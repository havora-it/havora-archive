#!/usr/bin/python3 -I
"""SMTP-Senke statt piler-smtp: legt jede Transaktion als <n>.eml mit Envelope ab."""
import socketserver, sys, json
from pathlib import Path
OUT = Path(sys.argv[2]); OUT.mkdir(parents=True, exist_ok=True)
class H(socketserver.StreamRequestHandler):
    def handle(self):
        w = lambda s: self.wfile.write(s.encode() + b"\r\n")
        w("220 sink"); frm = None; rcpt = []
        while True:
            line = self.rfile.readline()
            if not line: return
            cmd = line.decode(errors="replace").strip(); up = cmd.upper()
            if up.startswith(("EHLO", "HELO")): w("250 sink")
            elif up.startswith("MAIL FROM"): frm = cmd[10:]; rcpt = []; w("250 ok")
            elif up.startswith("RCPT TO"): rcpt.append(cmd[8:]); w("250 ok")
            elif up == "DATA":
                w("354 go"); data = []
                while True:
                    l = self.rfile.readline()
                    if l in (b".\r\n", b".\n", b""): break
                    data.append(l[1:] if l.startswith(b"..") else l)
                n = len(list(OUT.glob("*.eml")))
                (OUT / f"{n:04d}.eml").write_bytes(b"".join(data))
                (OUT / f"{n:04d}.json").write_text(json.dumps({"from": frm, "rcpt": rcpt}))
                w("250 queued")
            elif up == "QUIT": w("221 bye"); return
            else: w("250 ok")
socketserver.ThreadingTCPServer.allow_reuse_address = True
socketserver.ThreadingTCPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
