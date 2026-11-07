"""System-Units mit Condition auf die Daten und [Install] hängen an
havora-data-unlocked.target (havora-core 0.80.0, ADR 0005 Nachtrag
2026-11-07). An multi-user.target übersprang systemd sie beim Boot, wenn
erst ein späterer Entsperrversuch gelang, und startete sie nie."""
import re
from pathlib import Path

DEBIAN = Path(__file__).resolve().parent.parent / "debian"
DATA = re.compile(r"^(?:Condition|Assert)\w+=[|!]*(?:/srv/hv|/var/lib/havora)(?:/|\s|$)", re.M)


def test_data_units_on_unlocked_target():
    checked = []
    for unit in sorted(DEBIAN.glob("*.service")):
        text = unit.read_text()
        if not DATA.search(text) or not re.search(r"^WantedBy=", text, re.M):
            continue
        checked.append(unit.name)
        assert re.search(r"^WantedBy=.*\bhavora-data-unlocked\.target\b", text, re.M), unit.name
        assert not re.search(r"^WantedBy=.*\bmulti-user\.target\b", text, re.M), unit.name
        assert re.search(r"^After=.*\bhavora-data-unlocked\.target\b", text, re.M), unit.name
    assert len(checked) == 1, checked
