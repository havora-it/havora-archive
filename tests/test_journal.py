"""Journal-Brücke (module/container/journal.py) gegen einen Test-SMTP-Server.

Prüft: Mail unverändert (Bytes, 8 Bit, Punkt am Zeilenanfang), Envelope
samt Bcc, Token als erste Kopfzeile, Rekonstruktion, wenn der Body keine
Kopfzeilen enthält, Spool bei Ausfall und Nachlieferung, tempfail nur
wenn auch der Spool scheitert, Stapel bei vielen Empfängern, Zeitbudget je
Zustellung bei hängendem, langsamem bzw. ablehnendem piler, Spool über
einen Neustart, Reste abgebrochener Spool-Schreibvorgänge und Kurzschluss
nach einer Zeitüberschreitung (offen, Probe, zu).
"""
import importlib.util
import json
import os

import socket
import socketserver
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import milter_client  # noqa: E402

RAW = (b"From: Anna <anna@muster.de>\r\nTo: Bert <bert@muster.de>\r\nSubject: Gr\xfc\xdfe\r\n"
       b"Message-ID: <x1@muster.de>\r\n\r\n.Punkt am Anfang\r\nLatin-1: \xe4\xf6\xfc\r\n..zwei\r\nEnde\r\n")


class Sink(socketserver.StreamRequestHandler):
    """Minimaler SMTP-Server wie piler-smtp: nimmt alles an, merkt Envelope und Daten.

    mode: ok; hang (Begrüßung bleibt aus); hang-data (Daten angenommen, 250
    bleibt aus); trickle (Begrüßung byteweise, langsamer als das Budget);
    slow (jede Antwort mit delay s Verzögerung); reject (554 nach den Daten).
    """
    received = []
    fail = False
    mode = "ok"
    delay = 0.0
    release = threading.Event()

    def hold(self):
        Sink.release.wait(30)

    def handle(self):
        if Sink.fail:
            return
        if Sink.mode == "hang":
            return self.hold()
        if Sink.mode == "trickle":
            for byte in b"220 sink und noch viel mehr Text\r\n":
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                if Sink.release.wait(0.3):
                    return
            return
        out = self.wfile.write

        def w(data):
            if Sink.mode == "slow":
                time.sleep(Sink.delay)
            out(data)
        w(b"220 sink\r\n")
        mail, rcpts = None, []
        while True:
            line = self.rfile.readline()
            if not line:
                return
            cmd = line.strip().upper()
            if cmd.startswith(b"EHLO"):
                w(b"250 ok\r\n")
            elif cmd.startswith(b"MAIL FROM:"):
                mail, rcpts = line.strip()[10:].decode(), []
                w(b"250 ok\r\n")
            elif cmd.startswith(b"RCPT TO:"):
                rcpts.append(line.strip()[8:].decode())
                w(b"250 ok\r\n")
            elif cmd == b"DATA":
                w(b"354 go\r\n")
                data = bytearray()
                while True:
                    part = self.rfile.readline()
                    if part == b".\r\n":
                        break
                    if part.startswith(b".."):
                        part = part[1:]
                    data += part
                if Sink.mode == "reject":
                    w(b"554 abgelehnt\r\n")
                    continue
                Sink.received.append((mail, list(rcpts), bytes(data)))
                if Sink.mode == "hang-data":
                    return self.hold()
                w(b"250 stored\r\n")
            elif cmd == b"QUIT":
                w(b"221 bye\r\n")
                return
            else:
                w(b"500 ?\r\n")


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    Sink.received, Sink.fail, Sink.mode, Sink.delay = [], False, "ok", 0.0
    Sink.release = threading.Event()
    sink = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Sink)
    sink.daemon_threads = True
    threading.Thread(target=sink.serve_forever, daemon=True).start()
    monkeypatch.setenv("HAVORA_JOURNAL_PILER", f"127.0.0.1:{sink.server_address[1]}")
    monkeypatch.setenv("HAVORA_JOURNAL_STATE", str(tmp_path / "state"))
    spec = importlib.util.spec_from_file_location("journal", HERE.parent / "module" / "container" / "journal.py")
    journal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(journal)
    journal.STATE.mkdir(parents=True)
    journal.Milter.token = "tok-123"
    server = journal.Server(("127.0.0.1", 0), journal.Milter)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield journal, ("127.0.0.1", server.server_address[1])
    Sink.release.set()
    server.shutdown()
    sink.shutdown()


def stripped(data):
    head = b""
    lines = data.split(b"\r\n")
    while lines[0].startswith(b"X-Havora-Journal"):
        head += lines.pop(0) + b"\r\n"
    return head, b"\r\n".join(lines)


