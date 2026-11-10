"""Migration (havora-core >= 0.83.0, ADR 0039): archive.public entfällt (ADR 0042).

Bis havora-archive 0.6.0 schaltete archive.public (Standard true) die
Erreichbarkeit des Mailarchivs. Ab 0.7.0 gilt der gemeinsame Schalter
access.exposure mit dem Dienst archive.web (Standard intern); das Schema von
archive kennt public nicht mehr (additionalProperties: false).

- archive.public: true (ausdrücklich gesetzt) wird zu
  access.exposure.archive.web: public: Die bewusste Entscheidung bleibt.
- archive.public: false bzw. ein anderer Wert wird nur entfernt: intern ist
  jetzt der Standard.
- Ohne archive.public: nichts. Wer den alten Standard (öffentlich) nur
  geerbt hat, bekommt den neuen (intern), wie ADR 0042 es für alle Dienste
  vorsieht.
Steht unter access.exposure schon ein Wert für archive.web, gewinnt er.
"""

ID = "archive-public-exposure"
DESCRIPTION = ("archive.public entfernt (ADR 0042); public: true übernommen als "
               "access.exposure archive.web: public, sonst gilt der Standard intern")

SERVICE = "archive.web"


def migrate(answers):
    archive = answers.get("archive")
    if not isinstance(archive, dict) or "public" not in archive:
        return []
    ops = [("delete", ("archive", "public"))]
    access = answers.get("access") if isinstance(answers.get("access"), dict) else {}
    exposure = access.get("exposure") if isinstance(access.get("exposure"), dict) else {}
    if archive["public"] is True and SERVICE not in exposure:
        ops.append(("set", ("access", "exposure", SERVICE), "public"))
    return ops
