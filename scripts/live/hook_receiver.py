"""Webhook receiver for step 8 of the live check, run on the host.

POST: checks `X-NCA-Signature: t=<ts>,v1=<hex HMAC-SHA256(secret, "<ts>.<body>")>` with the
secret from $HOOK_SECRET and appends `valid <type,...>` or `invalid <reason>` to the log.
GET /drain?from=NAME: the worker pods' drain hook calls this; appends `drain NAME`.

  python3 hook_receiver.py PORT LOGFILE
"""

import hashlib
import hmac
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SECRET = os.environ.get("HOOK_SECRET", "").encode()
LOCK = threading.Lock()
LOG = sys.argv[2] if len(sys.argv) > 2 else "hook.log"


def record(line):
    with LOCK, open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def verify(header, body):
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    ts, sig = parts.get("t"), parts.get("v1")
    if not ts or not sig:
        return "missing t or v1"
    want = hmac.new(SECRET, ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return None if hmac.compare_digest(want, sig.strip().lower()) else "bad signature"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/drain":
            who = parse_qs(url.query).get("from", ["?"])[0]
            record("drain " + who)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok\n")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(min(length, 16 * 1024 * 1024))
        header = self.headers.get("X-NCA-Signature", "")
        problem = verify(header, body) if header else "unsigned"
        if problem:
            record("invalid " + problem)
            self.send_response(401)
        else:
            types = []
            try:
                data = json.loads(body)
                events = data if isinstance(data, list) else [data]
                types = [str(e.get("type")) for e in events if isinstance(e, dict)]
            except ValueError:
                pass
            record("valid " + ",".join(types))
            self.send_response(200)
        self.end_headers()


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), Handler).serve_forever()
