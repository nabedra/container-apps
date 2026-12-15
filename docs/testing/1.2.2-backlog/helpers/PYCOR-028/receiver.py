#!/usr/bin/env python3
"""PYCOR-028 live step: an HTTPS webhook receiver that records every delivery as it arrived.

Runs in the client container of the live cluster (python 3.11, the SDK under test on PYTHONPATH).
Serves 0.0.0.0:9443 with the leaf certificate of the run's test CA (the machines trust that CA in
their system store). For each POST it appends one JSON line to /tmp/hooks/deliveries.jsonl:
the raw body (base64), the headers exactly as received (name, value pairs, in order), the receiving
time, and the outcome of webhook.verify called live with the default max_skew. It always answers 200.

    receiver.py <signing key> [port]
"""

import base64
import http.server
import json
import ssl
import sys
import time
from pathlib import Path

from nabedra_container_apps import webhook

KEY = sys.argv[1]
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 9443
OUT = Path("/tmp/hooks/deliveries.jsonl")
OUT.parent.mkdir(parents=True, exist_ok=True)


def fields(event):
    return {"id": event.id, "cursor": event.cursor, "type": event.type, "timestamp": event.timestamp.isoformat(),
            "utcoffset_s": event.timestamp.utcoffset().total_seconds(), "cluster_id": event.cluster_id,
            "app_id": event.app_id, "machine_id": event.machine_id, "data": event.data,
            "job_id": event.job_id, "run_id": event.run_id}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        headers = [[k, v] for k, v in self.headers.items()]
        live: dict = {}
        try:
            live = {"ok": True, "event": fields(webhook.verify(body, dict(self.headers.items()), secret=KEY))}
        except Exception as error:  # noqa: BLE001
            live = {"ok": False, "error": f"{type(error).__name__}: {error}"[:200]}
        row = {"received_at_ms": time.time_ns() // 1_000_000, "path": self.path, "headers": headers,
               "body_b64": base64.b64encode(body).decode(), "live_verify_default_skew": live}
        with OUT.open("a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/tmp/pki/srv.crt", "/tmp/pki/srv.key")
server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
Path("/tmp/hooks/ready").write_text(str(PORT))
server.serve_forever()
