Historische Antwortdateien (bzw. ihre Abschnitte `archive` und `access`), wie
ältere Fassungen von havora-archive oder dem Assistenten sie geschrieben
haben, ohne persönliche Daten. `tests/test_answers_alt.py` prüft jede Datei
gegen das aktuelle Schema, nachdem die Migrationsschritte
(`module/migrations/`) gelaufen sind.

Regel: Wer das Schema so verschärft, dass eine bisher gültige Datei
ungültig wird, legt hier ein Beispiel ab und liefert einen Migrationsschritt
mit (ADR 0039). Ohne Schritt schlägt die CI fehl.
