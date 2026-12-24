#!/usr/bin/env python3
"""SEC-039 capture receiver. Runs in the client container (Python 3.11, the SDK under test on PYTHONPATH).

    receiver.py OUTFILE         HTTPS on 0.0.0.0:9443, certificate from /tmp/pki issued by the run's test CA

One JSON line per request, written after the answer: arrival and answer time (ns, the container's clock), path,
the delivery id header, the headers exactly as received (name, value pairs, in order), the raw body (base64),
the status answered and what `webhook.verify(body, headers, secret=KEY)` (default max_skew) did at receipt.

Answers: 200, except that the event with delivery rank r (0-based, in order of first arrival per webhook, test
event excluded) of plan.forced_ranks gets 500 on its first request only. Rank and forced set come from plan.py.
"""
import base64
import http.server
import json
import ssl
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan as P  # noqa: E402
from nabedra_container_apps import webhook  # noqa: E402

OUT = Path(sys.argv[1])
FORCED = set(P.plan()["forced_ranks"])
LOCK = threading.Lock()
SEEN = {}          # (webhook, event id) -> [rank, requests so far]
NEXT_RANK = {}     # webhook -> next rank


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        t_in = time.time_ns()
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        delivery = self.headers.get("X-NCA-Delivery-Id", "")
        hook, _, event = delivery.rpartition(":")
        with LOCK:
            if event == "0" or not event.isdigit():
                rank, seen, status = None, 0, 200
            else:
                key = (hook, event)
                if key not in SEEN:
                    SEEN[key] = [NEXT_RANK.get(hook, 0), 0]
                    NEXT_RANK[hook] = NEXT_RANK.get(hook, 0) + 1
                rank, seen = SEEN[key]
                SEEN[key][1] += 1
                status = 500 if (rank in FORCED and seen == 0) else 200
        try:
            ev = webhook.verify(body, dict(self.headers.items()), secret=P.KEY)
            live = {"ok": True, "event_id": ev.id, "type": ev.type}
        except Exception as error:  # noqa: BLE001
            live = {"ok": False, "error": type(error).__name__, "message": str(error)[:120]}
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()
        row = {"t_in_ns": t_in, "t_out_ns": time.time_ns(), "path": self.path, "source": self.client_address[0],
               "delivery_id": delivery, "rank": rank, "request_no": seen + 1, "status": status,
               "headers": [[k, v] for k, v in self.headers.items()], "body_b64": base64.b64encode(body).decode(),
               "live_verify_default_skew": live}
        with LOCK, OUT.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/tmp/pki/srv.crt", "/tmp/pki/srv.key")
server = http.server.ThreadingHTTPServer(("0.0.0.0", P.PORT), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
Path(str(OUT) + ".ready").write_text(str(P.PORT))
server.serve_forever()
