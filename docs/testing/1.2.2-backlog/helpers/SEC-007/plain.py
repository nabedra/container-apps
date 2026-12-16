#!/usr/bin/env python3
"""SEC-007: plaintext HTTP to port 7400. Run from the host (only the lab network is touched).

Expectation, fixed before the run: a plain request gets no HTTP response and no data except at most
one TLS alert record (at most 7 bytes: 15 03 0x 00 02 level description), and the connection is
closed by the server. Three kinds of plain client: a whole request at once (an admin route, a peer
route and `/`), `curl http://...`, and a request sent one byte every 250 ms. A silent half-open
connection is only reported.
"""
import argparse
import os
import re
import socket
import subprocess
import sys
import threading
import time

ALERT = re.compile(rb"^\x15\x03[\x00-\x04]\x00\x02[\x01\x02][\x00-\xff]$")
NAMES = {10: "unexpected_message", 40: "handshake_failure", 50: "decode_error", 70: "protocol_version", 80: "internal_error"}


def describe(data):
    if not data:
        return "no bytes"
    if ALERT.match(data):
        return f"one TLS alert record: level {data[5]} {NAMES.get(data[6], data[6])}"
    return f"{len(data)} bytes {data[:32]!r}"


def talk(ip, port, payload, pace=None, limit=20.0):
    """Send payload (all at once, or one byte per `pace` seconds); read until the server closes."""
    t0 = time.monotonic()
    s = socket.create_connection((ip, port), timeout=10)
    s.settimeout(0.05)
    data, closed, sent = b"", "still open at limit", 0
    chunks = [payload] if pace is None else [payload[i:i + 1] for i in range(len(payload))]
    nxt = t0
    i = 0
    while time.monotonic() - t0 < limit:
        if i < len(chunks) and time.monotonic() >= nxt:
            try:
                s.sendall(chunks[i])
                sent += len(chunks[i])
            except (BrokenPipeError, ConnectionResetError):
                closed = "RST on send"
                break
            i += 1
            nxt = time.monotonic() + (pace or 0)
        try:
            chunk = s.recv(4096)
            if not chunk:
                closed = "FIN"
                break
            data += chunk
        except socket.timeout:
            pass
        except ConnectionResetError:
            closed = "RST"
            break
    dt = time.monotonic() - t0
    s.close()
    return data, closed, round(dt, 3), sent, len(payload)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--target", action="append", required=True, help="name:ip")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    tsv = open(os.path.join(a.out, "results.tsv"), "a")
    lock = threading.Lock()
    rows = []

    def res(name, check, ok, detail):
        line = f"{'PASS' if ok else 'FAIL'}\t{name}\t-\t{check}\t{detail}"
        with lock:
            print(line, flush=True)
            tsv.write(line + "\n")
            tsv.flush()
            rows.append(ok)

    curl_v = subprocess.run(["curl", "--version"], capture_output=True, text=True).stdout.splitlines()[0]
    print("client:", curl_v, "; python", sys.version.split()[0])
    for t in a.target:
        name, ip = t.split(":")
        port = 7400
        # half-open runs in the background while the other probes go on (it is reported only)
        half = {}

        def half_open():
            half["r"] = talk(ip, port, b"", limit=30.0)

        th = threading.Thread(target=half_open)
        th.start()
        for path in ("/v3/machines", "/peer/v1/ping", "/"):
            req = f"GET {path} HTTP/1.1\r\nHost: {ip}:{port}\r\nAccept: */*\r\n\r\n".encode()
            data, closed, dt, sent, total = talk(ip, port, req)
            ok = (not data or bool(ALERT.match(data))) and b"HTTP/" not in data and closed in ("FIN", "RST", "RST on send")
            res(name, f"plain_http_{path.strip('/').replace('/', '_') or 'root'}", ok,
                f"request {path}: received {describe(data)} hex={data.hex() or '-'}; connection closed by server: {closed} after {dt}s")
        p = subprocess.run(["curl", "-sS", "-i", "-m", "20", f"http://{ip}:{port}/"], capture_output=True)
        out = p.stdout + p.stderr
        res(name, "plain_http_curl", b"HTTP/" not in p.stdout and len(p.stdout) == 0,
            f"curl exit {p.returncode}; stdout {len(p.stdout)} bytes; stderr {p.stderr.decode().strip()!r}")
        req = f"GET /v3/machines HTTP/1.1\r\nHost: {ip}\r\n\r\n".encode()
        data, closed, dt, sent, total = talk(ip, port, req, pace=0.25, limit=30.0)
        ok = (not data or bool(ALERT.match(data))) and b"HTTP/" not in data and closed in ("FIN", "RST", "RST on send")
        res(name, "plain_http_slow", ok,
            f"{total}-byte request, one byte per 0.25 s: {sent} bytes sent when the connection ended; received {describe(data)} hex={data.hex() or '-'}; closed by server: {closed} after {dt}s")
        th.join()
        data, closed, dt, _, _ = half["r"]
        res(name, "half_open_info", True,
            f"sent nothing: received {describe(data)}; connection {closed} after {dt}s (report only)")
    print(f"SUMMARY plain {a.label}: {sum(rows)} pass, {len(rows) - sum(rows)} fail")
    return 0 if all(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
