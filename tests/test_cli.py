"""sbin/havora-archive: SQL der Aufbewahrung, Argumente."""
import base64
import importlib.machinery
import importlib.util
import os
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parent.parent / "sbin" / "havora-archive"
loader = importlib.machinery.SourceFileLoader("havora_archive", str(PATH))
spec = importlib.util.spec_from_loader("havora_archive", loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "module" / "container" / "schema"
loader = importlib.machinery.SourceFileLoader("havora_archive_schema", str(SCHEMA_PATH))
spec = importlib.util.spec_from_loader("havora_archive_schema", loader)
schema = importlib.util.module_from_spec(spec)
loader.exec_module(schema)


def test_retention_sql_end_of_year():
    text = schema.retention_sql(10)
    assert text.count("CREATE TRIGGER") == 5
    for name in ("havora_retention_insert", "havora_retention_update", "havora_retention_delete",
                 "havora_rcpt_delete", "havora_attachment_delete"):
        assert f"DROP TRIGGER IF EXISTS {name};" in text and f"CREATE TRIGGER {name} " in text
    assert "MAKEDATE(YEAR(FROM_UNIXTIME(NEW.arrived)) + 10 + 1, 1)" in text
    assert "MAKEDATE(YEAR(FROM_UNIXTIME(OLD.arrived)) + 10 + 1, 1)" in text
    assert "{" not in text and "}" not in text
    assert "MAKEDATE(YEAR(FROM_UNIXTIME(arrived)) + 6 + 1, 1)" in schema.retention_sql(6)
    assert text.strip().endswith(";")


def test_triggers_current():
    body = {n: "BEGIN END" for n in schema.TRIGGERS}
    body["havora_retention_insert"] = ("BEGIN   SET NEW.retained = GREATEST(NEW.retained, UNIX_TIMESTAMP("
                                       "MAKEDATE(YEAR(FROM_UNIXTIME(NEW.arrived)) + 10 + 1, 1))); END")
    assert schema.triggers_current(body, 10)
    assert not schema.triggers_current(body, 11)
    assert not schema.triggers_current({k: v for k, v in body.items() if k != "havora_rcpt_delete"}, 10)
    assert not schema.triggers_current({}, 10)


def test_upgrades_pending(tmp_path):
    assert schema.upgrades_pending(set(), tmp_path / "fehlt") == []
    for name in ("002-b.sql", "001-a.sql", "notiz.txt"):
        (tmp_path / name).write_text("SELECT 1;")
    assert [p.name for p in schema.upgrades_pending(set(), tmp_path)] == ["001-a.sql", "002-b.sql"]
    assert [p.name for p in schema.upgrades_pending({"001-a.sql"}, tmp_path)] == ["002-b.sql"]


def test_sql_runtime_account_by_default(monkeypatch):
    """Ohne owner: Laufzeitkonto von mailpiler (.my.cnf im Container), kein Passwort im Spiel."""
    calls = []

    class Done:
        returncode, stdout, stderr = 0, b"1\n", b""

    def podman(*args, **kw):
        calls.append((args, kw))
        return Done()

    monkeypatch.setattr(cli, "podman", podman)
    monkeypatch.setattr(cli, "DB_CONF", Path("/gibt/es/nicht"))
    assert cli.sql("SELECT 1;") == "1\n"
    args, kw = calls[0]
    assert args[:3] == ("exec", "-i", "havora-archive-piler") and "--defaults-file=/etc/piler/.my.cnf" in args[-1]
    assert "env" not in kw


def test_sql_as_owner_password_not_on_command_line(tmp_path, monkeypatch):
    conf = tmp_path / "schema.env"
    conf.write_text("# Kommentar\nMYSQL_HOST=169.254.1.3\nMYSQL_USER=piler\nMYSQL_PASSWORD=Geheim123\n"
                    "MYSQL_DATABASE=piler\nARCHIVE_RETENTION_YEARS=10\n")
    monkeypatch.setattr(cli, "DB_CONF", conf)
    calls = []

    class Done:
        returncode, stdout, stderr = 0, b"1\n", b""

    def podman(*args, **kw):
        calls.append((args, kw))
        return Done()

    monkeypatch.setattr(cli, "podman", podman)
    assert cli.sql("SELECT 1;", owner=True) == "1\n"
    args, kw = calls[0]
    assert "Geheim123" not in " ".join(args)
    assert args[:5] == ("exec", "-i", "-e", "MYSQL_PWD", "havora-archive-piler")
    assert args[args.index("-h") + 1] == "169.254.1.3" and args[args.index("-u") + 1] == "piler"
    assert kw["env"] == {"MYSQL_PWD": "Geheim123"} and kw["input"] == b"SELECT 1;"


def test_no_grants_or_triggers_in_setup():
    """Rechte vergibt havora-mariadb, Trigger legt havora-archive-schema an, nicht setup."""
    assert not hasattr(cli, "GRANTS") and not hasattr(cli, "retention_sql")


class Done:
    def __init__(self, rc, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = rc, stdout, stderr


def fake_dc(groups):
    """samba-tool group show gegen ein dict {Gruppe: DN oder None (Base64)}."""
    calls = []

    def samba(*args, check=True, input=None):
        calls.append((args, input))
        if args[:3] == ("samba-tool", "group", "show"):
            if args[3] not in groups:
                return Done(255, stderr="Unable to find group")
            dn = groups[args[3]]
            if dn is None:
                # Umlaut im DN: LDIF mit „dn::“ und Base64
                return Done(0, "dn:: " + base64.b64encode(f"CN={args[3]},OU=Büro,DC=ad,DC=x".encode()).decode()
                            + "\nadminDescription: havora:archive\n")
            # lange DN wie im LDIF umgebrochen
            return Done(0, f"dn: {dn[:40]}\n {dn[40:]}\nadminDescription: havora:archive\n")
        return Done(0)
    return samba, calls


CONF = {"auditor_group": "havora-archive-auditors", "admin_group": "havora-archive-admins"}


def test_role_dns(monkeypatch):
    """DNs aus dem AD (auch verschoben, umgebrochen, Base64); fehlende Gruppe gemeldet, nie angelegt."""
    long = "CN=havora-archive-auditors,OU=Groups,OU=Havora,DC=ad,DC=sehr-lange-domain-fuer-den-umbruch,DC=de"
    samba, calls = fake_dc({"havora-archive-auditors": long})
    monkeypatch.setattr(cli, "samba", samba)
    assert cli.role_dns(CONF) == ({"LDAP_AUDITOR_MEMBER_DN": long}, ["havora-archive-admins"])
    assert all(a[:3] == ("samba-tool", "group", "show") for a, i in calls)
    samba, calls = fake_dc({"havora-archive-auditors": long, "havora-archive-admins": None})
    monkeypatch.setattr(cli, "samba", samba)
    found, missing = cli.role_dns(CONF)
    assert not missing and found["LDAP_ADMIN_MEMBER_DN"] == "CN=havora-archive-admins,OU=Büro,DC=ad,DC=x"


def test_write_role_dns(monkeypatch, tmp_path):
    """etc/havora-groups.php für mailpiler; nur bei Änderung neu, Anführungszeichen maskiert."""
    monkeypatch.setattr(cli, "HOME", tmp_path)
    me = cli.pwd.getpwuid(os.getuid())
    monkeypatch.setattr(cli.pwd, "getpwnam", lambda name: me)
    monkeypatch.setattr(cli.safefs, "write_file", lambda path, data, mode, uid, gid, **kw: (
        Path(path).parent.mkdir(parents=True, exist_ok=True), Path(path).write_bytes(data)))
    found = {"LDAP_AUDITOR_MEMBER_DN": "CN=pruefer,OU=Groups,OU=Havora,DC=ad,DC=x",
             "LDAP_ADMIN_MEMBER_DN": "CN=O'Brien\\, Team,OU=Groups,DC=ad,DC=x"}
    assert cli.write_role_dns(found) is True
    text = (tmp_path / "etc/havora-groups.php").read_text()
    assert text.startswith("<?php\n")
    assert "$config['LDAP_AUDITOR_MEMBER_DN'] = 'CN=pruefer,OU=Groups,OU=Havora,DC=ad,DC=x';" in text
    assert "$config['LDAP_ADMIN_MEMBER_DN'] = 'CN=O\\'Brien\\\\, Team,OU=Groups,DC=ad,DC=x';" in text
    assert cli.write_role_dns(found) is False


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
    """Zustand weg, AD-Gruppen bleiben (ADR 0052): kein Aufruf von samba."""
    conf = tmp_path / "archive.json"
    conf.write_text('{"auditor_group": "havora-archive-auditors", "admin_group": "pruefer-kunde"}')
    state = tmp_path / "state"
    state.mkdir()
    (state / "setup.json").write_text("{}")
    monkeypatch.setattr(cli, "CONF", conf)
    monkeypatch.setattr(cli, "STATE", state)
    samba, calls = fake_dc({"havora-archive-auditors": "CN=havora-archive-auditors,CN=Users,DC=ad,DC=x"})
    monkeypatch.setattr(cli, "samba", samba)
    assert cli.cmd_purge_hook(None) == 0
    assert calls == [] and not state.exists()
    assert "piler.key" in capsys.readouterr().out


@pytest.mark.parametrize("address, ok", [("anna@muster.de", True), ("x'; DROP TABLE metadata; --@a", False),
                                         ("ohne-at", False), ('a"b@c', False)])
def test_address_check(address, ok):
    assert bool(cli.ADDRESS.match(address)) is ok


def test_root_required(capsys, monkeypatch):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert cli.main(["info"]) == 1
    assert "nur als root" in capsys.readouterr().err


# --- Angriffe über Symlinks (havora.safefs): setup läuft als root und
# schreibt in /srv/hv/archive (hv-archive) bzw. liest aus dem Home von
# hv-identity. Nur als root aussagekräftig (CI-Container).

ATTACKER = 65534  # nobody
needs_root = pytest.mark.skipif(os.geteuid() != 0, reason="Angriffstest braucht root (Container)")


def dc_ca_setup(tmp_path, monkeypatch):
    home, ident, outside = tmp_path / "home", tmp_path / "identity", tmp_path / "outside"
    for d in (home, ident, outside):
        d.mkdir()
    os.chown(home, ATTACKER, ATTACKER)
    os.chown(ident, ATTACKER, ATTACKER)
    (ident / "ca.pem").write_text("DC-CA")
    victim = outside / "victim"
    victim.write_text("GEHEIM")
    monkeypatch.setattr(cli, "HOME", home)
    monkeypatch.setattr(cli, "DC_CA", ident / "ca.pem")
    monkeypatch.setattr(cli, "USER", "nobody")
    return home, ident, outside, victim


def untouched(victim):
    st = victim.stat()
    return victim.read_text() == "GEHEIM" and (st.st_uid, st.st_mode & 0o777) == (0, 0o644)


@needs_root
def test_copy_dc_ca(tmp_path, monkeypatch):
    home, _, _, _ = dc_ca_setup(tmp_path, monkeypatch)
    assert cli.copy_dc_ca() is True
    target = home / "tls" / "dc-ca.pem"
    st = target.stat()
    assert target.read_text() == "DC-CA" and (st.st_uid, st.st_mode & 0o777) == (ATTACKER, 0o644)
    assert cli.copy_dc_ca() is False


@needs_root
def test_copy_dc_ca_symlink_dir(tmp_path, monkeypatch):
    home, _, outside, victim = dc_ca_setup(tmp_path, monkeypatch)
    (home / "tls").symlink_to(outside)
    with pytest.raises(Exception, match="Symlink"):
        cli.copy_dc_ca()
    assert untouched(victim) and sorted(p.name for p in outside.iterdir()) == ["victim"]


@needs_root
def test_copy_dc_ca_symlink_tmp(tmp_path, monkeypatch):
    home, _, _, victim = dc_ca_setup(tmp_path, monkeypatch)
    (home / "tls").mkdir()
    os.chown(home / "tls", ATTACKER, ATTACKER)
    (home / "tls" / "dc-ca.tmp").symlink_to(victim)
    cli.copy_dc_ca()
    assert untouched(victim)


@needs_root
def test_copy_dc_ca_symlink_source(tmp_path, monkeypatch):
    home, ident, _, victim = dc_ca_setup(tmp_path, monkeypatch)
    (ident / "ca.pem").unlink()
    (ident / "ca.pem").symlink_to(victim)
    with pytest.raises(Exception, match="Symlink"):
        cli.copy_dc_ca()
    assert not (home / "tls" / "dc-ca.pem").exists()


# --- export (root, von Hand): Zip in /srv/hv/archive/export (hv-archive),
# Mails aus export/data, das der Container von piler (hv-archive) beschreibt
import argparse  # noqa: E402
import datetime  # noqa: E402
import zipfile  # noqa: E402

STAMP = "20261108-100000"


def export_setup(tmp_path, monkeypatch, mails=None, out=None):
    home, outside = tmp_path / "home", tmp_path / "outside"
    for d in (home, home / "export", home / "export" / "data", outside):
        d.mkdir()
    for d in (home, home / "export", home / "export" / "data"):
        os.chown(d, ATTACKER, ATTACKER)
    os.chmod(outside, 0o755)
    victim = outside / "victim"
    victim.write_text("GEHEIM")
    os.chmod(victim, 0o644)
    monkeypatch.setattr(cli, "HOME", home)
    monkeypatch.setattr(cli, "STATE", tmp_path / "state")
    monkeypatch.setattr(cli.time, "strftime", lambda fmt, *a: STAMP)
    monkeypatch.setattr(cli, "rows", lambda q: [])
    work = home / "export" / "data" / f".export-{STAMP}"
    calls = []

    def in_piler(script, timeout=7200):
        # pilerexport im Container: legt die Mails als hv-archive an
        calls.append(script)
        if "pilerexport" in script and work.parent.is_dir():
            work.mkdir(exist_ok=True)
            os.chown(work, ATTACKER, ATTACKER, follow_symlinks=False)
            for name, make in (mails or {"1.eml": b"Mail 1", "2.eml": b"Mail 2"}).items():
                if callable(make):
                    make(work / name)
                else:
                    (work / name).write_bytes(make)
                    os.chown(work / name, ATTACKER, ATTACKER)

        class R:
            stdout, stderr, returncode = b"exported: 2", b"", 0
        return R()

    monkeypatch.setattr(cli, "in_piler", in_piler)
    args = argparse.Namespace(address=None, date_from=datetime.date(2026, 1, 1),
                              date_to=datetime.date(2026, 12, 31), out=str(out) if out else None)
    return home, outside, victim, args, calls


def secret_exported(*dirs):
    for d in dirs:
        for p in d.rglob("*.zip"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                with zipfile.ZipFile(p) as z:
                    if any(b"GEHEIM" in z.read(n) for n in z.namelist()):
                        return True
            except zipfile.BadZipFile:
                pass
    return False


def victim_untouched(victim):
    st = victim.stat()
    return victim.read_text() == "GEHEIM" and (st.st_uid, st.st_mode & 0o777) == (0, 0o644)


@needs_root
def test_export(tmp_path, monkeypatch):
    home, _, _, args, _ = export_setup(tmp_path, monkeypatch)
    assert cli.cmd_export(args) == 0
    out = home / "export" / f"havora-archiv-export-{STAMP}.zip"
    st = out.stat()
    assert (st.st_uid, st.st_mode & 0o777) == (0, 0o600)
    with zipfile.ZipFile(out) as z:
        assert z.read("mails/0000000001.eml") == b"Mail 1" and "SHA256SUMS" in z.namelist()
    assert not (home / "export" / "data" / f".export-{STAMP}").exists()


@needs_root
@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_export_mail_link(tmp_path, monkeypatch, link):
    """Mail im Export als Symlink bzw. harter Link auf eine Datei von root: nicht ins Zip."""
    victim = tmp_path / "outside" / "victim"

    def make(p):
        if link == "symlink":
            p.symlink_to(victim)
        else:
            os.link(victim, p)

    home, outside, victim, args, _ = export_setup(tmp_path, monkeypatch, mails={"1.eml": b"Mail 1", "2.eml": make})
    with pytest.raises((cli.Fail, cli.safefs.SafeFsError), match="Symlink|harte"):
        cli.cmd_export(args)
    assert victim_untouched(victim) and not secret_exported(home, outside)
    # unvollständiges Zip bleibt nicht liegen
    assert list((home / "export").glob("*.zip")) == []


@needs_root
def test_export_out_symlink(tmp_path, monkeypatch):
    """Zieldatei als Symlink auf eine Datei von root: wird nicht überschrieben."""
    out = tmp_path / "home" / "export" / "x.zip"
    home, outside, victim, args, _ = export_setup(tmp_path, monkeypatch, out=out)
    out.symlink_to(victim)
    with pytest.raises((cli.Fail, cli.safefs.SafeFsError)):
        cli.cmd_export(args)
    assert victim_untouched(victim) and out.is_symlink()


@needs_root
def test_export_dir_symlink(tmp_path, monkeypatch):
    """export/ als Symlink auf ein Verzeichnis von root: kein Zip dort."""
    home, outside, victim, args, _ = export_setup(tmp_path, monkeypatch)
    data = home / "export" / "data"
    (home / "export").rename(home / "export.alt")
    (home / "export").symlink_to(outside)
    with pytest.raises((cli.Fail, cli.safefs.SafeFsError), match="Symlink"):
        cli.cmd_export(args)
    assert sorted(p.name for p in outside.iterdir()) == ["victim"] and victim_untouched(victim)
    assert not data.exists()


@needs_root
def test_export_cleanup_data_symlink(tmp_path, monkeypatch):
    """export/data als Symlink: das Aufräumen löscht nichts außerhalb."""
    home, outside, victim, args, _ = export_setup(tmp_path, monkeypatch)
    keep = outside / f".export-{STAMP}"
    keep.mkdir()
    (keep / "wichtig").write_text("root")
    (home / "export" / "data").rmdir()
    (home / "export" / "data").symlink_to(outside)
    with pytest.raises((cli.Fail, cli.safefs.SafeFsError)):
        cli.cmd_export(args)
    assert (keep / "wichtig").read_text() == "root" and victim_untouched(victim)


# --- Quittung (havora archive ack, Entscheidung Thorsten 2026-11-19) ---------

def ack_setup(tmp_path, monkeypatch, result):
    import json
    module = tmp_path / "module"
    (module / "bin").mkdir(parents=True, exist_ok=True)
    status = module / "bin" / "status"
    status.write_text(f"#!/bin/sh\n[ \"$1\" = compare ] || exit 9\ncat <<'X'\n{json.dumps(result)}\nX\n")
    status.chmod(0o755)
    logged = []
    monkeypatch.setattr(cli, "MODULE_DIR", module)
    monkeypatch.setattr(cli, "STATE", tmp_path / "state")
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli, "journal_log", logged.append)
    monkeypatch.setenv("SUDO_USER", "thorsten")
    return logged


MISSING = {"comparable": True, "now": 1_800_000_000, "from": 1_799_913_600, "until": 1_799_999_710.5,
           "expected": 3, "missing": 1, "pending": 0, "previous_ack": None,
           "events": [{"time": 1_799_990_000, "kind": "inbound", "account": None, "queue_id": "4711"}]}


def test_ack_records_and_logs(tmp_path, monkeypatch, capsys):
    import json
    logged = ack_setup(tmp_path, monkeypatch, MISSING)
    assert cli.main(["ack", "--reason", "Milter versehentlich entfernt", "--yes"]) == 0
    (entry,) = [json.loads(x) for x in (tmp_path / "state" / "acks.jsonl").read_text().splitlines()]
    assert entry["by"] == "thorsten" and entry["reason"] == "Milter versehentlich entfernt"
    assert (entry["from"], entry["missing"], entry["expected"]) == (1_799_913_600, 1, 3)
    # Ende auf die volle Minute aufgerundet (Zählung der Brücke je Minute)
    assert entry["until"] == 1_799_999_760 and entry["mails"][0]["queue_id"] == "4711"
    assert (tmp_path / "state" / "acks.jsonl").stat().st_mode & 0o077 == 0
    assert "Archiv quittiert von thorsten" in logged[0] and "4711" in logged[0]
    assert "Milter versehentlich entfernt" in logged[0]
    # Zweite Quittung hängt an, --list zeigt beide
    assert cli.main(["ack", "--reason", "noch einmal, andere Mail", "--yes"]) == 0
    capsys.readouterr()
    assert cli.main(["ack", "--list"]) == 0
    out = capsys.readouterr().out
    assert out.count("thorsten: 1 von 3 Mails fehlen") == 2
    assert cli.main(["ack", "--list", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2


def test_ack_refused(tmp_path, monkeypatch, capsys):
    ack_setup(tmp_path, monkeypatch, MISSING)
    assert cli.main(["ack", "--yes"]) == 1
    assert "Begründung fehlt" in capsys.readouterr().err
    assert cli.main(["ack", "--reason", "kurz", "--yes"]) == 1
    # Ohne Terminal und ohne --yes keine Quittung
    monkeypatch.setattr(cli.sys, "stdin", open("/dev/null"))
    assert cli.main(["ack", "--reason", "Milter versehentlich entfernt"]) == 1
    assert "Bestätigung nötig" in capsys.readouterr().err
    assert not (tmp_path / "state" / "acks.jsonl").exists()
    # Nichts fehlt: nichts zu quittieren
    ack_setup(tmp_path, monkeypatch, dict(MISSING, missing=0))
    assert cli.main(["ack", "--reason", "Milter versehentlich entfernt", "--yes"]) == 1
    assert "Nichts zu quittieren" in capsys.readouterr().out
    ack_setup(tmp_path, monkeypatch, {"comparable": False, "reason": "havora-mail ohne intake"})
    assert cli.main(["ack", "--reason", "Milter versehentlich entfernt", "--yes"]) == 1
    assert not (tmp_path / "state" / "acks.jsonl").exists()
