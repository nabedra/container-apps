#!/usr/bin/env python3
"""COR-112 receiver: an HTTPS server outside the cluster machines that records every request.

    receiver.py PORT OUTFILE

Runs in the client container (172.31.<n>.30), certificate from /tmp/pki issued by the run's test CA, which
the machines trust. The last segment of the path chooses the answer: ok 200, busy 503, x204 204, x404 404,
x302 302 (with a Location it is never followed). One JSON line per request: arrival and answer time (ns,
the client container's clock), path, method, source address, the event ids and types found in the body, and
whether a signature header was present. The signature itself and the body are not written.
"""
import http.server
import json
import ssl
import sys
import time

PORT = int(sys.argv[1])
OUT = sys.argv[2]
ANSWER = {"ok": 200, "busy": 503, "x204": 204, "x404": 404, "x302": 302}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802
        t0 = time.time_ns()
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        ids, types = [], []
        try:
            doc = json.loads(body)
            for ev in doc if isinstance(doc, list) else [doc]:
                ids.append(ev.get("id"))
                types.append(ev.get("type"))
        except ValueError:
            pass
        status = ANSWER.get(self.path.rstrip("/").rsplit("/", 1)[-1], 404)
        self.send_response(status)
        self.send_header("Content-Length", "0")
        if status == 302:
            self.send_header("Location", "https://127.0.0.1:1/never-followed")
        self.end_headers()
        row = {"t_in_ns": t0, "t_out_ns": time.time_ns(), "path": self.path, "method": "POST",
               "source": self.client_address[0], "status": status, "event_ids": ids, "event_types": types,
               "signed": bool(self.headers.get("X-NCA-Signature")), "bytes": len(body)}
        with open(OUT, "a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")

    def log_message(self, *args):  # noqa: ANN002
        pass


ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain("/tmp/pki/srv.crt", "/tmp/pki/srv.key")
server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
server.socket = ctx.wrap_socket(server.socket, server_side=True)
open(OUT + ".ready", "w").write(str(PORT))
server.serve_forever()
