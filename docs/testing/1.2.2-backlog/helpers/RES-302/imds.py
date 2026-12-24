#!/usr/bin/env python3
"""RES-302: a fake AWS instance metadata service (IMDSv2) that gives each machine of the cluster a zone.

Runs in the client container of the fixture (standard library only):  imds.py PORT
The zone follows from the address the request comes from: m1, m3, m5 (.11, .13, .15) are in zone `a`,
m2, m4, m6 (.12, .14, .16) in zone `b`. The daemon reads it through `metadata_url` of /etc/nca/config.json.
"""
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ZONE = {"11": "a", "13": "a", "15": "a", "12": "b", "14": "b", "16": "b"}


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
        if self.path == "/latest/api/token":
            self._send(200, "res302-token")
        else:
            self._send(404, "")

    def do_GET(self):
        last = self.client_address[0].rsplit(".", 1)[1]
        zone = ZONE.get(last)
        if self.headers.get("X-aws-ec2-metadata-token") != "res302-token":
            return self._send(401, "")
        if self.path == "/latest/meta-data/placement/availability-zone" and zone:
            return self._send(200, zone)
        if self.path == "/latest/meta-data/instance-id":
            return self._send(200, f"i-res302{last}")
        if self.path == "/latest/meta-data/instance-type":
            return self._send(200, "t3.small")
        self._send(404, "")


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), H).serve_forever()
