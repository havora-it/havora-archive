"""Migration (havora-core >= 0.83.0, ADR 0039): access.exposure archive.web entfällt.

havora-archive 0.7.0 machte archive.web schaltbar (Klasse optional) und
übernahm archive.public: true als access.exposure archive.web: public. Ab
0.8.0 ist das Archiv immer nur intern (Klasse internal, Entscheidung
Thorsten 2026-11-10); ein Eintrag dort wäre für havora check ein Fehler.
Der Schritt entfernt ihn, gleich mit welchem Wert; der Hinweis der
Migration nennt den Grund.
"""

ID = "archive-exposure-internal"
DESCRIPTION = ("access.exposure archive.web entfernt: Das Mailarchiv ist immer nur intern "
               "(Entscheidung 2026-11-10), public wird ignoriert; externe Prüfer brauchen einen VPN-Zugang")

SERVICE = "archive.web"


def migrate(answers):
    access = answers.get("access")
    exposure = access.get("exposure") if isinstance(access, dict) else None
    if not isinstance(exposure, dict) or SERVICE not in exposure:
        return []
    return [("delete", ("access", "exposure", SERVICE))]
