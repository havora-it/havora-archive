"""container/port-free: begrenztes Warten auf den Port von piler-smtp (Issue #22).

Nach einem Neustart von havora-archive-piler kann 127.0.0.1:25 im Netz des
Pods noch in TIME-WAIT stehen; piler-smtp bindet ohne SO_REUSEADDR und
scheiterte dann mit "cannot bind to port: 0.0.0.0:25". Die Tests ersetzen
/proc/net durch Dateien (HAVORA_PROC_NET).
"""
import os
import subprocess
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "module" / "container" / "port-free"
HEAD = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
HEAD6 = ("  sl  local_address                         remote_address                        st tx_queue "
         "rx_queue tr tm->when retrnsmt   uid  timeout inode\n")
REST = " 00000000:00000000 00:00000000 00000000     0        0 0 1 0000000000000000 100 0 0 10 0\n"


def line(n, local, remote, st):
    return f"{n:4d}: {local} {remote} {st}{REST}"


def write(net, tcp=(), tcp6=()):
    (net / "tcp").write_text(HEAD + "".join(tcp))
    (net / "tcp6").write_text(HEAD6 + "".join(tcp6))


def run(net, port="25", limit="0"):
    env = dict(os.environ, HAVORA_PROC_NET=str(net))
    return subprocess.run(["bash", str(SCRIPT), port, limit], env=env, capture_output=True, text=True, timeout=30)


def test_executable_and_called_before_piler_smtp():
    assert SCRIPT.stat().st_mode & 0o111
    start = (ROOT / "module" / "container" / "piler-start").read_text()
    call = start.index('/havora/bin/port-free "${smtp_port:-25}" 120')
    assert call < start.index("/usr/sbin/piler-smtp -d")
    # Port aus piler.conf (listen_port), nicht fest verdrahtet
    assert "listen_port=" in start


def test_free_port(tmp_path):
    # Anderer Port belegt (Milter 7358), Client-Socket mit Ziel 25 (lokal
    # ein flüchtiger Port) blockiert 25 nicht
    write(tmp_path, tcp=[line(0, "0100007F:1CBE", "00000000:0000", "0A"),
                         line(1, "0100007F:D148", "0100007F:0019", "06")])
    r = run(tmp_path)
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""


def test_time_wait_blocks(tmp_path):
    write(tmp_path, tcp=[line(0, "0100007F:0019", "0100007F:D148", "06"),
                         line(1, "0100007F:0019", "0100007F:D150", "06")])
    r = run(tmp_path)
    assert r.returncode == 1
    assert "Port 25 noch belegt (2 TIME-WAIT)" in r.stdout
    assert "nach 0 s noch belegt (2 TIME-WAIT)" in r.stderr


def test_listener_ipv6_blocks(tmp_path):
    write(tmp_path, tcp6=[line(0, "00000000000000000000000000000000:0019",
                               "00000000000000000000000000000000:0000", "0A")])
    r = run(tmp_path)
    assert r.returncode == 1 and "1 LISTEN" in r.stdout


def test_other_port_argument(tmp_path):
    write(tmp_path, tcp=[line(0, "0100007F:0019", "0100007F:D148", "06")])
    assert run(tmp_path, port="2525").returncode == 0
    write(tmp_path, tcp=[line(0, "00000000:09DD", "00000000:0000", "0A")])
    assert run(tmp_path, port="2525").returncode == 1


def test_waits_until_free(tmp_path):
    write(tmp_path, tcp=[line(0, "0100007F:0019", "0100007F:D148", "05")])

    def release():
        time.sleep(1.5)
        write(tmp_path)

    t = threading.Thread(target=release)
    t.start()
    r = run(tmp_path, limit="20")
    t.join()
    assert r.returncode == 0, r.stderr
    assert "1 FIN-WAIT-2" in r.stdout and "Port 25 nach " in r.stdout and " s frei" in r.stdout


def test_missing_files_mean_free(tmp_path):
    # Ohne IPv6 im Netz fehlt tcp6
    (tmp_path / "tcp").write_text(HEAD)
    assert run(tmp_path).returncode == 0
