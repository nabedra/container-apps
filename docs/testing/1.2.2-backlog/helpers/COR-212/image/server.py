"""COR-212 test image: a small HTTP server whose health handler answers by the `probe` query (standard library only).

Port 8080 (the app's port):
  GET /h or /health        `probe=ready` answers the set ready status (after the set delay), `probe=live` the set live
                           status, a request without a `probe` query 200. A 3xx answer points at /followed (which
                           answers 500), so a caller that followed it would not see the 3xx.
  anything else            200 with JSON {ip, host, start}: the route's traffic; logged as REQ.
Port 9000 (control, asked from inside the container):
  /ctl?ready=503&live=200&delay_ready=3&listen=0|1
  /state?since=<seq>       the set values, the process start, and the probe events after <seq>

Environment (start values): READY, LIVE (statuses, default 200), CLOSED=1 (port 8080 closed until /ctl?listen=1),
OPEN_AFTER=<s> (port 8080 opens that long after the process started), READY_AFTER=<s> (`probe=ready` answers 503
until the process is that old). Values set over /ctl are kept in /tmp/state.json, so a restarted container keeps them.

Every line on stdout is one JSON object: {"k": kind, "t": epoch seconds, ...}. Kinds: START, PROBE, GONE, CTL, REQ,
FOLLOWED, CONN (a connection closed without a request: a TCP probe), OPEN, CLOSE, RST (refused connections while the
port is closed, from the pod's own TCP counter), SIGTERM.
"""
import collections
import json
import os
import select
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

START = time.time()
STATE_FILE = "/tmp/state.json"
READY_AFTER = float(os.environ.get("READY_AFTER", "0"))
OPEN_AFTER = float(os.environ.get("OPEN_AFTER", "0"))
LOCK = threading.RLock()
EVENTS = collections.deque(maxlen=3000)
SEQ = 0
STATE = {"ready": int(os.environ.get("READY", "200")), "live": int(os.environ.get("LIVE", "200")),
         "delay_ready": 0.0, "listen": 0 if os.environ.get("CLOSED") == "1" or OPEN_AFTER else 1}
RESTORED = os.path.exists(STATE_FILE)
if RESTORED:
    with open(STATE_FILE) as f:
        STATE.update(json.load(f))
SERVER = None


def log(kind, keep=True, **kw):
    global SEQ
    with LOCK:
        SEQ += 1
        row = {"k": kind, "t": round(time.time(), 3), **kw}
        if keep:
            EVENTS.append({"seq": SEQ, **row})
        print(json.dumps(row), flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *_a):
        pass

    def handle(self):
        self.asked = False
        try:
            super().handle()
        except OSError:
            pass
        if not self.asked:
            log("CONN", peer=self.client_address[0])

    def parse_request(self):
        self.asked = True
        return super().parse_request()

    def reply(self, code, body=b"ok\n", headers=()):
        try:
            self.send_response(code)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        t = time.time()
        u = urlsplit(self.path)
        if u.path in ("/h", "/health"):
            self.health(t, u)
        elif u.path == "/followed":
            log("FOLLOWED", peer=self.client_address[0])
            self.reply(500)
        else:
            ip = self.connection.getsockname()[0]
            log("REQ", keep=False, path=self.path, peer=self.client_address[0])
            self.reply(200, json.dumps({"ip": ip, "host": socket.gethostname(), "start": START}).encode())

    def health(self, t, u):
        probe = (parse_qs(u.query).get("probe") or [None])[0]
        delay = 0.0
        if probe == "ready":
            status = 503 if t - START < READY_AFTER else STATE["ready"]
            delay = STATE["delay_ready"]
        elif probe == "live":
            status = STATE["live"]
        else:
            status = 200
        # logged on arrival, before a held answer
        log("PROBE", target=self.path, probe=probe, status=status, delay=delay,
            ua=self.headers.get("User-Agent"), peer=self.client_address[0])
        if delay:
            end = t + delay
            while time.time() < end:
                r, _, _ = select.select([self.connection], [], [], 0.02)
                if r:
                    try:
                        if not self.connection.recv(1, socket.MSG_PEEK):
                            log("GONE", after=round(time.time() - t, 3), probe=probe)
                            return
                    except OSError:
                        log("GONE", after=round(time.time() - t, 3), probe=probe)
                        return
        self.reply(status, headers=[("Location", "/followed")] if 300 <= status < 400 else ())


def set_listen(on):
    global SERVER
    with LOCK:
        if on and SERVER is None:
            SERVER = ThreadingHTTPServer(("", 8080), Handler)
            threading.Thread(target=SERVER.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            log("OPEN")
        elif not on and SERVER is not None:
            SERVER.shutdown()
            SERVER.server_close()
            SERVER = None
            log("CLOSE")


def persist():
    with open(STATE_FILE, "w") as f:
        json.dump(STATE, f)


class Control(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def do_GET(self):
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/ctl":
            with LOCK:
                for k in ("ready", "live", "listen"):
                    if k in q:
                        STATE[k] = int(q[k])
                if "delay_ready" in q:
                    STATE["delay_ready"] = float(q["delay_ready"])
                persist()
                log("CTL", set=q)
            set_listen(STATE["listen"] == 1)
        since = int(q.get("since", "0"))
        with LOCK:
            body = json.dumps({"state": STATE, "listening": SERVER is not None, "start": START, "now": time.time(),
                               "seq": SEQ, "events": [e for e in EVENTS if e["seq"] > since] if "since" in q else []
                               }).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def refused():
    """Count refused connections while the port is closed: the pod's own Tcp OutRsts counter."""
    def rsts():
        with open("/proc/net/snmp") as f:
            names, values = [line.split() for line in f if line.startswith("Tcp:")]
        return int(values[names.index("OutRsts")])
    last = rsts()
    while True:
        time.sleep(0.1)
        now = rsts()
        with LOCK:
            if now > last and SERVER is None:
                log("RST", n=now - last)
        last = now


def on_term(_sig, _frame):
    log("SIGTERM")
    os._exit(0)


signal.signal(signal.SIGTERM, on_term)
log("START", pid=os.getpid(), restored=RESTORED, state=dict(STATE), ready_after=READY_AFTER, open_after=OPEN_AFTER)
threading.Thread(target=refused, daemon=True).start()
if STATE["listen"] == 1:
    set_listen(True)
elif OPEN_AFTER and not RESTORED:
    def opener():
        time.sleep(max(0.0, START + OPEN_AFTER - time.time()))
        STATE["listen"] = 1
        persist()
        set_listen(True)
    threading.Thread(target=opener, daemon=True).start()
ThreadingHTTPServer(("", 9000), Control).serve_forever()
