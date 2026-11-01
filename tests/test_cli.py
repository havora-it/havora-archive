"""sbin/havora-archive: SQL der Aufbewahrung, Argumente."""
import importlib.machinery
import importlib.util
import re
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


def test_grants_without_drop_and_trigger():
    grant = re.search(r"GRANT (.*?) ON piler", cli.GRANTS, re.S).group(1)
    privileges = {p.strip() for p in grant.split(",")}
    assert "DROP" not in privileges and "TRIGGER" not in privileges and "ALL PRIVILEGES" not in privileges
    assert "REVOKE ALL PRIVILEGES ON piler.* FROM 'piler'@'%';" in cli.GRANTS


@pytest.mark.parametrize("address, ok", [("anna@muster.de", True), ("x'; DROP TABLE metadata; --@a", False),
                                         ("ohne-at", False), ('a"b@c', False)])
def test_address_check(address, ok):
    assert bool(cli.ADDRESS.match(address)) is ok


def test_root_required(capsys, monkeypatch):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert cli.main(["info"]) == 1
    assert "nur als root" in capsys.readouterr().err
