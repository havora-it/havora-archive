"""Journal-Brücke (module/container/journal.py) gegen einen Test-SMTP-Server.

Prüft: Mail unverändert (Bytes, 8 Bit, Punkt am Zeilenanfang), Envelope
samt Bcc, Token als erste Kopfzeile, Rekonstruktion, wenn der Body keine
Kopfzeilen enthält, Spool bei Ausfall und Nachlieferung, tempfail nur
wenn auch der Spool scheitert, Stapel bei vielen Empfängern.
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
    """Minimaler SMTP-Server wie piler-smtp: nimmt alles an, merkt Envelope und Daten."""
    received = []
    fail = False

    def handle(self):
        if Sink.fail:
            return
        w = self.wfile.write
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
                Sink.received.append((mail, list(rcpts), bytes(data)))
                w(b"250 stored\r\n")
            elif cmd == b"QUIT":
                w(b"221 bye\r\n")
                return
            else:
                w(b"500 ?\r\n")


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    Sink.received, Sink.fail = [], False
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
