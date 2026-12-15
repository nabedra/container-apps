#!/usr/bin/env python3
"""EDGE-001 receiver: an HTTPS server outside the cluster machine that records every cluster webhook delivery.

    receiver.py PORT OUTFILE CERT KEY

Environment: WH_SECRET holds the signing secret of the webhook. It is read from the environment and never
written. For each POST one JSON line is appended to OUTFILE: arrival time (ns), source address, path, every
header as received, the raw body (base64) and the outcome of the signature check (HMAC-SHA256 over
"<t>.<body>", compared in constant time). The receiver always answers 200. It writes OUTFILE.ready when it
listens.
"""

import base64
import hashlib
import hmac
import http.server
import json
import os
import ssl
import sys
import time

PORT, OUT, CERT, KEY = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
SECRET = os.environ.get("WH_SECRET", "")


def check_signature(header: str, body: bytes) -> dict:
    result = {"present": bool(header), "ok": False, "t_ms": None}
    if not header or not SECRET:
        return result
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    t, v1 = parts.get("t"), parts.get("v1")
    if t is None or v1 is None:
        return result
    expect = hmac.new(SECRET.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
    result["ok"] = hmac.compare_digest(expect, v1)
    result["t_ms"] = int(t) if t.isdigit() else None
    return result


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        ns = time.time_ns()
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        row = {
            "received_at_ns": ns,
            "client_ip": self.client_address[0],
            "path": self.path,
            "headers": [[k, v] for k, v in self.headers.items()],
            "body_b64": base64.b64encode(body).decode(),
            "signature": check_signature(self.headers.get("X-NCA-Signature", ""), body),
        }
        with open(OUT, "a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


os.makedirs(os.path.dirname(OUT), exist_ok=True)
server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(CERT, KEY)
server.socket = context.wrap_socket(server.socket, server_side=True)
open(OUT + ".ready", "w").write(str(PORT))
server.serve_forever()
