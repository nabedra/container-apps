"""hook_recv.py [PORT [PKI_DIR [STORE]]]: an HTTPS webhook receiver that keeps what the daemon really sent.

Runs in the client container (up.sh starts it). Serves 0.0.0.0:PORT (default 8443) with
``PKI_DIR/srv.crt`` and ``srv.key`` (a certificate for the client's IP, signed by a test CA that
up.sh installs on every machine). Every POST is appended to STORE (default
/tmp/work/deliveries.ndjson) as one JSON line, nothing interpreted:

    {"received_ms": int, "path": str, "headers": {name: value}, "body_b64": str, "body": str}

``body_b64`` is the exact bytes (verify with these), ``body`` a lossy text copy for reading.
The answer is 200 unless the file ``STORE.status`` holds another status code (a test can make the
receiver fail deliveries that way). A GET answers 200 ``ok``. Standard library only.
"""

import base64
import http.server
import json
import os
import ssl
import sys
import time

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8443
PKI = sys.argv[2] if len(sys.argv) > 2 else "/tmp/proxypki-hook"
STORE = sys.argv[3] if len(sys.argv) > 3 else "/tmp/work/deliveries.ndjson"
os.makedirs(os.path.dirname(STORE), exist_ok=True)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        row = {"received_ms": int(time.time() * 1000), "path": self.path, "headers": {k: v for k, v in self.headers.items()},
               "body_b64": base64.b64encode(body).decode(), "body": body.decode("utf-8", "replace")}
        with open(STORE, "a") as out:
            out.write(json.dumps(row) + "\n")
        try:
            status = int(open(STORE + ".status").read().strip())
        except (OSError, ValueError):
            status = 200
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(os.path.join(PKI, "srv.crt"), os.path.join(PKI, "srv.key"))
server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
