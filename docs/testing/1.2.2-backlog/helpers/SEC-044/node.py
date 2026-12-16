#!/usr/bin/env python3
"""SEC-044 workload program, standard library only. Every app of the check runs it (the apps differ only in
where they are placed and what they may connect to).

It listens on 8080 (TCP and UDP) and records what reaches it:

  * a TCP connection whose first line is ``<marker>|<seq>|<padding>`` : one message, answered ``ACK <seq>``;
  * a UDP datagram ``<marker>|<seq>|<padding>`` : one message, no answer;
  * an HTTP request: ``GET /__nca_health`` answers ``ok`` (the pod's health check); ``GET /counts`` answers the table
    below as JSON (the driver reads it through the pod's own loopback, never over the network between machines);
    any other request is one message: the marker is the part of its body before ``|`` (POST), answered 200 ``ACK <seq>``.

``/counts`` : {"messages": {marker: {"tcp": n, "udp": n, "http": n, "seqs": {proto: [seq, ...]},
"sources": [ip, ...]}}, "started": epoch}. The source of a message is the address the kernel of the pod saw, so a
pod's address arrives as itself and a forged packet that is delivered shows the address it claimed.

Nothing here prints a marker to stdout: the daemon can ship a pod's output through the control plane, and the markers
must not travel anywhere but the flows under test.
"""
import json
import os
import socket
import socketserver
import threading
import time

PORT = int(os.environ.get("PORT", "8080"))   # 8080 in the pods; the reference flow runs it on another port
LOCK = threading.Lock()
TABLE = {}
STARTED = time.time()


def record(marker, proto, seq, source):
    with LOCK:
        row = TABLE.setdefault(marker, {"tcp": 0, "udp": 0, "http": 0, "seqs": {}, "sources": []})
        row[proto] += 1
        row["seqs"].setdefault(proto, []).append(seq)
        if source not in row["sources"]:
            row["sources"].append(source)


def parse(line):
    """``marker|seq|padding`` -> (marker, seq) or None."""
    parts = line.strip().split(b"|")
    if len(parts) < 2 or not parts[0] or not parts[1].isdigit():
        return None
    return parts[0].decode("latin-1"), int(parts[1])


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
        if first.startswith((b"GET ", b"POST ", b"HEAD ")):
            self.http(s, first, rest, source)
            return
        got = parse(first)
        if got:
            record(got[0], "tcp", got[1], source)
            try:
                s.sendall(b"ACK %d\n" % got[1])
            except OSError:
                pass

    def http(self, s, first, rest, source):
        target = first.split(b" ")[1].decode("latin-1") if first.count(b" ") >= 2 else "/"
        method = first.split(b" ")[0]
        headers = {}
        data = rest
        while b"\r\n\r\n" not in (b"\n" + data) and b"\n\n" not in data and len(data) < 65536:
            try:
                chunk = s.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        head, sep, body = data.partition(b"\r\n\r\n")
        for line in head.split(b"\r\n"):
            if b":" in line:
                k, _, v = line.partition(b":")
                headers[k.strip().lower()] = v.strip()
        want = int(headers.get(b"content-length", b"0") or 0)
        while len(body) < want:
            try:
                chunk = s.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            body += chunk
        status, payload = 200, b"ok\n"
        if target == "/__nca_health":
            pass
        elif target == "/counts":
            with LOCK:
                payload = json.dumps({"messages": TABLE, "started": STARTED}).encode()
        elif method == b"POST":
            got = parse(body)
            if got:
                record(got[0], "http", got[1], source)
                payload = b"ACK %d\n" % got[1]
            else:
                status, payload = 400, b"no marker\n"
        resp = (b"HTTP/1.1 %d OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                % (status, len(payload))) + payload
        try:
            s.sendall(resp)
        except OSError:
            pass


class TcpServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256


def udp_loop():
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    u.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    u.bind(("0.0.0.0", PORT))
    while True:
        data, addr = u.recvfrom(65536)
        got = parse(data.split(b"\n")[0])
        if got:
            record(got[0], "udp", got[1], addr[0])


if __name__ == "__main__":
    threading.Thread(target=udp_loop, daemon=True).start()
    TcpServer(("0.0.0.0", PORT), Tcp).serve_forever()
