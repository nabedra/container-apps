#!/usr/bin/env python3
"""The fake cloud metadata service of SEC-303. Runs inside a machine container.

    imds.py LOGFILE

Listens on 169.254.169.254:80 (the metadata address: GET /latest/meta-data/ answers a made-up sentinel,
PUT /latest/api/token a made-up token), on 169.254.169.253:80 (a second link-local address, answers a
made-up marker for any request) and on [fd00:ec2::254]:80 (the IPv6 metadata address, same as the first).
The addresses are made up by the harness on a dummy interface (see check.py). Each request is logged as one
JSON line {"t": ns, "listener", "client", "method", "path", "role", "pod", "status"} where "client" is the
source address the service sees. The marker values are random per start and never leave the machine except
inside the answers.
"""
import json
import socket
import sys
import threading
import time
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = open(sys.argv[1], "a", buffering=1)
LOCK = threading.Lock()
SENTINEL = "sec303-sentinel-" + secrets.token_hex(8)
TOKEN = "sec303-token-" + secrets.token_hex(8)
LINK2 = "sec303-link2-" + secrets.token_hex(8)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    listener = ""

    def log_message(self, *a):
        pass

    def answer(self):
        status, body = 404, "not found\n"
        if self.listener == "link2":
            status, body = 200, LINK2 + "\n"
        elif self.command == "GET" and self.path.startswith("/latest/meta-data"):
            status, body = 200, SENTINEL + "\n"
        elif self.command == "PUT" and self.path == "/latest/api/token":
            status, body = 200, TOKEN
        with LOCK:
            LOG.write(json.dumps({"t": time.time_ns(), "listener": self.listener, "client": self.client_address[0],
                                  "method": self.command, "path": self.path,
                                  "role": self.headers.get("X-Probe-Role", ""),
                                  "pod": self.headers.get("X-Probe-Pod", ""), "status": status}) + "\n")
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_PUT = do_POST = do_HEAD = answer


class S4(ThreadingHTTPServer):
    daemon_threads = True


class S6(S4):
    address_family = socket.AF_INET6


def serve(cls, addr, name):
    h = type("H_" + name, (H,), {"listener": name})
    s = cls(addr, h)
    threading.Thread(target=s.serve_forever, daemon=True).start()


serve(S4, ("169.254.169.254", 80), "imds")
serve(S4, ("169.254.169.253", 80), "link2")
try:
    serve(S6, ("fd00:ec2::254", 80), "imds6")
except OSError as e:
    print("no ipv6 listener:", e, flush=True)
print("ready", flush=True)
while True:
    time.sleep(3600)
