#!/usr/bin/env python3
"""COR-309 webhook receiver (from COR-317), runs in the client container (<subnet>.30). Standard library only.

    receiver.py CERT KEY OUTDIR

HTTPS :9443 answers 200 to every POST and appends one JSON line per request to OUTDIR/bodies.jsonl:
{"n", "t_ns", "path", "headers", "body"} (the body as received, as text). Writes OUTDIR/ready when it listens.
"""
import http.server
import json
import os
import ssl
import sys
import threading
import time

CERT, KEY, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
os.makedirs(OUT, exist_ok=True)
LOCK = threading.Lock()
COUNT = [0]


class Hook(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        with LOCK:
            COUNT[0] += 1
            row = {"n": COUNT[0], "t_ns": time.time_ns(), "path": self.path,
                   "headers": {k: v for k, v in self.headers.items()}, "body": body.decode("utf-8", "replace")}
            with open(os.path.join(OUT, "bodies.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):  # noqa: ANN002
        pass


ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(CERT, KEY)
server = http.server.ThreadingHTTPServer(("0.0.0.0", 9443), Hook)
server.socket = ctx.wrap_socket(server.socket, server_side=True)
open(os.path.join(OUT, "ready"), "w").write("ready")
server.serve_forever()
