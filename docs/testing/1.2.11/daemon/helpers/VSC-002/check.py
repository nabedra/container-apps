"""VSC-002 public HTTP check. No simulated reports or direct calls to the scaler."""
import concurrent.futures
import http.client
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback

from nabedra_container_apps import App, Autoscale, Cluster, Metric, Route, ValidationError

PREFIX = os.environ["LIVE_PREFIX"]
IPS = {i: f"{os.environ['LIVE_SUBNET_PREFIX']}.{10+i}" for i in (1, 2, 3)}
DOMAIN = "scale.vsc002.test"
SERVER = Path(__file__).with_name("server.py").read_text()
START = time.monotonic()
FAILURES = []


def elapsed():
    return round(time.monotonic() - START, 5)


def note(step, ok=True, **details):
    if not ok:
        FAILURES.append(step)
    print(json.dumps(dict(t=elapsed(), step=step, ok=bool(ok), **details),
                     separators=(",", ":")), flush=True)


def cli(machine, *args, data=""):
    result = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m{machine}",
                             "nca", "--context", "local", "--json", *args],
                            input=data, text=True, capture_output=True, timeout=180)
    if result.returncode:
        raise RuntimeError("machine setup")
    return json.loads(result.stdout or "null")


def setup():
    key = cli(1, "setup", "--name", "vsc002", "--advertise", IPS[1]+":7400")["api_key"]
    for i, flags in ((2, ["--ingress"]), (3, [])):
        token = cli(1, "machine", "invite")["value"]
        cli(i, "join", "--advertise", IPS[i]+":7400", *flags, data=token+"\n")
    c = Cluster("https://"+IPS[1]+":7400", api_key=key)
    deadline = elapsed()+180
    while c.status().voters_ready != 3:
        if elapsed() > deadline:
            raise TimeoutError("voters")
        time.sleep(1)
    hosts = {m.address.split(":")[0]: m for m in c.machines.list()}
    ingress = [i for i, ip in IPS.items() if hosts[ip].ingress]
    c.machines.label(hosts[IPS[3]].id, {"host": "m3"})
    note("machines", ingress == [1, 2], addresses=IPS, ingress=ingress)
    return c


def app(name, minimum):
    return App(name, image=sys.argv[1], command=["python", "-u", "-c", SERVER],
               env={"SERVICE": name}, port=8080, health="/health", requires={"host": "m3"},
               reserved_cpu=.25, max_cpu=1, reserved_memory="64Mi", stop_timeout="1s",
               routes=[Route(DOMAIN, path="/"+name, https=False)],
               scale=Autoscale(min=minimum, max=6, scale_up_cooldown="2s",
                               scale_down_cooldown="25s",
                               rules=[Metric.cpu(target=70), Metric.requests(concurrent=2)]))


def invalid(c, service):
    # Bypass local SDK validation so the daemon itself must reject the duplicate.
    spec = service.to_dict()
    spec["scale"]["rules"].append({"type": "requests", "target": 2})
    body = dict(resources=[dict(kind="app", spec=spec)], refresh_images=False,
                dry_run=True, adopt=[])
    try:
        c._transport.request("POST", "/v3/deploy", body, write="repeatable")
    except ValidationError as exc:
        note("duplicate", exc.status in (400, 422) and "rules" in (exc.path or exc.message),
             status=exc.status, code=exc.code, path=exc.path, message=exc.message)
    else:
        note("duplicate", False)


def get(source, app_id, ticket=None, gate=None):
    headers = {"Host": DOMAIN, "Connection": "close"}
    if ticket:
        headers["X-Ticket"] = ticket
        gate.wait(10)
    conn = http.client.HTTPConnection(IPS[source], 80, timeout=90)
    row = dict(source=source, ticket=ticket, sent=elapsed())
    try:
        conn.request("GET", f"/{app_id}/echo", headers=headers)
        reply = conn.getresponse()
        row["status"] = reply.status
        if reply.status == 200:
            echo = json.loads(reply.read())
            row.update(app=echo["app"], received_ticket=echo["ticket"],
                       start=round(echo["start"]-START, 5), end=round(echo["end"]-START, 5))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        row["error"] = type(exc).__name__
    finally:
        conn.close()
    row["done"] = elapsed()
    return row


