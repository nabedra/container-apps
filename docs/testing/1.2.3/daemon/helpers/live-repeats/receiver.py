"""VUSE-001 live repeat: the usage receiver. HTTPS on 0.0.0.0:8443 with /pki/srv.crt (signed by the test CA the
machines trust). Every POST is checked two ways and answered 200:

  1. by hand: HMAC-SHA256 of "<t>.<body>" with the dummy secret against the `v1` of `X-NCA-Signature`;
  2. by the SDK, as the batch arrives: `nabedra_container_apps.webhook.verify_usage(body, headers, secret=...)`
     with the default `max_skew` (5 minutes), from the SDK source mounted at /sdk.

Each request is appended to /data/batches.ndjson as one line

  {"recv_ms", "signature_ok", "signature_t", "sdk_verify", "sdk_error", "sha256", "headers_sig",
   "method", "path", "client", "headers": [[name, value], ...] (every request header), "body": "<raw text>"}

Nothing is dropped or deduplicated: a retry of a batch is a second line with the same batch id. The raw body is kept
so that it can be verified again, and tampered with, later.
"""

import hashlib
import hmac
import http.server
import json
import os
import ssl
import sys
import threading
import time

sys.path.insert(0, "/sdk")
from nabedra_container_apps import webhook  # noqa: E402
from nabedra_container_apps.errors import ContainerAppsError  # noqa: E402

SECRET = os.environ.get("LIVE_SECRET", "dummy-live-secret")
LOCK = threading.Lock()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        header = self.headers.get("X-NCA-Signature", "")
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        t = parts.get("t", "")
        want = hmac.new(SECRET.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
        ok = hmac.compare_digest(want, parts.get("v1", ""))
        sdk_ok, sdk_error = False, None
        try:
            batch = webhook.verify_usage(body, dict(self.headers.items()), secret=SECRET)
            sdk_ok = isinstance(batch.id, str)
        except ContainerAppsError as e:
            sdk_error = f"{type(e).__name__}: {e}"[:300]
        except Exception as e:  # noqa: BLE001
            sdk_error = f"{type(e).__name__}: {e}"[:300]
        row = {"recv_ms": int(time.time() * 1000), "signature_ok": ok, "signature_t": t, "sdk_verify": sdk_ok,
               "sdk_error": sdk_error, "sha256": hashlib.sha256(body).hexdigest(), "headers_sig": header,
               "method": self.command, "path": self.path, "client": self.client_address[0],
               "headers": [[k, v] for k, v in self.headers.items()],
               "body": body.decode("utf-8", "replace")}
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
