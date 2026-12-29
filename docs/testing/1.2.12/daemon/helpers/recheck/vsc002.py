"""VSC-002 on a live cluster, whole. run.sh puts it beside check.py of 1.2.11 and runs it instead.

check.py shows everything but two sentences, which 1.2.11 showed with invented reports to the scaler, for which the
daemon's library has to be built. Here the cluster itself shows them, after check.py has ended:

  missing   Five requests hold three pods. The daemon of ingress m2 stops, so its reports end while its ingress still
            serves. The requests end more than 60 s later, when the last report of m2 is too old. The app keeps its
            three pods for a minute, and goes to one after m2 reports again, which is the control.
  larger    Two requests at target 2 need one pod. The same two using a whole pod's CPU need two by the CPU rule.
"""
import math
import subprocess
import sys
import threading
import time
import traceback

import check
from check import DOMAIN, FAILURES, IPS, PREFIX, elapsed, note
from nabedra_container_apps import App, Autoscale, Cluster, Metric, Route

STALE = 60  # seconds after which a report counts as missing (docs/api/v3.md, sleep and wake)
KEEP = 60   # seconds for which the count has to stay
SERVER = '''
import os, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Hold(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        end, work = time.monotonic() + float(self.headers.get("X-Hold", 0)), self.headers.get("X-Work")
        while time.monotonic() < end:
            if work:
                sum(range(20000))
            time.sleep(0.0005 if work else 0.05)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

ThreadingHTTPServer(("0.0.0.0", 8080), Hold).serve_forever()
'''
KEY = []


def cli(machine, *args, real=check.cli, **options):
    answer = real(machine, *args, **options)
    if args[0] == "setup":
        KEY.append(answer["api_key"])
    return answer


def on(machine, *command):
    done = subprocess.run(["docker", "exec", f"{PREFIX}-m{machine}", *command], capture_output=True, text=True, timeout=60)
    return done.stdout.strip()


def app(name, **more):
    return App(name, image=sys.argv[1], command=["python", "-u", "-c", SERVER], port=8080, health="/health",
               requires={"host": "m3"}, reserved_cpu=.25, reserved_memory="64Mi", stop_timeout="1s",
               routes=[Route(DOMAIN, path="/"+name, https=False)],
               scale=Autoscale(min=1, max=4, scale_up_cooldown="2s", scale_down_cooldown="25s",
                               rules=[Metric.cpu(target=70), Metric.requests(concurrent=2)]), **more)


class Held:
    """Requests that stay open, `count` for each ingress machine."""

    def __init__(self, name, count, seconds, work=False):
        self.rows, self.threads = [], []
        headers = {"Host": DOMAIN, "Connection": "close", "X-Hold": str(seconds), **({"X-Work": "1"} if work else {})}
        for source, n in count.items():
            for _ in range(n):
                self.threads.append(threading.Thread(target=self.one, args=(source, name, headers, seconds)))
        for thread in self.threads:
            thread.start()

    def one(self, source, name, headers, seconds):
        connection = check.http.client.HTTPConnection(IPS[source], 80, timeout=seconds+30)
        row = dict(source=source, sent=elapsed())
        try:
            connection.request("GET", f"/{name}/", headers=headers)
            row["status"] = connection.getresponse().status
        except (OSError, check.http.client.HTTPException) as exc:
            row["error"] = type(exc).__name__
        row["done"] = elapsed()
        self.rows.append(row)

    def open(self):
        return any(thread.is_alive() for thread in self.threads)

    def end(self):
        for thread in self.threads:
            thread.join()
        return min(row["done"] for row in self.rows), all(row.get("status") == 200 for row in self.rows)


def state(c, name):
    status, usage = c.apps.status(name), c.apps.metrics(name)
    return dict(t=elapsed(), desired=status.desired_pods, ready=status.ready_pods, cpu=usage.cpu_usage)


def reach(c, name, wanted, limit):
    """The first state with `wanted` desired and ready pods, else None."""
    end = elapsed()+limit
    while elapsed() < end:
        now = state(c, name)
        if now["desired"] == now["ready"] == wanted:
            return now
        time.sleep(.5)
    return None


def missing(c):
    c.deploy(app("held", max_cpu=1)).wait_ready(timeout=120)
    held = Held("held", {1: 3, 2: 2}, 130)
    grown = reach(c, "held", 3, 40)
    note("missing: five requests hold three pods", grown is not None, state=grown,
         leader=int(c.status().leader_id))
    on(2, "systemctl", "stop", "nca")
    stopped = elapsed()
    serving = on(2, "sh", "-c", "systemctl list-units --state=running --plain --no-legend 'nca-ingress*' | wc -l")
    note("missing: the daemon of m2 is down, its ingress is not",
         on(2, "systemctl", "is-active", "nca") == "inactive" and int(serving or 0) > 0, t_stopped=stopped)
    first, good = held.end()
    last = max(row["done"] for row in held.rows)
    note("missing: the five answers", good and first-stopped > STALE, rows=held.rows,
         report_age_at_the_first_end=round(first-stopped, 2))
    seen = []
    while elapsed() < last+KEEP:
        seen.append(state(c, "held"))
        time.sleep(1)
    cpu = [s["cpu"] for s in seen if s["cpu"] is not None]
    note("missing: three pods without the report", len(seen) > KEEP/3 and {s["desired"] for s in seen} == {3},
         samples=len(seen), seconds=round(seen[-1]["t"]-last, 2), desired=sorted({s["desired"] for s in seen}),
         most_cpu=max(cpu, default=None))
    on(2, "systemctl", "start", "nca")
    back = elapsed()
    shrunk = reach(c, "held", 1, 90)
    note("missing: one pod with the report back", shrunk is not None, after=shrunk and round(shrunk["t"]-back, 2))


def larger(c):
    c.deploy(app("hot", max_cpu=.5)).wait_ready(timeout=120)
    time.sleep(15)  # what its start used is not demand
    for work, wanted in ((False, 1), (True, 2)):
        held, seen = Held("hot", {1: 1, 2: 1}, 75, work), []
        while held.open():
            seen.append(state(c, "hot"))
            time.sleep(1)
        _, good = held.end()
        most = max(seen, key=lambda s: s["desired"])
        note("larger: two requests "+("that use the CPU" if work else "that wait"),
             good and most["desired"] == wanted, by_requests=math.ceil(2/2), desired=most["desired"], state=most,
             most_cpu=max((s["cpu"] for s in seen if s["cpu"] is not None), default=None), samples=len(seen))


def main():
    check.main()
    note("check.py is over", not FAILURES, failed=list(FAILURES))
    with Cluster("https://"+IPS[1]+":7400", api_key=KEY[0]) as c:
        for name in ("busy", "quiet"):
            c.apps.stop(name)
        missing(c)
        larger(c)


if __name__ == "__main__":
    check.cli = cli
    check.START_WALL = time.time()-elapsed()
    try:
        main()
    except Exception as exc:
        note("exception", False, error=type(exc).__name__, path=getattr(exc, "path", None),
             lines=[f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno}" for f in traceback.extract_tb(exc.__traceback__)][-4:])
    note("complete", not FAILURES, failed=list(FAILURES))
    sys.exit(bool(FAILURES))
