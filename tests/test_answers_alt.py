"""Historische Antwortdateien bleiben nach Migration gültig (ADR 0039).

Nach freehold-mail tests/test_answers_alt.py: tests/fixtures/answers-alt/*.yaml gegen das
aktuelle Schema-Fragment, nachdem alle Schritte aus module/migrations/
gelaufen sind. Ist havora-core im Pfad (CI: HAVORA_CORE_SRC), läuft die
Migration zusätzlich über havora.migrate samt Umschreiben des Texts
(Kommentare bleiben).
"""
import copy
import importlib.util
from pathlib import Path

import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
SECTION = "archive"
SCHEMA = yaml.safe_load((MODULE / "schema.json").read_text())
FIXTURES = sorted((ROOT / "tests" / "fixtures" / "answers-alt").glob("*.yaml"))


def steps():
    result = []
    for path in sorted((MODULE / "migrations").glob("*.py")):
        spec = importlib.util.spec_from_file_location(f"migration_{path.stem}", path)
        code = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(code)
        assert isinstance(code.ID, str) and isinstance(code.DESCRIPTION, str) and callable(code.migrate)
        result.append(code)
    return result


def run_steps(data):
    """Wie havora.migrate.plan: Schritte nacheinander, set/delete auf dem dict."""
    data = copy.deepcopy(data)
    for step in steps():
        for op in step.migrate(copy.deepcopy(data)):
            *parents, last = op[1]
            node = data
            for key in parents:
                node = node.setdefault(key, {})
            if op[0] == "set":
                node[last] = op[2]
            else:
                node.pop(last, None)
    return data


def errors(data):
    schema = dict(SCHEMA["properties"][SECTION], **{"$defs": SCHEMA.get("$defs", {})})
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    return [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in validator.iter_errors(data)]


def test_fixtures_exist():
    assert FIXTURES


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.name)
def test_old_answers_valid_after_migration(path):
    data = yaml.safe_load(path.read_text())
    migrated = run_steps(data)
    assert not errors(migrated[SECTION]), errors(migrated[SECTION])
    assert run_steps(migrated) == migrated      # idempotent


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.name)
def test_with_havora_core(path):
    migrate = pytest.importorskip("havora.migrate", reason="havora-core >= 0.83.0 nicht im Pfad")

    class Module:
        name = SECTION
        tier = "standard"      # ab havora-core 0.138.0 (Stufen-Migrationsschritt)
    Module.path = MODULE
    text = path.read_text()
    data, changes = migrate.plan(yaml.safe_load(text), migrate.load_steps({SECTION: Module}))
    assert data == run_steps(yaml.safe_load(text))
    if changes:
        new, kept = migrate.rewrite(text, changes, data)
        assert kept and new.startswith(text.splitlines()[0])


def test_public_true_is_ignored():
    """Archiv immer intern (2026-11-10): public: true wird nicht mehr übernommen."""
    data = run_steps({"archive": {"public": True, "retention_years": 10}})
    assert data == {"archive": {"retention_years": 10}}


def test_public_false_is_removed():
    assert run_steps({"archive": {"public": False}}) == {"archive": {}}


def test_exposure_archive_web_removed():
    for value in ("public", "internal"):
        data = {"archive": {"public": True}, "access": {"exposure": {"archive.web": value, "mail.webmail": "public"}}}
        assert run_steps(data) == {"archive": {}, "access": {"exposure": {"mail.webmail": "public"}}}


def test_without_public_nothing():
    for data in ({}, {"archive": {"retention_years": 8}}, {"archive": None}):
        assert run_steps(data) == data
