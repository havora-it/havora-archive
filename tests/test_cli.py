"""sbin/havora-archive: SQL der Aufbewahrung, Argumente."""
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parent.parent / "sbin" / "havora-archive"
loader = importlib.machinery.SourceFileLoader("havora_archive", str(PATH))
spec = importlib.util.spec_from_loader("havora_archive", loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)


def test_retention_sql_end_of_year():
    text = cli.retention_sql(10)
    assert text.count("CREATE TRIGGER") == 5
    for name in ("havora_retention_insert", "havora_retention_update", "havora_retention_delete",
                 "havora_rcpt_delete", "havora_attachment_delete"):
        assert f"DROP TRIGGER IF EXISTS {name};" in text and f"CREATE TRIGGER {name} " in text
    assert "MAKEDATE(YEAR(FROM_UNIXTIME(NEW.arrived)) + 10 + 1, 1)" in text
    assert "MAKEDATE(YEAR(FROM_UNIXTIME(OLD.arrived)) + 10 + 1, 1)" in text
    assert "{" not in text and "}" not in text
    assert "MAKEDATE(YEAR(FROM_UNIXTIME(arrived)) + 6 + 1, 1)" in cli.retention_sql(6)
    assert text.strip().endswith(";")


def test_sql_as_owner_password_not_on_command_line(tmp_path, monkeypatch):
    conf = tmp_path / "archive-db.env"
    conf.write_text("# Kommentar\nARCHIVE_DB_USER=piler\nARCHIVE_DB_PASSWORD=Geheim123\nARCHIVE_DB_NAME=piler\n")
    monkeypatch.setattr(cli, "DB_CONF", conf)
    calls = []

    class Done:
        returncode, stdout, stderr = 0, b"1\n", b""

    def podman(*args, **kw):
        calls.append((args, kw))
        return Done()

    monkeypatch.setattr(cli, "podman", podman)
    assert cli.sql("SELECT 1;") == "1\n"
    args, kw = calls[0]
    assert "Geheim123" not in " ".join(args)
    assert args[:5] == ("exec", "-i", "-e", "MYSQL_PWD", "havora-archive-piler")
    assert args[args.index("-h") + 1] == "169.254.1.3" and args[args.index("-u") + 1] == "piler"
    assert kw["env"] == {"MYSQL_PWD": "Geheim123"} and kw["input"] == b"SELECT 1;"


def test_no_grants_of_its_own():
    """Rechte vergibt havora-mariadb (Eigentümer ALL; Laufzeitkonto F2), nicht setup."""
    assert not hasattr(cli, "GRANTS")


def test_retention_check(monkeypatch, tmp_path, capsys):
    answers = {}
    monkeypatch.setattr(cli, "rows", lambda q: answers["legal" if "legal_hold" in q else "meta"])
    monkeypatch.setattr(cli, "HOME", tmp_path)
    answers.update(meta=[["0", "0"]], legal=[["0"]])
    assert cli.cmd_retention_check(None) == 0
    answers.update(meta=[["3", "2082758400"]], legal=[["0"]])
    assert cli.cmd_retention_check(None) == 1
    assert "3 Mails in der Frist, die späteste bis 2035-12-31" in capsys.readouterr().out
    answers.update(meta=[["0", "0"]], legal=[["2"]])
    assert cli.cmd_retention_check(None) == 1
    assert "Legal Hold für 2 Adressen" in capsys.readouterr().out


def test_retention_check_without_database(monkeypatch, tmp_path, capsys):
    def fail(q):
        raise cli.Fail("Container läuft nicht")

    monkeypatch.setattr(cli, "rows", fail)
    monkeypatch.setattr(cli, "HOME", tmp_path)
    # leerer Store: nichts aufzubewahren
    (tmp_path / "store" / "data").mkdir(parents=True)
    assert cli.cmd_retention_check(None) == 0
    mail = tmp_path / "store" / "data" / "00" / "abc" / "4000000000.m"
    mail.parent.mkdir(parents=True)
    mail.write_bytes(b"x")
    assert cli.cmd_retention_check(None) == 1
    assert "Frist nicht prüfbar" in capsys.readouterr().out


def test_purge_hook(monkeypatch, tmp_path, capsys):
    conf = tmp_path / "archive.json"
    conf.write_text('{"auditor_group": "havora-archive-auditors", "admin_group": "havora-archive-admins"}')
    state = tmp_path / "state"
    state.mkdir()
    (state / "setup.json").write_text("{}")
    monkeypatch.setattr(cli, "CONF", conf)
    monkeypatch.setattr(cli, "STATE", state)
    calls = []

    class Done:
        def __init__(self, rc):
            self.returncode = rc

    def samba(*args, check=True):
        calls.append(args)
        if args[2] == "show":
            return Done(0 if args[3] == "havora-archive-auditors" else 255)
        return Done(0)

    monkeypatch.setattr(cli, "samba", samba)
    assert cli.cmd_purge_hook(None) == 0
    assert ("samba-tool", "group", "delete", "havora-archive-auditors") in calls
    assert ("samba-tool", "group", "delete", "havora-archive-admins") not in calls
    assert not state.exists()
    assert "piler.key" in capsys.readouterr().out


@pytest.mark.parametrize("address, ok", [("anna@muster.de", True), ("x'; DROP TABLE metadata; --@a", False),
                                         ("ohne-at", False), ('a"b@c', False)])
def test_address_check(address, ok):
    assert bool(cli.ADDRESS.match(address)) is ok


def test_root_required(capsys, monkeypatch):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert cli.main(["info"]) == 1
    assert "nur als root" in capsys.readouterr().err
