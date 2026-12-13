"""The workload of the VZERO-001 / VZERO-002 live check (scripts/live/vzero.py): a small HTTP server
on the Python standard library, run in the pod as `python -u -c <this file>`.

Any method on any path except /healthz answers 200 with a JSON object:

  method, path       the request line as received (path and query)
  probe              the value of the request header X-Vzero-Probe (null when absent)
  body_sha256        SHA-256 of the request body; body_len its length
  env                the environment variable VZ_VALUE (null when unset)
  pod                the container's hostname; started: when the server started (epoch seconds)
  held               the seconds the request was held open

A request is held open for N seconds before the answer when its path starts with /hold/N or its
query has hold=N. /burn (or burn=1) starts one process that keeps a CPU core busy, once per pod.
/healthz answers 200, or 503 forever when VZ_MODE is never-ready (a pod that never becomes ready).
"""

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

STARTED = time.time()
MODE = os.environ.get("VZ_MODE", "ok")
BURNER = []
LOCK = threading.Lock()


def burn():
    with LOCK:
        if not BURNER:
            BURNER.append(subprocess.Popen([sys.executable, "-c", "while True: pass"]))
        return BURNER[0].pid


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stdout.write("%.3f %s %s\n" % (time.time(), self.client_address[0], fmt % args))

    def read_body(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            data = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    return data
                data += self.rfile.read(size)
                self.rfile.readline()
        want = int(self.headers.get("Content-Length") or 0)
        data = b""
        while len(data) < want:
            chunk = self.rfile.read(min(65536, want - len(data)))
            if not chunk:
                break
            data += chunk
        return data

    def send_json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def handle_any(self):
        body = self.read_body()
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path == "/healthz":
            ok = MODE != "never-ready"
            return self.send_json(200 if ok else 503, {"ready": ok, "mode": MODE})
        held = 0.0
        if url.path.startswith("/hold/"):
            held = float(url.path.split("/")[2])
        elif "hold" in query:
            held = float(query["hold"][0])
        burner = burn() if url.path == "/burn" or "burn" in query else None
        if held:
            time.sleep(held)
        self.send_json(200, {
            "method": self.command,
            "path": self.path,
            "probe": self.headers.get("X-Vzero-Probe"),
            "body_sha256": hashlib.sha256(body).hexdigest(),
            "body_len": len(body),
            "env": os.environ.get("VZ_VALUE"),
            "pod": socket.gethostname(),
            "started": STARTED,
            "held": held,
            "burner": burner,
        })

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = handle_any


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


Server(("0.0.0.0", int(os.environ.get("VZ_PORT", "8080"))), Handler).serve_forever()
