"""COR-210 app for the routed and live parts: says who answers, and when it first passed `ready`.

`/health` answers 503 until HEALTH_DELAY seconds (5) after the start, then 200 (`probe=live` always 200).
SIGTERM: stop accepting, finish the requests in hand, exit.
"""

import json
import os
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

START = time.time()
DELAY = float(os.environ.get("HEALTH_DELAY", "5"))
VERSION = os.environ["APP_VERSION"]
SLOT = os.environ.get("NCA_SLOT", "")
IP = socket.gethostbyname(socket.gethostname())
READY_AT = None
HISTORY = []
if os.path.isdir("/data"):
    with open("/data/history", "a") as f:
        f.write(f"{VERSION} slot={SLOT} ip={IP}\n")
    with open("/data/history") as f:
        HISTORY = [line.split()[0] for line in f]


def say(**kw):
    print(json.dumps({"t": time.time(), **kw}), flush=True)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        global READY_AT
        now = time.time()
        if self.path.startswith("/health"):
            ok = "probe=live" in self.path or now - START >= DELAY
            if ok and "probe=ready" in self.path and READY_AT is None:
                READY_AT = now
                say(event="first_ready_pass")
            self.answer(200 if ok else 503, {})
            return
        self.answer(200, {"version": VERSION, "slot": SLOT, "ip": IP, "started": START,
                          "ready_at": READY_AT, "now": now, "history": HISTORY})


class Server(ThreadingHTTPServer):
    daemon_threads = False  # server_close waits for the requests in hand
    request_queue_size = 128


server = Server(("0.0.0.0", 8080), Handler)


def stop(*_):
    say(event="sigterm")
    threading.Thread(target=server.shutdown).start()


signal.signal(signal.SIGTERM, stop)
say(event="start", version=VERSION, slot=SLOT, ip=IP)
server.serve_forever(poll_interval=0.1)
server.server_close()
say(event="exit")
