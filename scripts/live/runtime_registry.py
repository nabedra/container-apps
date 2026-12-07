"""Test proxy for a disposable Distribution registry on the hosted runner."""

import http.client
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import time


listen, port, upstream, mode_file = sys.argv[1:]
mode_file = Path(mode_file)


class RegistryProxy(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def record(self, action, status=None):
        print(json.dumps({"ts": time.monotonic(), "source": self.client_address[0],
                          "method": self.command, "path": self.path, "action": action,
                          "status": status}), flush=True)

    def wait_for_disconnect(self, action):
        self.record(action)
        self.connection.settimeout(370)
        self.close_connection = True
        try:
            self.connection.recv(1)
        except TimeoutError:
            self.record("stub-deadline")
        else:
            self.record("client-closed")

    def handle_pull(self):
        mode = mode_file.read_text().strip()
        if mode == "silent" and self.client_address[0].endswith(".12"):
            self.wait_for_disconnect("silent")
            return
        if mode == "outage" or (mode == "manifest-outage" and self.path != "/v2/"):
            self.record("unavailable", 503)
            self.send_error(503)
            return
        backend = http.client.HTTPConnection(upstream, timeout=20)
        try:
            headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection")}
            backend.request(self.command, self.path, headers=headers)
            response = backend.getresponse()
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() not in ("connection", "transfer-encoding", "date", "server"):
                    self.send_header(name, value)
            self.end_headers()
            if self.command == "HEAD":
                self.record("forward", response.status)
                return
            if (mode == "stall" and response.status == 200 and
                    self.path.startswith("/v2/stall/blobs/")):
                # The manifest and the blob response headers arrive. No bytes of the blob
                # follow, so Docker's own header handshake timeout cannot end this fault.
                self.wfile.flush()
                self.wait_for_disconnect("stall")
                return
            self.record("forward", response.status)
            while chunk := response.read(64 * 1024):
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            self.record("client-closed")
        finally:
            backend.close()

    do_GET = handle_pull
    do_HEAD = handle_pull


ThreadingHTTPServer((listen, int(port)), RegistryProxy).serve_forever()
