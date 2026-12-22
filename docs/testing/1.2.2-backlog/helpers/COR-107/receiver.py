#!/usr/bin/env python3
"""COR-107 webhook receiver: one HTTPS server in the client container, outside the machines.

    receiver.py OUTFILE

Every request is answered 200 and written as one JSON line in the order of arrival: the path, the delivery id and the
event of the body. No signature and no header with a secret is written.
"""
import http.server
import json
import ssl
import sys
import threading
import time

OUT = sys.argv[1]
PORT = 9443
LOCK = threading.Lock()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        try:
            event = json.loads(body)
        except ValueError:
            event = {"unparsed": body[:200].decode("latin-1")}
        with LOCK, open(OUT, "a", encoding="utf-8") as f:
            f.write(json.dumps({"path": self.path, "t_ns": time.time_ns(), "delivery_id": self.headers.get("X-NCA-Delivery-Id"),
                                "signed": bool(self.headers.get("X-NCA-Signature")), "event": event}, sort_keys=True) + "\n")
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):  # noqa: ANN002
        pass


ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain("/tmp/c107/srv.crt", "/tmp/c107/srv.key")
server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
server.daemon_threads = True
server.socket = ctx.wrap_socket(server.socket, server_side=True)
open(OUT + ".ready", "w").write("ready")
server.serve_forever()
