#!/usr/bin/env python3
"""REC-025 receiver: an HTTP server outside the cluster machines that records every request as it arrives.

    receiver.py PORT OUTFILE MODE        MODE is "normal" or "hold"

Environment: WH_SECRET holds the signing secret of the webhook (read from the environment, never written).

normal: answers every POST with 200 after writing the row.
hold:   reads the whole request, writes a "held_start" row, and does not answer. It waits on the connection
        and writes a "held_end" row when the sender closes it (reason "peer_closed") or after 60 s ("timeout").
        A held request is therefore a send in flight: the daemon has connected and sent the event, and the
        receiver has taken it and holds the answer.

OUTFILE gets one JSON line per row, with arrival time (ns), source address, path, every header, the raw body
(base64) and the outcome of the signature check (HMAC-SHA256 over "<t>.<body>", constant-time compare).
OUTFILE.pid holds the process id and OUTFILE.ready is created when the socket listens.
"""

import base64
import hashlib
import hmac
import http.server
import json
import os
import select
import socket
import sys
import time

PORT = int(sys.argv[1])
OUT = sys.argv[2]
MODE = sys.argv[3]
SECRET = os.environ.get("WH_SECRET", "")
HOLD_LIMIT_S = 60


def check_signature(header: str, body: bytes) -> dict:
    result = {"present": bool(header), "ok": False, "t_ms": None}
    if not header or not SECRET:
        return result
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    t, v1 = parts.get("t"), parts.get("v1")
    if t is None or v1 is None:
        return result
    expect = hmac.new(SECRET.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
    result["ok"] = hmac.compare_digest(expect, v1)
    result["t_ms"] = int(t) if t.isdigit() else None
    return result


def write(row: dict) -> None:
    with open(OUT, "a", encoding="utf-8") as out:
        out.write(json.dumps(row) + "\n")


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        ns = time.time_ns()
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        headers = [[k, v] for k, v in self.headers.items()]
        row = {
            "kind": "held_start" if MODE == "hold" else "post",
            "mode": MODE,
            "answered": None if MODE == "hold" else 200,
            "received_at_ns": ns,
            "client": f"{self.client_address[0]}:{self.client_address[1]}",
            "path": self.path,
            "headers": headers,
            "body_b64": base64.b64encode(body).decode(),
            "signature": check_signature(self.headers.get("X-NCA-Signature", ""), body),
        }
        write(row)
        if MODE == "hold":
            reason = "timeout"
            deadline = time.time() + HOLD_LIMIT_S
            while time.time() < deadline:
                ready, _, _ = select.select([self.connection], [], [], 0.05)
                if ready:
                    try:
                        if self.connection.recv(1, socket.MSG_PEEK) == b"":
                            reason = "peer_closed"
                            break
                    except OSError:
                        reason = "peer_closed"
                        break
                    time.sleep(0.05)
            write({"kind": "held_end", "reason": reason, "client": row["client"], "received_at_ns": time.time_ns(),
                   "held_since_ns": ns})
            self.close_connection = True
            return
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


os.makedirs(os.path.dirname(OUT), exist_ok=True)
server = Server(("0.0.0.0", PORT), Handler)
open(OUT + ".pid", "w").write(str(os.getpid()))
open(OUT + ".ready", "w").write(MODE)
server.serve_forever()
