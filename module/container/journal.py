#!/usr/bin/python3 -I
"""Journal-Brücke von havora-archive: Milter für Stalwart (havora-mail).

Stalwart ruft den Milter in der DATA-Stufe jeder angenommenen Mail auf (SMTP
von außen, Versand der Nutzer über 587/465, Webmailer über JMAP, Einladungen
aus dem Kalender), bevor es mit 250 antwortet. Die Brücke bekommt dabei den
Envelope (MAIL FROM, alle RCPT TO, auch Bcc) und die Mail, wie Stalwart sie
empfangen hat, und liefert sie per SMTP an piler-smtp im selben Pod
(127.0.0.1:25) mit genau diesen Envelope-Empfängern; piler legt sie als
X-Piler-Envelope-To vor die Mail (process_rcpt_to_addresses). Davor zwei
eigene Kopfzeilen: das Token (security_header von piler) und
X-Havora-Journal mit Absender, Zeit, Client und Herkunft.

Nimmt piler die Mail nicht an oder antwortet nicht binnen DELIVER_TIMEOUT
Sekunden (Zeitbudget für die ganze Zustellung, nicht je Lesevorgang), landet
sie im Spool (Datei mit fsync) und geht später nach; Stalwart erfährt davon
nichts. Der Einlieferer wartet in der DATA-Stufe also höchstens etwa so lange
auf die Brücke, auch wenn piler hängt (Entscheidung Thorsten 2026-11-27).
Kurzschluss (Entscheidung Thorsten 2026-11-28): Nach einer
Zeitüberschreitung bei piler gehen neue Mails HAVORA_JOURNAL_BREAKER
Sekunden (Standard 60) direkt in den Spool, ohne das Zeitbudget abzuwarten
(offen). Danach versucht genau eine Mail die Zustellung (halb offen, Probe);
alle anderen gehen solange weiter in den Spool. Gelingt die Probe oder
liefert die Nachlieferung erfolgreich, ist der Kurzschluss wieder zu; läuft
die Probe ab, bleibt er für dieselbe Dauer offen. Nur Zeitüberschreitungen
öffnen ihn: Lehnt piler ab bzw. ist nicht erreichbar, kommt die Antwort
sofort, niemand wartet. Zustand in journal.json (breaker, breaker_until,
breaker_trips, breaker_direct) und im Log; 0 schaltet ihn ab.
Der Spool überlebt Neustarts: Die Brücke liefert ihn gleich nach dem Start
und dann alle HAVORA_JOURNAL_RETRY Sekunden nach.

Doppelte Zustellung: Läuft das Zeitbudget ab, nachdem piler die Daten schon
hatte, aber bevor sein 250 kam, liegt die Mail in piler und im Spool. piler
erkennt die Nachlieferung an der Message-ID als Duplikat (is_duplicated_message:
verworfen, Zähler duplicate, Envelope-Empfänger ergänzt), archiviert sie also
nicht zweimal. Nur Mails ohne Message-ID speichert piler dann doppelt
(archive_emails_not_having_message_id=1); dabei geht nichts verloren. Nur wenn auch der Spool
scheitert (Platte voll), antwortet die Brücke mit tempfail: Stalwart weist
die Mail vorläufig ab (451), der Absender versucht es erneut. So geht keine
angenommene Mail am Archiv vorbei.

Stalwart (1.0) schickt im Body-Schritt die ganze Mail samt Kopfzeilen
(raw_message); erkannt am ersten Kopf. Sonst setzt die Brücke die Mail aus
den Kopfzeilen des Milters und dem Body zusammen und vermerkt das
(raw=reconstructed).

Socket-Aktivierung (ADR 0028, A2): Das Socket 127.0.0.1:7358 hält systemd
(havora-archive-journal.socket beim Dienstnutzer hv-archive) im Netz des
Hosts; Podman reicht es als LISTEN_FDS in den Container. Startet die Brücke
neu (auto-update, apply), warten neue Verbindungen im Backlog, statt dass
Stalwart abweist. HAVORA_JOURNAL_LISTEN=systemd verlangt das Socket; fehlt
es, endet die Brücke mit Fehler (sie wäre sonst nur im Pod erreichbar).

Gesundheit: Die Hauptschleife schreibt alle 10 s state/journal.alive;
--check prüft, dass die Datei jünger als 60 s ist (der Port lauscht im Netz
des Hosts und wäre auch bei hängender Brücke erreichbar).

Umgebung: HAVORA_JOURNAL_LISTEN (systemd bzw. 127.0.0.1:7358), HAVORA_JOURNAL_PILER
(127.0.0.1:25), HAVORA_JOURNAL_TOKEN (Pflicht), HAVORA_JOURNAL_STATE
(Verzeichnis für journal.json und spool/), HAVORA_JOURNAL_RETRY (Sekunden),
HAVORA_JOURNAL_TIMEOUT (Zeitbudget je Zustellung in Sekunden, Standard 10),
HAVORA_JOURNAL_BREAKER (Sekunden Kurzschluss nach einer Zeitüberschreitung,
Standard 60, 0 = aus).
Aufruf: journal.py [--check]
"""
import email.utils
import json
import os
import socket
import socketserver
import struct
import sys
import threading
import time
import uuid
from pathlib import Path

