#!/usr/bin/env python3
"""FT-025 target map server on the WSL host: `targets.py ADDR PORT FILE`. `GET /targets?c=<client>` answers
{"gen": N, "targets": {...}} from the JSON file FILE ({"gen": N, "clients": {client: {label: {...}}}}), re-read on every
request. Bound to the address of the Docker network's gateway only, so the probe pods (which reach addresses outside the
pod network through their machine) can read it and nothing else can. Standard library only."""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ADDR, PORT, FILE = sys.argv[1], int(sys.argv[2]), sys.argv[3]


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        try:
            with open(FILE) as f:
                d = json.load(f)
            c = parse_qs(u.query).get("c", [""])[0]
            body = json.dumps({"gen": d["gen"], "targets": d["clients"].get(c, {})}).encode()
            self.send_response(200)
        except Exception as e:  # noqa: BLE001
            body = json.dumps({"error": str(e)}).encode()
            self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


ThreadingHTTPServer((ADDR, PORT), H).serve_forever()
