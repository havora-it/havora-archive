"""bin/status (havora status, Checkmk) mit vorgegebenen Zuständen."""
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

STATUS = Path(__file__).resolve().parent.parent / "module" / "bin" / "status"
NOW = 1_800_000_000
UNITS_OK = {u: "active" for u in ("havora-archive-db.service", "havora-archive-index.service",
                                  "havora-archive-piler.service", "havora-archive-journal.service")}
INFO = {"total": 42, "last_arrived": NOW - 600, "oldest_arrived": NOW - 86400, "min_retained": NOW + 10 ** 8,
        "expired": 0, "triggers": ["havora_attachment_delete", "havora_rcpt_delete", "havora_retention_delete",
                                   "havora_retention_insert", "havora_retention_update"],
        "purge_enabled": False, "legal_holds": 1, "local_accounts_open": 0, "retention_too_short": 0}


# Stalwart hat in 24 h nichts angenommen; die Brücke zählt seit zwei Tagen
INTAKE_NONE = {"now": NOW, "hours": 24, "since": NOW - 30 * 86400, "covered_since": NOW - 30 * 86400,
               "events": []}
RECEIVED_SINCE = NOW - 2 * 86400


def minute(ts):
    return str(int(ts // 60 * 60))


def run(tmp_path, units=None, info=None, journal=None, verify=None, conf=None, port="1", milter="0",
        intake=None, acks=None):
    home, state = tmp_path / "home", tmp_path / "state"
    (home / "state").mkdir(parents=True, exist_ok=True)
    state.mkdir(exist_ok=True)
    if acks is not None:
        (state / "acks.jsonl").write_text("".join(json.dumps(a) + "\n" for a in acks))
    (home / "state" / "journal.json").write_text(json.dumps(journal if journal is not None else
                                                            {"archived": 42, "spool": 0, "failed": 0,
                                                             "last_archived": NOW - 600,
                                                             "received_since": RECEIVED_SINCE}))
    if verify is not None:
        (state / "verify.json").write_text(json.dumps(verify))
    (tmp_path / "archive.json").write_text(json.dumps(conf or {"retention_years": 10, "purge_expired": False,
                                                               "system_mail": False}))
    env = dict(os.environ, HAVORA_HOME=str(home), HAVORA_ARCHIVE_STATE=str(state),
               HAVORA_ARCHIVE_CONF=str(tmp_path / "archive.json"), HAVORA_ARCHIVE_NOW=str(NOW),
               HAVORA_ARCHIVE_UNITS=json.dumps(units or UNITS_OK), HAVORA_ARCHIVE_INFO=json.dumps(info or INFO),
               HAVORA_ARCHIVE_PORT_OK=port, HAVORA_ARCHIVE_MILTER_ERRORS=milter,
               HAVORA_ARCHIVE_INTAKE=intake if isinstance(intake, str) else json.dumps(intake or INTAKE_NONE))
    out = subprocess.run([str(STATUS)], env=env, capture_output=True, text=True, check=True).stdout
    services = {}
    for line in out.splitlines():
        state_, rest = line.split(" ", 1)
        name = rest.split('"')[1]
        services[name] = (int(state_), rest)
    assert set(services) == {"Archiv", "Archiv Journal", "Archiv Integrität", "Archiv Aufbewahrung"}
    return services


GOOD_VERIFY = {"time": NOW - 3600, "total": 42, "checked": 42, "failed": []}


def test_all_ok(tmp_path):
    s = run(tmp_path, verify=GOOD_VERIFY)
    assert {k: v[0] for k, v in s.items()} == dict.fromkeys(s, 0)
    assert "42 Mails, letzte archiviert vor 10 min" in s["Archiv"][1]
    assert "Stalwart hat in 24 h keine Mail angenommen" in s["Archiv"][1]
    assert "Legal Hold: 1 Adressen" in s["Archiv Aufbewahrung"][1]


def test_container_down_and_quiet(tmp_path):
    s = run(tmp_path, units=dict(UNITS_OK, **{"havora-archive-piler.service": "failed"}), verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 2 and "havora-archive-piler" in s["Archiv"][1]
    # Lange keine Mail: Über Stalwart kam nichts herein, das meldet havora-mail
    # („Mail Eingang“); das Archiv bleibt OK (Entscheidung 2026-11-16)
    s = run(tmp_path, info=dict(INFO, last_arrived=NOW - 4 * 86400), verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 0 and "keine Mail angenommen" in s["Archiv"][1]


def intake(*events):
    return dict(INTAKE_NONE, events=[{"time": t, "kind": k, "account": a} for t, k, a in events])


def test_accepted_and_archived(tmp_path):
    accepted = intake((NOW - 3600, "inbound", None), (NOW - 1800, "submission", "anna@muster.de"))
    journal = {"spool": 0, "failed": 0, "received_since": RECEIVED_SINCE,
               "received_minutes": {minute(NOW - 3601): 1, minute(NOW - 1801): 1}}
    s = run(tmp_path, journal=journal, intake=accepted, verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 0 and "alle 2 Mails, die Stalwart in 24 h angenommen hat" in s["Archiv"][1]
    assert "accepted=2|missing=0" in s["Archiv"][1]


def test_accepted_not_archived_is_crit(tmp_path):
    """Sofort CRIT, wenn angenommene Mails nicht bei der Brücke ankommen (z. B. Milter fehlt)."""
    accepted = intake((NOW - 3600, "inbound", None), (NOW - 1800, "submission", "anna@muster.de"))
    journal = {"spool": 0, "failed": 0, "received_since": RECEIVED_SINCE,
               "received_minutes": {minute(NOW - 3601): 1}}
    s = run(tmp_path, journal=journal, intake=accepted, verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 2 and "1 von 2 Mails" in s["Archiv"][1] and "missing=1" in s["Archiv"][1]
    # Brücke ganz ohne Mail
    s = run(tmp_path, journal=dict(journal, received_minutes={}), intake=accepted, verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 2 and "2 von 2 Mails" in s["Archiv"][1]


def test_grace_window_and_exceptions(tmp_path):
    journal = {"spool": 0, "failed": 0, "received_since": RECEIVED_SINCE, "received_minutes": {}}
    # Gerade angenommen (Karenz 5 min): noch kein Vergleich
    s = run(tmp_path, journal=journal, intake=intake((NOW - 120, "inbound", None)), verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 0 and "(1 gerade angenommen, Vergleich nach 5 min)" in s["Archiv"][1]
    # Dienstkonten havora-smtp-<modul> zählen nie (ins Archiv nur mit
    # archive.system_mail, die Brücke zählt sie getrennt): Umschalten von
    # system_mail führt nicht zu falschem CRIT
    system = intake((NOW - 3600, "submission", "havora-smtp-identity@muster.de"))
    assert run(tmp_path, journal=journal, intake=system, verify=GOOD_VERIFY)["Archiv"][0] == 0
    # Älter als 24 h zählt nicht mehr
    assert run(tmp_path, journal=journal, intake=intake((NOW - 25 * 3600, "inbound", None)),
               verify=GOOD_VERIFY)["Archiv"][0] == 0


def test_counting_starts_with_bridge_and_intake(tmp_path):
    """Vor dem Neustart der Brücke (Update) bzw. vor Beginn der Zählung in havora-mail kein Vergleich."""
    accepted = intake((NOW - 3600, "inbound", None))
    journal = {"spool": 0, "failed": 0, "received_since": NOW - 1800, "received_minutes": {}}
    s = run(tmp_path, journal=journal, intake=accepted, verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 0 and "seit 30 min keine Mail angenommen" in s["Archiv"][1]
    s = run(tmp_path, journal={"spool": 0, "failed": 0}, intake=accepted, verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 0 and "ohne Vergleich mit Stalwart" in s["Archiv"][1]
    late = dict(accepted, covered_since=NOW - 1800)
    journal = dict(journal, received_since=RECEIVED_SINCE)
    assert run(tmp_path, journal=journal, intake=late, verify=GOOD_VERIFY)["Archiv"][0] == 0


def test_intake_unavailable(tmp_path):
    s = run(tmp_path, intake="old", verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 0 and "havora-mail ohne intake" in s["Archiv"][1]
    s = run(tmp_path, intake="error:journalctl: kaputt", verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 3 and "journalctl: kaputt" in s["Archiv"][1]
    # Ohne archivierte Mail, aber angenommen: trotzdem CRIT
    s = run(tmp_path, info=dict(INFO, total=0, last_arrived=None), intake=intake((NOW - 3600, "inbound", None)),
            verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 2 and "noch keine Mail archiviert" in s["Archiv"][1]


def test_journal_states(tmp_path):
    assert run(tmp_path, port="0", verify=GOOD_VERIFY)["Archiv Journal"][0] == 2
    s = run(tmp_path, journal={"spool": 3, "failed": 0, "last_error_text": "weg"}, verify=GOOD_VERIFY)
    assert s["Archiv Journal"][0] == 1 and "3 Mails im Spool" in s["Archiv Journal"][1]
    assert "Kurzschluss" not in s["Archiv Journal"][1]
    s = run(tmp_path, journal={"spool": 3, "failed": 0, "last_error_text": "weg", "breaker": "open"},
            verify=GOOD_VERIFY)
    assert s["Archiv Journal"][0] == 1 and "Kurzschluss offen" in s["Archiv Journal"][1]
    assert run(tmp_path, journal={"spool": 0, "failed": 1}, verify=GOOD_VERIFY)["Archiv Journal"][0] == 2


@pytest.mark.parametrize("verify, state", [
    (None, 0),
    ({"time": NOW - 3600, "total": 42, "checked": 42, "failed": [7]}, 2),
    ({"time": NOW - 3600, "total": 42, "checked": 40, "failed": []}, 2),
    ({"time": NOW - 9 * 86400, "total": 42, "checked": 42, "failed": []}, 1),
])
def test_integrity(tmp_path, verify, state):
    assert run(tmp_path, verify=verify)["Archiv Integrität"][0] == state


def test_integrity_never_checked(tmp_path):
    """Neu eingerichtet: kein WARN bis zur ersten Prüfung durch den Timer."""
    s = run(tmp_path, info=dict(INFO, oldest_arrived=NOW - 86400))
    assert s["Archiv Integrität"][0] == 0 and "erste Prüfung mit dem Timer" in s["Archiv Integrität"][1]
    assert run(tmp_path, info=dict(INFO, total=0, oldest_arrived=None))["Archiv Integrität"][0] == 0
    s = run(tmp_path, info=dict(INFO, oldest_arrived=NOW - 9 * 86400))
    assert s["Archiv Integrität"][0] == 1 and "noch nicht geprüft" in s["Archiv Integrität"][1]


def test_retention_problems(tmp_path):
    s = run(tmp_path, info=dict(INFO, triggers=INFO["triggers"][:2]), verify=GOOD_VERIFY)
    assert s["Archiv Aufbewahrung"][0] == 2 and "Trigger" in s["Archiv Aufbewahrung"][1]
    s = run(tmp_path, info=dict(INFO, retention_too_short=3), verify=GOOD_VERIFY)
    assert s["Archiv Aufbewahrung"][0] == 2
    s = run(tmp_path, info=dict(INFO, purge_enabled=True), verify=GOOD_VERIFY)
    assert s["Archiv Aufbewahrung"][0] == 1 and "Löschen nach Ablauf im WebUI an" in s["Archiv Aufbewahrung"][1]
    assert run(tmp_path, info=dict(INFO, local_accounts_open=2), verify=GOOD_VERIFY)["Archiv Aufbewahrung"][0] == 2
    assert time.time() > 0


def test_setup_pending_only_after_30_min(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "setup.json").write_text(json.dumps({"pending": "DC startet", "pending_since": NOW - 600, "time": NOW}))
    assert run(tmp_path, verify=GOOD_VERIFY)["Archiv Aufbewahrung"][0] == 0
    (state / "setup.json").write_text(json.dumps({"pending": "DC startet", "pending_since": NOW - 3600, "time": NOW}))
    s = run(tmp_path, verify=GOOD_VERIFY)
    assert s["Archiv Aufbewahrung"][0] == 1 and "Einrichtung ausstehend: DC startet" in s["Archiv Aufbewahrung"][1]


def test_journal_socket_and_milter_errors(tmp_path):
    """Socket inaktiv bzw. keine Antwort: CRIT; Milter-Fehler bei Stalwart: WARN (ADR 0028, A2)."""
    units = dict(UNITS_OK, **{"havora-archive-journal.socket": "failed"})
    services = run(tmp_path, units=units)
    assert services["Archiv Journal"][0] == 2 and "havora-archive-journal.socket: failed" in services["Archiv Journal"][1]
    # Das Socket zählt nicht als Container des Archivs
    assert services["Archiv"][0] == 0
    state, text = run(tmp_path, port="0")["Archiv Journal"]
    assert state == 2 and "antwortet nicht" in text and "451" in text
    state, text = run(tmp_path, milter="3")["Archiv Journal"]
    assert state == 1 and "3 Milter-Fehler" in text and "milter_errors=3;1" in text
    state, text = run(tmp_path)["Archiv Journal"]
    assert state == 0 and "milter_errors=0;1" in text


def test_unit_states_one_systemctl_call(tmp_path):
    """Zustände der Units mit einem systemctl show (Blöcke je Unit, Reihenfolge der Argumente)."""
    import importlib.machinery
    import importlib.util
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls"
    fake = bindir / "systemctl"
    fake.write_text(f"""#!/bin/sh
echo "$*" >>{log}
first=1
for a in "$@"; do
	case $a in *.service|*.socket) ;; *) continue ;; esac
	[ $first = 1 ] || echo
	first=0
	case $a in *piler*) echo ActiveState=failed ;; *) echo ActiveState=active ;; esac
done
""")
    fake.chmod(0o755)
    loader = importlib.machinery.SourceFileLoader("archive_status", str(STATUS))
    spec = importlib.util.spec_from_loader("archive_status", loader)
    module = importlib.util.module_from_spec(spec)
    old_path = os.environ["PATH"]
    os.environ["PATH"] = f"{bindir}:{old_path}"
    os.environ.pop("HAVORA_ARCHIVE_UNITS", None)
    try:
        loader.exec_module(module)
        states = module.unit_states()
    finally:
        os.environ["PATH"] = old_path
    assert states == {u: ("failed" if "piler" in u else "active") for u in module.UNITS + [module.SOCKET]}
    assert len(log.read_text().splitlines()) == 1


def ack(until, missing=1, expected=2, by="thorsten", reason="Milter von Hand entfernt, Mails angefordert"):
    return {"time": until + 400, "by": by, "uid": 0, "reason": reason, "from": until - 7200, "until": until,
            "expected": expected, "missing": missing, "mails": []}


def compare_json(tmp_path, journal, accepted, acks=None):
    home, state = tmp_path / "home", tmp_path / "state"
    (home / "state").mkdir(parents=True, exist_ok=True)
    state.mkdir(exist_ok=True)
    (home / "state" / "journal.json").write_text(json.dumps(journal))
    if acks is not None:
        (state / "acks.jsonl").write_text("".join(json.dumps(a) + "\n" for a in acks))
    env = dict(os.environ, HAVORA_HOME=str(home), HAVORA_ARCHIVE_STATE=str(state), HAVORA_ARCHIVE_NOW=str(NOW),
               HAVORA_ARCHIVE_INTAKE=json.dumps(accepted))
    return json.loads(subprocess.run([str(STATUS), "compare"], env=env, capture_output=True, text=True,
                                     check=True).stdout)


def test_ack_covers_known_failures_only(tmp_path):
    """Quittung (havora archive ack): bis zu ihrem Ende OK mit Hinweis, neue Fehlfälle wieder CRIT."""
    accepted = intake((NOW - 7200, "inbound", None), (NOW - 3600, "submission", "anna@muster.de"))
    journal = {"spool": 0, "failed": 0, "received_since": RECEIVED_SINCE,
               "received_minutes": {minute(NOW - 7201): 1}}
    assert run(tmp_path, journal=journal, intake=accepted, verify=GOOD_VERIFY)["Archiv"][0] == 2
    until = int((NOW - 3000) // 60 * 60)
    s = run(tmp_path, journal=journal, intake=accepted, verify=GOOD_VERIFY, acks=[ack(until)])
    assert s["Archiv"][0] == 0, s["Archiv"]
    assert "quittiert: 1 fehlende Mails" in s["Archiv"][1] and "von thorsten am" in s["Archiv"][1]
    assert "Milter von Hand entfernt" in s["Archiv"][1] and "seit der Quittung" in s["Archiv"][1]
    # Neue Mail nach der Quittung fehlt: wieder CRIT, Hinweis bleibt
    later = intake((NOW - 7200, "inbound", None), (NOW - 3600, "submission", "anna@muster.de"),
                   (NOW - 1200, "inbound", None))
    s = run(tmp_path, journal=journal, intake=later, verify=GOOD_VERIFY, acks=[ack(until)])
    assert s["Archiv"][0] == 2 and "1 von 1 Mails, die Stalwart seit der Quittung" in s["Archiv"][1]
    assert "havora apply" in s["Archiv"][1] and "reload havora-mail-stalwart" not in s["Archiv"][1]
    # ... und bei der Brücke angekommen: OK
    arrived = dict(journal, received_minutes={minute(NOW - 7201): 1, minute(NOW - 1201): 1})
    s = run(tmp_path, journal=arrived, intake=later, verify=GOOD_VERIFY, acks=[ack(until)])
    assert s["Archiv"][0] == 0 and "alle 1 Mails" in s["Archiv"][1]
    # Übergaben vor der Grenze der Quittung zählen nicht für die Zeit danach
    before = dict(journal, received_minutes={minute(NOW - 7201): 1, minute(until - 30): 1})
    s = run(tmp_path, journal=before, intake=later, verify=GOOD_VERIFY, acks=[ack(until)])
    assert s["Archiv"][0] == 2


def test_ack_older_than_window(tmp_path):
    """Quittung, deren Zeitraum vor den 24 h liegt: kein Hinweis mehr, normaler Vergleich."""
    accepted = intake((NOW - 3600, "inbound", None))
    journal = {"spool": 0, "failed": 0, "received_since": RECEIVED_SINCE, "received_minutes": {}}
    s = run(tmp_path, journal=journal, intake=accepted, verify=GOOD_VERIFY, acks=[ack(NOW - 30 * 3600)])
    assert s["Archiv"][0] == 2 and "quittiert" not in s["Archiv"][1]
    # Unlesbare Zeilen im Protokoll stören nicht; die letzte gültige gilt
    home_state = tmp_path / "state" / "acks.jsonl"
    home_state.write_text(json.dumps(ack(int(NOW - 600) // 60 * 60)) + "\nkaputt\n")
    s = run(tmp_path, journal=journal, intake=accepted, verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 0 and "quittiert" in s["Archiv"][1]


def test_compare_json(tmp_path):
    accepted = intake((NOW - 3600, "inbound", None), (NOW - 1800, "submission", "havora-smtp-vault"),
                      (NOW - 60, "inbound", None))
    accepted["events"][0]["queue_id"] = "42"
    journal = {"received_since": RECEIVED_SINCE, "received_minutes": {}}
    res = compare_json(tmp_path, journal, accepted)
    assert res["comparable"] and (res["expected"], res["missing"], res["pending"]) == (1, 1, 1)
    assert res["until"] == NOW - 300 and res["from"] == NOW - 24 * 3600
    assert [e["queue_id"] for e in res["events"]] == ["42"] and res["previous_ack"] is None
    res = compare_json(tmp_path, journal, accepted, acks=[ack(int(NOW - 600) // 60 * 60)])
    assert res["missing"] == 0 and res["previous_ack"]["by"] == "thorsten"
    assert compare_json(tmp_path, {}, accepted) == {"comparable": False,
                                                    "reason": "die Journal-Brücke zählt noch nicht"}