LISTEN = os.environ.get("HAVORA_JOURNAL_LISTEN", "127.0.0.1:7358")
PILER = os.environ.get("HAVORA_JOURNAL_PILER", "127.0.0.1:25")
STATE = Path(os.environ.get("HAVORA_JOURNAL_STATE", "/havora/state"))
RETRY = int(os.environ.get("HAVORA_JOURNAL_RETRY", "60"))
# Zeitbudget für eine Zustellung an piler während DATA (Verbindung bis zum
# 250 nach den Daten), nicht je Lesevorgang: So lange wartet Stalwart und mit
# ihm der Einlieferer höchstens auf die Brücke, danach geht die Mail in den
# Spool. 10 s reichen piler-smtp im selben Pod gut (es schreibt die Mail nur
# in seine Warteschlange); je angefangene DELIVER_BYTES_PER_S kommt eine
# Sekunde dazu, damit große Mails nicht grundlos im Spool landen. Bewusst kein
# Feld in der Antwortdatei (technischer Wert, kein Kundenwunsch); die
# Umgebung übersteuert ihn für Tests und Diagnose.
DELIVER_TIMEOUT = float(os.environ.get("HAVORA_JOURNAL_TIMEOUT", "10"))
DELIVER_BYTES_PER_S = 5 * 1024 * 1024
# Kurzschluss nach einer Zeitüberschreitung (siehe oben); technischer Wert
# wie DELIVER_TIMEOUT, kein Feld in der Antwortdatei
BREAKER_HOLD = float(os.environ.get("HAVORA_JOURNAL_BREAKER", "60"))
# Nachlieferung aus dem Spool: Niemand wartet darauf, deshalb großzügiger
RETRY_TIMEOUT = 120
# Reste eines abgebrochenen Spool-Schreibens (.<name>.json/.eml, <name>.json
# ohne .eml) nach so vielen Sekunden entfernen: Stalwart hat für diese Mail
# kein continue bekommen (Absturz bzw. tempfail), der Absender liefert neu ein
SPOOL_STALE = 3600
# piler-smtp nimmt höchstens 128 Empfänger je Transaktion (MAX_RCPT_TO);
# weitere Transaktionen derselben Mail ergänzt piler beim Duplikat um die
# Envelope-Empfänger
RCPT_BATCH = 100
SPOOL = STATE / "spool"
ALIVE = STATE / "journal.alive"
ALIVE_EVERY, ALIVE_MAX = 10, 60

# Milter-Befehle (sendmail libmilter, Protokoll 6)
SMFIC_ABORT, SMFIC_BODY, SMFIC_CONNECT, SMFIC_MACRO = b"A", b"B", b"C", b"D"
SMFIC_BODYEOB, SMFIC_HELO, SMFIC_HEADER, SMFIC_MAIL = b"E", b"H", b"L", b"M"
SMFIC_EOH, SMFIC_OPTNEG, SMFIC_QUIT, SMFIC_RCPT = b"N", b"O", b"Q", b"R"
SMFIC_DATA, SMFIC_UNKNOWN, SMFIC_QUIT_NC = b"T", b"U", b"K"
SMFIR_CONTINUE, SMFIR_TEMPFAIL = b"c", b"t"

