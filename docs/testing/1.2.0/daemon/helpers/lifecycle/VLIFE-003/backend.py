"""One tagged HTTP backend with a durable marker and non-cooperative SIGTERM."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import time
from uuid import uuid4


BACKEND = f"{socket.gethostname()}-{uuid4().hex[:12]}"
APP = os.environ["CASE"]
COLLECTOR = (os.environ["COLLECTOR"], int(os.environ["COLLECTOR_PORT"]))
SOCKET = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
MARKER = Path("/durable/marker")
EXISTED = MARKER.exists()
if not EXISTED:
    with MARKER.open("xb") as stream:
        stream.write(os.urandom(64))
        stream.flush()
        os.fsync(stream.fileno())
HASH = hashlib.sha256(MARKER.read_bytes()).hexdigest()


def report(event):
    row = {"event": event, "app": APP, "backend": BACKEND, "at_ns": time.monotonic_ns(),
           "utc_ns": time.time_ns(), "sha256": HASH, "preexisting": EXISTED}
    encoded = json.dumps(row).encode()
    print(encoded.decode(), flush=True)
    try:
        SOCKET.sendto(encoded, COLLECTOR)
    except OSError:
        # Docker logs still capture the signal while the worker is disconnected.
        pass


def terminate(_signum, _frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    report("sigterm")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        body = json.dumps({"backend": BACKEND, "received_ns": time.monotonic_ns(),
                           "sha256": HASH}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


signal.signal(signal.SIGTERM, terminate)
server = ThreadingHTTPServer(("", int(os.environ["PORT"])), Handler)
Path("/tmp/vpod006-identity").write_text(BACKEND)
report("listening")
server.serve_forever()
