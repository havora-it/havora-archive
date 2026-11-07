#!/usr/bin/python3 -I
"""Einlieferungswege ins Journal (tests/stalwart/run.sh): echtes Stalwart, journal.py, Senke.

Je Einlieferungsweg eine Mail mit eindeutigem Betreff; danach geprüft, ob
sie in der Senke (statt piler-smtp) mit den Envelope-Empfängern ankam.
Aufruf (im Pod): journal_paths.py <system_mail true|false> [all]
"""
import base64, json, smtplib, ssl, subprocess, sys, time, urllib.request, uuid
from email.message import EmailMessage
from pathlib import Path

SYSTEM_MAIL = sys.argv[1] == "true"
# Erwartung von Thorsten (Symptom): jede Mail im Archiv, auch die der Module
EXPECT_ALL = len(sys.argv) > 2 and sys.argv[2] == "all"
W = Path("/work"); SINK = W / "sink"
REC = "havora:Test-Recovery-1234567890"
SC = ["python3", "/mail/module/bin/stalwart-config", "--recovery", "--env-file", "/work/none.env"]
DOM = "muster.de"
CLIENTS = [{"module": "identity", "user": "havora-smtp-identity", "login": f"havora-smtp-identity@{DOM}",
            "sender_address": f"sso@{DOM}"},
           {"module": "vault", "user": "havora-smtp-vault", "login": f"havora-smtp-vault@{DOM}",
            "sender_address": f"vault@{DOM}"}]


