#!/usr/bin/env python3
"""COR-072 outside server: one HTTP server (port 8080) and one UDP echo server (port 9999).

Runs in a container on the cluster's Docker network, outside the cluster. Every HTTP request and
every UDP datagram is appended as one JSON line to $LOG (default /srv/log/requests.jsonl) with the
source address and port the kernel reports, the protocol, and the payload (the query string of an
HTTP request, the datagram text). The pod puts its identity in the payload.

HTTP answers 200 with the body `echo <query string>`. UDP answers with the datagram unchanged.
"""
import http.server
import json
import os
import socket
import socketserver
import threading
import time

LOG = os.environ.get("LOG", "/srv/log/requests.jsonl")
LOCK = threading.Lock()
SEQ = [0]


def log(proto, src, payload):
    with LOCK:
        SEQ[0] += 1
        row = {"n": SEQ[0], "t": round(time.time(), 3), "proto": proto, "src": src[0], "sport": src[1],
               "payload": payload}
        with open(LOG, "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())


class Http(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def do_GET(self):
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        log("http", self.client_address, query)
        body = ("echo " + query).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    request_queue_size = 128


def udp():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", 9999))
    while True:
        data, src = s.recvfrom(65535)
        log("udp", src, data.decode("utf-8", "replace"))
        s.sendto(data, src)


if __name__ == "__main__":
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    threading.Thread(target=udp, daemon=True).start()
    Server(("0.0.0.0", 8080), Http).serve_forever()
