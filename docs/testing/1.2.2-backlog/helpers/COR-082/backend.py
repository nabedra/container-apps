#!/usr/bin/env python3
"""COR-082 backend, standard library only (runs in python:3.11-slim-bookworm, nothing installed).

Port 8080. The image version comes from the image itself (``ENV BACKEND_VERSION=v1`` or ``v2`` baked into the
image config by ``run.sh``), not from the declaration. Every pod has a random ``boot`` id (the instance name,
for example ``main-0``, repeats across generations, so it does not identify a pod).

  GET /healthz[?probe=ready|live]  200 ``ok``. This is the app's ``health`` path. The first answer of each probe
                                   kind is logged.
  any other GET                    200 and one JSON object: version, boot, host, addr (the pod's own address),
                                   seq (requests this pod has answered), t (server time, epoch seconds) and
                                   a padding field so that the body is about 1 KiB. ``Content-Length`` is set and
                                   the connection is closed after each answer.

Log lines (stdout, one per event, epoch seconds from this container's clock = the host's clock):
  COR082 START          the server listens (host name and own address)
  COR082 PROBE          first answer of a ``probe=ready`` or ``probe=live`` health call (and of a call with no probe)
  COR082 FIRST_REQUEST  first request that is not a health call
  COR082 SIGTERM        the signal arrived: ``last_request_start`` and ``last_request_end`` are the server times of the
                        most recent request that began and that ended, ``inflight`` the requests being answered at that
                        moment, ``served`` the total.

On SIGTERM the process logs that line and exits at once with status 0 (``os._exit(0)``): it does not wait for a request
in flight, so a request being answered at that moment is cut (the client sees a reset or a short body).
"""
import json
import os
import random
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = os.environ.get("BACKEND_VERSION", "?")
BOOT = "%08x" % random.getrandbits(32)
HOST = socket.gethostname()
try:
    ADDR = socket.gethostbyname(HOST)
except OSError:
    ADDR = "?"
LOCK = threading.Lock()
S = {"served": 0, "inflight": 0, "last_start": None, "last_end": None, "first_request": False, "probe_seen": set()}
PAD = "x" * 700


def log(tag, **kw):
    print("COR082", tag, f"boot={BOOT}", f"version={VERSION}", "t=%.3f" % time.time(),
          *[f"{k}={v}" for k, v in kw.items()], flush=True)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        t = time.time()
        path, _, query = self.path.partition("?")
        self.close_connection = True
        if path == "/healthz":
            kind = "ready" if "probe=ready" in query else "live" if "probe=live" in query else "none"
            with LOCK:
                first = kind not in S["probe_seen"]
                S["probe_seen"].add(kind)
            if first:
                log("PROBE", kind=kind)
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        with LOCK:
            S["served"] += 1
            S["inflight"] += 1
            S["last_start"] = t
            seq = S["served"]
            first = not S["first_request"]
            S["first_request"] = True
        if first:
            log("FIRST_REQUEST")
        info = {"version": VERSION, "boot": BOOT, "host": HOST, "addr": self.connection.getsockname()[0],
                "seq": seq, "t": t, "pad": PAD}
        body = (json.dumps(info) + "\n").encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        finally:
            with LOCK:
                S["inflight"] -= 1
                S["last_end"] = time.time()


def on_term(signum, frame):
    # The main thread never holds LOCK, so reading the counters here cannot deadlock.
    log("SIGTERM", last_request_start="%.3f" % S["last_start"] if S["last_start"] else "none",
        last_request_end="%.3f" % S["last_end"] if S["last_end"] else "none",
        inflight=S["inflight"], served=S["served"])
    os._exit(0)


class Server(ThreadingHTTPServer):
    request_queue_size = 256
    daemon_threads = True


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, on_term)
    srv = Server(("0.0.0.0", 8080), H)
    log("START", host=HOST, addr=ADDR)
    srv.serve_forever()