def sleep(c, step):
    deadline = elapsed()+120
    while True:
        s = c.apps.status("busy")
        count = [s.desired_pods, s.running_pods, s.ready_pods]
        note("idle poll", stage=step, busy=count)
        if count == [0, 0, 0] and not c.apps.pods("busy"):
            note(step, not s.stopped and "sleeping" in (s.message or "").lower(),
                 message=s.message, busy=count)
            return True
        if elapsed() > deadline:
            note(step, False)
            return False
        time.sleep(1)


def sample(c):
    start = elapsed()
    a = c.apps.status("busy")
    b = c.apps.status("quiet")
    usage = c.apps.metrics("busy")
    row = dict(start=start, end=elapsed(), desired=a.desired_pods, ready=a.ready_pods,
               quiet=[b.desired_pods, b.running_pods, b.ready_pods],
               cpu=usage.cpu_usage, measured=usage.timestamp.timestamp()-START_WALL)
    note("sample", **row)
    return row


def burst(c):
    sources = [1, 1, 1, 2, 2]
    gate = threading.Barrier(len(sources))
    samples = [sample(c)]
    with concurrent.futures.ThreadPoolExecutor(len(sources)) as pool:
        calls = [pool.submit(get, i, "busy", str(n), gate) for n, i in enumerate(sources)]
        while not all(f.done() for f in calls):
            samples.append(sample(c))
            time.sleep(.8)
        replies = [f.result() for f in calls]
    samples.append(sample(c))
    ok = all(r.get("status") == 200 and r.get("app") == "busy"
             and r.get("received_ticket") == r["ticket"] for r in replies)
    note("responses", ok, rows=replies)
    if not ok:
        return
    start, end = max(r["start"] for r in replies), min(r["end"] for r in replies)
    held = [s for s in samples if start <= s["start"] and s["end"] <= end]
    note("overlap", end > start and held, seconds=round(end-start, 5), samples=len(held))
    desired = math.ceil(len(replies)/2)
    single = {i: math.ceil(sum(r["source"] == i for r in replies)/2) for i in (1, 2)}
    note("single source control", max(single.values()) < desired, single=single, both=desired)
    peak = [s for s in held if s["desired"] == desired and s["cpu"] is not None
            and s["cpu"] < .7 and start <= s["measured"] <= end]
    note("wake and grow", samples[0]["desired"] == 0 and bool(peak)
         and all(s["desired"] <= desired for s in held), peak_samples=len(peak),
         first=peak[0] if peak else None, max_ready=max((s["ready"] for s in held), default=0))
    note("path isolation", all(s["quiet"] == [1, 1, 1] for s in samples),
         samples=len(samples))


def main():
    with setup() as c:
        busy, quiet = app("busy", 0), app("quiet", 1)
        c.deploy(busy, quiet).wait_ready(timeout=120)
        for service in (busy, quiet):
            declared = c.apps.get(service.id)
            note("policy", declared.scale == service.scale and declared.routes == service.routes,
                 app=service.id, route=declared.routes[0].id, scale=declared.scale.to_dict(),
                 max_cpu=declared.max_cpu)
        invalid(c, busy)
        if not sleep(c, "initial sleep"):
            return
        for source in (1, 2):
            probe = get(source, "quiet")
            note("sibling route", probe.get("app") == "quiet", reply=probe)
        burst(c)
        sleep(c, "shrink and sleep")
        s = c.apps.status("quiet")
        note("sibling after sleep", s.desired_pods == s.ready_pods == 1,
             desired=s.desired_pods, ready=s.ready_pods)


if __name__ == "__main__":
    START_WALL = time.time() - elapsed()
    try:
        main()
    except Exception as exc:
        note("exception", False, error=type(exc).__name__, path=getattr(exc, "path", None),
             lines=[f.lineno for f in traceback.extract_tb(exc.__traceback__) if f.filename == __file__])
    note("complete", not FAILURES, failed=list(FAILURES))
    sys.exit(bool(FAILURES))
