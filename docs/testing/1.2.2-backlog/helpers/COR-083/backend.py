#!/usr/bin/env python3
"""COR-083 backend, standard library only (runs in python:3.11-slim-bookworm, nothing installed).

Port 8080. Every request is answered 200 with one JSON line that echoes what this pod received:
  app      the app this pod belongs to (APP_NAME, set in the declaration)
  pod      the pod's hostname
  addr     the pod's own address (the local address of the accepted connection)
  peer     the address the pod saw on the connection (the proxy)
  target   the request target as it came on the wire
  raw_headers  every header line exactly as it arrived (name, colon and value as sent, after the request
               line), repeated headers included, in the order received (read from the socket, before any parsing)
  seq      how many requests this pod has answered, health checks not counted
The path /__nca_health answers "ok" and is only the pod's health check (not counted, not logged).
Every other request is also printed to stdout as one line starting with REQ.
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


class Recorder:
    """Wraps the request's read side and keeps every line read with readline() (request line and header lines)."""

    def __init__(self, f, sink):
        self._f = f
        self._sink = sink

    def readline(self, *a):
        line = self._f.readline(*a)
        self._sink.append(line)
        return line

    def __getattr__(self, name):
        return getattr(self._f, name)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.sink = []
        self.rfile = Recorder(self.rfile, self.sink)

    def handle_one_request(self):
        self.sink.clear()
        super().handle_one_request()

    def log_message(self, fmt, *args):
        pass

    def raw_header_lines(self):
        lines = []
        for raw in self.sink[1:]:  # [0] is the request line
            if raw in (b"\r\n", b"\n", b""):
                break
            lines.append(raw.rstrip(b"\r\n").decode("latin-1"))
        return lines

    def handle_any(self):
        if self.path.split("?", 1)[0] == "/__nca_health":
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
            "peer": self.connection.getpeername()[0],
            "seq": seq,
            "method": self.command,
            "target": parts[1] if len(parts) >= 3 else None,
            "raw_headers": self.raw_header_lines(),
        }
        body = (json.dumps(info) + "\n").encode()
        print("REQ", seq, json.dumps(info["target"]), json.dumps(info["raw_headers"]), flush=True)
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
