# freehold-archive

Mailarchiv von Havora Workspace (Paket `havora-archive`, Modul `archive`, **Basismodul**) auf Basis von **mailpiler Community Edition** (GPL-3.0-only); unterstützt die GoBD technisch, ohne Konformitätszusage (Havora liefert eine technische Beschreibung als Grundlage, keine Verfahrensdokumentation). Entscheidung und Begründung: ADR 0028 in `freehold-docs`. Kundenvorlage: `kunden/verfahrensdokumentation-mailarchiv.md`.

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
│                          + SHA-256), WebUI nginx/php-fpm (Unix-Socket)    │
│ havora-archive-index     Manticore 25 (Volltextsuche)                     │
│ havora-archive-schema    Einmal-Container vor piler: Schema, Trigger      │
└───────────────────────────────────────────────────────────────────────────┘
  ▲ /run/havora-proxy/archive/piler.sock (Verzeichnis 0750 hv-archive:hv-proxy)
havora-proxy (Caddy) archive.<domain>, forward_auth über Authelia (2FA) → Remote-User
  │ 169.254.1.3:3306 (pasta, = 127.0.0.1 des Hosts)
  ▼
havora-mariadb (hv-mariadb): Datenbank piler (Metadaten, Trigger der Aufbewahrung)
```

- **Basismodul** (Entscheidung 2026-11-05): aktiv, sobald das Paket installiert ist. Es kommt mit havora-mail über die Modulabhängigkeit (`requires: [archive]` in havora-mail, havora-einrichten installiert es mit), nicht über ein `Depends` im Paket havora-mail. Abhängig von `host`, `identity`, `proxy`, `mariadb` (nicht `mail`: Zyklus).

- **Rootless** als `hv-archive`, alle Container im Pod `havora-archive`; auf dem Host nur der Unix-Socket des WebUI (`/run/havora-proxy/archive/piler.sock`, siehe unten) und 127.0.0.1:7358 (Milter, per Socket-Aktivierung: `havora-archive-journal.socket` beim Dienstnutzer, die Brücke übernimmt es über `LISTEN_FDS`). piler-smtp ist auf dem Host nicht erreichbar.
- **Journal:** Jede Mail, die Stalwart annimmt (von außen, 587/465, Webmailer über JMAP, Kalender-Einladungen), geht vor der 250-Antwort samt Envelope an die Brücke. Sie liefert sie mit denselben Envelope-Empfängern an piler (`X-Piler-Envelope-To`), sonst in ihren Spool (`/srv/hv/archive/state/spool`, Nachlieferung jede Minute). Für die Zustellung hat sie 10 s (plus 1 s je 5 MB, `HAVORA_JOURNAL_TIMEOUT`); nach einer Zeitüberschreitung gehen neue Mails 60 s lang ohne Wartezeit direkt in den Spool (Kurzschluss, `HAVORA_JOURNAL_BREAKER`, 0 = aus), danach prüft eine einzelne Mail, ob piler wieder antwortet. Zustand in `state/journal.json` (`breaker`) und im Statusdienst. Ist die Brücke nicht erreichbar, weist Stalwart vorläufig ab (451; kein Fallback-Postfach, ADR 0028 Entscheidung A2). Neustarts der Brücke (auto-update, apply) sind dank Socket-Aktivierung unsichtbar: Verbindungen warten im Backlog. Statusdienst „Archiv Journal“: CRIT, wenn das Socket nicht lauscht oder die Brücke nicht auf den Milter-Handshake antwortet; WARN bei Milter-Fehlern im Log von Stalwart (letzte 15 min). Die Mail bleibt Byte für Byte erhalten; davor nur `X-Havora-Journal-Token` (für piler) und `X-Havora-Journal` (Envelope-Absender, Zeit, Client, Anmeldung). Nicht im Archiv: von Stalwart selbst erzeugte Mails (Bounces, Abwesenheit, Sieve-Weiterleitung), Systemmails der Havora-Dienste (`archive.system_mail`).
- **Unveränderbarkeit:** piler speichert jede Mail verschlüsselt (`/srv/hv/archive/etc/piler.key`) mit SHA-256; der Einmal-Container `havora-archive-schema` legt als Eigentümer der Datenbank Trigger an (kein Löschen vor Ablauf, Frist nie unter `retention_years` ab Jahresende, Prüfsummen fest). Wöchentlich `havora-archive verify`.
- **Datenbank:** `piler` im gemeinsamen MariaDB (havora-mariadb, ADR 0030) mit **zwei Konten** (`databases: [{name: piler, engine: mariadb, runtime_account: true}]`, havora-core ≥ 0.58.0 wegen `sockets`, havora-mariadb ≥ 0.3.0):
  - `piler` (alle Rechte auf `piler.*`) nur für den **Einmal-Container `havora-archive-schema`** im Pod. Er läuft vor jedem Start von `havora-archive-piler` (`Requires=`, `Before=`) und legt idempotent an, was fehlt: das Schema von mailpiler (erster Start), Schemaänderungen neuer mailpiler-Versionen (`container/schema.d/<nnn>-<name>.sql`, je Datei einmal, vermerkt in der Tabelle `havora_schema`) und die Trigger der Aufbewahrung (neu, wenn einer fehlt oder `retention_years` sich geändert hat; dann wird die Frist aller Mails angehoben, nie gesenkt). Das Passwort steht nur in `/srv/hv/archive/schema/schema.env` (0600, hv-archive), das der Container von piler nicht einhängt.
  - `piler_runtime` für mailpiler (piler, piler-smtp, WebUI, pilerpurge, Statistik) und `havora-archive` (setup, verify, export, legal-hold): nur `SELECT, INSERT, UPDATE, DELETE, CREATE TEMPORARY TABLES, LOCK TABLES, EXECUTE, SHOW VIEW`, also kein `DROP`, `ALTER`, `TRIGGER`, `CREATE`, `INDEX`. Die Anwendung (und wer `piler.conf` liest) kann die Schutz-Trigger weder entfernen noch umgehen. Nur `havora-archive info` liest die Trigger als Eigentümer (ob `information_schema.TRIGGERS` sie einem Konto ohne `TRIGGER` zeigt, hängt von der MariaDB-Version ab). Lokal gegen `mariadb:11.8` geprüft: Schema (43 Tabellen/Views), Trigger, Idempotenz, neue Frist (angehoben, nie gesenkt), Datei in `schema.d`; als Laufzeitkonto verweigert: `DROP TRIGGER`, `DELETE` in der Frist, `TRUNCATE`, `ALTER`, `CREATE TABLE`.
  - **Upgrades:** Bringt eine neue mailpiler-Version (Image-Linie `1.4`) Schemaänderungen mit, liefert havora-archive sie als Datei in `container/schema.d`; sie läuft beim nächsten Start von piler mit dem Eigentümer. Restrisiko: root und das Konto `piler` können Trigger entfernen; dagegen Snapshots und das Replikat ohne Löschrecht.
- **WebUI nur über einen Unix-Socket (ab 0.6.0, ADR 0037):** nginx im Container `havora-archive-piler` lauscht nur auf `/run/havora-proxy/archive/piler.sock` (im Container `/run/havora-archive-web`), kein TCP-Port mehr (bis 0.5 `127.0.0.1:18090` mit einer nftables-Regel für hv-proxy und root). Das Verzeichnis legt systemd-tmpfiles an (`/usr/lib/tmpfiles.d/havora-archive.conf`, 0750 `hv-archive:hv-proxy`; beim ersten `havora apply` `havora-archive-rundir.service`, weil es hv-archive vorher nicht gibt), der Socket selbst ist 0666. Durch das Verzeichnis kommen nur Caddy (primäre Gruppe hv-proxy) und root; nginx glaubt `Remote-User`, deshalb erreicht es auch kein anderer Container des Pods mehr über TCP. `container/piler-start` entfernt einen übrig gebliebenen Socket vor dem Start von nginx (sonst „Address already in use“ nach einem harten Ende). Der Healthcheck fragt `/ok.txt` über den Socket ab. Braucht havora-proxy ≥ 0.20.0 (Caddy hängt `/run/havora-proxy` ein).
- **Zugriff:** nur SSO (Authelia mit 2FA → `Remote-User` → LDAP-Abfrage im WebUI). Nutzer sehen Mails ihrer Adressen (`mail`, `proxyAddresses`, Gruppen mit Mail, direkte Mitgliedschaft), **Prüfer** (`havora-archive-auditors`) alle samt Bcc, **Verwalter** (`havora-archive-admins`) Einstellungen ohne Mails. Die beiden Gruppen stehen unter `directory` in `module.yaml` (ab 0.14.0, ADR 0052): havora-identity legt fehlende leer in `OU=Groups,OU=Havora` an. `setup` liest ihre DNs zur Laufzeit aus dem AD und schreibt sie nach `/srv/hv/archive/etc/havora-groups.php` (im Container `/etc/piler`, von `config-site.php` eingebunden); eine Gruppe, die der Kunde verschiebt, funktioniert nach dem nächsten Lauf (Timer alle 10 min) weiter. Bis zum ersten Lauf gilt der DN in der OU, in der havora-identity sie anlegt. Lokale Konten gesperrt, `login.php` 403. Die Sitzung des WebUI hängt an `Remote-User` (anderer Nutzer im selben Browser → neue Sitzung).
- **Aufbewahrungspflicht und purge:** `retention` in `module.yaml`: `havora module purge archive` verweigert, solange eine Mail in der Frist liegt oder ein Legal Hold besteht (`havora-archive retention-check`); ist die Datenbank nicht erreichbar, zählt ein nicht leerer Store als aufzubewahren. Übergehen nur interaktiv (havora-core). `hooks.purge` entfernt `/var/lib/havora-archive`, weist auf `piler.key` hin Die AD-Gruppen der Rollen bleiben (ab 0.14.0, ADR 0052: Mitgliedschaften sind Kundendaten); `havora module purge` nennt sie mit Mitgliederzahl. Bis 0.13 löschte der Hook die von `setup` angelegten (Kennzeichen `adminDescription: havora-archive`).
- **Secrets:** `archive_journal` (Token Brücke → piler) mit `rotate: restart` (beide Container neu). Die Datenbank-Passwörter `db_piler` und `db_piler_runtime` erzeugt und rotiert havora (Verbindung, Anbieter havora-mariadb). **`piler.key` ist kein havora-Secret und wird nie rotiert:** Er verschlüsselt jede archivierte Mail (`/srv/hv/archive/etc/piler.key`, Dataset `archive`, mitrepliziert); ohne ihn sind Mails im Store und im Replikat unlesbar.
- **Erreichbarkeit (ADR 0042; immer intern ab 0.8.0):** `exposure` `archive.web` (Name `archive`), Klasse **`internal`**: nur über WireGuard bzw. das interne Netz, immer mit Anmeldung über Authelia (2FA, `import havora-route-auth … internal …`). Kein Schalter (Entscheidung Thorsten 2026-11-10): Weder der frühere Schalter `archive.public` (bis 0.6.0) noch `access.exposure archive.web` (0.7.0) machen das Archiv öffentlich. Die Migrationsschritte `archive-public-exposure` und `archive-exposure-internal` entfernen beide Einträge mit Hinweis (`havora validate`, `apply`); `public: true` wird nicht übernommen. Externe Prüfer brauchen einen VPN-Zugang.
- **DSGVO:** Web-Bibliotheken im Image lokal (kein CDN), Manticore ohne Telemetrie.

## Antwortdatei

```yaml
archive:                           # Basismodul: kein Eintrag in modules.optional
  retention_years: 10              # 6–30, ab Ende des Eingangsjahres (§ 147 Abs. 4 AO)
  purge_expired: false             # nach Ablauf löschen (pilerpurge), außer Legal Hold
  system_mail: false               # Mails der Havora-Dienste (havora-smtp-<modul>) archivieren
  auditor_group: havora-archive-auditors
  admin_group: havora-archive-admins
  max_message_size_mb: 100
  log_level: info
