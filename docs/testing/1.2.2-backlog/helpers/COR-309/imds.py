#!/usr/bin/env python3
"""A fake AWS instance metadata service (IMDSv2) that gives each machine its zone (from COR-310's).

Runs in the client container of the fixture (standard library only): imds.py PORT ZONES.json
ZONES.json maps the last part of a machine's address ("11" for m1) to its zone and is read on every request. The
daemon reads it when it starts, through `metadata_url` of /etc/nca/config.json.
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_PUT(self):
        self._send(200, "cor309-token") if self.path == "/latest/api/token" else self._send(404, "")

    def do_GET(self):
        last = self.client_address[0].rsplit(".", 1)[1]
        try:
            with open(sys.argv[2]) as f:
                zone = json.load(f).get(last)
        except (OSError, ValueError):
            zone = None
        if self.path == "/latest/meta-data/placement/availability-zone" and zone:
            return self._send(200, zone)
        if self.path == "/latest/meta-data/instance-id":
            return self._send(200, f"i-cor309{last}")
        if self.path == "/latest/meta-data/instance-type":
            return self._send(200, "t3.xlarge")
        self._send(404, "")


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), H).serve_forever()
