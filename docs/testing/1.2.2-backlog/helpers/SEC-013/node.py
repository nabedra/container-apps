#!/usr/bin/env python3
"""SEC-013 workload program, standard library only. Every app of the check runs it.

It listens on 8080 (TCP and UDP) and records what reaches it, with the source address its own kernel saw:

  * a UDP datagram ``<marker>|<seq>|<field>`` : one message. When ``<field>`` is ``R`` the datagram is answered ``ACK <seq>``
    (an answered datagram makes its conntrack entry "established"); ``PUSH|<marker>|R`` also registers the sender, and for the
    next 600 s the program sends it ``push|<n>`` from port 8080 every 0.5 s (traffic in the direction of the replies);
  * a TCP connection whose first line is ``<marker>|<seq>|<field>`` : one message, answered ``ACK <seq>``; ``HOLD|<marker>|R``
    keeps the connection and sends ``tick|<n>`` every 0.5 s for up to 600 s;
  * HTTP: ``GET /__nca_health`` answers ``ok``; ``GET /counts`` answers {"messages": {marker: {"tcp": n, "udp": n, "seqs": {proto: [seq]},
    "sources": [ip]}}, "pushed": [ip:port], "started": epoch}; the driver reads it through the pod's own loopback.

Nothing here prints a marker to stdout.
"""
import json
import os
import socket
import socketserver
import threading
import time

PORT = int(os.environ.get("PORT", "8080"))
LOCK = threading.Lock()
TABLE = {}
PUSHED = {}
STARTED = time.time()


def record(marker, proto, seq, source):
    with LOCK:
        row = TABLE.setdefault(marker, {"tcp": 0, "udp": 0, "seqs": {}, "sources": []})
        row[proto] += 1
        row["seqs"].setdefault(proto, []).append(seq)
        if source not in row["sources"]:
            row["sources"].append(source)


def parse(line):
    """``marker|seq|field`` -> (marker, seq, field) or None."""
    parts = line.strip().split(b"|")
    if len(parts) < 3 or not parts[0] or not parts[1].isdigit():
        return None
    return parts[0].decode("latin-1"), int(parts[1]), parts[2].decode("latin-1")


class Tcp(socketserver.BaseRequestHandler):
    def handle(self):
        s = self.request
        s.settimeout(10)
        data = b""
        try:
            while b"\n" not in data and len(data) < 65536:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        except OSError:
            return
        source = self.client_address[0]
        first, _, rest = data.partition(b"\n")
        if first.startswith(b"GET "):
            self.http(s, first)
            return
        if first.startswith(b"HOLD|"):
            parts = first.strip().split(b"|")
            record(parts[1].decode("latin-1"), "tcp", 0, source)
            s.settimeout(5)
            n = 0
            t0 = time.time()
            try:
                while time.time() - t0 < 600:
                    n += 1
                    s.sendall(b"tick|%d\n" % n)
                    time.sleep(0.5)
            except OSError:
                pass
            return
        got = parse(first)
        if got:
            record(got[0], "tcp", got[1], source)
            try:
                s.sendall(b"ACK %d\n" % got[1])
            except OSError:
                pass

    def http(self, s, first):
        target = first.split(b" ")[1].decode("latin-1") if first.count(b" ") >= 2 else "/"
        payload = b"ok\n"
        if target == "/counts":
            with LOCK:
                payload = json.dumps({"messages": TABLE, "pushed": sorted(PUSHED), "started": STARTED}).encode()
        resp = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(payload)) + payload
        try:
            s.sendall(resp)
        except OSError:
            pass


class TcpServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256


def pusher(u):
    n = 0
    while True:
        time.sleep(0.5)
        n += 1
        now = time.time()
        with LOCK:
            targets = [a for a, t in PUSHED.items() if now - t < 600]
        for a in targets:
            try:
                u.sendto(b"push|%d\n" % n, a)
            except OSError:
                pass


def udp_loop():
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    u.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    u.bind(("0.0.0.0", PORT))
    threading.Thread(target=pusher, args=(u,), daemon=True).start()
    while True:
        data, addr = u.recvfrom(65536)
        got = parse(data.split(b"\n")[0])
        if not got:
            continue
        if got[0] == "PUSH":
            with LOCK:
                PUSHED[addr] = time.time()
            record("PUSH", "udp", got[1], addr[0])
        else:
            record(got[0], "udp", got[1], addr[0])
        if got[2] == "R":
            try:
                u.sendto(b"ACK %d\n" % got[1], addr)
            except OSError:
                pass


if __name__ == "__main__":
    threading.Thread(target=udp_loop, daemon=True).start()
    TcpServer(("0.0.0.0", PORT), Tcp).serve_forever()
