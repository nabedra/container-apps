#!/usr/bin/env python3
"""A throttling proxy in front of the fixture registry (COR-319): makes the pull of a layer take PULL_S seconds.

Runs in a container on the cluster's network (see slow-up.sh). Plain HTTP, standard library only.

  UP      host:port of the real registry (default 172.31.242.29:5000)
  PULL_S  seconds one layer blob takes to arrive (default 20)
  MIN     only blobs of at least MIN bytes are slowed (default 100000: the config blob and the manifests pass)
  LOG     JSON lines, one per request: {"t0","t1","client","method","path","status","bytes","throttled"} (ms since epoch)

A GET of a layer blob of L bytes is answered at L / PULL_S bytes per second, in chunks of 16 KiB, so the
pull of that layer takes PULL_S seconds from the first byte. Everything else is forwarded untouched.
"""
import http.client
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UP_HOST, _, UP_PORT = os.environ.get("UP", "172.31.242.29:5000").partition(":")
UP_PORT = int(UP_PORT or 5000)
PULL_S = float(os.environ.get("PULL_S", "20"))
MIN = int(os.environ.get("MIN", "100000"))
LOG = os.environ.get("LOG", "/log/proxy.jsonl")
CHUNK = 16384
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host"}
LOCK = threading.Lock()


def now_ms():
    return int(time.time() * 1000)


def log(rec):
    with LOCK, open(LOG, "a") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # noqa: D401 - silence the default stderr line
        pass

    def forward(self):
        t0 = now_ms()
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        conn = http.client.HTTPConnection(UP_HOST, UP_PORT, timeout=300)
        # a header that occurs several times (Docker sends one `Accept` line per media type) is forwarded whole
        headers = {k: ", ".join(self.headers.get_all(k)) for k in set(self.headers.keys()) if k.lower() not in HOP}
        conn.request(self.command, self.path, body=body, headers=headers)
        resp = conn.getresponse()
        size = resp.getheader("Content-Length")
        size = int(size) if size is not None else None
        is_blob = "/blobs/sha256:" in self.path.split("?")[0]
        throttled = bool(self.command == "GET" and is_blob and resp.status == 200 and size is not None and size >= MIN)
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in HOP:
                self.send_header(k, v)
        if size is None and self.command != "HEAD":
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        sent = 0
        if self.command != "HEAD":
            start = time.monotonic()
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                    break
                sent += len(chunk)
                if throttled:
                    due = start + PULL_S * sent / size
                    wait = due - time.monotonic()
                    if wait > 0:
                        time.sleep(wait)
        conn.close()
        log({"t0": t0, "t1": now_ms(), "client": self.client_address[0], "method": self.command,
             "path": self.path.split("?")[0], "status": resp.status, "bytes": sent, "throttled": throttled})

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = forward


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", 5000), Handler)
    srv.daemon_threads = True
    srv.serve_forever()
