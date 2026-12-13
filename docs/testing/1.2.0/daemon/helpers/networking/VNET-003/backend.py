"""HTTP backend used by the local ingress campaign."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import time


ROLE = os.environ["FIXTURE_ROLE"]
RELEASE = os.environ["FIXTURE_RELEASE"]
BACKEND = socket.gethostname()
SLOT = int(os.environ["NCA_SLOT"])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def do_GET(self):
        state = 200
        if self.path == "/health?probe=ready":
            if RELEASE == "bad" or Path("/tmp/deny-ready").exists():
                state = 503
        if self.path == "/health?probe=live" and Path("/tmp/deny-live").exists():
            state = 503
        data = {"role": ROLE, "release": RELEASE, "backend": BACKEND, "slot": SLOT,
                "path": self.path, "backend_ns": time.time_ns()}
        encoded = json.dumps(data).encode()
        self.send_response(state)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)
        if self.path.startswith("/health?probe="):
            print(json.dumps({"probe": self.path, "status": state, **data}), flush=True)


for marker in ("/tmp/deny-ready", "/tmp/deny-live"):
    Path(marker).unlink(missing_ok=True)
ThreadingHTTPServer(("", int(os.environ["PORT"])), Handler).serve_forever()
