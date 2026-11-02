# freehold-archive

Mailarchiv von Havora Workspace (Paket `havora-archive`, Modul `archive`, optional) auf Basis von **mailpiler Community Edition** (GPL-3.0-only), ab Werk auf die GoBD ausgerichtet. Entscheidung und Begründung: ADR 0028 in `freehold-docs`. Kundenvorlage: `kunden/verfahrensdokumentation-mailarchiv.md`.

**Keine Rechtsberatung:** Das Modul liefert Technik (vollständig, unverändert, Fristen, Zugriff, Export). Fristen, Verfahrensdokumentation, Datenschutz und Mitbestimmung verantwortet der Kunde.

## Überblick

```
Stalwart (havora-mail, Network=host)
  │ Milter, DATA-Stufe, nach dem Virenscan: Envelope (auch Bcc) + Mail als Bytes
  ▼ 127.0.0.1:7358 (nftables: nur hv-mail und root)
┌──────────── Pod havora-archive (hv-archive, rootless, pasta) ────────────┐
│ havora-archive-journal   Journal-Brücke (container/journal.py)            │
│        │ SMTP 127.0.0.1:25 im Pod, Token als erste Kopfzeile, Spool       │
│        ▼                                                                  │
│ havora-archive-piler     piler-smtp → piler (Store: zlib + Verschlüsselung│
│                          + SHA-256), WebUI nginx/php-fpm :80              │
│ havora-archive-db        MariaDB 11.8 (Metadaten, Trigger der Aufbewahrung)│
│ havora-archive-index     Manticore 25 (Volltextsuche)                     │
└───────────────────────────────────────────────────────────────────────────┘
  ▲ 127.0.0.1:18090 (nftables: nur hv-proxy und root)
havora-proxy (Caddy) archive.<domain>, forward_auth über Authelia (2FA) → Remote-User
```

- **Rootless** als `hv-archive`, alle Container im Pod `havora-archive`; auf dem Host nur 127.0.0.1:18090 (WebUI, Pod) und 127.0.0.1:7358 (Milter, per Socket-Aktivierung: `havora-archive-journal.socket` beim Dienstnutzer, die Brücke übernimmt es über `LISTEN_FDS`). piler-smtp ist auf dem Host nicht erreichbar.
- **Journal:** Jede Mail, die Stalwart annimmt (von außen, 587/465, Webmailer über JMAP, Kalender-Einladungen), geht vor der 250-Antwort samt Envelope an die Brücke. Sie liefert sie mit denselben Envelope-Empfängern an piler (`X-Piler-Envelope-To`), sonst in ihren Spool (`/srv/hv/archive/state/spool`, Nachlieferung jede Minute). Ist die Brücke nicht erreichbar, weist Stalwart vorläufig ab (451; kein Fallback-Postfach, ADR 0028 Entscheidung A2). Neustarts der Brücke (auto-update, apply) sind dank Socket-Aktivierung unsichtbar: Verbindungen warten im Backlog. Statusdienst „Archiv Journal“: CRIT, wenn das Socket nicht lauscht oder die Brücke nicht auf den Milter-Handshake antwortet; WARN bei Milter-Fehlern im Log von Stalwart (letzte 15 min). Die Mail bleibt Byte für Byte erhalten; davor nur `X-Havora-Journal-Token` (für piler) und `X-Havora-Journal` (Envelope-Absender, Zeit, Client, Anmeldung). Nicht im Archiv: von Stalwart selbst erzeugte Mails (Bounces, Abwesenheit, Sieve-Weiterleitung), Systemmails der Havora-Dienste (`archive.system_mail`).
- **Unveränderbarkeit:** piler speichert jede Mail verschlüsselt (`/srv/hv/archive/etc/piler.key`) mit SHA-256; `havora-archive setup` legt Trigger an (kein Löschen vor Ablauf, Frist nie unter `retention_years` ab Jahresende, Prüfsummen fest) und nimmt dem Konto `piler` DROP und TRIGGER. Wöchentlich `havora-archive verify`.
- **Zugriff:** nur SSO (Authelia mit 2FA → `Remote-User` → LDAP-Abfrage im WebUI). Nutzer sehen Mails ihrer Adressen (`mail`, `proxyAddresses`, Gruppen mit Mail, direkte Mitgliedschaft), **Prüfer** (`havora-archive-auditors`) alle samt Bcc, **Verwalter** (`havora-archive-admins`) Einstellungen ohne Mails. Lokale Konten gesperrt, `login.php` 403. Die Sitzung des WebUI hängt an `Remote-User` (anderer Nutzer im selben Browser → neue Sitzung).
- **DSGVO:** Web-Bibliotheken im Image lokal (kein CDN), Manticore ohne Telemetrie.

## Antwortdatei

```yaml
modules: {optional: [archive]}     # bzw. havora module enable archive
archive:
  retention_years: 10              # 6–30, ab Ende des Eingangsjahres (§ 147 Abs. 4 AO)
  purge_expired: false             # nach Ablauf löschen (pilerpurge), außer Legal Hold
  system_mail: false               # Mails der Havora-Dienste (havora-smtp-<modul>) archivieren
  public: true                     # false: nur WireGuard/interne Netze
  auditor_group: havora-archive-auditors
  admin_group: havora-archive-admins
  max_message_size_mb: 100
  monitoring: {max_quiet_hours: 72}
  log_level: info
```

