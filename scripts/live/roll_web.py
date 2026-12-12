"""Versioned HTTP fixture for the rolling-update campaign."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import signal
import socket
import threading
import time
import uuid


version = Path("/nca-roll-version").read_text().strip()
app = os.environ["ROLL_APP"]
identity = f"{app}-{socket.gethostname()}-{uuid.uuid4().hex[:8]} {version}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 2

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path not in ("/", "/health"):
            self.send_error(404)
            return
        arrived_ms = time.time_ns() // 1_000_000
        response = b"ready\n" if path == "/health" else f"{identity} {arrived_ms}\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(response)))
        self.send_header("Connection", "close")
        self.close_connection = True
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


class Server(ThreadingHTTPServer):
    # Closing the listening socket joins the active handlers after their responses finish.
    daemon_threads = False


if __name__ == "__main__":
    with Server(("0.0.0.0", 8080), Handler) as server:
        def stop(_signal, _frame):
            threading.Thread(target=server.shutdown, daemon=True).start()

        # A PID 1 service must install its own SIGTERM handler.
        signal.signal(signal.SIGTERM, stop)
        server.serve_forever(poll_interval=0.02)
