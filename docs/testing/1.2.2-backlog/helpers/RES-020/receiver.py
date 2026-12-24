#!/usr/bin/env python3
"""receiver.py PORT OUTFILE: a webhook receiver over HTTPS that answers 200 to every event.

One JSON line per request, appended after the answer is sent: [received_ms, event_id, type, stamped_ms, digest].
The digest covers the whole body as canonical JSON. Certificate: /tmp/r020/srv.{crt,key}.
"""
import http.server
import json
import ssl
import sys
import time

sys.path.insert(0, "/tmp/r020")
from receiver_digest import digest  # noqa: E402

OUT = open(sys.argv[2], "a", buffering=1, encoding="utf-8")


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        event = json.loads(body)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()
        OUT.write(json.dumps([time.time_ns() // 1_000_000, event["id"], event["type"], event["timestamp"], digest(event)]) + "\n")

    def log_message(self, *args):
        pass


server = http.server.ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/tmp/r020/srv.crt", "/tmp/r020/srv.key")
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
