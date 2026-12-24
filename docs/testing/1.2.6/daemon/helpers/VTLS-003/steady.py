#!/usr/bin/env python3
"""The second app's visitors: one HTTPS request every 100 ms, each on a new connection.

    steady.py --address 172.31.210.11 --domain ok.tls.test --root pebble-root.pem --out steady.jsonl

Each request is started on its own clock, so a slow answer doesn't slow the rate. A line per request:
`t`, `ok`, `status` or `error`, `ms`, and `serial` of the certificate that was presented. The chain, the
name and the dates are verified. SIGTERM stops it after the requests in progress.
"""
import argparse
import json
import signal
import socket
import ssl
import threading
import time

RATE = 10.0
TIMEOUT = 5.0


def request(address, port, domain, context, path="/"):
    """One request: (status, body start, certificate serial). Raises on any failure."""
    with socket.create_connection((address, port), timeout=TIMEOUT) as raw:
        with context.wrap_socket(raw, server_hostname=domain) as tls:
            serial = tls.getpeercert().get("serialNumber")
            tls.sendall(f"GET {path} HTTP/1.1\r\nHost: {domain}\r\nConnection: close\r\n\r\n".encode())
            answer = b""
            while b"\r\n\r\n" not in answer and len(answer) < 65536:
                chunk = tls.recv(4096)
                if not chunk:
                    break
                answer += chunk
            head = answer.split(b"\r\n", 1)[0].split()
            if len(head) < 2:
                raise OSError("no status line")
            return int(head[1]), answer, serial


def context_for(root):
    context = ssl.create_default_context(cafile=root)
    # Chain, name and dates, as a browser checks them; not the extra rules Python 3.13 added for CA fields.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


def main():
    parser = argparse.ArgumentParser()
    for name in ("address", "domain", "root", "out"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--port", type=int, default=443)
    args = parser.parse_args()
    context = context_for(args.root)
    stop = threading.Event()
    lock = threading.Lock()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    out = open(args.out, "a")

    def one():
        started = time.time()
        entry = {"t": round(started, 3)}
        try:
            status, _, serial = request(args.address, args.port, args.domain, context)
            entry.update(ok=status == 200, status=status, serial=serial)
        except (OSError, ssl.SSLError) as error:
            entry.update(ok=False, error=f"{type(error).__name__}: {str(error)[:120]}")
        entry["ms"] = round((time.time() - started) * 1000)
        with lock:
            out.write(json.dumps(entry) + "\n")
            out.flush()

    threads = []
    due = time.monotonic()
    while not stop.is_set():
        thread = threading.Thread(target=one)
        thread.start()
        threads = [t for t in threads if t.is_alive()] + [thread]
        due += 1 / RATE
        time.sleep(max(0.0, due - time.monotonic()))
    for thread in threads:
        thread.join(TIMEOUT + 1)


if __name__ == "__main__":
    main()