Adresse `archive.<domain>` (übersteuerbar mit `domain.hostnames.archive`). Ohne havora-mail warnt `validate`: dann kommt nichts ins Archiv.

## Befehle (root)

```
havora-archive setup [--timeout S] [--strict]  CA des DC, AD-Gruppen, Trigger, Rechte, lokale Konten, purge
havora-archive verify                   alle Mails entschlüsseln und SHA-256 prüfen (Exit 2 bei Abweichung)
havora-archive export --from 2026-01-01 --to 2026-12-31 [--address a@b] [--out datei.zip]
havora-archive legal-hold list|add|remove [adresse]
havora-archive info                     Kennzahlen (JSON)
havora logs archive-piler | archive-journal | archive-db | archive-index
```

Export (Z3): ZIP mit `mails/<id>.eml` (wie archiviert), `index.csv` (Semikolon, UTF-8 mit BOM: Eingang, Absender, Empfänger samt Envelope, Betreff, Message-ID, Prüfsummen, Aufbewahrung), `SHA256SUMS`, `LIESMICH.txt`; Vorgabe-Ziel `/srv/hv/archive/export` (Dataset `archive/export`, 0600).

Units (System): `havora-archive-setup.service` (nach dem Entsperren, wartet auf das Schema), `havora-archive-setup.timer` (alle 10 Minuten; fehlt beim ersten apply noch etwas, meldet setup „ausstehend“ statt eines Fehlers), `havora-archive-verify.timer` (sonntags 03:30).

## Dienste in `havora status`

| Dienst | OK | WARN | CRIT |
|---|---|---|---|
| Archiv | Container aktiv, Anzahl, letzte Mail | keine neue Mail seit `max_quiet_hours` | Container nicht aktiv, Datenbank nicht lesbar |
| Archiv Journal | Brücke nimmt an, Spool leer | Mails im Spool | Brücke nicht erreichbar, Mail weder archiviert noch im Spool |
| Archiv Integrität | letzte Prüfung ohne Befund | nie bzw. vor > 8 Tagen geprüft | Prüfsumme weicht ab, Prüfung unvollständig |
| Archiv Aufbewahrung | Trigger, Fristen, Konten, purge wie eingestellt | purge abweichend (WebUI) | Trigger fehlen, Frist zu kurz, lokale Konten offen |

## Datasets

Die Dienste schreiben in `data/` unter der Wurzel des Datasets: `havora apply` setzt die Wurzel auf `hv-archive` 0750, MariaDB, Manticore und piler laufen im Container unter anderen UIDs.

| Dataset | Inhalt | recordsize |
|---|---|---|
| `archive` | Home: `conf/` (gerendert, 0600), `etc/` (**piler.key**, piler.pem), `tls/` (CA des DC), `state/` (Brücke, Spool), `spool/`, `error/` von piler | Vorgabe |
| `archive/store` | Mails und Anhänge (eine Datei je Mail) | Vorgabe |
| `archive/db` | MariaDB | 16K |
| `archive/index` | Manticore | 16K |
| `archive/export` | Exporte, Integritätsprüfung | 1M |

Replikation per zsync wie alle Datasets unter `rpool/hv`, Ziel ohne Löschrecht (ADR 0028).

## Bauen und testen

```
tests/run-in-container.sh            # tests/ci.sh in debian:trixie: Lint, pytest, php -l, Paketbau, lintian, Installationstest
python3 tests/render.py <ws> <out>   # Rendern mit dem echten havora-core (freehold-core, -identity, -proxy, -crowdsec, -mail)
python3 ../freehold-ci/lint/quadlet-lint.py --dryrun module/quadlet
```

`tests/test_journal.py` prüft die Brücke gegen einen Test-SMTP-Server mit einem Milter-Client wie Stalwart 1.0 (`tests/milter_client.py`): Bytes unverändert, Bcc im Envelope, Rekonstruktion, Spool und Nachlieferung, tempfail, über 100 Empfänger.

### E2E auf der VM

```
MAIL_SRC=../freehold-mail sh tests/vm/eingabe.sh <arbeitsbereich> <eingabe>   # lokal: Pakete archive und mail, Testdateien
IMAGES=override sh tests/vm/run-e2e.sh <eingabe> [--keep]                     # auf pvebuild als root, VM 9287
```

Minimalausstattung aus havora-testing (apt über den apt-Cache), havora-mail und havora-archive aus der Eingabe, Images vor der Veröffentlichung aus `registry.havora-it.de/archiv-e2e/…` (`tests/vm/images.sh`). Geprüft: Einrichtung, Mail eingehend/ausgehend/intern/Bcc im Archiv samt Envelope, Bytes unverändert, Nutzer/Prüfer über Caddy und Authelia, Ports, lokale Anmeldung, Löschen vor Ablauf (piler, WebUI, pilerpurge, Frist verkürzen), Integrität (ein Bit), Export, Spool, 451 ohne Brücke, Neustart.

## Lizenz

AGPL-3.0-or-later (eigener Code). mailpiler GPL-3.0-only, MariaDB GPL-2.0, Manticore GPL-3.0-or-later (Images aus `freehold-images`).
