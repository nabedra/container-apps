"""VNET-001: the HTTP server of the workloads and of the outside host.

Run as the command of the pods `sink`, `src` and `other` (python:3.11-alpine, port 8080) and as the
"outside HTTP server" on the client host (port 8081, PORT=8081):

  GET  /healthz           200 "ok"
  GET  /down?mib=N        200 with N MiB of zero bytes (Content-Length set)
  POST /up                reads Content-Length bytes (any amount), discards them, answers 200 with the count
  GET  /                  200 "vnet"
"""

import http.server
import os
import urllib.parse

CHUNK = bytes(65536)
MIB = 1 << 20


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, status, body=b"", ctype="text/plain"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        if url.path == "/down":
            mib = int(urllib.parse.parse_qs(url.query).get("mib", ["1"])[0])
            total = mib * MIB
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(total))
            self.end_headers()
            sent = 0
            while sent < total:
                n = min(len(CHUNK), total - sent)
                self.wfile.write(CHUNK[:n])
                sent += n
            return
        if url.path == "/healthz":
            return self._send(200, b"ok")
        self._send(200, b"vnet")

    def do_POST(self):  # noqa: N802
        left = int(self.headers.get("Content-Length", "0"))
        got = 0
        while left > 0:
            data = self.rfile.read(min(left, 1 << 20))
            if not data:
                break
            got += len(data)
            left -= len(data)
        self._send(200, str(got).encode())

    def log_message(self, *args):  # noqa: ANN002
        pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
