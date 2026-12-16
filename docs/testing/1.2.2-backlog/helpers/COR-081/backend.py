#!/usr/bin/env python3
"""COR-081 backend, standard library only (runs in python:3.11-slim-bookworm, nothing installed).

Port 8080. Two kinds of request:

  /__nca_health?probe=ready   200 unless the file /tmp/not_ready exists, then 503 (the toggle: `touch` and `rm`
                              from outside, through `docker exec`; nothing here reacts to a request)
  /__nca_health?probe=live    always 200
  any other target            200 with one JSON line naming this pod: app, pod (hostname = instance name),
                              addr (the pod's own address), target (the request target as it arrived), t_pod
                              (time.time() of this host when the request was read, the host clock is the kernel
                              clock shared by every container), seq (requests answered by this process).

The pod answers ordinary requests whether or not it is ready: a request that reaches a not-ready pod is therefore
visible as a 200 that names it. Every ordinary request and every probe is also printed to stdout with t_pod
(`docker logs`), which is the pod's own record of what it received.
"""
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = os.environ.get("APP_NAME", "?")
POD = socket.gethostname()
LOCK = threading.Lock()
COUNT = [0]
FLAG = "/tmp/not_ready"
PRINT_LOCK = threading.Lock()


def log(line):
    """One write per line: lines of concurrent requests must not run into each other."""
    with PRINT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def reply(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        t = time.time()
        parts = self.requestline.split(" ")
        target = parts[1] if len(parts) >= 3 else self.path
        if target.startswith("/__nca_health"):
            kind = "live" if "probe=live" in target else "ready"
            code = 503 if (kind == "ready" and os.path.exists(FLAG)) else 200
            log(f"PROBE {t:.6f} {kind} {code}")
            self.reply(code, b"ok\n" if code == 200 else b"not ready\n", "text/plain")
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        with LOCK:
            COUNT[0] += 1
            seq = COUNT[0]
        info = {
            "app": APP,
            "pod": POD,
            "addr": self.connection.getsockname()[0],
            "seq": seq,
            "t_pod": round(t, 6),
            "target": target,
            "host": self.headers.get("Host"),
        }
        log(f"REQ {t:.6f} {seq} {target}")
        self.reply(200, (json.dumps(info) + "\n").encode(), "application/json")

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = do_PATCH = handle_any


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", 8080), H)
    srv.daemon_threads = True
    srv.request_queue_size = 128
    print("backend", APP, POD, sys.version.split()[0], flush=True)
    srv.serve_forever()
