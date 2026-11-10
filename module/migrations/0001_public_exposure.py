"""Migration (havora-core >= 0.83.0, ADR 0039): archive.public entfällt (ADR 0042).

Bis havora-archive 0.6.0 schaltete archive.public (Standard true) die
Erreichbarkeit des Mailarchivs; das Schema kennt public nicht mehr
(additionalProperties: false). Ab 0.8.0 ist das Archiv immer nur intern
(Entscheidung Thorsten 2026-11-10): archive.public wird entfernt, auch
true wird nicht mehr übernommen (0.7.0 machte daraus access.exposure
archive.web: public; das entfernt 0002_exposure_internal).
"""

ID = "archive-public-exposure"
DESCRIPTION = ("archive.public entfernt: Das Mailarchiv ist immer nur intern (Entscheidung 2026-11-10), "
               "public: true wird nicht übernommen")


def migrate(answers):
    archive = answers.get("archive")
    if not isinstance(archive, dict) or "public" not in archive:
        return []
    return [("delete", ("archive", "public"))]
