#!/usr/bin/env python3
"""COR-081 load generator: a fixed rate of requests through one ingress machine, a new connection for each.

Standard library only. Request i is planned at START + i / RATE and sent on a new thread at that time (a late request
is sent anyway; its lateness is logged). One request is `GET /?ing=<name>&n=<i>` with `Host: <host>` and
`Connection: close` on a new TCP connection to <ip>:80. It ends when the stop file exists; the requests in flight
are awaited (at most the socket timeout), then every request is written to OUT as one JSON line:

    n, ing, planned, t_start (before connect), t_req (the request bytes written), t_done (the answer read to its end),
    sent (the target), status, echo (the backend's JSON line: app, pod, addr, seq, t_pod, target, host) or error.

All times are time.time() of this host, which is the clock of every container too (one kernel).

Usage: load.py NAME IP RATE HOST START_EPOCH STOP_FILE OUT
"""
import json
import os
import socket
import sys
import threading
import time

NAME, IP, RATE, HOST, START, STOP, OUT = sys.argv[1], sys.argv[2], float(sys.argv[3]), sys.argv[4], float(sys.argv[5]), sys.argv[6], sys.argv[7]
TIMEOUT = 10.0
RECORDS = []


def one(i, planned):
    target = f"/?ing={NAME}&n={i}"
    rec = {"n": i, "ing": NAME, "planned": planned, "sent": target}
    rec["t_start"] = time.time()
    s = None
    try:
        s = socket.create_connection((IP, 80), timeout=TIMEOUT)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.sendall(f"GET {target} HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\nUser-Agent: cor081\r\n\r\n".encode())
        rec["t_req"] = time.time()
        chunks = []
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
        rec["t_done"] = time.time()
        data = b"".join(chunks)
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        rec["status"] = int(lines[0].split(" ")[1]) if lines and lines[0].startswith("HTTP/") else None
        hdrs = {l.split(":", 1)[0].lower(): l.split(":", 1)[1].strip() for l in lines[1:] if ":" in l}
        if "chunked" in hdrs.get("transfer-encoding", ""):
            rec["note"] = "chunked"
        try:
            rec["echo"] = json.loads(body)
        except ValueError:
            rec["body"] = body[:120].decode("latin-1")
    except Exception as e:  # refused, reset, timed out, malformed
        rec["error"] = f"{type(e).__name__}: {e}"[:160]
        rec["t_done"] = time.time()
    finally:
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
    RECORDS.append(rec)


def main():
    threads = []
    i = 0
    while time.time() < START:
        time.sleep(0.01)
    while not os.path.exists(STOP):
        planned = START + i / RATE
        d = planned - time.time()
        if d > 0:
            time.sleep(d)
        t = threading.Thread(target=one, args=(i, planned), daemon=True)
        t.start()
        threads.append(t)
        i += 1
        if len(threads) > 2000:
            threads = [x for x in threads if x.is_alive()]
    for t in threads:
        t.join(TIMEOUT + 5)
    RECORDS.sort(key=lambda r: r["n"])
    with open(OUT, "w") as f:
        for r in RECORDS:
            f.write(json.dumps(r) + "\n")
    print(f"{NAME}: {len(RECORDS)} requests written", flush=True)


if __name__ == "__main__":
    main()
