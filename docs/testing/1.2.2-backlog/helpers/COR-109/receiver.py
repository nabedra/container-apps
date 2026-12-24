#!/usr/bin/env python3
"""COR-109 receiver: an HTTPS server outside the cluster machines that records every request in arrival order.

    receiver.py PORT OUTFILE

Runs in the client container (172.31.<n>.30), certificate from /tmp/pki issued by the run's test CA, which the
machines trust. The path is /sNN (a seed) or /live. Each POST is read completely, then given the next arrival
number n of its path and the time (ns, the client container's clock, which is the host clock), then answered 200
after a pause: for /sNN the seeded pause plan.delay_s(NN, n) for the n-th request of the path (0 to 100 ms), for
/live none. At the end of the pause it is given the next answer number m of its path (the order in which the
receiver accepted the events) and the time. One JSON line per request, written after the answer: the path, n, m,
the time of arrival, of the answer's start and of the end of the answer, the pause, the source address, the X-NCA
headers that are not secret, and the body text. The signature header's value is not written, only whether one
was present.
"""
import http.server
import json
import ssl
import sys
import threading
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0] if "/" in __file__ else ".")
import plan as P  # noqa: E402

PORT = int(sys.argv[1])
OUT = sys.argv[2]
LOCK = threading.Lock()
COUNT = {}
ACKED = {}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        with LOCK:
            t_in = time.time_ns()
            n = COUNT.get(self.path, 0)
            COUNT[self.path] = n + 1
        delay = 0.0
        if self.path.startswith("/s") and self.path[2:].isdigit():
            delay = P.delay_s(int(self.path[2:]), n)
        time.sleep(delay)
        with LOCK:
            t_ack = time.time_ns()
            m = ACKED.get(self.path, 0)
            ACKED[self.path] = m + 1
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.wfile.flush()
        row = {"path": self.path, "n": n, "m": m, "t_in_ns": t_in, "t_ack_ns": t_ack, "t_out_ns": time.time_ns(), "delay_ms": round(delay * 1000, 3),
               "method": "POST", "source": self.client_address[0], "content_type": self.headers.get("Content-Type"),
               "event_id_header": self.headers.get("X-NCA-Event-Id"), "delivery_id_header": self.headers.get("X-NCA-Delivery-Id"),
               "signed": bool(self.headers.get("X-NCA-Signature")), "body": body.decode("utf-8", "replace")}
        with LOCK:
            with open(OUT, "a", encoding="utf-8") as out:
                out.write(json.dumps(row) + "\n")

    def log_message(self, *args):  # noqa: ANN002
        pass


ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain("/tmp/pki/srv.crt", "/tmp/pki/srv.key")
server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
server.request_queue_size = 128
server.socket = ctx.wrap_socket(server.socket, server_side=True)
open(OUT + ".ready", "w").write(str(PORT))
server.serve_forever()
