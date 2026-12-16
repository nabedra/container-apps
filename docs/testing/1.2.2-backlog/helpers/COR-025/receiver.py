#!/usr/bin/env python3
"""COR-025 fixture: an HTTPS receiver for cluster webhooks. It answers 200 to every POST and keeps a count.

Runs in the client container of the live cluster (172.31.<n>.30:9443) with the leaf certificate of a throwaway test CA
that `fixtures.py` installed in the system trust store of every machine (the daemon reads the system roots for webhook
deliveries). Standard library only.

    receiver.py CERT KEY [PORT]

Each POST appends the line "<unix ms> <path> <x-nca-delivery-id>" to /tmp/receiver.log.
"""
import http.server
import ssl
import sys
import time

CERT, KEY = sys.argv[1], sys.argv[2]
PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 9443


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(n)
        with open("/tmp/receiver.log", "a") as out:
            out.write(f"{time.time_ns() // 1_000_000} {self.path} {self.headers.get('x-nca-delivery-id', '-')}\n")
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):  # noqa: ANN002
        pass


ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(CERT, KEY)
srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
open("/tmp/receiver.ready", "w").write(str(PORT))
srv.serve_forever()
