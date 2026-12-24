#!/usr/bin/env python3
"""SEC-302 receiver, runs in the client container (<subnet>.30) of the cluster. Standard library only.

    receiver.py CERT KEY OUTDIR

HTTPS :9443  a cluster-webhook receiver. Answers 200 to every POST, appends one JSON line per request to OUTDIR/bodies.jsonl
             ({"n", "t_ns", "path", "headers", "body"}).
HTTP  :9080  the handler pods' endpoint and the check's control channel. One JSON line per request in OUTDIR/capture.jsonl for
             POST /key (the value is the run key: the file holds secrets, it is read by the check and never copied), /status, /nokey.
    GET  /plan?type=T            the next mode of the queue of type T ("ok" when the queue is empty)
    POST /key                    stores the key, answers its sequence number n
    POST /status | /nokey        stores the pod's report
    GET  /release?n=N            "go" once the check released N, else "wait"
    POST /control/plan           body {"type": T, "modes": [...]}: replaces the queue of T
    POST /control/release?n=N    releases N
"""
import http.server
import json
import os
import ssl
import sys
import threading
import time
import urllib.parse

CERT, KEY, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
os.makedirs(OUT, exist_ok=True)
LOCK = threading.Lock()
COUNT = {"bodies": 0, "capture": 0, "key": 0}
PLAN = {}
RELEASED = set()
PLAN_LOG = []


def append(name, row):
    with LOCK:
        COUNT[name] += 1
        row = {"n": COUNT[name], "t_ns": time.time_ns(), **row}
        with open(os.path.join(OUT, name + ".jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        return row["n"]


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
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path == "/plan":
            with LOCK:
                queue = PLAN.setdefault(q.get("type", [""])[0], [])
                mode = queue.pop(0) if queue else "ok"
                PLAN_LOG.append({"t_ns": time.time_ns(), "type": q.get("type", [""])[0], "mode": mode})
            self.reply(200, mode.encode())
        elif url.path == "/release":
            n = int(q.get("n", ["0"])[0])
            self.reply(200, b"go" if n in RELEASED else b"wait")
        elif url.path == "/planlog":
            self.reply(200, json.dumps(PLAN_LOG).encode())
        else:
            self.reply(200)

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path == "/key":
            n = append("key", {"path": "/key", "headers": {k: v for k, v in self.headers.items()}, "value": body.decode("utf-8", "replace")})
            self.reply(200, str(n).encode())
        elif url.path in ("/status", "/nokey"):
            append("capture", {"path": url.path, "headers": {k: v for k, v in self.headers.items()}, "value": body.decode("utf-8", "replace")})
            self.reply(200)
        elif url.path == "/control/plan":
            doc = json.loads(body)
            with LOCK:
                PLAN[doc["type"]] = list(doc["modes"])
            self.reply(200)
        elif url.path == "/control/release":
            RELEASED.add(int(q["n"][0]))
            self.reply(200)
        else:
            self.reply(404)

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
