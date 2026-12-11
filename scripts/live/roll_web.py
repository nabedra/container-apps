"""Versioned HTTP fixture for the rolling-update campaign."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import time
import uuid


version = Path("/nca-roll-version").read_text().strip()
app = os.environ["ROLL_APP"]
identity = f"{app}-{socket.gethostname()}-{uuid.uuid4().hex[:8]} {version}\n".encode()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path not in ("/", "/health"):
            self.send_error(404)
            return
        response = b"ready\n" if path == "/health" else identity
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        try:
            if path == "/":
                # Leave a response in flight long enough for the SIGKILL control.
                self.wfile.write(response[:1])
                self.wfile.flush()
                time.sleep(0.08)
                self.wfile.write(response[1:])
            else:
                self.wfile.write(response)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
