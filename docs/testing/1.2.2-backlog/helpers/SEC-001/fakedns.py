#!/usr/bin/env python3
"""SEC-001, negative control only: a DNS listener on 0.0.0.0:53 (UDP and TCP) that answers every query
with its own question and the QR bit set. Run in the network namespace of a machine
(`docker run --network container:<machine> ...`), after the daemon of that machine was stopped so that
the address is free. This is the "instrumented configuration that exposes a DNS listener on all addresses".
"""
import socket
import struct
import threading


def answer(q):
    if len(q) < 12:
        return q
    return q[:2] + struct.pack(">H", 0x8180) + q[4:]


def udp():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", 53))
    while True:
        q, a = s.recvfrom(4096)
        s.sendto(answer(q), a)


def tcp():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", 53))
    s.listen(16)
    while True:
        c, _ = s.accept()
        try:
            c.settimeout(3)
            n = struct.unpack(">H", c.recv(2))[0]
            q = c.recv(n)
            r = answer(q)
            c.sendall(struct.pack(">H", len(r)) + r)
        except Exception:
            pass
        finally:
            c.close()


threading.Thread(target=udp, daemon=True).start()
tcp()
