#!/usr/bin/env python3
"""SEC-045 workload program, standard library only. Every app of the check runs it.

It listens on 8080 (TCP and UDP) and records every message with the time it arrived:

  * a TCP connection whose first line is ``<marker>|<seq>|<padding>`` : one message, answered ``ACK <seq> <marker>``
    (so that the segments the server sends back carry the marker too);
  * a UDP datagram ``<marker>|<seq>|<padding>`` : one message, no answer;
  * HTTP: ``GET /__nca_health`` answers ``ok`` (the pod's health check); ``GET /rows?since=<epoch>`` answers the rows
    ``[[marker, proto, seq, arrival epoch, source address], ...]`` with an arrival time of ``since`` or later (read by the
    driver through the pod's own loopback, never across machines).

The source of a message is the address the kernel of the pod saw. Nothing is printed to stdout.
"""
import json
import os
import socket
import socketserver
import threading
import time
import urllib.parse

PORT = int(os.environ.get("PORT", "8080"))
LOCK = threading.Lock()
ROWS = []


def record(marker, proto, seq, source):
    with LOCK:
        ROWS.append([marker, proto, seq, round(time.time(), 4), source])


def parse(line):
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
        first = data.partition(b"\n")[0]
        if first.startswith(b"GET "):
            target = first.split(b" ")[1].decode("latin-1") if first.count(b" ") >= 2 else "/"
            url = urllib.parse.urlparse(target)
            payload = b"ok\n"
            if url.path == "/rows":
                since = float(urllib.parse.parse_qs(url.query).get("since", ["0"])[0])
                with LOCK:
                    rows = [r for r in ROWS if r[3] >= since]
                payload = json.dumps(rows).encode()
            resp = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                    % len(payload)) + payload
            try:
                s.sendall(resp)
            except OSError:
                pass
            return
        got = parse(first)
        if got:
            record(got[0], "tcp", got[1], source)
            try:
                s.sendall(b"ACK %d %s\n" % (got[1], got[0].encode("latin-1")))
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