def test_mail_unchanged_with_bcc(bridge):
    journal, addr = bridge
    code = milter_client.send_mail(addr, "anna@muster.de", ["bert@muster.de", "geheim@muster.de"], RAW,
                                   auth="anna@muster.de")
    assert code == b"c"
    ((mail, rcpts, data),) = Sink.received
    assert mail == "<anna@muster.de>" and rcpts == ["<bert@muster.de>", "<geheim@muster.de>"]
    head, body = stripped(data)
    assert body == RAW, "Mail muss Byte für Byte gleich sein"
    assert head.startswith(b"X-Havora-Journal-Token: tok-123\r\nX-Havora-Journal: from=<anna@muster.de>; rcpt=2;")
    assert b"raw=full" in head and b"client=192.0.2.7" in head and b"auth=anna@muster.de" in head
    stats = json.loads((journal.STATE / "journal.json").read_text())
    assert stats["archived"] == 1 and stats["spool"] == 0 and stats["failed"] == 0
    # Übergabe je Minute gezählt (bin/status vergleicht mit Stalwart)
    assert stats["received"] == 1 and sum(stats["received_minutes"].values()) == 1
    (minute,) = stats["received_minutes"]
    assert int(minute) % 60 == 0 and 0 <= stats["last_received"] - int(minute) < 60


def test_system_accounts_counted_apart(bridge):
    journal, addr = bridge
    assert milter_client.send_mail(addr, "noreply@muster.de", ["b@muster.de"], RAW,
                                   auth="havora-smtp-identity@muster.de") == b"c"
    stats = json.loads((journal.STATE / "journal.json").read_text())
    assert stats["received_system"] == 1 and stats["received"] == 0 and stats["received_minutes"] == {}


