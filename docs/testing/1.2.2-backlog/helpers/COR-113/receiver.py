#!/usr/bin/env python3
"""COR-113 receiver: an HTTP server outside the cluster machines that records every delivery as it arrives.

    receiver.py PORT OUTFILE

Environment: WH_SECRET_M2 and WH_SECRET_M3 hold the signing secrets of the webhooks that post to /m2 and
/m3. They are read from the environment and never written. For each POST one JSON line is appended to
OUTFILE: arrival time (ms and ns), source address, path, every header as received, the raw body (base64)
and the outcome of the signature check (HMAC-SHA256 over "<t>.<body>" with the path's secret, compared
in constant time). The receiver always answers 200.
"""

import base64
import hashlib
import hmac
import http.server
import json
import os
import sys
import time

PORT = int(sys.argv[1])
OUT = sys.argv[2]
SECRETS = {"/m2": os.environ.get("WH_SECRET_M2", ""), "/m3": os.environ.get("WH_SECRET_M3", "")}


def check_signature(header: str, body: bytes, secret: str) -> dict:
    result = {"present": bool(header), "ok": False, "t_ms": None}
    if not header or not secret:
        return result
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    t, v1 = parts.get("t"), parts.get("v1")
    if t is None or v1 is None:
        return result
    expect = hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
    result["ok"] = hmac.compare_digest(expect, v1)
    result["t_ms"] = int(t) if t.isdigit() else None
    return result


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        ns = time.time_ns()
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        headers = [[k, v] for k, v in self.headers.items()]
        sig = check_signature(self.headers.get("X-NCA-Signature", ""), body, SECRETS.get(self.path, ""))
        row = {
            "received_at_ms": ns // 1_000_000,
            "received_at_ns": ns,
            "client_ip": self.client_address[0],
            "path": self.path,
            "headers": headers,
            "body_b64": base64.b64encode(body).decode(),
            "signature": sig,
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
open(OUT + ".ready", "w").write(str(PORT))
server.serve_forever()
