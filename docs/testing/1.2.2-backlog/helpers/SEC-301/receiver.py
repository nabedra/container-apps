#!/usr/bin/env python3
"""SEC-301 receiver, runs in the client container (<subnet>.30) of the cluster. Two servers, standard library only.

    receiver.py CERT KEY OUTDIR

HTTPS :9443  a cluster-webhook receiver. Answers 200 to every POST and appends one JSON line to OUTDIR/bodies.jsonl:
             {"n", "t_ns", "path", "headers": {name: value}, "body": text}. The body and headers are kept whole: the check scans them.
HTTP  :9080  the capture endpoint of the handler pods: POST /key, /invite, /ping; one JSON line per request in OUTDIR/capture.jsonl:
             {"n", "t_ns", "path", "headers", "value"}. It holds secret values: it is read by the check and never copied anywhere.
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
COUNT = {"bodies": 0, "capture": 0}


def append(name, row):
    with LOCK:
        COUNT[name] += 1
        row = {"n": COUNT[name], "t_ns": time.time_ns(), **row}
        with open(os.path.join(OUT, name + ".jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")


class Hook(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        append("bodies", {"path": self.path, "headers": {k: v for k, v in self.headers.items()}, "body": body.decode("utf-8", "replace")})
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):  # noqa: ANN002
        pass


class Capture(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, status, text=b"ok"):
        self.send_response(status)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text)

    def do_GET(self):  # noqa: N802
        self.reply(200)

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path in ("/key", "/invite"):
            append("capture", {"path": self.path, "headers": {k: v for k, v in self.headers.items()}, "value": body.decode("utf-8", "replace")})
        self.reply(200)

    def log_message(self, *args):  # noqa: ANN002
        pass


ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(CERT, KEY)
hook = http.server.ThreadingHTTPServer(("0.0.0.0", 9443), Hook)
hook.socket = ctx.wrap_socket(hook.socket, server_side=True)
capture = http.server.ThreadingHTTPServer(("0.0.0.0", 9080), Capture)
threading.Thread(target=capture.serve_forever, daemon=True).start()
open(os.path.join(OUT, "ready"), "w").write("ready")
hook.serve_forever()
