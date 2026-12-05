"""Checkmk-Steuerung der Archiv-Container (cmk-push-agent container-apps).

Jeder Container des Moduls, der dauerhaft läuft, trägt das Label
org.bashclub.cmk-push-agent.plugins=none: Das Archiv prüft havora status
selbst; die generischen Plugins piler und phpversions meldeten in diesen
Containern Fehlalarme (havora-ws, 2026-12-05).
"""
from pathlib import Path

import pytest

QUADLET = Path(__file__).resolve().parent.parent / "module" / "quadlet"
LABEL = "Label=org.bashclub.cmk-push-agent.plugins=none"


def _oneshot(text):
    return "Type=oneshot" in text


@pytest.mark.parametrize("path", sorted(QUADLET.glob("*.container")), ids=lambda p: p.name)
def test_running_containers_without_app_plugins(path):
    text = path.read_text()
    if _oneshot(text):
        return
    assert LABEL in text.splitlines(), f"{path.name}: {LABEL} fehlt"
