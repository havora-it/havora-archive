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


def run(tmp_path, units=None, info=None, journal=None, verify=None, conf=None, port="1"):
    home, state = tmp_path / "home", tmp_path / "state"
    (home / "state").mkdir(parents=True, exist_ok=True)
    state.mkdir(exist_ok=True)
    (home / "state" / "journal.json").write_text(json.dumps(journal if journal is not None else
                                                            {"archived": 42, "spool": 0, "failed": 0,
                                                             "last_archived": NOW - 600}))
    if verify is not None:
        (state / "verify.json").write_text(json.dumps(verify))
    (tmp_path / "archive.json").write_text(json.dumps(conf or {"retention_years": 10, "purge_expired": False,
                                                               "monitoring": {"max_quiet_hours": 72}}))
    env = dict(os.environ, HAVORA_HOME=str(home), HAVORA_ARCHIVE_STATE=str(state),
               HAVORA_ARCHIVE_CONF=str(tmp_path / "archive.json"), HAVORA_ARCHIVE_NOW=str(NOW),
               HAVORA_ARCHIVE_UNITS=json.dumps(units or UNITS_OK), HAVORA_ARCHIVE_INFO=json.dumps(info or INFO),
               HAVORA_ARCHIVE_PORT_OK=port)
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
    assert "Legal Hold: 1 Adressen" in s["Archiv Aufbewahrung"][1]


def test_container_down_and_quiet(tmp_path):
    s = run(tmp_path, units=dict(UNITS_OK, **{"havora-archive-piler.service": "failed"}), verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 2 and "havora-archive-piler" in s["Archiv"][1]
    s = run(tmp_path, info=dict(INFO, last_arrived=NOW - 4 * 86400), verify=GOOD_VERIFY)
    assert s["Archiv"][0] == 1


def test_journal_states(tmp_path):
    assert run(tmp_path, port="0", verify=GOOD_VERIFY)["Archiv Journal"][0] == 2
    s = run(tmp_path, journal={"spool": 3, "failed": 0, "last_error_text": "weg"}, verify=GOOD_VERIFY)
    assert s["Archiv Journal"][0] == 1 and "3 Mails im Spool" in s["Archiv Journal"][1]
    assert run(tmp_path, journal={"spool": 0, "failed": 1}, verify=GOOD_VERIFY)["Archiv Journal"][0] == 2


@pytest.mark.parametrize("verify, state", [
    (None, 1),
    ({"time": NOW - 3600, "total": 42, "checked": 42, "failed": [7]}, 2),
    ({"time": NOW - 3600, "total": 42, "checked": 40, "failed": []}, 2),
    ({"time": NOW - 9 * 86400, "total": 42, "checked": 42, "failed": []}, 1),
])
def test_integrity(tmp_path, verify, state):
    assert run(tmp_path, verify=verify)["Archiv Integrität"][0] == state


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