def test_received_minutes_pruned(bridge):
    journal, _ = bridge
    journal.save_stats(received=1_800_000_000.5)
    journal.save_stats(received=1_800_000_010.0)
    journal.save_stats(received=1_800_000_000.0 + journal.RECEIVED_KEEP + 120)
    stats = json.loads((journal.STATE / "journal.json").read_text())
    assert stats["received"] == 3
    assert stats["received_minutes"] == {str(int((1_800_000_000 + journal.RECEIVED_KEEP + 120) // 60 * 60)): 1}


def test_reconstructed_when_body_without_headers(bridge):
    _, addr = bridge
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW, body_is_raw=False) == b"c"
    ((_, _, data),) = Sink.received
    head, body = stripped(data)
    assert b"raw=reconstructed" in head
    assert body.startswith(b"From: Anna <anna@muster.de>\r\nTo: Bert <bert@muster.de>\r\n")
    assert body.endswith(b"\r\n\r\n.Punkt am Anfang\r\nLatin-1: \xe4\xf6\xfc\r\n..zwei\r\nEnde\r\n")


def test_bounce_sender_and_many_recipients(bridge):
    _, addr = bridge
    rcpts = [f"r{i}@muster.de" for i in range(230)]
    assert milter_client.send_mail(addr, "", rcpts, RAW) == b"c"
    assert [len(r) for _, r, _ in Sink.received] == [100, 100, 30]
    assert {m for m, _, _ in Sink.received} == {"<>"}
    assert [r for _, batch, _ in Sink.received for r in batch] == [f"<{a}>" for a in rcpts]


def test_spool_and_retry(bridge):
    journal, addr = bridge
    Sink.fail = True
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de", "c@muster.de"], RAW) == b"c"
    assert Sink.received == []
    spooled = list((journal.STATE / "spool").glob("*.eml"))
    assert len(spooled) == 1 and json.loads(spooled[0].with_suffix(".json").read_text())["rcpt"] == [
        "b@muster.de", "c@muster.de"]
    assert json.loads((journal.STATE / "journal.json").read_text())["spool"] == 1
    Sink.fail = False
    journal.retry_spool("tok-123")
    ((mail, rcpts, data),) = Sink.received
    assert rcpts == ["<b@muster.de>", "<c@muster.de>"] and stripped(data)[1] == RAW
    assert list((journal.STATE / "spool").glob("*")) == []
    stats = json.loads((journal.STATE / "journal.json").read_text())
    assert stats["archived"] == 1 and stats["spooled"] == 1 and stats["spool"] == 0
    # Nachliefern aus dem Spool ist keine neue Übergabe
    assert stats["received"] == 1


def test_tempfail_only_if_spool_fails(bridge):
    journal, addr = bridge
    Sink.fail = True
    (journal.STATE / "spool").write_text("keine Verzeichnis")
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"t"
    assert json.loads((journal.STATE / "journal.json").read_text())["failed"] == 1


def stats_of(journal):
    return json.loads((journal.STATE / "journal.json").read_text())


@pytest.mark.parametrize("mode", ["hang", "hang-data", "trickle"])
def test_hanging_piler_goes_to_spool_within_budget(bridge, monkeypatch, mode):
    """Hängt piler (vor der Begrüßung, nach den Daten, tröpfchenweise): continue nach dem Budget, Mail im Spool."""
    journal, addr = bridge
    monkeypatch.setattr(journal, "DELIVER_TIMEOUT", 1.0)
    Sink.mode = mode
    start = time.monotonic()
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"
    took = time.monotonic() - start
    # Budget 1 s plus 1 s für die angefangenen 5 MB
    assert 1.0 <= took < 3.5, took
    assert len(journal.spooled()) == 1
    stats = stats_of(journal)
    assert stats["spooled"] == 1 and stats["spool"] == 1 and stats["archived"] == 0
    assert "antwortet nicht binnen 2 s" in stats["last_error_text"]
    # piler wieder da: Nachlieferung, die Mail kommt (bei hang-data ein zweites Mal, piler verwirft das Duplikat)
    Sink.release.set()
    Sink.mode = "ok"
    journal.retry_spool("tok-123")
    assert journal.spooled() == [] and stats_of(journal)["archived"] == 1
    assert stripped(Sink.received[-1][2])[1] == RAW
    assert len(Sink.received) == (2 if mode == "hang-data" else 1)


def test_slow_piler_within_budget_is_archived(bridge, monkeypatch):
    journal, addr = bridge
    monkeypatch.setattr(journal, "DELIVER_TIMEOUT", 3.0)
    Sink.mode, Sink.delay = "slow", 0.2
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"
    assert len(Sink.received) == 1 and journal.spooled() == []
    assert stats_of(journal)["archived"] == 1


def test_budget_grows_with_size(bridge):
    journal, _ = bridge
    assert journal.budget(b"x", 10) == 11
    assert journal.budget(b"x" * (20 * 1024 * 1024), 10) == 14
    assert journal.DELIVER_TIMEOUT == 10


def test_rejecting_piler_spool_keeps_others_moving(bridge):
    """554 von piler: Mail im Spool; beim Nachliefern bleibt eine abgelehnte liegen, die nächste geht durch."""
    journal, addr = bridge
    Sink.mode = "reject"
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"
    assert milter_client.send_mail(addr, "a@muster.de", ["c@muster.de"], RAW) == b"c"
    assert len(journal.spooled()) == 2
    assert "554" in stats_of(journal)["last_error_text"]
    # nur die erste lehnt piler weiter ab
    real = journal.deliver

    def picky(envelope, message, token, timeout=None):
        if envelope["rcpt"] == ["b@muster.de"]:
            raise journal.SmtpError("Ende der Daten: 554 abgelehnt", 554)
        return real(envelope, message, token, timeout)
    Sink.mode = "ok"
    journal.deliver = picky
    journal.retry_spool("tok-123")
    (left,) = journal.spooled()
    assert json.loads(left.with_suffix(".json").read_text())["rcpt"] == ["b@muster.de"]
    assert [r for _, r, _ in Sink.received] == [["<c@muster.de>"]]


def test_unreachable_piler_stops_retry_round(bridge, monkeypatch):
    journal, addr = bridge
    Sink.fail = True
    for rcpt in ("b@muster.de", "c@muster.de"):
        assert milter_client.send_mail(addr, "a@muster.de", [rcpt], RAW) == b"c"
    calls = []
    real = journal.deliver

    def counting(*args, **kwargs):
        calls.append(args[0]["rcpt"])
        return real(*args, **kwargs)
    monkeypatch.setattr(journal, "deliver", counting)
    journal.retry_spool("tok-123")
    assert len(calls) == 1 and len(journal.spooled()) == 2


def test_spool_survives_restart(bridge):
    """Spool nach einem Neustart: eine neue Brücke findet ihn auf der Platte und liefert nach."""
    journal, addr = bridge
    Sink.fail = True
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"
    assert len(journal.spooled()) == 1
    Sink.fail = False
    # neue Instanz des Moduls wie nach einem Neustart des Containers
    spec = importlib.util.spec_from_file_location("journal2", HERE.parent / "module" / "container" / "journal.py")
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    # wie der erste Durchlauf des Nachliefer-Fadens gleich nach dem Start (retry_loop)
    fresh.retry_spool("tok-123")
    assert fresh.spooled() == [] and len(Sink.received) == 1
    assert stats_of(fresh)["archived"] == 1


def test_spool_leftovers_ignored_and_cleaned(bridge):
    """Reste abgebrochener Schreibvorgänge (Punktdateien, .json ohne .eml) blockieren nichts und verschwinden."""
    journal, addr = bridge
    spool = journal.STATE / "spool"
    spool.mkdir()
    (spool / ".20261127T000000-aa.eml").write_bytes(b"halb")
    (spool / ".20261127T000000-bb.json").write_text("{")
    (spool / "20261127T000000-cc.json").write_text("{}")
    fresh = spool / ".20261127T000001-dd.eml"
    fresh.write_bytes(b"wird gerade geschrieben")
    old = time.time() - journal.SPOOL_STALE - 10
    for name in (".20261127T000000-aa.eml", ".20261127T000000-bb.json", "20261127T000000-cc.json"):
        os.utime(spool / name, (old, old))
    Sink.fail = True
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"
    assert stats_of(journal)["spool"] == 1, "Punktdateien zählen nicht"
    Sink.fail = False
    journal.retry_spool("tok-123")
    assert len(Sink.received) == 1 and journal.spooled() == []
    assert sorted(p.name for p in spool.iterdir()) == [fresh.name], "nur der frische Rest bleibt"


def test_check_and_missing_token(bridge, monkeypatch):
    journal, addr = bridge
    # Lebenszeichen der Hauptschleife statt Port (der lauscht im Netz des Hosts)
    assert journal.check() == 1
    journal.Server.service_actions(journal.Server.__new__(journal.Server))
    assert journal.check() == 0
    assert journal.check(now=journal.ALIVE.stat().st_mtime + 61) == 1
    monkeypatch.delenv("HAVORA_JOURNAL_TOKEN", raising=False)
    monkeypatch.setattr(sys, "argv", ["journal.py"])
    assert journal.main() == 2


def test_garbage_does_not_kill_server(bridge):
    _, addr = bridge
    with socket.create_connection(addr) as s:
        s.sendall(b"\xff\xff\xff\xffGET / HTTP/1.0\r\n\r\n")
        time.sleep(0.2)
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"


def test_socket_activation(bridge, monkeypatch):
    """LISTEN_FDS: Die Brücke übernimmt das Socket von systemd und bindet nichts selbst."""
    journal, _ = bridge
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    fd = os.dup(listener.fileno())
    port = listener.getsockname()[1]
    listener.close()
    env = {"LISTEN_FDS": "1", "LISTEN_PID": "1"}
    assert journal.activated_socket(env, pid=2, fd=fd) is None
    assert journal.activated_socket({"LISTEN_FDS": "0"}, fd=fd) is None
    sock = journal.activated_socket(env, pid=1, fd=fd)
    assert sock.getsockname()[1] == port
    monkeypatch.setattr(journal, "activated_socket", lambda: sock)
    server, where = journal.serve()
    assert server.socket is sock and where == f"Socket von systemd (LISTEN_FDS) auf 127.0.0.1:{port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert milter_client.send_mail(("127.0.0.1", port), "a@muster.de", ["b@muster.de"], RAW) == b"c"
    finally:
        server.shutdown()
        server.server_close()


def test_systemd_required_without_socket(bridge, monkeypatch):
    journal, _ = bridge
    monkeypatch.setattr(journal, "LISTEN", "systemd")
    monkeypatch.setattr(journal, "activated_socket", lambda: None)
    with pytest.raises(RuntimeError, match="kein Socket"):
        journal.serve()
    monkeypatch.setenv("HAVORA_JOURNAL_TOKEN", "x")
    monkeypatch.setattr(sys, "argv", ["journal.py"])
    assert journal.main() == 2


def test_breaker_after_timeout_spools_directly_then_probes(bridge, monkeypatch):
    """Kurzschluss: Nach einer Zeitüberschreitung wartet nur die erste Mail, die folgenden gehen sofort in den Spool;
    nach Ablauf versucht genau eine Mail die Zustellung (Probe), gelingt sie, ist der Kurzschluss zu."""
    journal, addr = bridge
    monkeypatch.setattr(journal, "DELIVER_TIMEOUT", 1.0)
    journal.breaker.hold = 2.0
    Sink.mode = "hang"
    start = time.monotonic()
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"
    assert time.monotonic() - start >= 1.0
    stats = stats_of(journal)
    assert stats["breaker"] == "open" and stats["breaker_trips"] == 1 and stats["breaker_until"]
    for rcpt in ("c@muster.de", "d@muster.de", "e@muster.de"):
        start = time.monotonic()
        assert milter_client.send_mail(addr, "a@muster.de", [rcpt], RAW) == b"c"
        assert time.monotonic() - start < 0.5
    stats = stats_of(journal)
    assert len(journal.spooled()) == 4 and stats["spooled"] == 4 and stats["breaker_direct"] == 3
    # Ursache bleibt sichtbar, nicht der Kurzschluss
    assert "antwortet nicht binnen" in stats["last_error_text"]
    assert stats["received"] == 4
    # piler wieder da, Kurzschluss abgelaufen: Probe gelingt, danach zu
    Sink.release.set()
    Sink.mode = "ok"
    breaker = journal.breaker
    monkeypatch.setattr(breaker, "until", time.monotonic() - 0.1)
    assert milter_client.send_mail(addr, "a@muster.de", ["f@muster.de"], RAW) == b"c"
    stats = stats_of(journal)
    assert stats["breaker"] == "closed" and stats["breaker_until"] is None and stats["archived"] == 1
    assert [r for _, r, _ in Sink.received] == [["<f@muster.de>"]]


def test_breaker_probe_timeout_reopens(bridge, monkeypatch):
    journal, addr = bridge
    monkeypatch.setattr(journal, "DELIVER_TIMEOUT", 1.0)
    journal.breaker.hold = 30.0
    Sink.mode = "hang"
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"
    monkeypatch.setattr(journal.breaker, "until", time.monotonic() - 0.1)
    start = time.monotonic()
    assert milter_client.send_mail(addr, "a@muster.de", ["c@muster.de"], RAW) == b"c"
    # die Probe wartet das Budget ab
    assert time.monotonic() - start >= 1.0
    stats = stats_of(journal)
    assert stats["breaker"] == "open" and stats["breaker_trips"] == 1
    assert journal.breaker.remaining() > 25
    start = time.monotonic()
    assert milter_client.send_mail(addr, "a@muster.de", ["d@muster.de"], RAW) == b"c"
    assert time.monotonic() - start < 0.5


def test_breaker_single_probe_while_half_open():
    """Halb offen: nur ein Aufrufer bekommt die Probe, die anderen gehen in den Spool."""
    spec = importlib.util.spec_from_file_location("journal3", HERE.parent / "module" / "container" / "journal.py")
    journal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(journal)
    b = journal.Breaker(10)
    assert b.admit(0) == "deliver"
    assert b.result(True, now=0) == "opened"
    assert b.admit(5) == "spool"
    assert b.admit(10) == "probe" and b.state == "half-open"
    assert b.admit(10.1) == "spool"
    assert b.result(False, now=11) == "closed" and b.admit(11) == "deliver"
    assert b.result(False, now=12) is None
    off = journal.Breaker(0)
    assert off.result(True, now=0) is None and off.admit(0) == "deliver"


def test_breaker_closed_by_successful_retry(bridge, monkeypatch):
    journal, addr = bridge
    monkeypatch.setattr(journal, "DELIVER_TIMEOUT", 1.0)
    journal.breaker.hold = 300.0
    Sink.mode = "hang"
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"
    assert stats_of(journal)["breaker"] == "open"
    Sink.release.set()
    Sink.mode = "ok"
    journal.retry_spool("tok-123")
    assert stats_of(journal)["breaker"] == "closed" and journal.spooled() == []
    start = time.monotonic()
    assert milter_client.send_mail(addr, "a@muster.de", ["c@muster.de"], RAW) == b"c"
    assert len(Sink.received) == 2 and time.monotonic() - start < 0.5


def test_breaker_not_opened_by_rejects_or_refused(bridge):
    journal, addr = bridge
    Sink.fail = True
    assert milter_client.send_mail(addr, "a@muster.de", ["b@muster.de"], RAW) == b"c"
    Sink.fail, Sink.mode = False, "reject"
    assert milter_client.send_mail(addr, "a@muster.de", ["c@muster.de"], RAW) == b"c"
    assert stats_of(journal)["breaker"] == "closed" and journal.breaker.state == "closed"


def test_breaker_default_and_env(monkeypatch):
    monkeypatch.setenv("HAVORA_JOURNAL_BREAKER", "15")
    spec = importlib.util.spec_from_file_location("journal4", HERE.parent / "module" / "container" / "journal.py")
    journal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(journal)
    assert journal.BREAKER_HOLD == 15 and journal.breaker.hold == 15
