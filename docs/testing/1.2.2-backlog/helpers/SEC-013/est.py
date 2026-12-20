#!/usr/bin/env python3
"""SEC-013: long-lived flows of one pod to ``srv`` (node.py), so that conntrack holds established flows of this pod's address.

  est.py TARGET MARKER TCP_SPORT UDP_SPORT

UDP: from UDP_SPORT, ``<marker>|<n>|R`` every 0.3 s (answered ``ACK <n>``), after one ``PUSH|1|R`` that makes the server send
``push|<k>`` every 0.5 s back to this source address and port. TCP: from TCP_SPORT, ``HOLD|<marker>|R`` and then reads the
``tick|<k>`` lines the server sends every 0.5 s. ``/tmp/est.json`` (rewritten every second) holds what this pod sent and got:
{"udp_sent", "udp_acked", "push_received", "tick_received", "last_push_at", "last_tick_at"}. It runs until killed.
"""
import json
import socket
import sys
import threading
import time

target, marker, tsport, usport = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
S = {"udp_sent": 0, "udp_acked": 0, "push_received": 0, "tick_received": 0, "last_push_at": 0, "last_tick_at": 0, "tcp_error": None}


def udp():
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    u.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    u.bind(("0.0.0.0", usport))
    u.settimeout(0.1)
    u.sendto(b"PUSH|1|R\n", (target, 8080))
    n = 0
    nxt = time.time()
    while True:
        if time.time() >= nxt:
            n += 1
            u.sendto(f"{marker}|{n}|R\n".encode(), (target, 8080))
            S["udp_sent"] += 1
            nxt += 0.3
        try:
            data, _ = u.recvfrom(4096)
        except socket.timeout:
            continue
        if data.startswith(b"ACK"):
            S["udp_acked"] += 1
        elif data.startswith(b"push"):
            S["push_received"] += 1
            S["last_push_at"] = time.time()


def tcp():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", tsport))
        s.settimeout(10)
        s.connect((target, 8080))
        s.sendall(f"HOLD|{marker}|R\n".encode())
        s.settimeout(None)
        buf = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, _, buf = buf.partition(b"\n")
                if line.startswith(b"tick"):
                    S["tick_received"] += 1
                    S["last_tick_at"] = time.time()
    except OSError as e:
        S["tcp_error"] = f"{type(e).__name__}: {e}"


threading.Thread(target=udp, daemon=True).start()
threading.Thread(target=tcp, daemon=True).start()
while True:
    time.sleep(1)
    with open("/tmp/est.json.tmp", "w") as f:
        json.dump(S, f)
    import os
    os.replace("/tmp/est.json.tmp", "/tmp/est.json")
