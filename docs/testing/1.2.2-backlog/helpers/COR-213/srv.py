#!/usr/bin/env python3
"""COR-213 pod, standard library only (python:3.11-alpine), PID 1 of its container.

``MODE`` (baked into the two images, or set by a declaration):

  exit2   logs SIGTERM, goes on serving, exits 0 two seconds after the signal
  ignore  logs SIGTERM and goes on serving (a heartbeat line every 50 ms from then on); only SIGKILL ends it
  trap11  appends ``sigterm <time>`` to /data/sigterm, goes on serving, exits 0 three seconds after the signal

Port 8080. ``GET /healthz`` is the app's health path. ``GET /r?id=N`` answers 50 ms later with JSON naming the pod
(``boot``: random per process; ``slot``; ``ip``). Every line on stdout is ``<tag> <epoch seconds> key=value...`` from
this container's clock (the host's clock). ``REQ`` is written when the request has been read, before anything else:
a request "starts" at that time.
"""
import json
import os
import signal
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

MODE = os.environ.get("MODE", "ignore")
APP = os.environ.get("APP", "")
SLOT = os.environ.get("NCA_SLOT", "?")
BOOT = uuid.uuid4().hex[:10]
FILE = "/data/sigterm"
STATE = {"term": False, "first": False, "health_after_term": False}


def log(tag, t=None, **kw):
    line = " ".join([tag, "%.6f" % (time.time() if t is None else t), f"boot={BOOT}",
                     *[f"{k}={v}" for k, v in kw.items()]])
    os.write(1, (line + "\n").encode())


def dns(why):
    """What the pod's own resolver answers for its app's name (the pod resolves its own app)."""
    t = time.time()
    try:
        got = sorted({a[4][0] for a in socket.getaddrinfo(f"{APP}.internal", 8080, socket.AF_INET)})
        log("DNS", t, why=why, addrs=",".join(got))
    except OSError as e:
        log("DNS", t, why=why, addrs="", error=type(e).__name__)


def after_term(t):
    dns("sigterm")
    if MODE in ("exit2", "trap11"):
        time.sleep(max(0.0, t + (2.0 if MODE == "exit2" else 3.0) - time.time()))
        log("EXIT")
        os._exit(0)
    while True:
        log("HB")
        time.sleep(0.05)


def on_term(signum, frame):
    t = time.time()
    log("SIGTERM", t)
    if STATE["term"]:
        return
    STATE["term"] = True
    if MODE == "trap11":
        with open(FILE, "a") as f:
            f.write("sigterm %.6f\n" % t)
            f.flush()
            os.fsync(f.fileno())
        log("WROTE")
    threading.Thread(target=after_term, args=(t,), daemon=True).start()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def answer(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        t = time.time()
        url = urlsplit(self.path)
        if url.path == "/healthz":
            if STATE["term"] and not STATE["health_after_term"]:
                STATE["health_after_term"] = True
                log("HEALTH_AFTER_TERM", t)
            self.answer(b"ok\n")
            return
        rid = parse_qs(url.query).get("id", ["-"])[0]
        ip = self.connection.getsockname()[0]
        log("REQ", t, id=rid, path=url.path, conn=self.client_address[1], peer=self.client_address[0])
        if not STATE["first"] and rid != "-":
            STATE["first"] = True
            log("ADDR", ip=ip)
            threading.Thread(target=dns, args=("first",), daemon=True).start()
        time.sleep(0.05)
        self.answer(json.dumps({"boot": BOOT, "slot": SLOT, "ip": ip}).encode())
        log("DONE", id=rid)


class Server(ThreadingHTTPServer):
    request_queue_size = 256
    daemon_threads = True

    def get_request(self):
        sock, addr = super().get_request()
        log("CONN", conn=addr[1], peer=addr[0])
        return sock, addr


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, on_term)
    server = Server(("0.0.0.0", 8080), H)
    lines = ""
    if os.path.isdir("/data"):
        try:
            with open(FILE) as f:
                lines = "|".join(f.read().split("\n")).strip("|").replace(" ", "_")
        except FileNotFoundError:
            pass
    log("START", mode=MODE, slot=SLOT, file=lines)
    server.serve_forever()
