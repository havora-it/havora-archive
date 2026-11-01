"""Minimaler Milter-Client wie Stalwart 1.0 (crates/smtp/src/inbound/milter):
Aushandlung, Connect, Helo, Mail, Rcpt, Data, Kopfzeilen, Body = ganze Mail
(raw_message), Ende. Für tests/test_journal.py und die VM-Prüfung."""
import socket
import struct


def packet(cmd, data=b""):
    return struct.pack("!I", len(data) + 1) + cmd + data


def read(f):
    head = f.read(4)
    (length,) = struct.unpack("!I", head)
    data = f.read(length)
    return data[:1], data[1:]


def send_mail(addr, mail_from, rcpts, raw, client_ip="192.0.2.7", body_is_raw=True, auth=None):
    """Antwort auf das Ende der Mail: b'c' (weiter) oder b't' (tempfail)."""
    host, port = addr
    with socket.create_connection((host, port), timeout=30) as s, s.makefile("rb") as f:
        def ask(cmd, data=b""):
            s.sendall(packet(cmd, data))
            return read(f)
        code, _ = ask(b"O", struct.pack("!III", 6, 0x1FF, 0x42))
        assert code == b"O", code
        s.sendall(packet(b"D", b"C" + b"j\0havora\0"))
        assert ask(b"C", b"client.example\0" + b"4" + struct.pack("!H", 4711) + client_ip.encode() + b"\0")[0] == b"c"
        assert ask(b"H", b"client.example\0")[0] == b"c"
        macros = b"M" + (b"{auth_authen}\0" + auth.encode() + b"\0" if auth else b"")
        s.sendall(packet(b"D", macros))
        assert ask(b"M", f"<{mail_from}>".encode() + b"\0")[0] == b"c"
        for r in rcpts:
            assert ask(b"R", f"<{r}>".encode() + b"\0")[0] == b"c"
        assert ask(b"T")[0] == b"c"
        head, _, body = raw.partition(b"\r\n\r\n")
        for line in head.split(b"\r\n"):
            name, _, value = line.partition(b":")
            assert ask(b"L", name + b"\0" + value.strip() + b"\0")[0] == b"c"
        assert ask(b"N")[0] == b"c"
        data = raw if body_is_raw else body
        for i in range(0, len(data), 65535):
            assert ask(b"B", data[i:i + 65535])[0] == b"c"
        code, _ = ask(b"E")
        s.sendall(packet(b"Q"))
        return code
