#!/usr/bin/env python3
"""COR-079 backend, standard library only (runs in python:3.11-slim-bookworm, nothing installed).

Port 8080. Every request is answered 200 with one JSON line that echoes what this pod received:
  app      the app this pod belongs to (APP_NAME, set in the declaration)
  pod      the pod's hostname (the instance name, e.g. "web-0")
  addr     the pod's own address (the local address of the accepted connection)
  target   the request target exactly as it came on the wire (second word of the request line)
  path     BaseHTTPRequestHandler.path as the handler reads it (Python may normalise a leading "//")
  requestline, method, host (the Host header as received), headers (every header as received, in order)
  seq      how many requests this pod has answered, health checks not counted
The path /__nca_health answers "ok" and is only the pod's health check (it is not counted and not logged).
Every other request is also printed to stdout as one line.
"""
import json
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = os.environ.get("APP_NAME", "?")
POD = socket.gethostname()
LOCK = threading.Lock()
COUNT = [0]


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def handle_any(self):
        if self.path == "/__nca_health":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        with LOCK:
            COUNT[0] += 1
            seq = COUNT[0]
        parts = self.requestline.split(" ")
        info = {
            "app": APP,
            "pod": POD,
            "addr": self.connection.getsockname()[0],
            "seq": seq,
            "method": self.command,
            "target": parts[1] if len(parts) >= 3 else None,
            "path": self.path,
            "requestline": self.requestline,
            "host": self.headers.get("Host"),
            "headers": [[k, v] for k, v in self.headers.items()],
        }
        body = (json.dumps(info) + "\n").encode()
        print("REQ", seq, json.dumps(info["target"]), json.dumps(info["host"]), flush=True)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = do_PATCH = handle_any


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", 8080), H)
    srv.daemon_threads = True
    print("backend", APP, POD, sys.version.split()[0], flush=True)
    srv.serve_forever()
