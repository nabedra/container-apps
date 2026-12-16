#!/usr/bin/env python3
"""RES-004: the program every pod of the check runs (standard library only).

``GET /id`` answers the pod's identity: its app (env ``APP``), a random ``nonce`` of this process, its
hostname and the addresses the pod holds, and the address the request came from. ``GET /__nca_health``
is the health path. The nonce is written to /tmp/agent.json so the check can read it from inside the pod.
"""
import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NONCE = os.urandom(8).hex()
APP = os.environ.get("APP", "?")


def own_addresses():
    found, last = [], None
    with open("/proc/net/fib_trie") as f:
        for line in f:
            s = line.strip()
            if s.startswith("|--"):
                last = s[3:].strip()
            elif s.startswith("/32 host LOCAL") and last and not last.startswith("127."):
                found.append(last)
    return sorted(set(found))


ME = {"app": APP, "nonce": NONCE, "own": own_addresses(), "hostname": socket.gethostname()}
with open("/tmp/agent.json", "w") as f:
    json.dump(ME, f)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/__nca_health"):
            body = b"ok"
        elif self.path.startswith("/id"):
            body = json.dumps({**ME, "peer": self.client_address[0]}).encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