lock = threading.Lock()


def log(text):
    print(text, flush=True)


def load_stats():
    try:
        return json.loads((STATE / "journal.json").read_text())
    except (OSError, ValueError):
        return {}


# received: Mails, die Stalwart der Brücke übergeben hat (je Minute der
# letzten RECEIVED_KEEP Sekunden in received_minutes, seit received_since);
# bin/status vergleicht das mit den von Stalwart angenommenen Mails. Mails
# der Dienstkonten havora-smtp-<modul> (nur mit archive.system_mail hier)
# zählen getrennt (received_system), der Vergleich nimmt sie immer aus
stats = {"archived": 0, "spooled": 0, "failed": 0, "last_archived": None, "last_error": None,
         "last_error_text": None, "started": None, "received": 0, "received_since": None,
         "received_minutes": {}, "last_received": None, "received_system": 0,
         "breaker": "closed", "breaker_until": None, "breaker_trips": 0, "breaker_direct": 0}
RECEIVED_KEEP = 49 * 3600
SYSTEM_ACCOUNT = "havora-smtp-"


def save_stats(**changes):
    with lock:
        for key, value in changes.items():
            if key in ("archived", "spooled", "failed", "received_system", "breaker_trips", "breaker_direct"):
                stats[key] = stats.get(key, 0) + value
            elif key == "received":
                # value: Zeitpunkt der Übergabe
                stats["received"] = stats.get("received", 0) + 1
                stats["last_received"] = value
                minutes = stats.setdefault("received_minutes", {})
                minute = str(int(value // 60 * 60))
                minutes[minute] = minutes.get(minute, 0) + 1
                for old in [m for m in minutes if value - int(m) > RECEIVED_KEEP]:
                    del minutes[old]
            else:
                stats[key] = value
        stats["spool"] = len(spooled())
        tmp = STATE / ".journal.json.tmp"
        tmp.write_text(json.dumps(stats, indent=1))
        os.replace(tmp, STATE / "journal.json")


def address(arg):
    """'<a@b>' bzw. 'a@b' → 'a@b'; leerer Absender (Bounce) → ''."""
    arg = arg.strip()
    if arg.startswith("<") and ">" in arg:
        arg = arg[1:arg.index(">")]
    return arg


def cstrings(data):
    return [p.decode("utf-8", "replace") for p in data.split(b"\0")[:-1]] if data else []


def journal_header(envelope, raw_kind):
    fields = [f"from=<{envelope['from']}>", f"rcpt={len(envelope['rcpt'])}",
              f"received={email.utils.format_datetime(email.utils.localtime())}",
              f"raw={raw_kind}"]
    for key in ("client", "auth", "queue"):
        if envelope.get(key):
            fields.append(f"{key}={envelope[key]}")
    return ("X-Havora-Journal: " + "; ".join(fields)).encode() + b"\r\n"


def dot_stuff(data):
    if data.startswith(b"."):
        data = b"." + data
    data = data.replace(b"\r\n.", b"\r\n..")
    if not data.endswith(b"\r\n"):
        data += b"\r\n"
    return data


class SmtpError(Exception):
    """Fehler der Zustellung an piler; code: SMTP-Antwort von piler, falls es eine gab."""

    def __init__(self, text, code=None, timeout=False):
        super().__init__(text)
        self.code = code
        # Zeitüberschreitung (Zeitbudget abgelaufen): öffnet den Kurzschluss
        self.timeout = timeout


def smtp_reply(f):
    lines = []
    while True:
        line = f.readline()
        if not line.endswith(b"\n"):
            # leer bzw. abgeschnitten: Verbindung getrennt (auch durch den Wecker in deliver)
            raise SmtpError("Verbindung zu piler-smtp getrennt")
        lines.append(line.decode("utf-8", "replace").rstrip())
        if line[3:4] != b"-":
            break
    return int(lines[-1][:3]), " ".join(lines)


def budget(payload, base):
    """Zeitbudget einer Zustellung: base plus 1 s je angefangene DELIVER_BYTES_PER_S."""
    return base + -(-len(payload) // DELIVER_BYTES_PER_S)


def deliver(envelope, message, token, timeout=None):
    """Mail an piler-smtp; SmtpError bei jedem Fehler.

    timeout: Grundwert des Zeitbudgets (Standard DELIVER_TIMEOUT). Das Budget
    gilt für die ganze Zustellung: Ein Wecker schließt die Verbindung, sobald
    es abgelaufen ist, auch wenn piler tröpfchenweise antwortet.
    """
    host, port = PILER.rsplit(":", 1)
    head = f"X-Havora-Journal-Token: {token}\r\n".encode()
    payload = dot_stuff(head + message)
    rcpts = envelope["rcpt"] or ["unbekannt@journal.havora.invalid"]
    limit = budget(payload, DELIVER_TIMEOUT if timeout is None else timeout)
    deadline = time.monotonic() + limit
    expired = threading.Event()
    try:
        s = socket.create_connection((host, int(port)), timeout=limit)
    except TimeoutError as e:
        raise SmtpError(f"piler-smtp nimmt die Verbindung nicht binnen {limit:g} s an", timeout=True) from e

    def stop():
        expired.set()
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    alarm = threading.Timer(max(0.0, deadline - time.monotonic()), stop)
    alarm.daemon = True
    alarm.start()
    try:
        with s, s.makefile("rb") as f:
            def cmd(line, ok):
                s.sendall(line.encode() + b"\r\n")
                code, text = smtp_reply(f)
                if code not in ok:
                    raise SmtpError(f"{line.split(':')[0]}: {text}", code)
            code, text = smtp_reply(f)
            if code != 220:
                raise SmtpError(f"Begrüßung: {text}", code)
            cmd("EHLO havora-archive-journal", (250,))
            for i in range(0, len(rcpts), RCPT_BATCH):
                cmd(f"MAIL FROM:<{envelope['from']}>", (250,))
                for rcpt in rcpts[i:i + RCPT_BATCH]:
                    cmd(f"RCPT TO:<{rcpt}>", (250, 251))
                cmd("DATA", (354,))
                s.sendall(payload + b".\r\n")
                code, text = smtp_reply(f)
                if code != 250:
                    raise SmtpError(f"Ende der Daten: {text}", code)
            try:
                s.sendall(b"QUIT\r\n")
            except OSError:
                pass  # archiviert ist die Mail schon mit dem 250
    except (OSError, SmtpError) as e:
        if expired.is_set() or isinstance(e, TimeoutError):
            raise SmtpError(f"piler-smtp antwortet nicht binnen {limit:g} s", timeout=True) from e
        raise
    finally:
        alarm.cancel()


class Breaker:
    """Kurzschluss vor piler: closed (zustellen), open (direkt in den Spool), half-open (eine Probe).

    hold: Sekunden offen nach einer Zeitüberschreitung; 0 schaltet ab.
    """

    def __init__(self, hold):
        self.hold = hold
        self.state = "closed"
        self.until = 0.0
        self.probing = False
        self.lock = threading.Lock()

    def admit(self, now=None):
        """'deliver' (zu), 'probe' (die eine Probe im halb offenen Zustand) oder 'spool'."""
        now = time.monotonic() if now is None else now
        with self.lock:
            if self.state == "closed":
                return "deliver"
            if self.state == "open" and now >= self.until:
                self.state = "half-open"
            if self.state == "half-open" and not self.probing:
                self.probing = True
                return "probe"
            return "spool"

    def result(self, timed_out, now=None):
        """Ausgang einer Zustellung melden; gibt den Wechsel zurück ('opened', 'reopened', 'closed') oder None."""
        now = time.monotonic() if now is None else now
        with self.lock:
            was = self.state
            self.probing = False
            if timed_out and self.hold > 0:
                self.state, self.until = "open", now + self.hold
                return "opened" if was == "closed" else "reopened"
            if timed_out:
                return None
            self.state = "closed"
            return "closed" if was != "closed" else None

    def remaining(self, now=None):
        now = time.monotonic() if now is None else now
        return max(0.0, self.until - now)


breaker = Breaker(BREAKER_HOLD)


def report(timed_out):
    """Ausgang einer Zustellung an den Kurzschluss; Wechsel ins Log und nach journal.json."""
    change = breaker.result(timed_out)
    if change in ("opened", "reopened"):
        log(f"Kurzschluss {'offen' if change == 'opened' else 'bleibt offen'}: piler antwortet nicht, "
            f"neue Mails gehen {breaker.hold:g} s direkt in den Spool")
        save_stats(breaker="open", breaker_until=time.time() + breaker.hold,
                   **({"breaker_trips": 1} if change == "opened" else {}))
    elif change == "closed":
        log("Kurzschluss zu: piler nimmt wieder an")
        save_stats(breaker="closed", breaker_until=None)


def spooled():
    """Fertige Mails im Spool, älteste zuerst; ohne Reste mit Punkt (pathlib findet auch die)."""
    if not SPOOL.is_dir():
        return []
    return sorted(p for p in SPOOL.glob("*.eml") if not p.name.startswith("."))


def clean_spool(now=None):
    """Reste abgebrochener Spool-Schreibvorgänge entfernen, die älter als SPOOL_STALE sind."""
    now = now or time.time()
    for path in list(SPOOL.iterdir()):
        orphan = path.suffix == ".json" and not path.with_suffix(".eml").exists()
        if not (path.name.startswith(".") or orphan):
            continue
        try:
            if now - path.stat().st_mtime > SPOOL_STALE:
                path.unlink()
                log(f"Spool: Rest {path.name} entfernt (nie an Stalwart bestätigt)")
        except OSError as e:
            log(f"Spool: Rest {path.name}: {e}")


def spool(envelope, message):
    SPOOL.mkdir(parents=True, exist_ok=True)
    name = f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex}"
    for suffix, data in ((".json", json.dumps(envelope).encode()), (".eml", message)):
        tmp = SPOOL / f".{name}{suffix}"
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, SPOOL / f"{name}{suffix}")
    fd = os.open(SPOOL, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return name


def counted(envelope, received):
    """Zähler der Übergabe: received (Zeit) bzw. received_system für die Dienstkonten."""
    if (envelope.get("auth") or "").lower().startswith(SYSTEM_ACCOUNT):
        return {"received_system": 1}
    return {"received": received}


def archive(envelope, message, token):
    """True: archiviert oder im Spool; False: weder noch (tempfail)."""
    received = time.time()
    extra = {}
    try:
        mode = breaker.admit()
        if mode == "spool":
            extra = {"breaker_direct": 1}
            raise SmtpError(f"Kurzschluss offen (piler antwortete nicht), noch {breaker.remaining():.0f} s")
        if mode == "probe":
            log("Kurzschluss halb offen: Probe-Zustellung an piler")
            save_stats(breaker="half-open")
        try:
            deliver(envelope, message, token)
        except (OSError, SmtpError) as e:
            report(getattr(e, "timeout", False) or isinstance(e, TimeoutError))
            raise
        report(False)
        save_stats(archived=1, last_archived=time.time(), **counted(envelope, received))
        return True
    except (OSError, SmtpError) as e:
        log(f"piler nimmt nicht an ({e}), Mail in den Spool")
        try:
            name = spool(envelope, message)
        except OSError as e2:
            log(f"FEHLER: Spool gescheitert ({e2}), tempfail an Stalwart")
            save_stats(failed=1, last_error=time.time(), last_error_text=f"Spool: {e2}", **counted(envelope, received),
                       **extra)
            return False
        if extra:
            # last_error_text bleibt die Ursache (Zeitüberschreitung), nicht der Kurzschluss
            save_stats(spooled=1, **counted(envelope, received), **extra)
        else:
            save_stats(spooled=1, last_error=time.time(), last_error_text=str(e), **counted(envelope, received))
        log(f"im Spool: {name}")
        return True


def retry_spool(token, timeout=RETRY_TIMEOUT):
    """Spool nachliefern (älteste zuerst).

    Ist piler nicht erreichbar bzw. antwortet nicht, bricht der Durchlauf ab
    (nächster Versuch nach RETRY). Lehnt piler eine einzelne Mail ab (5xx)
    oder ist ihr Envelope unlesbar, bleibt sie liegen (Status: Spool nicht
    leer) und die übrigen gehen trotzdem nach.
    """
    if not SPOOL.is_dir():
        return
    clean_spool()
    for eml in spooled():
        meta = eml.with_suffix(".json")
        try:
            envelope = json.loads(meta.read_text())
            message = eml.read_bytes()
        except (OSError, ValueError) as e:
            log(f"FEHLER: Spool: {eml.name} unlesbar ({e}), bleibt liegen")
            continue
        try:
            deliver(envelope, message, token, timeout=timeout)
        except (OSError, SmtpError) as e:
            log(f"Spool: {eml.name} noch nicht archiviert ({e})")
            if getattr(e, "timeout", False) or isinstance(e, TimeoutError):
                report(True)
            if getattr(e, "code", None) and e.code >= 500:
                continue
            return
        report(False)
        eml.unlink()
        meta.unlink(missing_ok=True)
        save_stats(archived=1, last_archived=time.time())
        log(f"Spool: {eml.name} archiviert")


class Milter(socketserver.StreamRequestHandler):
    token = None

    def reset(self):
        self.envelope = {"from": "", "rcpt": [], "client": self.client, "auth": None, "queue": None}
        self.headers = []
        self.body = bytearray()

    def send(self, code, data=b""):
        self.wfile.write(struct.pack("!I", len(data) + 1) + code + data)
        self.wfile.flush()

    def packets(self):
        while True:
            head = self.rfile.read(4)
            if len(head) < 4:
                return
            (length,) = struct.unpack("!I", head)
            if not 1 <= length <= 64 * 1024 * 1024:
                raise ValueError(f"Paketlänge {length}")
            data = self.rfile.read(length)
            if len(data) < length:
                return
            yield data[:1], data[1:]

    def handle(self):
        self.client = None
        self.reset()
        try:
            for cmd, data in self.packets():
                if self.command(cmd, data) is False:
                    return
        except (OSError, ValueError, struct.error) as e:
            log(f"Milter-Verbindung: {e}")

    def message(self):
        body = bytes(self.body)
        if self.headers:
            first = self.headers[0][0].encode("utf-8", "replace")
            if body[:len(first) + 1].lower() == first.lower() + b":":
                return body, "full"
        head = b"".join(f"{k}: {v}\r\n".encode("utf-8", "replace") for k, v in self.headers)
        return head + b"\r\n" + body, "reconstructed"

    def command(self, cmd, data):
        if cmd == SMFIC_OPTNEG:
            version = min(struct.unpack("!I", data[:4])[0], 6) if len(data) >= 4 else 6
            self.send(SMFIC_OPTNEG, struct.pack("!III", version, 0, 0))
        elif cmd == SMFIC_MACRO:
            macros = cstrings(data[1:])
            values = dict(zip(macros[0::2], macros[1::2]))
            for key, value in values.items():
                if key in ("{auth_authen}", "auth_authen"):
                    self.envelope["auth"] = value
                elif key in ("i", "{i}"):
                    self.envelope["queue"] = value
        elif cmd == SMFIC_CONNECT:
            parts = data.split(b"\0", 1)
            rest = parts[1] if len(parts) > 1 else b""
            if len(rest) >= 3:
                self.client = rest[3:].split(b"\0")[0].decode("utf-8", "replace") or None
                self.envelope["client"] = self.client
            self.send(SMFIR_CONTINUE)
        elif cmd == SMFIC_MAIL:
            args = cstrings(data)
            self.envelope["from"] = address(args[0]) if args else ""
            self.envelope["rcpt"] = []
            self.send(SMFIR_CONTINUE)
        elif cmd == SMFIC_RCPT:
            args = cstrings(data)
            if args and address(args[0]):
                self.envelope["rcpt"].append(address(args[0]))
            self.send(SMFIR_CONTINUE)
        elif cmd == SMFIC_HEADER:
            parts = cstrings(data)
            if len(parts) >= 2:
                self.headers.append((parts[0], parts[1]))
            self.send(SMFIR_CONTINUE)
        elif cmd == SMFIC_BODY:
            self.body += data
            self.send(SMFIR_CONTINUE)
        elif cmd == SMFIC_BODYEOB:
            if data:
                self.body += data
            message, kind = self.message()
            ok = archive(self.envelope, journal_header(self.envelope, kind) + message, self.token)
            self.send(SMFIR_CONTINUE if ok else SMFIR_TEMPFAIL)
            client = self.client
            self.reset()
            self.client = client
        elif cmd == SMFIC_ABORT:
            client = self.client
            self.reset()
            self.client = client
        elif cmd in (SMFIC_QUIT, SMFIC_QUIT_NC):
            return False
        elif cmd in (SMFIC_HELO, SMFIC_DATA, SMFIC_EOH, SMFIC_UNKNOWN):
            self.send(SMFIR_CONTINUE)
        else:
            log(f"unbekannter Milter-Befehl {cmd!r}")
            self.send(SMFIR_CONTINUE)
        return True


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    alive = 0.0

    def service_actions(self):
        # Je Durchlauf von serve_forever: Lebenszeichen für --check
        now = time.time()
        if now - self.alive >= ALIVE_EVERY:
            self.alive = now
            try:
                ALIVE.touch()
            except OSError as e:
                log(f"Lebenszeichen: {e}")


def activated_socket(environ=os.environ, pid=None, fd=3):
    """Erstes Socket aus der systemd-Socket-Aktivierung (LISTEN_FDS) bzw. None.

    LISTEN_PID fehlt oder nennt diesen Prozess (im Container PID 1).
    """
    try:
        fds = int(environ.get("LISTEN_FDS", "0"))
    except ValueError:
        return None
    listen_pid = environ.get("LISTEN_PID")
    if fds < 1 or (listen_pid and listen_pid != str(pid or os.getpid())):
        return None
    return socket.socket(fileno=fd)


def serve(handler=None):
    """Server am aktivierten Socket bzw. an HAVORA_JOURNAL_LISTEN."""
    handler = handler or Milter
    sock = activated_socket()
    if sock is not None:
        server = Server(sock.getsockname()[:2], handler, bind_and_activate=False)
        server.socket.close()
        server.socket = sock
        return server, "Socket von systemd (LISTEN_FDS) auf {}:{}".format(*sock.getsockname()[:2])
    if LISTEN == "systemd":
        raise RuntimeError("HAVORA_JOURNAL_LISTEN=systemd, aber kein Socket (LISTEN_FDS): "
                           "havora-archive-journal.socket beim Dienstnutzer aktiv?")
    host, port = LISTEN.rsplit(":", 1)
    return Server((host, int(port)), handler), LISTEN


def check(now=None):
    try:
        age = (now or time.time()) - ALIVE.stat().st_mtime
    except OSError:
        print("kein Lebenszeichen (journal.alive)")
        return 1
    if age > ALIVE_MAX:
        print(f"Lebenszeichen vor {int(age)} s")
        return 1
    return 0


def main():
    if sys.argv[1:] == ["--check"]:
        return check()
    token = os.environ.get("HAVORA_JOURNAL_TOKEN")
    if not token:
        log("HAVORA_JOURNAL_TOKEN fehlt")
        return 2
    STATE.mkdir(parents=True, exist_ok=True)
    stats.update({k: v for k, v in load_stats().items() if k in stats})
    now = time.time()
    # Zählung der übergebenen Mails beginnt mit dem ersten Start dieser Fassung
    # Der Kurzschluss beginnt nach einem Neustart zu
    save_stats(started=now, received_since=stats.get("received_since") or now, breaker="closed",
               breaker_until=None)
    Milter.token = token

    def retry_loop():
        while True:
            try:
                retry_spool(token)
            except Exception as e:  # noqa: BLE001 – der Faden darf nicht sterben
                log(f"Spool: {e}")
            time.sleep(RETRY)

    try:
        server, where = serve()
    except (RuntimeError, OSError) as e:
        log(str(e))
        return 2
    threading.Thread(target=retry_loop, daemon=True).start()
    with server:
        log(f"Journal-Brücke: {where}, Archiv {PILER}")
        server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
