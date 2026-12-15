"""Health test app for COR-055 and COR-056 (standard library only).

Serves PORT (default 8080).

  GET /health?probe=ready|live   answers 200, or what the flags below say; every request is logged on arrival
  GET /ctl?live=500&for=15       answer 500 to `probe=live` for 15 s (for=forever: until cleared)
  GET /ctl?live_delay=3&for=40   hold each `probe=live` answer for 3 s before sending it
  GET /ctl?clear=1               clear all flags
  GET /info                      JSON: process start time, pid, flags

Environment (fixed at start, so a restarted process has the same settings):
  IGNORE_TERM=1     ignore SIGTERM (only SIGKILL ends the process)
  HEALTH_DELAY=40   every health request fails (503) until this many seconds after the process started
  NEVER_PASS=1      every health request fails (503)

Log lines on stdout, all with the app's own wall clock (epoch seconds, 3 decimals):
  START t=<epoch> pid=<pid> start_ticks=<field 22 of /proc/self/stat> host=<hostname> delay=<s> never=<0|1> ignore_term=<0|1>
  PROBE t=<arrival> q=<query string> status=<code> flag=<live flag or ->
  GONE t=<epoch> q=<query string> after=<s from arrival until the client hung up>   (only for a held answer)
  CTL t=<epoch> <what was set>
  SIGTERM t=<epoch> ignored=<0|1>
"""
import json
import os
import select
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

START = time.time()
PORT = int(os.environ.get("PORT", "8080"))
IGNORE_TERM = os.environ.get("IGNORE_TERM") == "1"
HEALTH_DELAY = float(os.environ.get("HEALTH_DELAY", "0"))
NEVER = os.environ.get("NEVER_PASS") == "1"
LOCK = threading.Lock()
FLAGS = {"live_status": None, "live_until": 0.0, "delay": 0.0, "delay_until": 0.0}


def out(line):
    with LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def ticks():
    with open("/proc/self/stat") as f:
        return f.read().rsplit(")", 1)[1].split()[19]  # field 22 (starttime)


def flag_live(now):
    if FLAGS["live_status"] is not None and now < FLAGS["live_until"]:
        return FLAGS["live_status"]
    return None


def flag_delay(now):
    return FLAGS["delay"] if FLAGS["delay"] and now < FLAGS["delay_until"] else 0.0


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *_a):
        pass

    def reply(self, code, body=b"ok\n", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        t = time.time()
        u = urlsplit(self.path)
        q = parse_qs(u.query)
        if u.path == "/health":
            self.health(t, u.query, q)
        elif u.path == "/ctl":
            self.ctl(t, q)
        elif u.path == "/info":
            now = time.time()
            self.reply(200, json.dumps({"start": START, "pid": os.getpid(), "start_ticks": ticks(), "now": now,
                                        "live_flag": flag_live(now), "delay": flag_delay(now)}).encode(), "application/json")
        else:
            self.reply(404, b"no\n")

    def health(self, t, query, q):
        probe = (q.get("probe") or [""])[0]
        gone = False
        flag = "-"
        if NEVER or t - START < HEALTH_DELAY:
            status = 503
        elif probe == "live" and flag_live(t) is not None:
            status, flag = flag_live(t), str(flag_live(t))
        else:
            status = 200
        d = flag_delay(t) if probe == "live" else 0.0
        if d:
            flag = "delay%s" % d
        # logged at once, before the answer is held or written, so the time is the request's arrival
        out("PROBE t=%.3f q=%s status=%d flag=%s" % (t, query, status, flag))
        if d:
            end = t + d
            while time.time() < end:  # stop waiting when the client hangs up
                r, _, _ = select.select([self.connection], [], [], 0.02)
                if r:
                    try:
                        if not self.connection.recv(1, socket.MSG_PEEK):
                            gone = True
                            break
                    except OSError:
                        gone = True
                        break
            if gone:
                out("GONE t=%.3f q=%s after=%.3f" % (time.time(), query, time.time() - t))
        if not gone:
            try:
                self.reply(status)
            except OSError:
                pass

    def ctl(self, t, q):
        one = lambda k: (q.get(k) or [None])[0]  # noqa: E731
        if one("clear"):
            FLAGS.update(live_status=None, live_until=0.0, delay=0.0, delay_until=0.0)
            out("CTL t=%.3f clear" % t)
        for key in ("live", "live_delay"):
            v = one(key)
            if v is None:
                continue
            secs = one("for") or "forever"
            until = float("inf") if secs == "forever" else t + float(secs)
            if key == "live":
                FLAGS.update(live_status=int(v), live_until=until)
            else:
                FLAGS.update(delay=float(v), delay_until=until)
            out("CTL t=%.3f %s=%s for=%s" % (t, key, v, secs))
        self.reply(200)


def on_term(_sig, _frm):
    out("SIGTERM t=%.3f ignored=%d" % (time.time(), IGNORE_TERM))
    if not IGNORE_TERM:
        os._exit(0)


signal.signal(signal.SIGTERM, on_term)
out("START t=%.3f pid=%d start_ticks=%s host=%s delay=%g never=%d ignore_term=%d" % (
    START, os.getpid(), ticks(), socket.gethostname(), HEALTH_DELAY, NEVER, IGNORE_TERM))
ThreadingHTTPServer(("", PORT), Handler).serve_forever()
