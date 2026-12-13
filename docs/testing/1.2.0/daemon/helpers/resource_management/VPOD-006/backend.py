"""Signal timer and routed backend for the live graceful termination test."""

import fcntl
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
MODE = os.environ["MODE"]
COLLECTOR = (os.environ["COLLECTOR"], int(os.environ["COLLECTOR_PORT"]))
SOCKET = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
CLEANUP_AT = None


def report(event, at=None, **fields):
    row = {"event": event, "app": APP, "backend": BACKEND,
           "at_ns": at or time.monotonic_ns(), **fields}
    encoded = json.dumps(row)
    print(encoded, flush=True)
    SOCKET.sendto(encoded.encode(), COLLECTOR)


def terminate(_signum, _frame):
    global CLEANUP_AT
    at = time.monotonic_ns()
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    report("sigterm", at)
    if MODE == "cleanup":
        CLEANUP_AT = at + 45_000_000_000


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        response = json.dumps({"backend": BACKEND, "received_ns": time.monotonic_ns(),
                               "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        try:
            self.wfile.write(response)
        except (BrokenPipeError, ConnectionResetError):
            pass


if Path("/ownership").is_mount():
    lock = open("/ownership/writer.lock", "a+", encoding="utf-8")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        report("writer-conflict")
        raise
    report("writer-acquired")

signal.signal(signal.SIGTERM, terminate)
server = ThreadingHTTPServer(("", int(os.environ["PORT"])), Handler)
server.timeout = 0.1
Path("/tmp/vpod006-identity").write_text(BACKEND)
report("listening")
while True:
    if CLEANUP_AT is not None and time.monotonic_ns() >= CLEANUP_AT:
        report("cleanup")
        break
    server.handle_request()
