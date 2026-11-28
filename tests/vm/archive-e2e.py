#!/usr/bin/python3
"""E2E-Prüfungen für havora-archive auf dem Testserver (als root).

Nutzt die AD-Nutzer, TOTP-Secrets und Geräte-Passwörter aus identity-e2e.py
und mail-e2e.py (/root/identity-e2e.json, /root/mail-e2e.json). Gesendete
Mails (Betreff, Message-ID, Bytes) merkt es sich in /root/archive-e2e.json.

Aufruf: archive-e2e.py <schritt> [argumente], Schritte siehe main().
MAIL_ADDR: Adresse des Servers für SMTP (192.0.2.1 aus dem Namespace
extern, 127.0.0.1 vom Server).
"""
import contextlib
import grp
import hashlib
import http.client
import importlib.machinery
import importlib.util
import io
import json
import os
import pwd
import re
import secrets
import smtplib
import socket
import ssl
import stat
import subprocess
import sys
import time
import urllib.parse
import zipfile
from pathlib import Path

STATE = Path("/root/archive-e2e.json")
ROOT_PEM = "/root/e2e-acme-root.pem"
ADDR = os.environ.get("MAIL_ADDR", "127.0.0.1")
# WebUI nur über den Unix-Socket für Caddy (ab 0.6.0, ADR 0037); root kommt
# durch das Verzeichnis (0750 hv-archive:hv-proxy)
ARCHIVE_DIR = "/run/havora-proxy/archive"
ARCHIVE_SOCK = f"{ARCHIVE_DIR}/piler.sock"


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP über den Unix-Socket des WebUI (direkt an nginx, an Caddy vorbei)."""

    def __init__(self, path=ARCHIVE_SOCK, timeout=60):
        super().__init__("archive", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def ident():
    return load("identity_e2e", "/root/identity-e2e.py")


def mail():
    return load("mail_e2e", "/root/mail-e2e.py")


def domain():
    return ident().domain()


def state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(**values):
    data = state()
    data.update(values)
    STATE.write_text(json.dumps(data))


def fail(text):
    print(f"FEHLER {text}")
    sys.exit(1)


def env_file(path):
    values = {}
    for raw in Path(path).read_text().splitlines():
        key, sep, value = raw.strip().partition("=")
        if sep and not key.startswith("#"):
            values[key] = value
    return values


def db_run(query, user, password):
    """SQL in der Datenbank piler im gemeinsamen MariaDB, mit dem Client im
    Container havora-archive-piler (wie havora-archive), Passwort per Umgebung."""
    uid = subprocess.run(["id", "-u", "hv-archive"], capture_output=True, text=True, check=True).stdout.strip()
    return subprocess.run(["runuser", "-u", "hv-archive", "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}",
                           f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus", "podman",
                           "exec", "-i", "-e", "MYSQL_PWD", "havora-archive-piler",
                           "mysql", "-h", "169.254.1.3", "-u", user, "-N", "-B", "piler"],
                          input=query, capture_output=True, text=True, cwd="/",
                          env=dict(os.environ, MYSQL_PWD=password))


SCHEMA_ENV = "/srv/hv/archive/schema/schema.env"


def sql(query):
    """Als Eigentümer der Datenbank (wie havora-archive-schema), tab-getrennt."""
    owner = env_file(SCHEMA_ENV)
    done = db_run(query, owner["MYSQL_USER"], owner["MYSQL_PASSWORD"])
    if done.returncode != 0:
        fail(f"SQL: {done.stderr.strip()[-300:]}")
    return [line.split("\t") for line in done.stdout.splitlines() if line]


def piler_account():
    """Konto, mit dem mailpiler arbeitet (Laufzeitkonto, sonst der Eigentümer)."""
    env = env_file("/srv/hv/archive/conf/piler.env")
    return env["MYSQL_USER"], env["MYSQL_PASSWORD"]


def runtime_account():
    """True, wenn mailpiler ein eigenes Laufzeitkonto hat (F2, havora-core 0.51.0)."""
    return piler_account()[0] != env_file(SCHEMA_ENV)["MYSQL_USER"]


def sql_as_piler(query):
    return db_run(query, *piler_account())


def archive_host():
    """Sichtbarer Name des Archivs (domain.hostnames.archive, z. B. archiv.<domain>)."""
    return json.loads(Path("/etc/havora/archive.json").read_text())["hostname"]


def raw_mail(sender, to, subject, cc=None, eight_bit=False):
    """Mail als Bytes mit CRLF; eight_bit: Latin-1-Bytes und Punkt am Zeilenanfang (unverändert archiviert?)."""
    d = domain()
    mid = f"<archiv-e2e-{secrets.token_hex(8)}@{d}>"
    head = [f"From: {sender}", f"To: {', '.join(to)}"] + ([f"Cc: {', '.join(cc)}"] if cc else []) + [
        f"Subject: {subject}", f"Message-ID: {mid}", f"Date: {time.strftime('%a, %d %b %Y %H:%M:%S %z')}",
        "MIME-Version: 1.0"]
    if eight_bit:
        head += ["Content-Type: text/plain; charset=iso-8859-1", "Content-Transfer-Encoding: 8bit"]
        body = b"Gr\xfc\xdfe aus dem Archivtest\r\n.Zeile mit Punkt am Anfang\r\n\xe4\xf6\xfc\r\n"
    else:
        head += ["Content-Type: text/plain; charset=utf-8"]
        body = "Grüße aus dem Archivtest\r\n".encode()
    return ("\r\n".join(head) + "\r\n\r\n").encode() + body, mid


def submit(user, rcpts, raw):
    ctx = ssl.create_default_context(cafile=ROOT_PEM)
    with smtplib.SMTP(ADDR, 587, local_hostname="client.e2e", timeout=60) as s:
        s._host = f"mail.{domain()}"
        s.starttls(context=ctx)
        s.login(f"{user}@{domain()}", mail().device(user))
        refused = s.sendmail(f"{user}@{domain()}", rcpts, raw, mail_options=["BODY=8BITMIME"])
    if refused:
        fail(f"abgelehnt: {refused}")


def remember(kind, subject, mid, raw, rcpts):
    mails = state().get("mails", {})
    mails[kind] = {"subject": subject, "message_id": mid, "sha256": hashlib.sha256(raw).hexdigest(),
                   "raw": raw.decode("latin-1"), "rcpts": rcpts}
    save(mails=mails)


def step_send():
    """Vom Server über 587 (Geräte-Passwort von e2e-anna): intern, nach außen, mit Bcc."""
    d = domain()
    tok = secrets.token_hex(3)
    anna, bert, carl = f"e2e-anna@{d}", f"e2e-bert@{d}", f"e2e-carl@{d}"
    cases = {
        "intern": ([bert], [bert], True),
        "aussen": (["extern@e2e-ziel.example.net"], ["extern@e2e-ziel.example.net"], False),
        "bcc": ([bert], [bert, carl, "bcc-extern@e2e-ziel.example.net"], False),
    }
    for kind, (to, rcpts, eight_bit) in cases.items():
        subject = f"archiv-{kind}-{tok}"
        raw, mid = raw_mail(f"Anna <{anna}>", to, subject, eight_bit=eight_bit)
        submit("e2e-anna", rcpts, raw)
        remember(kind, subject, mid, raw, rcpts)
        print(f"OK {kind}: {subject} an {', '.join(rcpts)}")


def step_send_inbound():
    """Von außen über 25 (Namespace extern) an e2e-bert, ohne Anmeldung."""
    d = domain()
    subject = f"archiv-eingang-{secrets.token_hex(3)}"
    raw, mid = raw_mail("Lieferant <info@e2e-lieferant.example.net>", [f"e2e-bert@{d}"], subject)
    ctx = ssl._create_unverified_context()
    with smtplib.SMTP(ADDR, 25, local_hostname="mx.e2e-lieferant.example.net", timeout=60) as s:
        s.starttls(context=ctx)
        s.sendmail("info@e2e-lieferant.example.net", [f"e2e-bert@{d}"], raw)
    remember("eingang", subject, mid, raw, [f"e2e-bert@{d}"])
    print(f"OK eingehend über 25: {subject}")


def step_send_paths():
    """Weitere Einlieferungswege von e2e-anna an e2e-bert (intern): 465 (TLS,
    Geräte-Passwort) und Webmailer (JMAP-EmailSubmission mit dem Passwort der
    Webmailer-Sitzung, wie Bulwark). Beide laufen bei Stalwart durch
    queue_message und damit durch den Journal-Milter."""
    d = domain()
    anna, bert = f"e2e-anna@{d}", f"e2e-bert@{d}"
    m = mail()
    subject = f"archiv-submissions-{secrets.token_hex(3)}"
    raw, mid = raw_mail(f"Anna <{anna}>", [bert], subject)
    with m.smtp_client(465) as s:
        s.login(anna, m.device("e2e-anna"))
        refused = s.sendmail(anna, [bert], raw)
    if refused:
        fail(f"465 abgelehnt: {refused}")
    remember("submissions", subject, mid, raw, [bert])
    print(f"OK submissions (465): {subject} an {bert}")

    subject = f"archiv-webmail-{secrets.token_hex(3)}"
    _jar, _session, secret = m.webmail_login("e2e-anna")
    auth = m.basic(anna, secret)
    host = f"webmail.{d}"
    using = ("urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail", "urn:ietf:params:jmap:submission")
    status, _, body = m.https(host, "GET", "/jmap/session", {"Authorization": auth})
    if status != 200:
        fail(f"JMAP-Sitzung über {host}: {status}")
    acc = json.loads(body)["primaryAccounts"]["urn:ietf:params:jmap:mail"]
    boxes, idents = m.jmap(host, auth, [["Mailbox/get", {"accountId": acc}, "0"],
                                        ["Identity/get", {"accountId": acc}, "1"]], using)
    drafts = next((b["id"] for b in boxes["list"] if b.get("role") == "drafts"), boxes["list"][0]["id"])
    ident_id = next((i["id"] for i in idents["list"] if i["email"].lower() == anna), None)
    if ident_id is None:
        (res,) = m.jmap(host, auth, [["Identity/set", {"accountId": acc, "create": {"i": {
            "name": "Anna", "email": anna}}}, "0"]], using)
        ident_id = res["created"]["i"]["id"]
    created, submitted = m.jmap(host, auth, [
        ["Email/set", {"accountId": acc, "create": {"e": {
            "mailboxIds": {drafts: True}, "keywords": {"$draft": True},
            "from": [{"name": "Anna", "email": anna}], "to": [{"email": bert}], "subject": subject,
            "bodyValues": {"b": {"value": "Grüße aus dem Webmailer"}},
            "textBody": [{"partId": "b", "type": "text/plain"}]}}}, "0"],
        ["EmailSubmission/set", {"accountId": acc, "create": {"s": {
            "identityId": ident_id, "emailId": "#e"}}}, "1"]], using)
    if not submitted.get("created"):
        fail(f"EmailSubmission abgelehnt: {json.dumps(submitted)[:300]}")
    (got,) = m.jmap(host, auth, [["Email/get", {"accountId": acc, "ids": [created["created"]["e"]["id"]],
                                                "properties": ["messageId"]}, "0"]], using)
    mid = "<" + got["list"][0]["messageId"][0] + ">"
    remember("webmail", subject, mid, b"", [bert])
    print(f"OK webmail (JMAP-EmailSubmission über {host}): {subject} an {bert}")


def system_mail_archived():
    """archive.system_mail aus der Antwortdatei (Standard false)."""
    import yaml
    answers = yaml.safe_load(Path("/var/lib/havora/havora.yaml").read_text()) or {}
    return bool((answers.get("archive") or {}).get("system_mail", False))


def step_send_system():
    """Systemmails der Module wie Authelia (Anmeldecode) und Vaultwarden: Konto
    havora-smtp-<modul> über 127.0.0.1:4587 (STARTTLS, App-Passwort aus
    /srv/hv/mail/smtp/<modul>, Absender smtp.sender) an e2e-bert. Ins Archiv
    nur mit archive.system_mail (ADR 0028), geprüft mit system-check."""
    d = domain()
    bert = f"e2e-bert@{d}"
    sent = {}
    for module in ("identity", "vault"):
        clients = json.loads(Path("/srv/hv/mail/etc/smtp-accounts.json").read_text())
        client = next((c for c in clients if c["module"] == module), None)
        if client is None:
            fail(f"kein Sendekonto für {module} in smtp-accounts.json: {clients}")
        password = Path(f"/srv/hv/mail/smtp/{module}").read_text().strip()
        subject = f"archiv-system-{module}-{secrets.token_hex(3)}"
        raw, mid = raw_mail(f"<{client['sender_address']}>", [bert], subject)
        with smtplib.SMTP("127.0.0.1", 4587, local_hostname="localhost", timeout=60) as s:
            s._host = f"mail.{d}"
            s.starttls(context=ssl.create_default_context(cafile=ROOT_PEM))
            s.login(client["login"], password)
            refused = s.sendmail(client["sender_address"], [bert], raw)
        if refused:
            fail(f"{module}: abgelehnt: {refused}")
        sent[module] = {"subject": subject, "message_id": mid}
        print(f"OK Systemmail {module} ({client['login']}, 4587): {subject} an {bert}")
    save(system_mails=sent)


def step_system_check():
    """Systemmails im Archiv genau dann, wenn archive.system_mail. Ohne: erst
    warten, bis die zuletzt gesendete Nutzermail (webmail) archiviert ist,
    dann noch 30 s, damit ein Fehlen nicht nur Verzögerung ist."""
    want = system_mail_archived()
    mails = state()["system_mails"]
    deadline = time.time() + 300
    if want:
        step_wait_subjects({f"system-{k}": v["subject"] for k, v in mails.items()}, deadline)
        print("OK Systemmails im Archiv (archive.system_mail: true)")
        return
    step_wait("webmail")
    time.sleep(30)
    found = {k: v["subject"] for k, v in mails.items() if archived(v["subject"]) is not None}
    if found:
        fail(f"Systemmails im Archiv trotz archive.system_mail: false: {found}")
    print(f"OK Systemmails ({', '.join(mails)}) nicht im Archiv (archive.system_mail: false, ADR 0028)")


def step_wait_subjects(subjects, deadline):
    for kind, subject in subjects.items():
        while archived(subject) is None:
            if time.time() > deadline:
                fail(f"{kind} ({subject}) nach 5 min nicht im Archiv")
            time.sleep(5)
        print(f"OK im Archiv: {kind} ({subject}), ID {archived(subject)}")


def step_send_one(kind, user, rcpt):
    raw, mid = raw_mail(f"<{user}@{domain()}>", [rcpt], f"archiv-{kind}-{secrets.token_hex(3)}")
    subject = re.search(rb"Subject: (\S+)", raw).group(1).decode()
    submit(user, [rcpt], raw)
    remember(kind, subject, mid, raw, [rcpt])
    print(f"OK {kind}: {subject}")


def archived(subject):
    rows = sql(f"SELECT id FROM metadata WHERE CAST(subject AS CHAR) = '{subject}';\n")
    return int(rows[0][0]) if rows else None


def step_wait(*kinds):
    mails = state()["mails"]
    deadline = time.time() + 300
    for kind in kinds or mails:
        subject = mails[kind]["subject"]
        while archived(subject) is None:
            if time.time() > deadline:
                fail(f"{kind} ({subject}) nach 5 min nicht im Archiv")
            time.sleep(5)
        print(f"OK im Archiv: {kind} ({subject}), ID {archived(subject)}")


def step_envelope():
    """Envelope-Empfänger (auch Bcc) in der Tabelle rcpt und als X-Piler-Envelope-To in der Mail."""
    for kind, m in state()["mails"].items():
        mid = archived(m["subject"])
        if mid is None:
            fail(f"{kind} fehlt")
        rcpts = {r[0] for r in sql(f"SELECT `to` FROM rcpt WHERE id = {mid};\n")}
        missing = {r.lower() for r in m["rcpts"]} - rcpts
        if missing:
            fail(f"{kind}: Envelope-Empfänger fehlen im Archiv: {missing} (da: {rcpts})")
        print(f"OK {kind}: Empfänger im Archiv {sorted(rcpts)}")
    bcc = state()["mails"]["bcc"]
    text = export_one(archived(bcc["subject"]))
    head = text.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    for r in bcc["rcpts"]:
        if f"X-Piler-Envelope-To: {r.lower()}" not in head:
            fail(f"X-Piler-Envelope-To: {r} fehlt in der archivierten Mail")
    if "e2e-carl" in head.split("X-Havora-Journal:")[1].split("\r\n", 1)[1]:
        fail("Bcc-Empfänger steht in den Kopfzeilen der Mail selbst")
    print("OK Bcc: X-Piler-Envelope-To für alle Empfänger, nicht in den Kopfzeilen der Mail")


def export_one(mid):
    uid = subprocess.run(["id", "-u", "hv-archive"], capture_output=True, text=True, check=True).stdout.strip()
    work = f"/var/piler/export/.e2e-{mid}"
    cmd = f"rm -rf {work}; mkdir -p {work} && cd {work} && pilerexport -w 'id={mid}' -i piler1 >/dev/null; cat {work}/*.eml 2>/dev/null; cd /; rm -rf {work}"
    done = subprocess.run(["runuser", "-u", "hv-archive", "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}", f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus", "podman",
                           "exec", "havora-archive-piler", "su", "-s", "/bin/sh", "piler", "-c", cmd],
                          capture_output=True, cwd="/")
    if not done.stdout:
        # Ersatz: pilerget gibt die Mail entschlüsselt aus
        piler_id = sql(f"SELECT piler_id FROM metadata WHERE id = {mid};\n")[0][0]
        done = subprocess.run(["runuser", "-u", "hv-archive", "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}", f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
                               "podman", "exec", "havora-archive-piler", "su", "-s", "/bin/sh", "piler", "-c",
                               f"pilerget {piler_id}"], capture_output=True, cwd="/")
    if not done.stdout:
        fail(f"Mail {mid} nicht lesbar: {done.stderr[-300:]!r}")
    return done.stdout


def step_unchanged(kind="intern"):
    """Archivierte Mail = gesendete Bytes (vor den Kopfzeilen von piler und der Brücke, ohne letztes CRLF)."""
    m = state()["mails"][kind]
    raw = m["raw"].encode("latin-1")
    data = export_one(archived(m["subject"]))
    lines = data.split(b"\r\n")
    while lines and lines[0].startswith((b"X-Piler-Envelope-To:", b"X-Havora-Journal")):
        lines.pop(0)
    body = b"\r\n".join(lines)
    if body.rstrip(b"\r\n") != raw.rstrip(b"\r\n"):
        Path("/root/archive-e2e-diff.eml").write_bytes(data)
        fail(f"{kind}: archivierte Mail weicht ab (gesendet {len(raw)} Byte, archiviert {len(body)} Byte, "
             "/root/archive-e2e-diff.eml)")
    print(f"OK {kind}: Byte für Byte wie gesendet (8 Bit, Punkt am Zeilenanfang), SHA-256 {m['sha256'][:16]}…")


# --- WebUI ------------------------------------------------------------------

class Web:
    """WebUI über Caddy (https://archive.<domain>, Authelia) bzw. direkt über den Unix-Socket mit Remote-User."""

    def __init__(self, user, direct=False):
        self.direct, self.user = direct, user
        self.host = archive_host()
        self.cookies = {}
        if not direct:
            self.cookies.update(ident().second_factor(user).cookies)

    def connect(self):
        if self.direct:
            return UnixHTTPConnection(timeout=60)
        ctx = ssl.create_default_context(cafile=ROOT_PEM)
        conn = http.client.HTTPConnection("127.0.0.1", 443, timeout=60)
        conn.sock = ctx.wrap_socket(socket.create_connection(("127.0.0.1", 443), timeout=60),
                                    server_hostname=self.host)
        return conn

    def request(self, method, path, body=None):
        conn = self.connect()
        h = {"Host": self.host}
        if self.direct:
            h["Remote-User"] = self.user
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if body is not None:
            body = urllib.parse.urlencode(body)
            h["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        for name, value in r.getheaders():
            if name.lower() == "set-cookie":
                key, _, rest = value.partition("=")
                self.cookies[key] = rest.split(";", 1)[0]
        return r.status, dict((k.lower(), v) for k, v in r.getheaders()), data.decode("utf-8", "replace")

    def get(self, path):
        for _ in range(6):
            status, headers, text = self.request("GET", path)
            if status in (301, 302, 303) and headers.get("location"):
                loc = urllib.parse.urlsplit(headers["location"])
                if loc.netloc and loc.netloc != self.host:
                    return status, headers, text
                path = loc.path + (f"?{loc.query}" if loc.query else "")
                continue
            return status, headers, text
        fail(f"zu viele Weiterleitungen: {path}")

    def login(self):
        status, headers, text = self.get("/")
        if status != 200 or "search" not in text.lower():
            fail(f"{self.user}: Anmeldung am Archiv: HTTP {status} {headers.get('location', '')} {text[:200]}")
        return text

    def search(self):
        status, _, text = self.request("POST", "/search-helper.php", {
            "searchtype": "expert", "search": "", "sort": "date", "order": "0", "page": "0", "ref": ""})
        if status != 200:
            fail(f"{self.user}: Suche HTTP {status}")
        return text


def subjects_of(kinds):
    mails = state()["mails"]
    return {k: mails[k]["subject"] for k in kinds.split(",") if k}


def step_web(user, visible, hidden="", mode="caddy"):
    """Nutzer sieht genau seine Mails (visible), andere nicht (hidden)."""
    w = Web(user, direct=(mode == "direct"))
    # Direkt nach einem Neustart von piler (Wiederherstellung, Neustart)
    # scheitert der erste LDAP-Bind mitunter („cannot bind to ldaps://dc…“),
    # piler leitet dann auf login.php (403): bis 2 min erneut, sichtbar
    start = time.time()
    while True:
        if time.time() - start > 120:
            w.login()
            break
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                w.login()
            break
        except SystemExit:
            time.sleep(10)
            w = Web(user, direct=(mode == "direct"))
    if time.time() - start > 1:
        print(f"OK Hinweis: Anmeldung von {user} erst nach {int(time.time() - start)} s (LDAP nach Neustart)")
    text = w.search()
    for kind, subject in subjects_of(visible).items():
        if subject not in text:
            fail(f"{user} sieht {kind} ({subject}) nicht")
    for kind, subject in subjects_of(hidden).items():
        if subject in text:
            fail(f"{user} sieht {kind} ({subject}), soll nicht")
    print(f"OK {user} ({'über Caddy und Authelia' if mode == 'caddy' else 'Remote-User direkt'}): "
          f"sieht {visible or '-'}, nicht {hidden or '-'}")
    return w


def step_headers(user, kind, expect, mode="caddy"):
    """Kopfzeilen einer Mail: Prüfer mit Envelope (Bcc), Nutzer ohne, fremde Mail verweigert."""
    w = Web(user, direct=(mode == "direct"))
    w.login()
    mid = archived(state()["mails"][kind]["subject"])
    # Download der Mail (EML): so, wie der Nutzer sie bekommt
    _, _, text = w.get(f"/index.php?route=message/download&id={mid}")
    if expect == "denied":
        if "no permission" not in text or state()["mails"][kind]["subject"] in text:
            fail(f"{user}: Kopfzeilen von {kind} nicht verweigert: {text[:200]}")
        print(f"OK {user}: fremde Mail {kind} verweigert")
    elif expect == "envelope":
        if "X-Piler-Envelope-To" not in text or "e2e-carl" not in text:
            fail(f"{user}: Envelope (Bcc) fehlt in den Kopfzeilen von {kind}")
        print(f"OK {user}: Mail {kind} (EML) mit Envelope-Empfängern (Bcc e2e-carl)")
    elif expect == "no-envelope":
        if state()["mails"][kind]["subject"] not in text:
            fail(f"{user}: Mail {kind} nicht erhalten: {text[:200]}")
        if "X-Piler-Envelope-To" in text or "e2e-carl" in text or "X-Havora-Journal" in text:
            fail(f"{user}: sieht Envelope bzw. Bcc in {kind}")
        print(f"OK {user}: Mail {kind} (EML) ohne Envelope, Bcc und Journal-Kopfzeilen")


def step_local_login_denied():
    s = UnixHTTPConnection(timeout=30)
    for path in ("/login.php", "/index.php?route=login/login"):
        s.request("POST", path, body="username=admin&password=pilerrocks",
                  headers={"Host": archive_host(), "Content-Type": "application/x-www-form-urlencoded"})
        r = s.getresponse()
        r.read()
        if r.status != 403:
            fail(f"{path}: HTTP {r.status}, erwartet 403")
    rows = sql("SELECT username FROM user WHERE password <> '!havora-sso-only';\n")
    if rows:
        fail(f"lokale Konten mit Passwort: {rows}")
    print("OK lokale Anmeldung (admin/pilerrocks) 403, lokale Konten gesperrt")


def step_ports():
    """WebUI nur über den Unix-Socket für hv-proxy, Milter 127.0.0.1:7358 nur für hv-mail (und root)."""
    probe = "import socket,sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=5)"
    for port, allowed in ((7358, "hv-mail"),):
        for user, ok in (("nobody", False), (allowed, True), ("hv-archive", False)):
            done = subprocess.run(["runuser", "-u", user, "--", "python3", "-c", probe, str(port)],
                                  capture_output=True, text=True, cwd="/")
            if (done.returncode == 0) != ok:
                fail(f"{user} → 127.0.0.1:{port}: {'verbunden' if done.returncode == 0 else 'abgewiesen'}")
        print(f"OK 127.0.0.1:{port}: {allowed} ja, nobody und hv-archive abgewiesen")
    st = os.stat(ARCHIVE_DIR)
    owner = (pwd.getpwuid(st.st_uid).pw_name, grp.getgrgid(st.st_gid).gr_name, oct(st.st_mode & 0o7777))
    if owner != ("hv-archive", "hv-proxy", "0o750") or not stat.S_ISSOCK(os.stat(ARCHIVE_SOCK).st_mode):
        fail(f"{ARCHIVE_DIR}: {owner}, erwartet hv-archive hv-proxy 0750 mit Socket piler.sock")
    probe = "import socket,sys; socket.socket(socket.AF_UNIX).connect(sys.argv[1])"
    for user, ok in (("nobody", False), ("hv-mail", False), ("hv-dms", False), ("hv-proxy", True)):
        try:
            pwd.getpwnam(user)
        except KeyError:
            continue
        done = subprocess.run(["runuser", "-u", user, "--", "python3", "-c", probe, ARCHIVE_SOCK],
                              capture_output=True, text=True, cwd="/")
        if (done.returncode == 0) != ok:
            fail(f"{user} → {ARCHIVE_SOCK}: {'verbunden' if done.returncode == 0 else 'abgewiesen'}")
    print(f"OK WebUI nur über {ARCHIVE_SOCK} (0750 hv-archive:hv-proxy): hv-proxy ja, nobody und hv-mail nein")


def step_forged_remote_user():
    """Ein Client kann Remote-User an Caddy vorbei nicht setzen: ohne Anmeldung zu Authelia."""
    ctx = ssl.create_default_context(cafile=ROOT_PEM)
    host = archive_host()
    conn = http.client.HTTPSConnection("127.0.0.1", 443, timeout=30, context=ctx)
    conn.sock = ctx.wrap_socket(socket.create_connection(("127.0.0.1", 443)), server_hostname=host)
    conn.request("GET", "/", headers={"Host": host, "Remote-User": "e2e-anna"})
    r = conn.getresponse()
    r.read()
    # Authelia antwortet je nach Accept mit 302 oder 401, beide mit Ziel sso
    if r.status not in (302, 401) or not r.getheader("Location", "").startswith(f"https://sso.{domain()}/"):
        fail(f"mit gefälschtem Remote-User: HTTP {r.status} {r.getheader('Location')}")
    print(f"OK gefälschter Remote-User ohne Anmeldung: HTTP {r.status} zu Authelia")


def step_delete_denied():
    """Löschen vor Ablauf: weder als piler (WebUI, pilerpurge) noch per Frist-Verkürzung."""
    mid = archived(state()["mails"]["intern"]["subject"])
    before = int(sql("SELECT COUNT(*) FROM metadata;\n")[0][0])
    year = time.localtime().tm_year
    checks = [(f"DELETE FROM metadata WHERE id = {mid};", "DELETE metadata"),
              (f"UPDATE metadata SET deleted = 1 WHERE id = {mid};", "deleted=1"),
              (f"DELETE FROM rcpt WHERE id = {mid};", "DELETE rcpt"),
              (f"UPDATE metadata SET digest = 'x' WHERE id = {mid};", "Prüfsumme ändern")]
    if not runtime_account():
        fail("mailpiler arbeitet als Eigentümer der Datenbank, nicht mit dem Laufzeitkonto")
    checks += [("DROP TRIGGER havora_retention_delete;", "Trigger entfernen"),
               ("DROP TABLE metadata;", "Tabelle löschen"),
               ("TRUNCATE TABLE rcpt;", "Tabelle leeren"),
               ("ALTER TABLE metadata DROP COLUMN digest;", "Tabelle ändern"),
               ("CREATE TRIGGER havora_x BEFORE DELETE ON metadata FOR EACH ROW SET @x = 1;", "Trigger anlegen")]
    for query, what in checks:
        done = sql_as_piler(query + "\n")
        if done.returncode == 0:
            fail(f"als piler möglich: {what}")
        print(f"OK als piler verweigert: {what} ({done.stderr.strip().splitlines()[-1][:90]})")
    done = sql_as_piler(f"UPDATE metadata SET retained = UNIX_TIMESTAMP() - 10 WHERE id = {mid};\n")
    (retained,) = sql(f"SELECT YEAR(FROM_UNIXTIME(retained)), MONTH(FROM_UNIXTIME(retained)), "
                      f"DAY(FROM_UNIXTIME(retained)) FROM metadata WHERE id = {mid};\n")
    years = json.loads(Path("/etc/havora/archive.json").read_text())["retention_years"]
    if retained != [str(year + years + 1), "1", "1"]:
        fail(f"Frist nach Verkürzungsversuch {retained}, erwartet {year + years + 1}-01-01")
    print(f"OK Frist verkürzen wirkt nicht: aufbewahrt bis {year + years}-12-31")
    uid = subprocess.run(["id", "-u", "hv-archive"], capture_output=True, text=True, check=True).stdout.strip()
    sql("UPDATE `option` SET `value` = '1' WHERE `key` = 'enable_purge';\n")
    done = subprocess.run(["runuser", "-u", "hv-archive", "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}", f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus", "podman",
                           "exec", "havora-archive-piler", "su", "-s", "/bin/sh", "piler", "-c",
                           "/usr/libexec/piler/pilerpurge.py"], capture_output=True, text=True, cwd="/")
    after = int(sql("SELECT COUNT(*) FROM metadata WHERE deleted = 0;\n")[0][0])
    subprocess.run(["havora-archive", "setup", "--timeout", "60"], capture_output=True)
    if re.search(r"command denied|Access denied", done.stdout + done.stderr):
        fail(f"pilerpurge: Rechte des Laufzeitkontos reichen nicht: {(done.stdout + done.stderr)[-300:]}")
    if after != before:
        fail(f"pilerpurge hat gelöscht: {before} → {after} ({done.stdout[-200:]} {done.stderr[-200:]})")
    print(f"OK pilerpurge (Löschen nach Ablauf an) löscht nichts vor Ablauf ({after} Mails), setup stellt aus")
    status = subprocess.run(["/usr/share/havora/modules/archive/bin/status"], capture_output=True, text=True).stdout
    if not re.search(r'^0 "Archiv Aufbewahrung"', status, re.M):
        fail(f"Archiv Aufbewahrung nicht OK: {status}")


def in_piler(script, user="piler"):
    uid = subprocess.run(["id", "-u", "hv-archive"], capture_output=True, text=True, check=True).stdout.strip()
    return subprocess.run(["runuser", "-u", "hv-archive", "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}",
                           f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus", "podman", "exec",
                           "havora-archive-piler", "su", "-s", "/bin/sh", user, "-c", script],
                          capture_output=True, text=True, cwd="/", timeout=900)


def step_runtime_rights():
    """Laufzeitkonto: Rechte wie in havora-mariadb, und sie reichen für Statistik, Indexer und Purge-Lauf."""
    done = sql_as_piler("SHOW GRANTS;\n")
    grants = done.stdout
    if done.returncode != 0 or "`piler`.*" not in grants:
        fail(f"SHOW GRANTS: {done.stdout[-300:]} {done.stderr[-300:]}")
    for forbidden in ("ALL PRIVILEGES", " DROP", " ALTER", " TRIGGER", "CREATE,", " INDEX"):
        if forbidden in grants.split("`piler`.*")[0].split("\n")[-1]:
            fail(f"Laufzeitkonto hat {forbidden.strip()}: {grants}")
    line = [g for g in grants.splitlines() if "`piler`.*" in g][0]
    print(f"OK Laufzeitkonto {piler_account()[0]}: {line.split(' TO ')[0]}")
    jobs = [("Statistik (generate_stats.php)", "php /usr/libexec/piler/generate_stats.php --webui /var/piler/www",
             "piler"),
            ("pilerstats", "pilerstats", "piler"),
            ("Indexer (indexer.delta.sh)", "/usr/libexec/piler/indexer.delta.sh", "piler"),
            ("Purge-Lauf (purge.sh)", "/usr/libexec/piler/purge.sh", "piler")]
    for what, script, user in jobs:
        if script.split()[0].startswith("/usr/libexec") and in_piler(f"test -x {script.split()[0]}").returncode:
            print(f"OK {what}: nicht im Image, übersprungen")
            continue
        done = in_piler(script, user)
        text = done.stdout + done.stderr
        if re.search(r"command denied|Access denied|denied to user", text):
            fail(f"{what}: Rechte des Laufzeitkontos reichen nicht: {text[-400:]}")
        print(f"OK {what}: Exit {done.returncode}, keine Rechtefehler ({' '.join(text.split())[-120:]})")


def step_retention_change(years):
    """Neue Frist: havora-archive-schema erneuert die Trigger, Frist aller Mails angehoben."""
    years = int(years)
    data = json.loads(subprocess.run(["havora-archive", "info"], capture_output=True, text=True,
                                     check=True).stdout)
    if len(data["triggers"]) != 5:
        fail(f"Trigger nach neuer Frist: {data['triggers']}")
    mid = archived(state()["mails"]["intern"]["subject"])
    (retained,) = sql(f"SELECT YEAR(FROM_UNIXTIME(retained)) FROM metadata WHERE id = {mid};\n")[0]
    year = time.localtime().tm_year
    if int(retained) != year + years + 1:
        fail(f"Frist nach neuer Vorgabe bis {retained}, erwartet {year + years + 1}-01-01")
    (body,) = sql("SELECT ACTION_STATEMENT FROM information_schema.TRIGGERS "
                  "WHERE TRIGGER_NAME = 'havora_retention_insert';\n")[0]
    if f"+ {years} + 1, 1)" not in body.replace("\\n", " "):
        fail(f"Einfüge-Trigger ohne neue Frist: {body[:200]}")
    print(f"OK Frist {years} Jahre: Trigger erneuert, Mails aufbewahrt bis {year + years}-12-31")


def step_webui_delete_denied(user="e2e-anna"):
    """Prüfer (auch Verwalter) können im WebUI nichts löschen (ENABLE_DELETE=0)."""
    w = Web(user, direct=True)
    w.login()
    mid = archived(state()["mails"]["intern"]["subject"])
    status, _, text = w.request("POST", "/bulkremove.php", {"idlist": str(mid), "reason": "e2e"})
    if sql(f"SELECT deleted FROM metadata WHERE id = {mid};\n")[0][0] != "0":
        fail("über das WebUI gelöscht")
    print(f"OK WebUI: Löschen von {mid} als {user} wirkungslos (HTTP {status})")


def step_tamper():
    """Eine Datei im Store verändern: verify erkennt es (Exit 2, Status CRIT), Original zurück: OK."""
    store = Path("/srv/hv/archive/store")
    mid = archived(state()["mails"]["aussen"]["subject"])
    piler_id = sql(f"SELECT piler_id FROM metadata WHERE id = {mid};\n")[0][0]
    files = [p for p in store.rglob(f"{piler_id}.m")]
    if not files:
        fail(f"Datei zu {piler_id} nicht im Store")
    path = files[0]
    original = path.read_bytes()
    try:
        data = bytearray(original)
        data[len(data) // 2] ^= 0x01
        path.write_bytes(bytes(data))
        done = subprocess.run(["havora-archive", "verify"], capture_output=True, text=True)
        status = subprocess.run(["/usr/share/havora/modules/archive/bin/status"], capture_output=True,
                                text=True).stdout
        if done.returncode != 2 or str(mid) not in done.stdout:
            fail(f"verify erkennt die Änderung nicht: {done.returncode} {done.stdout} {done.stderr}")
        if not re.search(rf'^2 "Archiv Integrität" .*ID {mid}', status, re.M):
            fail(f"Status nicht CRIT: {status}")
        print(f"OK eine Bit geändert in {path.name}: verify meldet Mail {mid} (Exit 2), Archiv Integrität CRIT")
    finally:
        path.write_bytes(original)
    done = subprocess.run(["havora-archive", "verify"], capture_output=True, text=True)
    if done.returncode != 0:
        fail(f"verify nach dem Zurücksetzen: {done.stdout} {done.stderr}")
    print(f"OK nach dem Zurücksetzen: {done.stdout.strip()}")


def step_export():
    today = time.strftime("%Y-%m-%d")
    out = Path("/root/archive-e2e-export.zip")
    out.unlink(missing_ok=True)
    done = subprocess.run(["havora-archive", "export", "--from", today, "--to", today, "--out", str(out)],
                          capture_output=True, text=True)
    if done.returncode != 0:
        fail(f"export: {done.stdout} {done.stderr}")
    total = int(sql("SELECT COUNT(*) FROM metadata WHERE deleted = 0 AND "
                    "DATE(FROM_UNIXTIME(arrived)) = CURDATE();\n")[0][0])
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        emls = [n for n in names if n.startswith("mails/")]
        if len(emls) != total or not {"index.csv", "SHA256SUMS", "LIESMICH.txt"} <= set(names):
            fail(f"Export: {len(emls)} Mails (erwartet {total}), Dateien {names[:5]}")
        sums = z.read("SHA256SUMS").decode().splitlines()
        for line in sums:
            digest, name = line.split("  ", 1)
            if hashlib.sha256(z.read(name)).hexdigest() != digest:
                fail(f"SHA256SUMS stimmt nicht für {name}")
        index = z.read("index.csv").decode("utf-8-sig")
        for kind, m in state()["mails"].items():
            if m["subject"] not in index:
                fail(f"{kind} fehlt in index.csv")
        bcc_line = next(line for line in index.splitlines() if state()["mails"]["bcc"]["subject"] in line)
        if f"e2e-carl@{domain()}" not in bcc_line:
            fail(f"Bcc-Empfänger fehlt in index.csv: {bcc_line}")
    # Nur Mails einer Adresse
    done = subprocess.run(["havora-archive", "export", "--from", today, "--to", today, "--address",
                           f"e2e-carl@{domain()}", "--out", "/root/archive-e2e-carl.zip"], capture_output=True, text=True)
    with zipfile.ZipFile("/root/archive-e2e-carl.zip") as z:
        index = z.read("index.csv").decode("utf-8-sig")
        if state()["mails"]["bcc"]["subject"] not in index or state()["mails"]["aussen"]["subject"] in index:
            fail("Export nach Adresse e2e-carl: falsche Auswahl")
    print(f"OK Export (Z3): {len(emls)} Mails als EML, index.csv, SHA256SUMS stimmt; nach Adresse (Bcc-Empfänger) "
          f"nur dessen Mails; {done.stdout.strip()}")


def step_spool():
    """piler aus: Mail geht in den Spool (Stalwart nimmt an), Status WARN, danach nachgeliefert."""
    ctl = ["systemctl", "--user", "-M", "hv-archive@"]
    subprocess.run([*ctl, "stop", "havora-archive-piler.service"], check=True)
    try:
        step_send_one("spool", "e2e-anna", f"e2e-bert@{domain()}")
        time.sleep(3)
        journal = json.loads(Path("/srv/hv/archive/state/journal.json").read_text())
        if journal.get("spool") != 1:
            fail(f"Spool: {journal}")
        status = subprocess.run(["/usr/share/havora/modules/archive/bin/status"], capture_output=True,
                                text=True).stdout
        if not re.search(r'^1 "Archiv Journal" .*1 Mails im Spool', status, re.M):
            fail(f"Status Journal nicht WARN: {status}")
        print("OK piler gestoppt: Stalwart nimmt an, Mail im Spool, Archiv Journal WARN")
    finally:
        subprocess.run([*ctl, "start", "havora-archive-piler.service"], check=True, timeout=900)
    step_wait("spool")
    journal = json.loads(Path("/srv/hv/archive/state/journal.json").read_text())
    if journal.get("spool"):
        fail(f"Spool nicht leer: {journal}")
    print("OK nach dem Start von piler nachgeliefert, Spool leer")


def step_piler_hang():
    """piler angehalten (Freezer, wie ein hängender Prozess): Einlieferung über 587 in unter 15 s, Spool, nachgeliefert.

    Kurzschluss: Nur die erste Mail wartet das Zeitbudget ab, die folgenden gehen sofort in den Spool.
    """
    ctl = ["systemctl", "--user", "-M", "hv-archive@"]
    journal_json = Path("/srv/hv/archive/state/journal.json")
    followers = ["haenger2", "haenger3", "haenger4"]
    subprocess.run([*ctl, "freeze", "havora-archive-piler.service"], check=True)
    try:
        frozen = subprocess.run([*ctl, "show", "-P", "FreezerState", "havora-archive-piler.service"],
                                capture_output=True, text=True).stdout.strip()
        if frozen != "frozen":
            fail(f"piler nicht angehalten (FreezerState {frozen})")
        start = time.monotonic()
        step_send_one("haenger", "e2e-anna", f"e2e-bert@{domain()}")
        took = time.monotonic() - start
        print(f"MESSUNG Einlieferung 587 bei angehaltenem piler: {took:.1f} s")
        if took >= 15:
            fail(f"Einlieferung dauerte {took:.1f} s (Zeitbudget der Brücke 10 s)")
        journal = json.loads(journal_json.read_text())
        if journal.get("spool") != 1 or "binnen" not in (journal.get("last_error_text") or ""):
            fail(f"Spool nach Zeitüberschreitung: {journal}")
        if journal.get("breaker") != "open":
            fail(f"Kurzschluss nach Zeitüberschreitung nicht offen: {journal}")
        print(f"OK piler angehalten: Stalwart nimmt nach {took:.1f} s an, Mail im Spool ({journal['last_error_text']}), "
              "Kurzschluss offen")
        times = []
        for kind in followers:
            start = time.monotonic()
            step_send_one(kind, "e2e-anna", f"e2e-bert@{domain()}")
            times.append(time.monotonic() - start)
        print("MESSUNG Einlieferung 587 bei offenem Kurzschluss: " + ", ".join(f"{t:.1f} s" for t in times))
        if max(times) >= 5:
            fail(f"Folgemails warteten trotz Kurzschluss: {times}")
        journal = json.loads(journal_json.read_text())
        if journal.get("spool") != 1 + len(followers) or journal.get("breaker_direct", 0) < len(followers):
            fail(f"Folgemails nicht direkt im Spool: {journal}")
        state_, text = journal_status()
        if state_ != 1 or "Kurzschluss offen" not in text:
            fail(f"Status zeigt den Kurzschluss nicht: {state_} {text}")
        print(f"OK Kurzschluss: {len(followers)} Folgemails ohne Wartezeit im Spool (höchstens {max(times):.1f} s), "
              f"Status WARN ({text[:80]})")
    finally:
        subprocess.run([*ctl, "thaw", "havora-archive-piler.service"], check=True)
    step_wait("haenger", *followers)
    deadline = time.time() + 180
    while True:
        journal = json.loads(journal_json.read_text())
        if not journal.get("spool") and journal.get("breaker") == "closed":
            break
        if time.time() > deadline:
            fail(f"Spool nach der Nachlieferung nicht leer bzw. Kurzschluss nicht zu: {journal}")
        time.sleep(5)
    print("OK nach dem Fortsetzen von piler nachgeliefert, Spool leer, Kurzschluss zu")


def journal_status():
    status = subprocess.run(["/usr/share/havora/modules/archive/bin/status"], capture_output=True, text=True).stdout
    found = re.search(r'^(\d) "Archiv Journal" (.*)$', status, re.M)
    if not found:
        fail(f"kein Statusdienst Archiv Journal: {status}")
    return int(found.group(1)), found.group(2)


def step_journal_down():
    """Socket und Brücke aus: Stalwart weist vorläufig ab (451), Status CRIT; danach WARN (Milter-Fehler)."""
    ctl = ["systemctl", "--user", "-M", "hv-archive@"]
    subprocess.run([*ctl, "stop", "havora-archive-journal.socket", "havora-archive-journal.service"], check=True)
    try:
        state_, text = journal_status()
        if state_ != 2 or "Socket der Journal-Brücke nicht aktiv" not in text:
            fail(f"Status ohne Socket nicht CRIT: {state_} {text}")
        print(f"OK Socket aus: Archiv Journal CRIT ({text[:80]})")
        raw, _ = raw_mail(f"<e2e-anna@{domain()}>", [f"e2e-bert@{domain()}"], "archiv-ohne-bruecke")
        try:
            submit("e2e-anna", [f"e2e-bert@{domain()}"], raw)
        except smtplib.SMTPDataError as e:
            if e.smtp_code // 100 != 4:
                fail(f"erwartet 4xx, bekommen {e.smtp_code} {e.smtp_error!r}")
            print(f"OK Brücke aus: Stalwart weist vorläufig ab ({e.smtp_code} {e.smtp_error.decode(errors='replace')[:60]})")
        else:
            fail("Stalwart hat ohne Journal-Brücke angenommen")
    finally:
        subprocess.run([*ctl, "start", "havora-archive-journal.socket", "havora-archive-journal.service"],
                       check=True, timeout=600)
    state_, text = journal_status()
    if state_ != 1 or "Milter-Fehler im Log von Stalwart" not in text:
        fail(f"Status nach dem Ausfall nicht WARN (Milter-Fehler): {state_} {text}")
    print(f"OK danach Archiv Journal WARN ({text[:80]})")


def step_journal_restart():
    """Socket-Aktivierung: Brücke gestoppt bzw. im Neustart, Stalwart nimmt trotzdem an (kein 451)."""
    ctl = ["systemctl", "--user", "-M", "hv-archive@"]
    listener = subprocess.run(["ss", "-Hltnp", "sport = :7358"], capture_output=True, text=True).stdout
    if "systemd" not in listener or "pasta" in listener or "rootlessport" in listener:
        fail(f"127.0.0.1:7358 hält nicht systemd: {listener}")
    print(f"OK 127.0.0.1:7358 hält systemd ({' '.join(listener.split())[:80]})")
    before = json.loads(Path("/srv/hv/archive/state/journal.json").read_text()).get("started")
    # 1. Brücke gestoppt, Socket aktiv: die erste Mail startet sie
    subprocess.run([*ctl, "stop", "havora-archive-journal.service"], check=True)
    step_send_one("aktiviert", "e2e-anna", f"e2e-bert@{domain()}")
    active = subprocess.run([*ctl, "is-active", "havora-archive-journal.service"], capture_output=True,
                            text=True).stdout.strip()
    if active not in ("active", "activating"):
        fail(f"Brücke nach Mail nicht gestartet: {active}")
    print(f"OK Brücke gestoppt: Mail angenommen, Brücke per Socket gestartet ({active})")
    # 2. Neustart wie auto-update/apply, währenddessen Mails
    subprocess.run([*ctl, "restart", "--no-block", "havora-archive-journal.service"], check=True)
    for i in range(3):
        step_send_one(f"neustart-{i}", "e2e-anna", f"e2e-bert@{domain()}")
        time.sleep(1)
    step_wait("aktiviert", "neustart-0", "neustart-1", "neustart-2")
    after = json.loads(Path("/srv/hv/archive/state/journal.json").read_text()).get("started")
    if after == before:
        fail("Brücke wurde nicht neu gestartet (journal.json started unverändert)")
    print("OK Neustart der Brücke: alle Mails angenommen und archiviert, kein 451")


def step_retention():
    """havora module purge archive verweigert, solange Mails in der Frist liegen (retention.check)."""
    check = subprocess.run(["/usr/share/havora/modules/archive/bin/retention"], capture_output=True, text=True)
    if check.returncode != 1 or "in der Frist" not in check.stdout:
        fail(f"retention.check: Exit {check.returncode}, {check.stdout.strip()} {check.stderr.strip()[-200:]}")
    print(f"OK retention.check: {check.stdout.strip()}")
    # mail mit nennen: archive allein lehnt core schon vorher ab (archive wird von
    # mail gebraucht). Die Aufbewahrungspflicht prüft core für alle genannten
    # Module, bevor irgendetwas gelöscht wird.
    done = subprocess.run(["havora", "module", "purge", "archive", "mail", "--confirm", "archive",
                           "--confirm", "mail"], capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, timeout=600)
    text = done.stdout + done.stderr
    if done.returncode == 0 or "purge verweigert: archive" not in text or "in der Frist" not in text:
        fail(f"purge nicht verweigert: Exit {done.returncode}: {text.strip()[-400:]}")
    if not Path("/srv/hv/archive/store").is_dir() or sql("SELECT COUNT(*) FROM metadata;")[0][0] == "0":
        fail("Archiv nach dem verweigerten purge nicht mehr da")
    print(f"OK havora module purge archive verweigert (Exit {done.returncode}): "
          f"{' '.join(text.split())[-160:]}")


ZFS_RESTORE = ["rpool/hv/archive", "rpool/hv/archive/store", "rpool/hv/archive/index", "rpool/hv/mariadb/data"]


def zfs(*args):
    done = subprocess.run(["zfs", *args], capture_output=True, text=True)
    if done.returncode != 0:
        fail(f"zfs {' '.join(args)}: {done.stderr.strip()[-300:]}")
    return done.stdout


def user_systemctl(user, *args):
    done = subprocess.run(["systemctl", "--user", "-M", f"{user}@", *args], capture_output=True, text=True)
    if done.returncode != 0:
        fail(f"systemctl --user -M {user}@ {' '.join(args)}: {done.stderr.strip()[-300:]}")


def step_snapshot():
    """Atomarer Snapshot über rpool/hv (wie havora snapshot auto), Stand merken."""
    name = f"e2e-restore-{int(time.time())}"
    zfs("snapshot", "-r", f"rpool/hv@{name}")
    count = int(sql("SELECT COUNT(*) FROM metadata;")[0][0])
    save(restore={"snapshot": name, "count": count})
    print(f"OK Snapshot rpool/hv@{name} mit {count} Mails")


def step_restore():
    """Nach einer neuen Mail und einer gelöschten Mail-Datei: Archiv und MariaDB auf den Snapshot
    zurück, danach derselbe Stand und verify OK."""
    info = state()["restore"]
    snap = info["snapshot"]
    # Schaden: Mail-Datei im Store gelöscht (verify muss ihn finden)
    files = sorted(Path("/srv/hv/archive/store/data").rglob("*.m"))
    if not files:
        fail("keine Mail-Datei im Store")
    files[0].unlink()
    done = subprocess.run(["havora-archive", "verify"], capture_output=True, text=True)
    if done.returncode == 0:
        fail("verify nach gelöschter Mail-Datei OK")
    print(f"OK Mail-Datei {files[0].name} gelöscht, verify meldet es (Exit {done.returncode})")
    user_systemctl("hv-archive", "stop", "havora-archive-pod.service")
    user_systemctl("hv-mariadb", "stop", "havora-mariadb.service")
    for dataset in ZFS_RESTORE:
        zfs("rollback", "-r", f"{dataset}@{snap}")
    print(f"OK zurückgesetzt auf @{snap}: {', '.join(ZFS_RESTORE)}")
    user_systemctl("hv-mariadb", "start", "havora-mariadb.service")
    done = subprocess.run(["havora", "apply"], capture_output=True, text=True, timeout=3600)
    if done.returncode != 0:
        fail(f"apply nach dem Zurücksetzen: {done.stdout[-400:]} {done.stderr[-400:]}")
    deadline = time.time() + 900
    while time.time() < deadline:
        ok = subprocess.run(["systemctl", "--user", "-M", "hv-archive@", "is-active", "havora-archive-piler.service"],
                            capture_output=True, text=True).stdout.strip() == "active"
        if ok:
            break
        time.sleep(10)
    count = int(sql("SELECT COUNT(*) FROM metadata;")[0][0])
    if count != info["count"]:
        fail(f"nach dem Zurücksetzen {count} Mails, erwartet {info['count']}")
    if archived(state()["mails"]["restore"]["subject"]) is not None:
        fail("Mail nach dem Snapshot noch im Archiv")
    done = subprocess.run(["havora-archive", "verify"], capture_output=True, text=True)
    if done.returncode != 0:
        fail(f"verify nach dem Zurücksetzen: {done.stdout.strip()} {done.stderr.strip()}")
    print(f"OK {count} Mails wie im Snapshot, Mail danach nicht mehr da, verify: {done.stdout.strip()}")


def step_stats():
    """havora-archive stats nach den ersten Mails: plausible Zahlen, keine Inhalte."""
    done = subprocess.run(["havora-archive", "stats", "--json"], capture_output=True, text=True)
    if done.returncode != 0:
        fail(f"stats: {done.stderr.strip()[-300:]}")
    if "@" in done.stdout or any(m["subject"] in done.stdout for m in state()["mails"].values()):
        fail("stats enthält Adressen oder Betreffs")
    doc = json.loads(done.stdout)
    (total,) = sql("SELECT COUNT(*) FROM metadata WHERE deleted = 0;")[0]
    m, c, s = doc["messages"], doc["counters"], doc["size"]
    # nur die Testmails, die wirklich im Archiv sind (Journaling prüft wait)
    sent = sum(1 for mail in state()["mails"].values() if archived(mail["subject"]) is not None)
    problems = []
    if m["total"] != int(total) or m["total"] < sent:
        problems.append(f"total {m['total']} (Datenbank {total}, Testmails im Archiv {sent})")
    if not m["last_24h"] >= sent or m["last_30d"] < m["last_24h"]:
        problems.append(f"Fenster {m['last_hour']}/{m['last_24h']}/{m['last_7d']}/{m['last_30d']}")
    if c["received"] < m["total"]:
        problems.append(f"counter.rcvd {c['received']} < {m['total']}")
    if not (s["original"] > 0 and s["stored"] > 0 and s["database"] > 0):
        problems.append(f"Größen {s}")
    store = doc["storage"]["store"]
    if not store or store["used"] <= 0 or store["available"] <= 0:
        problems.append(f"Store {store}")
    if doc["queue"]["error"]:
        problems.append(f"{doc['queue']['error']} Mails in error/")
    if doc["url"] != f"https://{archive_host()}/":
        problems.append(f"url {doc['url']}")
    if problems:
        fail("stats unplausibel: " + "; ".join(problems))
    print(f"OK stats: {m['total']} Mails, rcvd {c['received']}, Duplikate {c['duplicate']}, "
          f"{s['original']} B original / {s['stored']} B gespeichert, Datenbank {s['database']} B, "
          f"Store {store['used']} B belegt, Spool {doc['queue']['spool']}, Reichweite {doc['rate']['days_left']} Tage")


def status_line(name, command=("/usr/share/havora/modules/archive/bin/status",)):
    out = subprocess.run(list(command), capture_output=True, text=True, timeout=300).stdout
    found = re.search(rf'^(\d) "{re.escape(name)}" (.*)$', out, re.M)
    if not found:
        fail(f"kein Statusdienst {name}: {out}")
    return int(found.group(1)), found.group(2)


def step_intake_ok():
    """Angenommene Mails (havora-mail intake) alle bei der Brücke: Archiv OK; Mail Eingang OK.

    Mails der letzten 5 min zählen noch nicht (Karenz): bis 9 min warten,
    bis mindestens die Nutzermails (587, 465, Webmailer, 25) verglichen sind."""
    deadline = time.time() + 540
    while True:
        state_, text = status_line("Archiv")
        found = re.search(r"alle (\d+) Mails, die Stalwart", text)
        if state_ == 0 and found and int(found.group(1)) >= 4:
            break
        if state_ != 0 or time.time() > deadline:
            fail(f"Archiv: {state_} {text}")
        time.sleep(20)
    print(f"OK Archiv: {text[:160]}")
    state_, text = status_line("Mail Eingang", ("havora-mail", "status"))
    if state_ != 0 or "letzte Mail von außen vor" not in text:
        fail(f"Mail Eingang: {state_} {text}")
    print(f"OK Mail Eingang: {text[:160]}")
    intake = json.loads(subprocess.run(["havora-mail", "intake", "--json"], capture_output=True, text=True,
                                       check=True).stdout)
    system = [e for e in intake["events"] if (e["account"] or "").startswith("havora-smtp-")]
    if not system:
        fail(f"intake: keine Mail der Dienstkonten erkannt: {intake['events']}")
    print(f"OK intake: {intake['inbound']} von außen, {intake['submission']} versandt, davon {len(system)} "
          "von Dienstkonten (ausgenommen ohne archive.system_mail)")


def step_intake_missing(count):
    """Angenommene Mails fehlen im Archiv: Archiv CRIT mit „<count> von …“ (bis 9 min, Karenz 5 min)."""
    deadline = time.time() + 540
    while True:
        state_, text = status_line("Archiv")
        if state_ == 2 and re.search(rf"(^|\s){count} von \d+ Mails, die Stalwart", text):
            break
        if time.time() > deadline:
            fail(f"Archiv nicht CRIT mit {count} fehlenden: {state_} {text}")
        time.sleep(20)
    print(f"OK Archiv CRIT: {text[:200]}")


def step_milter_off():
    """Journal-Milter aus Stalwart entfernen (Fehlkonfiguration), Mail senden: angenommen, nicht archiviert."""
    plan = Path("/root/e2e-milter-off.json")
    plan.write_text(json.dumps({"objects": [{"object": "MtaMilter", "match": ["port"], "absent": True,
                                             "value": {"port": 7358}}]}))
    sc = ["/usr/share/havora/modules/mail/bin/stalwart-config", "--env-file", "/srv/hv/mail/stalwart.env"]
    done = subprocess.run([*sc, "apply", str(plan)], capture_output=True, text=True, timeout=300)
    if done.returncode not in (0, 3):
        fail(f"stalwart-config apply: {done.returncode} {done.stderr.strip()[-300:]}")
    milters = subprocess.run([*sc, "get", "MtaMilter"], capture_output=True, text=True, check=True).stdout
    if '"port": 7358' in milters:
        fail(f"Milter 7358 noch da: {milters[:300]}")
    before = json.loads(Path("/srv/hv/archive/state/journal.json").read_text()).get("received", 0)
    step_send_one("ohne-milter", "e2e-anna", f"e2e-bert@{domain()}")
    time.sleep(20)
    after = json.loads(Path("/srv/hv/archive/state/journal.json").read_text()).get("received", 0)
    if after != before or archived(state()["mails"]["ohne-milter"]["subject"]) is not None:
        fail(f"Mail trotz fehlendem Milter bei der Brücke ({before} → {after})")
    print("OK Milter entfernt: Stalwart nimmt an, die Brücke bekommt nichts")


def step_ack():
    """havora archive ack: CRIT quittieren; danach OK mit Hinweis, Protokoll und Journal; ohne Fehlfall nichts."""
    state_, text = status_line("Archiv")
    if state_ != 2:
        fail(f"Archiv vor der Quittung nicht CRIT: {state_} {text}")
    found = re.search(r"(\d+) von \d+ Mails, die Stalwart", text)
    reason = "E2E: Milter von Hand entfernt, Mails beim Absender angefordert"
    done = subprocess.run(["havora", "archive", "ack", "--reason", reason, "--yes"], capture_output=True, text=True,
                          timeout=300)
    if done.returncode != 0:
        fail(f"ack: {done.returncode} {done.stdout[-300:]} {done.stderr[-300:]}")
    print(f"OK {done.stdout.strip().splitlines()[-1][:160]}")
    state_, text = status_line("Archiv")
    if state_ != 0 or f"quittiert: {found.group(1)} fehlende Mails" not in text or reason not in text:
        fail(f"Archiv nach der Quittung: {state_} {text}")
    print(f"OK Archiv: {text[:220]}")
    acks = [json.loads(x) for x in Path("/var/lib/havora-archive/acks.jsonl").read_text().splitlines()]
    if acks[-1]["reason"] != reason or acks[-1]["missing"] != int(found.group(1)) or not acks[-1]["mails"]:
        fail(f"Protokoll: {acks[-1]}")
    journal = subprocess.run(["journalctl", "-q", "--no-pager", "-t", "havora-archive", "-g", "Archiv quittiert"],
                             capture_output=True, text=True, timeout=60).stdout
    if reason not in journal:
        fail(f"Quittung nicht im Journal: {journal[-300:]}")
    print(f"OK Protokoll und Journal: {journal.strip().splitlines()[-1][:200]}")
    again = subprocess.run(["havora", "archive", "ack", "--reason", reason, "--yes"], capture_output=True,
                           text=True, timeout=300)
    if again.returncode != 1 or "Nichts zu quittieren" not in again.stdout:
        fail(f"zweite Quittung ohne Fehlfall: {again.returncode} {again.stdout[-200:]} {again.stderr[-200:]}")
    print("OK ohne neuen Fehlfall nichts zu quittieren")


def step_count():
    print(f"OK {sql('SELECT COUNT(*) FROM metadata;')[0][0]} Mails im Archiv")


def main():
    args = sys.argv[2:]
    steps = {"send": step_send, "send-inbound": step_send_inbound, "send-paths": step_send_paths,
             "send-system": step_send_system, "system-check": step_system_check,
             "send-one": lambda: step_send_one(*args), "wait": lambda: step_wait(*args),
             "envelope": step_envelope, "unchanged": lambda: step_unchanged(*args),
             "web": lambda: step_web(*args), "headers": lambda: step_headers(*args),
             "local-login": step_local_login_denied, "ports": step_ports,
             "forged-remote-user": step_forged_remote_user, "delete-denied": step_delete_denied,
             "webui-delete": lambda: step_webui_delete_denied(*args), "tamper": step_tamper,
             "export": step_export, "spool": step_spool, "piler-hang": step_piler_hang, "journal-down": step_journal_down,
             "journal-restart": step_journal_restart, "count": step_count, "stats": step_stats,
             "retention": step_retention, "runtime-rights": step_runtime_rights,
             "retention-change": lambda: step_retention_change(*args), "snapshot": step_snapshot, "restore": step_restore,
             "intake-ok": step_intake_ok, "intake-missing": lambda: step_intake_missing(*args),
             "milter-off": step_milter_off, "ack": step_ack}
    steps[sys.argv[1]]()


if __name__ == "__main__":
    main()