def jmap(auth, calls, using=("urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail",
                             "urn:ietf:params:jmap:submission", "urn:stalwart:jmap")):
    req = urllib.request.Request("http://127.0.0.1:18080/jmap/", data=json.dumps(
        {"using": list(using), "methodCalls": calls}).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
    return json.loads(urllib.request.urlopen(req, timeout=30).read())["methodResponses"]


def plan():
    """Teilplan wie plan.json.j2 (MtaStageAuth, Milter 7358, Zustellung lokal)."""
    sender_rules, logins = {}, []
    for i, c in enumerate(CLIENTS):
        sender_rules[str(i)] = {"if": f"(authenticated_as == '{c['login']}' || authenticated_as == '{c['user']}')"
                                      f" && sender == '{c['sender_address']}'", "then": "false"}
        logins.append(f"authenticated_as == '{c['login']}' || authenticated_as == '{c['user']}'")
    system_rules = {} if SYSTEM_MAIL else {"0": {"if": " || ".join(logins), "then": "false"}}
    return {"objects": [
        {"object": "MtaStageAuth", "value": {
            "require": {"match": {}, "else": "listener != 'smtp'"},
            "saslMechanisms": {"match": {"0": {"if": "listener != 'smtp' && is_tls", "then": "[plain, login]"}},
                               "else": "false"},
            "mustMatchSender": {"match": sender_rules, "else": "true"}}},
        {"object": "MtaMilter", "match": ["port"], "value": {
            "host": "127.0.0.1", "port": 7358, "stages": {"data": True},
            "enable": {"match": system_rules, "else": "true"}, "tempFailOnError": True, "flagsAction": 0}},
        {"object": "MtaOutboundStrategy", "value": {"route": {"match": {"0": {
            "if": "is_local_domain(rcpt_domain)", "then": "'local'"}}, "else": "'local'"}}},
    ]}


def app_password(name):
    acc = jmap(REC, [["x:Account/get", {"ids": None, "properties": ["name"]}, "0"]])[0][1]["list"]
    aid = next(a["id"] for a in acc if a["name"] == name)
    r = jmap(REC, [["x:AppPassword/set", {"accountId": aid, "create": {"p": {
        "description": "jfix", "permissions": {"@type": "Inherit"}}}}, "0"]])[0][1]
    return r["created"]["p"]["secret"]


def msg(frm, to, subject):
    m = EmailMessage(); m["From"] = frm; m["To"] = to; m["Subject"] = subject
    m["Message-ID"] = f"<{uuid.uuid4()}@jfix>"; m.set_content("Test " + subject)
    return m


def smtp_send(port, frm, to, subject, login=None, tls=None):
    ctx = ssl._create_unverified_context()
    cls = smtplib.SMTP_SSL if tls == "implicit" else smtplib.SMTP
    kw = {"context": ctx} if tls == "implicit" else {}
    with cls("127.0.0.1", port, local_hostname="client.example.net", timeout=30, **kw) as s:
        if tls == "starttls":
            s.starttls(context=ctx)
        if login:
            s.login(*login)
        s.send_message(msg(frm, to, subject))


def jmap_send(user, pw, to, subject):
    auth = f"{user}@{DOM}:{pw}"
    sess = json.loads(urllib.request.urlopen(urllib.request.Request(
        "http://127.0.0.1:18080/jmap/session", headers={"Authorization": "Basic " + base64.b64encode(auth.encode()).decode()})).read())
    aid = sess["primaryAccounts"]["urn:ietf:params:jmap:mail"]
    r = jmap(auth, [["Mailbox/get", {"accountId": aid}, "m"], ["Identity/get", {"accountId": aid}, "i"]])
    drafts = next((b["id"] for b in r[0][1]["list"] if b.get("role") == "drafts"), r[0][1]["list"][0]["id"])
    idents = r[1][1]["list"]
    if not idents:
        idents = [jmap(auth, [["Identity/set", {"accountId": aid, "create": {"x": {
            "name": user, "email": f"{user}@{DOM}"}}}, "0"]])[0][1]["created"]["x"]]
    r = jmap(auth, [
        ["Email/set", {"accountId": aid, "create": {"d": {
            "mailboxIds": {drafts: True}, "keywords": {"$draft": True},
            "from": [{"email": f"{user}@{DOM}"}], "to": [{"email": to}], "subject": subject,
            "bodyValues": {"b": {"value": "Test " + subject}},
            "textBody": [{"partId": "b", "type": "text/plain"}]}}}, "e"],
        ["EmailSubmission/set", {"accountId": aid, "create": {"s": {
            "identityId": idents[0]["id"], "emailId": "#d"}}}, "s"]])
    sub = r[1][1]
    if not sub.get("created"):
        raise RuntimeError(f"EmailSubmission: {json.dumps(sub)[:300]}")


def archived():
    out = {}
    for j in sorted(SINK.glob("*.json")):
        env = json.loads(j.read_text())
        raw = j.with_suffix(".eml").read_bytes().decode(errors="replace")
        for line in raw.splitlines():
            if line.lower().startswith("subject:"):
                out[line.split(":", 1)[1].strip()] = env
    return out


def main():
    subprocess.run(SC + ["wait", "--timeout", "90"], check=True)
    Path("/work/plan.json").write_text(json.dumps(plan()))
    subprocess.run(SC + ["apply", "/work/plan.json"], check=True)
    Path("/work/clients.json").write_text(json.dumps(CLIENTS))
    subprocess.run(SC + ["smtp-accounts", DOM, "/work/clients.json", "/work/smtp"], check=True)
    alice = app_password("alice")
    tag = uuid.uuid4().hex[:6]
    cases = {  # Betreff -> (Weg, soll im Archiv)
        f"t25-{tag}": "SMTP 25 von außen an bob",
        f"t587-{tag}": "Submission 587 alice -> bob",
        f"t465-{tag}": "Submissions 465 alice -> bob",
        f"tjmap-{tag}": "JMAP EmailSubmission (Webmailer) alice -> bob",
        f"tidentity-{tag}": "Modul identity (havora-smtp-identity, 587) -> admin",
        f"tvault-{tag}": "Modul vault (havora-smtp-vault, 587) -> admin",
    }
    expect = {k: True for k in cases}
    expect[f"tidentity-{tag}"] = expect[f"tvault-{tag}"] = SYSTEM_MAIL or EXPECT_ALL
    errors = {}
    def go(subj, fn):
        try:
            fn()
        except Exception as e:  # Einlieferung selbst gescheitert
            errors[subj] = f"{type(e).__name__}: {str(e)[:200]}"
    go(f"t25-{tag}", lambda: smtp_send(2525, "ext@example.net", f"bob@{DOM}", f"t25-{tag}"))
    go(f"t587-{tag}", lambda: smtp_send(4587, f"alice@{DOM}", f"bob@{DOM}", f"t587-{tag}",
                                        (f"alice@{DOM}", alice), "starttls"))
    go(f"t465-{tag}", lambda: smtp_send(4465, f"alice@{DOM}", f"bob@{DOM}", f"t465-{tag}",
                                        (f"alice@{DOM}", alice), "implicit"))
    go(f"tjmap-{tag}", lambda: jmap_send("alice", alice, f"bob@{DOM}", f"tjmap-{tag}"))
    for mod, sender in (("identity", "sso"), ("vault", "vault")):
        pw = Path(f"/work/smtp/{mod}").read_text().strip()
        go(f"t{mod}-{tag}", lambda pw=pw, mod=mod, sender=sender: smtp_send(
            4587, f"{sender}@{DOM}", f"admin@{DOM}", f"t{mod}-{tag}",
            (f"havora-smtp-{mod}@{DOM}", pw), "starttls"))
    time.sleep(3)
    got = archived()
    bad = 0
    for subj, way in cases.items():
        if subj in errors:
            print(f"FEHLER {way}: Einlieferung gescheitert: {errors[subj]}"); bad += 1; continue
        ok = (subj in got) == expect[subj]
        bad += not ok
        print(f"{'OK    ' if ok else 'FEHLER'} {way}: im Archiv={subj in got} (soll {expect[subj]})"
              + (f" rcpt={got[subj]['rcpt']}" if subj in got else ""))
    print(f"Ergebnis system_mail={SYSTEM_MAIL}: {'OK' if not bad else f'{bad} FEHLER'}")
    return 1 if bad else 0


sys.exit(main())
