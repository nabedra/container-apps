"""VNET-001: the usage receiver. HTTPS on 0.0.0.0:8443 with /pki/srv.crt (signed by the test CA the
machines trust). Every POST body is checked against `X-NCA-Signature` (HMAC-SHA256 of "<t>.<body>" with the
secret, which is the dummy `dummy-vnet-secret`), answered 200, and appended to /data/batches.ndjson as one line

  {"recv_ms": ..., "signature_ok": bool, "signature_t": ..., "sha256": "...", "batch": {the parsed body}}

Nothing is dropped or deduplicated: a retry of a batch is a second line with the same batch id.
"""

import hashlib
import hmac
import http.server
import json
import os
import ssl
import threading
import time

SECRET = os.environ.get("VNET_SECRET", "dummy-vnet-secret").encode()
LOCK = threading.Lock()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        header = self.headers.get("X-NCA-Signature", "")
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        t = parts.get("t", "")
        want = hmac.new(SECRET, t.encode() + b"." + body, hashlib.sha256).hexdigest()
        ok = hmac.compare_digest(want, parts.get("v1", ""))
        try:
            batch = json.loads(body)
        except ValueError:
            batch = {"unparsed": body[:200].decode("latin-1")}
        row = {"recv_ms": int(time.time() * 1000), "signature_ok": ok, "signature_t": t,
               "sha256": hashlib.sha256(body).hexdigest(), "batch": batch}
        with LOCK, open("/data/batches.ndjson", "a") as f:
            f.write(json.dumps(row) + "\n")
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):  # noqa: ANN002
        pass


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/pki/srv.crt", "/pki/srv.key")
server = http.server.ThreadingHTTPServer(("0.0.0.0", 8443), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
