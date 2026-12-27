"""VZERO-003 against the SDK, real private DNS, TCP, HTTP ingress and Docker."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback

from nabedra_container_apps import App, Autoscale, Cluster, Route

HERE = Path(__file__).parent
IMAGE = sys.argv[1]
PREFIX = os.environ["LIVE_PREFIX"]
IPS = {n: f"{os.environ['LIVE_SUBNET_PREFIX']}.{10+n}" for n in range(1, 4)}
DOMAIN = "echo.vzero003.test"
SERVER = (HERE / "server.py").read_text()
CALLER = (HERE / "caller.py").read_text()
CLOCK = time.monotonic
START = CLOCK()
MACHINES = {}
FAILURES = []


def note(step, ok=True, **details):
    if not ok:
        FAILURES.append(step)
    print(json.dumps(dict(t=round(CLOCK()-START, 4), step=step, ok=bool(ok), **details),
                     separators=(",", ":")), flush=True)


def mx(machine, *args, data=""):
    p = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m{machine}", *args],
                       text=True, input=data, capture_output=True, timeout=180)
    if p.returncode:
        # Never log CLI input, output or exceptions containing credentials.
        raise RuntimeError(f"m{machine} {args[0]} returned {p.returncode}")
    return p.stdout


def cli(machine, *args, data=""):
    return json.loads(mx(machine, "nca", "--context", "local", "--json", *args, data=data) or "null")


def diagnostics(stage, c=None):
    """Capture only the local test policy and pod state, before cleanup changes either."""
    for machine in IPS:
        try:
            rules = mx(machine, "nft", "-n", "list", "table", "inet", "nca")
            lines = [line.strip() for line in rules.splitlines() if "comment" not in line]
            note("nft", stage=stage, host=machine, rules=lines)
        except Exception as e:
            note("nft unavailable", stage=stage, host=machine, error=type(e).__name__)
    if c is None:
        return
    for app in ("private", "steady", "allowed", "stranger", "stopped", "fixed", "routed"):
        try:
            s = c.apps.status(app)
            pods = [[p.id, p.state, p.ready, p.machine_id, p.addresses] for p in c.apps.pods(app)]
            note("status", stage=stage, app=app, state=s.state, stopped=s.stopped,
                 desired=s.desired_pods, pending=s.pending_pods, running=s.running_pods,
                 ready=s.ready_pods, pods=pods)
        except Exception as e:
            note("status unavailable", stage=stage, app=app, error=type(e).__name__)


def wait(test, seconds):
    end = CLOCK()+seconds
    while CLOCK() < end:
        if result := test():
            return result
        time.sleep(0.25)
    raise TimeoutError()


def setup():
    key = cli(1, "setup", "--name", "vzero003", "--advertise", IPS[1]+":7400")["api_key"]
    for n in (2, 3):
        token = cli(1, "machine", "invite")["value"]
        cli(n, "join", "--advertise", IPS[n]+":7400", data=token+"\n")
    endpoint = "https://"+IPS[1]+":7400"
    c = Cluster(endpoint, api_key=key)
    wait(lambda: c.status().voters_ready == 3, 180)
    for m in c.machines.list():
        n, = [i for i in IPS if m.address == IPS[i]+":7400"]
        MACHINES[n] = m.id
        c.machines.label(m.id, {"host": f"m{n}"})
    note("machines", len(MACHINES) == 3, ids=MACHINES)
    return c, Cluster(endpoint, api_key=key, timeout=3)


def service(name, minimum=0, fixed=False, route=False):
    policy = Autoscale(min=minimum, max=3, scale_down_cooldown="30s")
    return App(name, image=IMAGE, command=["python", "-u", "-c", SERVER],
               env={"SERVICE": name}, port=8080, health="/health",
               requires={"host": "m3"}, reserved_cpu=.25, reserved_memory="64Mi",
               scale=0 if fixed else policy, stop_timeout="1s",
               routes=[Route(DOMAIN, https=False)] if route else [])


def source(name, *grants):
    return App(name, image=IMAGE, command=["sleep", "1800"], port=None,
               requires={"host": "m2" if name == "allowed" else "m1"},
               connects_to=grants, reserved_cpu=.1, reserved_memory="64Mi", stop_timeout="1s")


def ready(c, app, host=3):
    pods = c.apps.pods(app)
    return (pods[0].id if len(pods) == 1 and pods[0].ready
            and pods[0].machine_id == MACHINES[host] else None)


def client(c, name="allowed"):
    host = 2 if name == "allowed" else 1
    pod = wait(lambda: ready(c, name, host), 45)
    address = next(p.addresses[0].split("/")[0] for p in c.apps.pods(name) if p.id == pod)
    rows = mx(host, "sh", "-ec", """for id in $(docker ps -q); do
        docker inspect -f '{{.Id}} {{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$id"
    done""")
    cid, = [row.split()[0] for row in rows.splitlines() if address in row.split()[1:]]
    note("caller", app=name, host=host, pod=pod, container=cid[:12], address=address)

    def invoke(mode, target):
        return json.loads(mx(host, "docker", "exec", "-i", cid, "python", "-", mode, target,
                             data=CALLER))
    return invoke


class Samples:
    """One independent SDK client. Record every pod ID, including pending pods."""
    def __init__(self, c):
        self.c = c
        self.rows = {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.sample)
        self.thread.start()

    def watch(self, app):
        self.rows[app] = []
        wait(lambda: self.rows[app], 5)

    def sample(self):
        while not self.stop.is_set():
            start = CLOCK()
            for app in list(self.rows):
                try:
                    pods = self.c.apps.pods(app)
                    self.rows[app].append((CLOCK(), [(p.id, p.ready) for p in pods]))
                except Exception as e:
                    note("sampling error", False, app=app, error=type(e).__name__)
            self.stop.wait(max(0, 0.8-(CLOCK()-start)))

    def window(self, app, start, end, predicate):
        rows = [(t, pods) for t, pods in self.rows[app] if start <= t <= end]
        times = [start, *(t for t, _ in rows), end]
        gap = max(b-a for a, b in zip(times, times[1:]))
        counts = sorted(set(len(pods) for _, pods in rows))
        ok = bool(rows) and gap <= 2 and all(predicate(pods) for _, pods in rows)
        note("samples", ok, app=app, start=round(start-START, 4), end=round(end-START, 4),
             duration=round(end-start, 4), counts=counts, samples=len(rows), gap=round(gap, 4))

    def finish(self, control):
        self.stop.set()
        self.thread.join()
        rows = self.rows["steady"]
        self.window("steady", rows[0][0], CLOCK(), lambda pods: pods == [(control, True)])
        for app, samples in self.rows.items():
            note("pod history", app=app,
                 rows=[[round(t-START, 4), pods] for t, pods in samples])


def sleeping(c, app, since):
    def quiet():
        if not c.apps.pods(app):
            s = c.apps.status(app)
            if (s.desired_pods == s.running_pods == s.ready_pods == 0
                    and "sleeping" in (s.message or "").lower()):
                return s
    try:
        status = wait(quiet, max(0, since+120-CLOCK()))
    except TimeoutError:
        s = c.apps.status(app)
        note("sleep timeout", False, app=app, desired=s.desired_pods, running=s.running_pods,
             ready=s.ready_pods, state=s.state)
        return False
    elapsed = CLOCK()-since
    note("sleep", 30 <= elapsed <= 120, app=app, seconds=round(elapsed, 4),
         count=0, message=status.message)
    return True


def grants(c, app, expected):
    incoming = sorted(g.id for g in c.apps.sources(app) if g.protocol == "tcp")
    note("grants", incoming == expected, app=app, sources=incoming)


def deny(c, samples, app, sender, target, label, cached=False):
    before = len(c.apps.pods(app))
    start = CLOCK()
    row, = sender("deny", target)
    time.sleep(15)
    after = len(c.apps.pods(app))
    samples.window(app, start, CLOCK(), lambda pods: not pods)
    denied = not 200 <= row.get("status", 0) < 300
    if cached:
        denied &= (row["connected"] is False and row.get("address") == target
                   and "error" in row and "status" not in row)
    note(label, denied and before == after == 0, target=target, before=before, after=after, probe=row)


def matches(row, app, path, query="", body=b""):
    echo = row.get("echo", {})
    return (row.get("status") == 200 and bool(echo.get("boot"))
            and echo == dict(app=app, boot=echo["boot"], seen=1, method="POST" if body else "GET",
                             path=path, query=query, header=f"ticket-{row['id']}", size=len(body),
                             digest=hashlib.sha256(body).hexdigest()))


def private(c, samples):
    start = CLOCK()
    c.deploy(service("private")).wait_ready(timeout=90)
    samples.watch("private")
    a = c.apps.get("private")
    pod = ready(c, "private")
    note("SDK private deployment", pod and a.port == 8080 and not a.routes
         and a.scale == service("private").scale, pod=pod, host=3, port=a.port,
         routes=len(a.routes), policy=a.scale.to_dict(), seconds=round(CLOCK()-start, 4))
    c.deploy(source("allowed", "private"), source("stranger")).wait_ready(timeout=90)
    allowed, stranger = client(c), client(c, "stranger")
    grants(c, "private", ["allowed"])
    if not sleeping(c, "private", start):
        return
    lookup = CLOCK()
    address = allowed("resolve", "private.internal")
    note("allowed lookup", address=address)
    deny(c, samples, "private", stranger, address, "ungranted address", cached=True)
    samples.window("private", lookup, CLOCK(), lambda pods: not pods)

    zero = not c.apps.pods("private")
    row, = allowed("post", "private.internal")
    pod = ready(c, "private")
    body = bytes(range(256))*4096
    note("one POST", zero and pod and row["seconds"] <= 30
         and matches(row, "private", "/upload/part%202", "seq=17&flag=yes&seq=21", body),
         pod=pod, host=3, zero=zero, expected_digest=hashlib.sha256(body).hexdigest(), reply=row)

    if pod:
        start = CLOCK()
        hold, = allowed("hold", "private.internal")
        end = CLOCK()
        samples.window("private", start, end, lambda pods: pods == [(pod, True)])
        note("held request", hold["seconds"] >= 60 and matches(hold, "private", "/hold")
             and hold["echo"]["boot"] == row.get("echo", {}).get("boot")
             and ready(c, "private") == pod, pod=pod, reply=hold)
        if not sleeping(c, "private", end):
            return
    else:
        note("hold requires awake pod", False)
        if c.apps.pods("private"):
            return

    zero = not c.apps.pods("private")
    start = CLOCK()
    rows = allowed("burst", "private.internal")
    end = CLOCK()
    pod = ready(c, "private")
    # Include the boundaries even for a cold start shorter than a sampling interval.
    time.sleep(max(0, 1-(CLOCK()-start)))
    samples.window("private", start, CLOCK(), lambda pods: len(pods) <= 1)
    elapsed = max(r["seconds"] + r["offset"] for r in rows)
    boots = {r.get("echo", {}).get("boot") for r in rows}
    note("burst", zero and pod and len(boots) == 1 and len(rows) == 20 and elapsed <= 30
         and all(r["id"] == i and matches(r, "private", "/burst", f"id={i}")
                 for i, r in enumerate(rows)), zero=zero, pod=pod, seconds=elapsed, replies=rows)

    c.deploy(source("allowed")).wait_ready(timeout=90)
    grants(c, "private", [])
    revoked = client(c)
    if sleeping(c, "private", end):
        deny(c, samples, "private", revoked, address, "removed grant", cached=True)


def disabled(c, samples):
    c.deploy(service("stopped"), service("fixed", fixed=True)).wait_ready(timeout=90)
    c.deploy(source("allowed", "stopped", "fixed")).wait_ready(timeout=90)
    sender = client(c)
    c.apps.stop("stopped")
    wait(lambda: not c.apps.pods("stopped"), 60)
    note("disabled declarations", c.apps.status("stopped").stopped and c.apps.get("fixed").scale == 0)
    for app in ("stopped", "fixed"):
        samples.watch(app)
        grants(c, app, ["allowed"])
        deny(c, samples, app, sender, app+".internal", app)


def routed(c, samples):
    start = CLOCK()
    c.deploy(service("routed", route=True)).wait_ready(timeout=90)
    samples.watch("routed")
    note("routed deployment", ready(c, "routed"))
    c.deploy(source("allowed", "routed")).wait_ready(timeout=90)
    sender = client(c)
    grants(c, "routed", ["allowed"])
    if not sleeping(c, "routed", start):
        return
    conn = http.client.HTTPConnection(IPS[1], 80, timeout=60)
    try:
        conn.request("GET", "/public", headers={"Host": DOMAIN, "X-Check": "ticket-0"})
        reply = conn.getresponse()
        row = dict(id=0, status=reply.status, echo=json.loads(reply.read()))
        end = CLOCK()
        note("public wake", matches(row, "routed", "/public"), reply=row)
    finally:
        conn.close()
    if sleeping(c, "routed", end):
        row, = sender("inside", "routed.internal")
        note("private wake with route", matches(row, "routed", "/inside"), reply=row)


def main():
    c, observer = setup()
    with c, observer:
        c.deploy(service("steady", minimum=1)).wait_ready(timeout=90)
        control = ready(c, "steady")
        note("min=1 control", control and c.apps.get("steady").scale.min == 1, pod=control)
        samples = Samples(observer)
        try:
            samples.watch("steady")
            for stage in (private, disabled, routed):
                previous = len(FAILURES)
                note("start", stage=stage.__name__)
                try:
                    stage(c, samples)
                except Exception as e:
                    note(stage.__name__, False, error=type(e).__name__,
                         lines=[f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == __file__])
                if len(FAILURES) > previous:
                    diagnostics(stage.__name__, c)
        finally:
            previous = len(FAILURES)
            samples.finish(control)
            if not control or len(FAILURES) > previous:
                diagnostics("control", c)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        note("fixture", False, error=type(e).__name__,
             lines=[f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == __file__])
        diagnostics("fixture")
    note("complete", not FAILURES, failed=list(FAILURES))
    sys.exit(bool(FAILURES))
