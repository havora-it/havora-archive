"""havora-archive stats: Kennzahlen wie die Statusseite von mailpiler, nur aggregiert."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parent.parent / "sbin" / "havora-archive"
loader = importlib.machinery.SourceFileLoader("havora_archive_stats", str(PATH))
spec = importlib.util.spec_from_loader("havora_archive_stats", loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)

NOW = 1_800_000_000
DAY = 86400


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Archiv mit Spool, Fehlerverzeichnis, Beacons, verify.json und journal.json."""
    home, state = tmp_path / "home", tmp_path / "state"
    for d in ("spool/0", "spool/1", "error", "stat", "state"):
        (home / d).mkdir(parents=True)
    (home / "spool" / "0" / "4000000000abc").write_bytes(b"x")
    (home / "spool" / "1" / "4000000000def").write_bytes(b"x")
    (home / "error" / "4000000000fff").write_bytes(b"x")
    for name, ts in (("indexer", NOW - 600), ("purge", NOW - DAY)):
        (home / "stat" / name).write_text("")
        os.utime(home / "stat" / name, (ts, ts))
    (home / "state" / "journal.json").write_text(json.dumps({
        "archived": 40, "spooled": 2, "failed": 1, "spool": 0, "last_archived": NOW - 60,
        "last_error": NOW - 3600, "last_error_text": "550 <chef@muster.de> abgelehnt", "started": NOW - DAY}))
    state.mkdir()
    (state / "verify.json").write_text(json.dumps({"time": NOW - 2 * DAY, "duration": 1.5, "total": 40,
                                                   "checked": 40, "failed": [], "exit": 0}))
    conf = tmp_path / "archive.json"
    conf.write_text(json.dumps({"retention_years": 10, "hostname": "archiv.muster.de"}))
    monkeypatch.setattr(cli, "HOME", home)
    monkeypatch.setattr(cli, "STATE", state)
    monkeypatch.setattr(cli, "CONF", conf)
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    queries = []

    def rows(statements, owner=False):
        assert not owner, "stats nur mit dem Laufzeitkonto"
        queries.append(statements)
        return [
            # Mails: gesamt, 60 min, 24 h, 7 Tage, 30 Tage, älteste, neueste
            ["40", "1", "5", "14", "30", str(NOW - 100 * DAY), str(NOW - 60)],
            # counter: rcvd, virus, duplicate, ignore, size, stored_size
            ["42", "0", "2", "0", "4200000", "1400000"],
            # Größe der Datenbank, enable_purge
            ["327680", "1"],
        ]

    monkeypatch.setattr(cli, "rows", rows)
    usage = {"store": {"used": 2_000_000, "available": 9_000_000_000, "logical": 4_000_000},
             "index": {"used": 800_000, "available": 9_000_000_000, "logical": 900_000}}
    monkeypatch.setattr(cli, "dataset_usage", lambda path: usage.get(path.name))
    return queries


def test_stats_json(archive, capsys, monkeypatch):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    assert cli.main(["stats", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["url"] == "https://archiv.muster.de/"
    assert doc["messages"] == {"total": 40, "last_hour": 1, "last_24h": 5, "last_7d": 14, "last_30d": 30,
                               "oldest_arrived": NOW - 100 * DAY, "last_arrived": NOW - 60}
    assert doc["counters"] == {"received": 42, "virus": 0, "duplicate": 2, "ignored": 0}
    assert doc["size"] == {"original": 4_200_000, "stored": 1_400_000, "database": 327_680, "index": 800_000}
    assert doc["storage"]["store"] == {"used": 2_000_000, "available": 9_000_000_000, "logical": 4_000_000}
    assert doc["queue"] == {"spool": 2, "error": 1}
    assert doc["jobs"] == {"purge_enabled": True, "purge_last": NOW - DAY, "indexer_last": NOW - 600}
    assert doc["verify"] == {"time": NOW - 2 * DAY, "checked": 40, "failed": 0, "ok": True}
    assert doc["journal"] == {"archived": 40, "spooled": 2, "failed": 1, "spool": 0, "last_archived": NOW - 60,
                              "last_error": NOW - 3600, "started": NOW - DAY}
    # 14 Mails in 7 Tagen = 2/Tag, 30 in 30 Tagen = 1/Tag: steigend
    assert doc["rate"]["per_day_week"] == 2.0 and doc["rate"]["per_day_month"] == 1.0
    assert doc["rate"]["trend"] == "steigend"


def test_stats_without_contents(archive, capsys, monkeypatch):
    """Keine Adressen, Betreffs oder Fehlertexte: nur Zahlen und Zeitpunkte."""
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    cli.main(["stats", "--json"])
    out = capsys.readouterr().out
    assert "@" not in out and "abgelehnt" not in out
    sql = " ".join(archive).lower()
    for column in ("subject", "`from`", "`to`", "sender", "rcpt", "message_id"):
        assert column not in sql


def test_stats_projection(archive, capsys, monkeypatch):
    """Reichweite des freien Platzes bei der Rate der letzten 30 Tage (wie mailpiler)."""
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    cli.main(["stats", "--json"])
    rate = json.loads(capsys.readouterr().out)["rate"]
    # je Mail: (1,4 MB Store + 0,33 MB DB + 0,8 MB Index) / 42 ≈ 60 250 Byte, 1 Mail/Tag
    assert rate["bytes_per_day"] == pytest.approx((1_400_000 + 327_680 + 800_000) / 42, rel=1e-3)
    assert rate["days_left"] == pytest.approx(9_000_000_000 / rate["bytes_per_day"], rel=1e-3)


def test_stats_empty_archive(archive, capsys, monkeypatch):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli, "rows", lambda s, owner=False: [["0", "0", "0", "0", "0", "0", "0"],
                                                             ["0", "0", "0", "0", "0", "0"], ["0", "0"]])
    for p in (cli.HOME / "stat").iterdir():
        p.unlink()
    (cli.STATE / "verify.json").unlink()
    assert cli.main(["stats", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["messages"]["oldest_arrived"] is None and doc["messages"]["last_arrived"] is None
    assert doc["rate"]["days_left"] is None and doc["rate"]["trend"] == "gleich"
    assert doc["jobs"]["indexer_last"] is None and doc["verify"] is None


def test_stats_text(archive, capsys, monkeypatch):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    assert cli.main(["stats"]) == 0
    out = capsys.readouterr().out
    assert "Archivierte Mails" in out and "40" in out and "Duplikate" in out and "https://archiv.muster.de/" in out