```

Adresse `archive.<domain>`, übersteuerbar mit `domain.hostnames.archive` (z. B. `archiv` für `archiv.<domain>`; der Schlüssel bleibt `archive`, eine andere Vorgabe als der Schlüssel kann ein Modul nicht setzen, das wäre Sache des Einrichtungsassistenten bzw. von havora-core). Ohne havora-mail warnt `validate`: dann kommt nichts ins Archiv.

## Befehle (root)

```
havora-archive setup [--timeout S] [--strict]  CA des DC, DNs der Rollen-Gruppen, lokale Konten, purge
havora-archive verify                   alle Mails entschlüsseln und SHA-256 prüfen (Exit 2 bei Abweichung)
havora-archive export --from 2026-01-01 --to 2026-12-31 [--address a@b] [--out datei.zip]
havora-archive legal-hold list|add|remove [adresse]
havora-archive info                     Kennzahlen (JSON)
havora-archive stats [--json]           Kennzahlen der Statusseite von mailpiler (nur aggregiert)
havora-archive retention-check          für havora module purge (Exit 1: Mails in der Frist)
havora-archive purge-hook               für havora module purge (Zustand; AD-Gruppen bleiben)
havora logs archive-piler | archive-journal | archive-index | archive-schema
```

Export (Z3): ZIP mit `mails/<id>.eml` (wie archiviert), `index.csv` (Semikolon, UTF-8 mit BOM: Eingang, Absender, Empfänger samt Envelope, Betreff, Message-ID, Prüfsummen, Aufbewahrung), `SHA256SUMS`, `LIESMICH.txt`; Vorgabe-Ziel `/srv/hv/archive/export` (Dataset `archive/export`, 0600). Das ZIP entsteht neu (O_EXCL|O_NOFOLLOW) im per Deskriptor geöffneten Zielverzeichnis, eine vorhandene Datei wird nicht ersetzt; die Mails aus `export/data` (vom Container beschrieben) liest havora-archive über havora.safefs ohne Symlink-Folge und nur als reguläre Dateien mit genau einem harten Link, sonst bricht der Export ab.

`stats` übernimmt die Statusseite der mailpiler-Oberfläche (Admin → Status, `webui/model/health/health.php`), damit Admins dafür nicht in mailpiler müssen (Anzeige in havora-admin unter „Archiv“). Nur Zahlen und Zeitpunkte, keine Adressen, Betreffs oder Fehlertexte; Datenbank nur mit dem Laufzeitkonto.

| Kennzahl | Quelle |
|---|---|
| Archivierte Mails, verarbeitet in 60 min/24 h/7/30 Tagen, älteste/neueste | `metadata` (`arrived`, `deleted`) |
| Empfangen, Duplikate, Viren, Ignoriert, Größe original/gespeichert | `counter` (schreibt piler direkt, `update_counters_to_memcached=0`) |
| Größe der Datenbank | `information_schema.TABLES` der Datenbank piler |
| Belegung Store und Index, frei | ZFS-Datasets `archive/store`, `archive/index` (`zfs list`) |
| Mails je Tag, Trend, Platz reicht (Tage) | wie mailpiler: Rate der letzten 30 Tage × (Store + Datenbank + Index) je Mail, freier Platz im Store |
| Warteschlange | Dateien in `spool/<n>/` (piler-smtp → piler) und `error/` (nicht verarbeitbar) |
| Löschen nach Ablauf, letzter Löschlauf, letzter Indexlauf | `option.enable_purge`, `stat/purge`, `stat/indexer` (mtime) |
| Letzte Integritätsprüfung | `/var/lib/havora-archive/verify.json` |
| Journal-Brücke | Zähler aus `state/journal.json` (ohne Fehlertext) |

Nicht übernommen: CPU, Speicher, Swap, Betriebssystem, Uptime (zeigt havora-admin unter „System“ bzw. Checkmk), SMTP-Banner (prüft `havora status`), Version von piler (Container-Übersicht).

Units (System): `havora-archive-setup.service` (nach dem Entsperren, wartet auf das Schema), `havora-archive-setup.timer` (alle 10 Minuten; fehlt beim ersten apply noch etwas, meldet setup „ausstehend“ statt eines Fehlers), `havora-archive-verify.timer` (sonntags 03:30).

## Dienste in `havora status`

| Dienst | OK | WARN | CRIT |
|---|---|---|---|
| Archiv | Container aktiv, Anzahl, letzte Mail; alle Mails, die Stalwart in 24 h (bzw. seit der letzten Quittung) angenommen hat, sind bei der Brücke angekommen (bzw. keine angenommen) | – | Container nicht aktiv, Datenbank nicht lesbar, **angenommene Mails fehlen** (UNKNOWN: `havora-mail intake` gescheitert) |
| Archiv Journal | Brücke nimmt an, Spool leer | Mails im Spool (mit Hinweis, wenn der Kurzschluss offen ist) | Brücke nicht erreichbar, Mail weder archiviert noch im Spool |
| Archiv Integrität | letzte Prüfung ohne Befund | vor > 8 Tagen bzw. nie geprüft, obwohl die älteste Mail älter als 8 Tage ist (bis zur ersten Prüfung durch den Timer OK) | Prüfsumme weicht ab, Prüfung unvollständig |
| Archiv Aufbewahrung | Trigger, Fristen, Konten, purge wie eingestellt | purge abweichend (WebUI) | Trigger fehlen, Frist zu kurz, lokale Konten offen |

### Angenommen gegen archiviert (ab 0.9.0)

Entscheidung Thorsten 2026-11-16: Kommt über Stalwart keine Mail herein, ist das kein Fehler des Archivs; die Warnung meldet havora-mail („Mail Eingang“, `mail.monitoring.max_quiet_hours`). Das Archiv meldet dann OK. Kommen Mails, die Stalwart angenommen hat, nicht im Archiv an, ist das sofort **CRIT**.

- **Angenommen:** `havora-mail intake --json` (havora-mail ab 0.39.0) zählt aus dem Journal von Stalwart `queue.message-queued` und `queue.authenticated-message-queued` mit dem angemeldeten Konto; Zustellberichte und vom Server erzeugte Mails zählen nicht (die laufen nicht durch den Milter). Der Zustand liegt bei havora-mail und übersteht eine Rotation von journald.
- **Ausnahmen:** Mails der Dienstkonten `havora-smtp-<modul>` zählen nie. Ins Archiv kommen sie nur mit `archive.system_mail: true`; die Brücke zählt sie dann getrennt (`received_system`, erkannt an der Anmeldung). So führt ein Umschalten von `system_mail` innerhalb des Fensters nicht zu falschem CRIT.
- **Übergeben:** Die Journal-Brücke zählt jede Mail, die Stalwart ihr in der DATA-Stufe übergibt (archiviert, im Spool oder abgewiesen; ohne Dienstkonten), je Minute der letzten 49 h in `state/journal.json` (`received_minutes`, ab `received_since`). Verglichen wird mit der Brücke, nicht mit der Datenbank von piler: piler legt eine Mail mit derselben Message-ID nur einmal ab. Ob die übergebenen Mails auch in piler ankommen, zeigt „Archiv Journal“ (Spool, Fehler).
- **Fenster:** die letzten 24 h, frühestens ab Beginn beider Zählungen (Neustart der Brücke nach dem Update, erster Lauf von `havora-mail intake`); Mails der letzten 5 min zählen noch nicht (Karenz), Übergaben bis 2 min vor dem Fenster schon (der Milter läuft vor der Annahme).
- Fehlt `havora-mail intake` (havora-mail älter als 0.39.0) oder zählt die Brücke noch nicht, meldet „Archiv“ OK mit Hinweis „ohne Vergleich mit Stalwart“.
- **Wiederherstellen (ab 0.11.0):** Fehlt der Journal-Milter in Stalwart (von Hand entfernt), stellt `havora apply` ihn wieder her (Ist-Abgleich von havora-mail ab 0.41.0, `hooks.reconcile`); der CRIT-Text nennt das.
- **Quittung (ab 0.11.0, Entscheidung Thorsten 2026-11-19):** `havora archive ack --reason "…"` (= `havora-archive ack`) quittiert den CRIT, wenn die Ursache geklärt ist. Gilt für die bis dahin bekannten Fehlfälle: Das Fenster beginnt danach am Ende der Quittung (5 min vor dem Aufruf, auf die volle Minute aufgerundet), ohne die 2 min Spielraum davor; neue Fehlfälle sind wieder CRIT. „Archiv“ zeigt die letzte Quittung (wer, wann, Zeitraum, Begründung), solange ihr Zeitraum in den 24 h liegt. Protokoll in `/var/lib/havora-archive/acks.jsonl` (0600, angehängt) und im Journal (`journalctl -t havora-archive`); `ack --list [--json]` zeigt es. Den Vergleich liefert `bin/status compare` (JSON).
- `archive.monitoring.max_quiet_hours` ist ohne Wirkung; die Migration `mail-monitoring-quiet` von havora-mail übernimmt den Wert nach `mail.monitoring.max_quiet_hours`.

## Datasets

Die Dienste schreiben in `data/` unter der Wurzel des Datasets: `havora apply` setzt die Wurzel auf `hv-archive` 0750, Manticore und piler laufen im Container unter anderen UIDs.

| Dataset | Inhalt | recordsize |
|---|---|---|
| `archive` | Home: `conf/` (gerendert, 0600), `etc/` (**piler.key**, piler.pem), `tls/` (CA des DC), `state/` (Brücke, Spool), `spool/`, `error/` von piler | Vorgabe |
| `archive/store` | Mails und Anhänge (eine Datei je Mail) | Vorgabe |
| `archive/index` | Manticore | 16K |
| `archive/export` | Exporte, Integritätsprüfung (ohne regelmäßige Snapshots: abgeleitete Daten) | 1M |
| `mariadb/data` (havora-mariadb) | Datenbank piler mit den übrigen MariaDB-Datenbanken | 16K |

**Snapshots und Replikation:** `havora snapshot auto` nimmt alle Datasets unter `<pool>/hv` atomar in einem Snapshot auf; Store (`archive/store`) und Datenbank (`mariadb/data`) desselben Zeitpunkts passen also zusammen. bashclub-zsync repliziert sie mit gleichem Snapshotnamen auf ein Ziel ohne Löschrecht vom Server aus. **Aufbewahrung (Entscheidung 2026-11-05, F5):** mindestens **12 monatliche** Snapshots für `archive*` (und `mariadb*`), lokal (Vorgabe `storage.snapshots.monthly: 12`; `havora validate` warnt, wenn es für das Archiv weniger sind) und auf dem Replikationsziel (zentrale Konfiguration von bashclub-zsync beim Betreiber, nicht auf dem Kundenserver). So bleibt eine Manipulation, die die wöchentliche Prüfung findet, aus Snapshots zurückholbar. Für das **Replikationsziel** gilt deshalb: mindestens 12 monatliche Snapshots für `archive*` und `mariadb*` vorhalten; das ist in der zentralen zsync-Konfiguration einzustellen (noch nicht automatisiert, späteres Thema).

**Wiederherstellung aus einem Snapshot:** Archiv-Pod und MariaDB stoppen (`systemctl --user -M hv-archive@ stop havora-archive-pod.service`, `systemctl --user -M hv-mariadb@ stop havora-mariadb.service`), dann `archive`, `archive/store`, `archive/index` und `mariadb/data` auf **denselben Snapshotnamen** zurücksetzen: `zfs rollback` auf den jüngsten Snapshot; ältere Stände nicht mit `rollback -r` (löscht alle jüngeren Snapshots), sondern über das Replikat bzw. `zfs clone`. Danach `havora apply` und `havora-archive verify`. **Achtung:** `mariadb/data` enthält alle Datenbanken des gemeinsamen MariaDB; nutzt ein weiteres Modul MariaDB, betrifft der Rollback auch dessen Daten (dann besser die Datenbank piler aus einem Klon per Dump zurückholen). Im E2E geprüft (`tests/vm/run-e2e.sh`, Schritt `restore`).

## Bauen und testen

```
tests/run-in-container.sh            # tests/ci.sh in debian:trixie: Lint, pytest, php -l, Paketbau, lintian, Installationstest
python3 tests/render.py <ws> <out>   # Rendern mit dem echten havora-core (freehold-core, -identity, -proxy, -crowdsec, -mail)
python3 ../freehold-ci/lint/quadlet-lint.py --dryrun module/quadlet
```

`tests/test_journal.py` prüft die Brücke gegen einen Test-SMTP-Server mit einem Milter-Client wie Stalwart 1.0 (`tests/milter_client.py`): Bytes unverändert, Bcc im Envelope, Rekonstruktion, Spool und Nachlieferung, tempfail, über 100 Empfänger, Zeitbudget und Kurzschluss bei hängendem piler.

`MAIL_SRC=../freehold-mail tests/stalwart/run.sh [true|false]` (lokal, podman, ca. 10 s) prüft die Einlieferungswege gegen ein echtes Stalwart 1.0.1 mit der echten Brücke und dem echten `stalwart-config` von havora-mail: 25 von außen, 587, 465 und Webmailer (JMAP-EmailSubmission) kommen ins Archiv, Systemmails der Module (`havora-smtp-identity`, `havora-smtp-vault`, z. B. Anmeldecode von Authelia, Mail von Vaultwarden) nur mit `archive.system_mail` (Argument `true`).

### E2E auf der VM

```
MAIL_SRC=../freehold-mail sh tests/vm/eingabe.sh <arbeitsbereich> <eingabe>   # lokal: Pakete archive und mail, Testdateien
IMAGES=override sh tests/vm/run-e2e.sh <eingabe> [--keep]                     # auf pvebuild als root, VM 9280
```

Minimalausstattung aus havora-testing (apt über den apt-Cache), havora-mail, havora-mariadb und havora-archive aus der Eingabe, Images vor der Veröffentlichung aus `registry.havora-it.de/archiv-e2e/…` (`tests/vm/images.sh`). Geprüft: Einrichtung, Mail eingehend (25)/ausgehend/intern (587, 465, Webmailer per JMAP)/Bcc im Archiv samt Envelope, Systemmails der Module nur mit `archive.system_mail`, Bytes unverändert, Nutzer/Prüfer über Caddy und Authelia, Ports, lokale Anmeldung, Löschen vor Ablauf (Laufzeitkonto: DROP/ALTER/TRIGGER verweigert, WebUI, pilerpurge, Frist verkürzen), Laufzeitrechte für pilerpurge und Statistik, Integrität (ein Bit), Export, Spool, 451 ohne Brücke, Neustart, Wiederherstellung aus Snapshot.

## Zielgruppe und bestimmungsgemäße Verwendung

Havora Workspace ist eine Software für Unternehmen, Selbstständige und Organisationen (Unternehmer im Sinne von § 14 BGB). Sie ist dafür bestimmt, von fachkundigem Personal oder einem IT-Dienstleister auf einem eigenen Server installiert und betrieben zu werden, und ausschließlich für berufliche Zwecke gedacht. Ein Angebot an Verbraucher besteht nicht.

Der Quellcode in diesem Repository wird unentgeltlich unter der AGPL-3.0-or-later veröffentlicht, ohne Gewährleistung im Rahmen dieser Lizenz. Wer die Software aus diesem Repository selbst installiert und betreibt, tut das in eigener Verantwortung; Support, Updates und Betrieb sind nur Gegenstand eines gesonderten Vertrags mit Spille IT Solutions oder einem anderen Dienstleister.

Eine Haftung ist ausgeschlossen, soweit dies gesetzlich zulässig ist; die zwingende gesetzliche Haftung, insbesondere nach dem Produkthaftungsgesetz, bleibt unberührt.

### Sicherheitsregeln

Der Betrieb setzt voraus, dass der Betreiber diese Regeln einhält:

- Betrieb nur mit eingerichteter und regelmäßig geprüfter Datensicherung.
- Automatische Updates und Snapshots nicht abschalten.
- Dienste nur bewusst nach außen freigeben.

Einzelheiten stehen im Handbuch für Administratoren unter „Sicherheitskonzept“ (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

### Sicherheitslücken melden

Vermutete Sicherheitslücken bitte vertraulich an security@havora-it.de melden, nicht als öffentliches Ticket. Ablauf und unterstützte Versionen stehen in [SECURITY.md](SECURITY.md).

### Intended use

Havora Workspace is intended for businesses, self-employed professionals and organisations, for professional use only, installed and operated by qualified staff or an IT service provider. It is not offered to consumers. The source code is published free of charge under AGPL-3.0-or-later without warranty as set out in that licence; self-installation from this repository is at your own responsibility. Liability is excluded to the extent permitted by law; mandatory statutory liability, in particular under product liability law, remains unaffected.

Security rules for operators: run the server only with a configured and regularly tested backup; do not disable automatic updates and snapshots; expose services to the internet only deliberately. Details: administrator handbook, “Security concept” (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

Please report suspected vulnerabilities privately to security@havora-it.de, not as a public issue; see [SECURITY.md](SECURITY.md).

## Lizenz

AGPL-3.0-or-later (eigener Code). mailpiler GPL-3.0-only, Manticore GPL-3.0-or-later (Images aus `freehold-images`); MariaDB (GPL-2.0) kommt aus havora-mariadb.

## Dashboard

Ab 0.4.0 meldet das Modul Kacheln für das Dashboard unter `start.<domain>/portal/` an (`portal` in `module.yaml`, Modulvertrag aus havora-core 0.67.0, Darstellung havora-proxy 0.17.0): Mailarchiv (Dienste). Gäste sehen keine Kacheln.
