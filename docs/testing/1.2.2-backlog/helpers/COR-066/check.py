#!/usr/bin/env python3
"""COR-066: drive the cluster and record what every machine does. `analyze.py` judges the record.

    check.py OUT_DIR

Runs on the machine that hosts the `live` cluster (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE),
with three machines m1, m2, m4, all controllers. Standard library and the SDK of this checkout.

Parts, in this order:
  seeds     COR066_SEEDS (default 1-100), COR066_PARALLEL at a time: random deploy, scale, update,
            restart, stop, start, remove and drain on one app per seed, until the seed did all
            eight and its app's containers were started COR066_STARTS (50) times
  live      a fixed 20-step sequence; every machine's labelled containers listed every 2 s
  idle      COR066_IDLE (60) seconds with no operation
  adoption  (beside the pass criteria, COR066_ADOPT=1) a container that names another allocation
            of a listed slot and generation, planted while the listed container is missing

Recorded: each machine's `docker events` (create, start, die, destroy of containers with
`nca.alloc`), every change of its own view (`observe.py`), and the moment its dockerd was asked
for each container start (dockerd's debug log, which is turned on for this). The admin API key is
read from the cluster's work directory and never written.
"""
import calendar
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 5))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))

import live  # noqa: E402
import nabedra_container_apps as nca  # noqa: E402

MACHINES = {"m1": "0000000000000001", "m2": "0000000000000002", "m4": "0000000000000004"}
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
COMMAND = ["sh", "-c", "trap 'exit 0' TERM; sleep 86400 & wait $!"]
KINDS = ["deploy", "scale", "update", "restart", "stop", "start", "remove", "drain"]
# The weights of the next operation, by the state the seed's app is in.
WEIGHTS = {
    "absent": {"deploy": 5, "drain": 0.3},
    "running": {"deploy": 0.5, "scale": 3, "update": 2, "restart": 2, "stop": 2.5, "remove": 1,
                "drain": 0.7},
    "stopped": {"start": 5, "scale": 0.5, "update": 0.5, "deploy": 0.3, "remove": 0.5, "drain": 0.3},
}
SETTLE_SHARE = 0.3          # of the operations, waited out; the others are followed at once
SETTLE_TIMEOUT = 120
MAX_OPS = 80
ANCHOR_SCALE = 12

# The live sequence: (operation, scale, waited out).
LIVE_STEPS = [
    ("deploy", 3, True), ("scale", 5, True), ("update", None, True), ("restart", None, True),
    ("stop", None, True), ("start", None, True), ("scale", 2, True), ("remove", None, True),
    ("deploy", 4, True), ("drain", None, True), ("update", None, False), ("scale", 6, False),
    ("deploy", None, True), ("restart", None, False), ("drain", None, True), ("remove", None, False),
    ("deploy", 4, False), ("stop", None, True), ("start", None, True), ("drain-complete", None, True),
]

lock = threading.Lock()
starts = {}                 # app -> start events seen
retries = []
out_dir = None


def now():
    return time.time()


def record(name, row):
    with lock:
        with open(os.path.join(out_dir, name), "a") as f:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")


def say(text):
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def client():
    return nca.Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=live.api_key())


def call(what, fn):
    """(True, result) or (False, error). `unavailable` and transport errors are retried for 30 s,
    each counted; an unknown outcome is never resent."""
    first = now()
    while True:
        try:
            return True, fn()
        except nca.UnknownOutcomeError as e:
            return False, e
        except (nca.UnavailableError, nca.TransportError) as e:
            if now() - first > 30:
                return False, e
            retries.append({"t": now(), "what": what, "error": f"{type(e).__name__}: {e}"[:200]})
            time.sleep(0.5)
        except nca.ContainerAppsError as e:
            return False, e


def app_spec(name, scale, version):
    return nca.App(name, image=IMAGE, command=COMMAND, port=None, reserved_cpu=0.01,
                   reserved_memory="16Mi", scale=scale, env={"V": str(version)})


# ---------------------------------------------------------------- observers

class Events:
    """`docker events` of one machine, from before the first deploy to the end."""

    def __init__(self, machine):
        self.machine = machine
        self.path = os.path.join(out_dir, f"events-{machine}.jsonl")
        self.proc = subprocess.Popen(
            ["docker", "exec", live.container(machine), "docker", "events", "--format", "{{json .}}",
             "--filter", "type=container", "--filter", "event=create", "--filter", "event=start",
             "--filter", "event=die", "--filter", "event=destroy"],
            stdout=subprocess.PIPE, text=True)
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        with open(self.path, "w", buffering=1) as out:
            for line in self.proc.stdout:
                e = json.loads(line)
                a = e["Actor"]["Attributes"]
                if "nca.alloc" not in a:
                    continue
                row = {"ns": e["timeNano"], "e": e["Action"], "id": e["Actor"]["ID"][:12],
                       "alloc": a.get("nca.alloc"), "gen": a.get("nca.generation"),
                       "at": a.get("nca.allocated_at"), "op": a.get("nca.op")}
                out.write(json.dumps(row, separators=(",", ":")) + "\n")
                if row["e"] == "start":
                    app = row["alloc"].split("/")[0]
                    with lock:
                        starts[app] = starts.get(app, 0) + 1

    def stop(self):
        self.proc.terminate()
        self.thread.join(timeout=10)


START_REQUEST = r"Calling POST (/v[0-9.]+)?/containers/[0-9a-f]+/start"


def log_start_requests():
    """dockerd logs every API call at debug level (turned on by a reload, which keeps the
    containers); journald is told to drop none of the lines."""
    for machine in MACHINES:
        live.mx(machine, "sh", "-c",
                "mkdir -p /etc/systemd/journald.conf.d && "
                "printf '[Journal]\\nRateLimitIntervalSec=0\\n' > /etc/systemd/journald.conf.d/cor066.conf && "
                "systemctl restart systemd-journald && "
                "sed -i 's/^{/{\\\"debug\\\": true, /' /etc/docker/daemon.json && systemctl reload docker")


class Requests:
    """The `POST /containers/{id}/start` calls of one machine's dockerd, with its time."""

    def __init__(self, machine):
        self.path = os.path.join(out_dir, f"requests-{machine}.jsonl")
        self.proc = subprocess.Popen(
            ["docker", "exec", live.container(machine), "sh", "-c",
             f"journalctl -u docker -f -n0 -o cat | grep --line-buffered -E '{START_REQUEST}'"],
            stdout=subprocess.PIPE, text=True)
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        with open(self.path, "w", buffering=1) as out:
            for line in self.proc.stdout:
                m = re.search(r'time="(\d+-\d+-\d+T\d+:\d+:\d+)(\.\d+)?Z".*containers/([0-9a-f]+)/start', line)
                if not m:
                    continue
                seconds = calendar.timegm(time.strptime(m[1], "%Y-%m-%dT%H:%M:%S"))
                out.write(json.dumps({"t": seconds + float(m[2] or 0), "id": m[3][:12]}) + "\n")

    def stop(self):
        self.proc.terminate()
        self.thread.join(timeout=10)


def docker_list(machine):
    fmt = ('{{.ID}} {{.State}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}} '
           '{{.Label "nca.allocated_at"}}')
    text = live.mx(machine, "docker", "ps", "-a", "--filter", "label=nca.alloc", "--format", fmt)
    return [line.split(" ") for line in text.splitlines()]


def api_keys(cluster, machine):
    ok, pods = call("machines.pods", lambda: cluster.machines.pods(MACHINES[machine]))
    if not ok:
        return None
    return [[p.id, p.app_id, p.slot, p.generation, p.state] for p in pods]


class Lister(threading.Thread):
    """Every machine's labelled containers every 2 s."""

    def __init__(self, machine):
        super().__init__(daemon=True)
        self.machine = machine
        self.done = threading.Event()
        self.step = 0
        self.start()

    def run(self):
        due = now()
        while not self.done.is_set():
            t0 = now()
            rows = docker_list(self.machine)
            t1 = now()
            record("listings.jsonl", {"m": self.machine, "step": self.step, "t0": t0, "t1": t1,
                                      "rows": rows})
            due += 2.0
            self.done.wait(max(0.0, due - now()))


class ApiLister(threading.Thread):
    """What the API lists for one machine, every second, as a second source beside its view."""

    def __init__(self, machine, done):
        super().__init__(daemon=True)
        self.machine, self.done = machine, done
        self.start()

    def run(self):
        cluster = client()
        while not self.done.is_set():
            t0 = now()
            pods = api_keys(cluster, self.machine)
            record("api.jsonl", {"m": self.machine, "t0": t0, "t1": now(), "pods": pods})
            self.done.wait(1.0)
        cluster.close()


# ---------------------------------------------------------------- drain

drain_lock = threading.Lock()
drain_on = None             # the machine whose drain was last started


def drain_state(cluster, machine):
    ok, status = call("drain_status", lambda: cluster.machines.drain_status(MACHINES[machine]))
    return status["state"] if ok else None


def anchor_pods(cluster, machine):
    ok, pods = call("machines.pods", lambda: cluster.machines.pods(MACHINES[machine]))
    return sum(1 for p in pods if p.app_id == "anchor" and p.state == "ready") if ok else 0


def post_drain(cluster, machine, timeout_ms):
    """`POST :drain` without waiting for its end (the SDK's `drain` waits)."""
    return call("drain", lambda: cluster._transport.request(
        "POST", f"/v3/machines/{MACHINES[machine]}:drain", {"timeout": timeout_ms},
        write="repeatable"))


def drain(cluster, rng):
    """Starts a drain that cannot finish (its timeout is under the two 10 s holds the machine's
    anchor pods need), or joins the one running. The machine is `active` again when it times out."""
    global drain_on
    with drain_lock:
        if drain_on and drain_state(cluster, drain_on) == "running":
            ok, answer = post_drain(cluster, drain_on, 10_000)
            return {"machine": drain_on, "mode": "joined", "ok": ok,
                    "answer": answer.get("state") if ok else str(answer)[:200]}
        candidates = [m for m in MACHINES if anchor_pods(cluster, m) >= 2]
        if not candidates:
            return {"machine": None, "mode": "skipped", "ok": True, "answer": "no machine with 2 anchor pods"}
        machine = rng.choice(candidates)
        timeout_ms = rng.randint(4_000, 16_000)
        ok, answer = post_drain(cluster, machine, timeout_ms)
        if ok:
            drain_on = machine
        return {"machine": machine, "mode": "started", "timeout_ms": timeout_ms, "ok": ok,
                "answer": answer.get("state") if ok else str(answer)[:200]}


def wait_drain_end(cluster, limit=60):
    end = now() + limit
    while now() < end:
        if not drain_on or drain_state(cluster, drain_on) != "running":
            break
        time.sleep(0.5)
    return drain_state(cluster, drain_on) if drain_on else "none"


# ---------------------------------------------------------------- one app

class App:
    """One app under random or listed operations; this process is its only writer."""

    def __init__(self, cluster, name):
        self.cluster, self.name = cluster, name
        self.state, self.scale, self.version = "absent", 0, 0

    def apply(self, op, scale, rng):
        c = self.cluster
        if op == "drain":
            return drain(c, rng)
        if op == "deploy":
            if self.state == "absent":
                self.scale, self.version = scale, self.version + 1
            fn = lambda: c.deploy(app_spec(self.name, self.scale, self.version))  # noqa: E731
        elif op == "scale":
            self.scale = scale
            fn = lambda: c.deploy(app_spec(self.name, self.scale, self.version))  # noqa: E731
        elif op == "update":
            self.version += 1
            fn = lambda: c.deploy(app_spec(self.name, self.scale, self.version))  # noqa: E731
        else:
            fn = lambda: getattr(c.apps, op)(self.name)  # noqa: E731
        ok, result = call(op, fn)
        if ok:
            if op == "deploy" and self.state == "absent":
                self.state = "running"
            elif op in ("stop", "start", "remove"):
                self.state = {"stop": "stopped", "start": "running", "remove": "absent"}[op]
        return {"ok": ok, "answer": None if ok else f"{type(result).__name__}: {result}"[:200]}

    def settled(self):
        if self.state == "absent":
            for machine in MACHINES:
                ok, pods = call("machines.pods", lambda: self.cluster.machines.pods(MACHINES[machine]))
                if not ok or any(p.app_id == self.name for p in pods):
                    return False
            return True
        ok, s = call("apps.status", lambda: self.cluster.apps.status(self.name))
        ok2, pods = call("apps.pods", lambda: self.cluster.apps.pods(self.name))
        if not (ok and ok2):
            return False
        if self.state == "stopped":
            return s.stopped and s.state == "stopped" and not pods
        return (not s.stopped and s.state == "ready" and s.desired_pods == self.scale
                and s.ready_pods == self.scale and s.running_pods == self.scale
                and s.pending_pods == 0 and len(pods) == self.scale
                and all(p.state == "ready" for p in pods))

    def wait_settled(self):
        end = now() + SETTLE_TIMEOUT
        while now() < end:
            if self.settled():
                return True
            time.sleep(0.5)
        return False


def choose(rng, state, done):
    weights = WEIGHTS[state]
    todo = [k for k in weights if k not in done]
    if todo and rng.random() < 0.7:
        return rng.choice(todo)
    return rng.choices(list(weights), list(weights.values()))[0]


def run_seed(seed, target):
    rng = random.Random(seed)
    cluster = client()
    app = App(cluster, f"s{seed}")
    done, ops, timeouts, began = set(), 0, 0, now()
    while ops < MAX_OPS and (len(done) < len(KINDS) or starts.get(app.name, 0) < target):
        op = choose(rng, app.state, done)
        scale = None
        if op == "deploy" and app.state == "absent":
            scale = rng.randint(2, 8)
        elif op == "scale":
            scale = rng.choice([n for n in range(1, 9) if n != app.scale])
        wait = rng.random() < SETTLE_SHARE
        pause = rng.uniform(0.2, 3.0)
        t0 = now()
        result = app.apply(op, scale, rng)
        t1 = now()
        settled = None
        if wait:
            settled = app.wait_settled()
            timeouts += not settled
        else:
            time.sleep(pause)
        record("ops.jsonl", {"seed": seed, "n": ops, "op": op, "scale": app.scale, "wait": wait,
                             "t0": t0, "t1": t1, "t2": now(), "settled": settled, **result})
        if result["ok"] and result.get("mode") != "skipped":
            done.add(op)
        ops += 1
    if app.state != "absent":
        app.apply("remove", None, rng)
    summary = {"seed": seed, "ops": ops, "kinds": sorted(done), "settle_timeouts": timeouts,
               "seconds": round(now() - began, 1), "starts_at_end": starts.get(app.name, 0)}
    record("seeds.jsonl", summary)
    say(f"seed {seed}: {ops} ops, {summary['starts_at_end']} starts, {summary['seconds']} s, "
        f"{len(done)}/8 kinds, {timeouts} settle timeouts")
    cluster.close()


# ---------------------------------------------------------------- parts

def load():
    with open("/proc/loadavg") as f:
        return f.read().split()[:3]


def mark(name, **extra):
    record("marks.jsonl", {"mark": name, "t": now(), "load": load(), **extra})
    say(f"== {name} (load {' '.join(load())})")


def deploy_anchor(cluster):
    anchor = App(cluster, "anchor")
    anchor.apply("deploy", ANCHOR_SCALE, random.Random(0))
    if not anchor.wait_settled():
        raise SystemExit("anchor did not settle")
    return anchor


def live_part(cluster):
    done = threading.Event()
    listers = [Lister(m) for m in MACHINES]
    api = [ApiLister(m, done) for m in MACHINES]
    time.sleep(2)
    app, rng = App(cluster, "live"), random.Random(20)
    for step, (op, scale, wait) in enumerate(LIVE_STEPS, 1):
        for lister in listers:
            lister.step = step
        t0 = now()
        if op == "drain-complete":
            machine = next(m for m in MACHINES if anchor_pods(cluster, m) >= 1)
            ok, _ = post_drain(cluster, machine, 600_000)
            end = now() + 300
            while now() < end and drain_state(cluster, machine) == "running":
                time.sleep(1)
            state = drain_state(cluster, machine)
            result = {"ok": ok and state == "completed", "machine": machine, "answer": state}
        else:
            result = app.apply(op, scale, rng)
        t1 = now()
        settled = None
        if wait:
            # A drain is waited to its end, so the next step begins on three active machines.
            if op == "drain":
                result["end"] = wait_drain_end(cluster)
            settled = app.wait_settled()
            time.sleep(4)
        else:
            time.sleep(1)
        record("live.jsonl", {"step": step, "op": op, "scale": app.scale, "wait": wait, "t0": t0,
                              "t1": t1, "t2": now(), "settled": settled, **result})
        say(f"live step {step} {op}: {result} settled={settled}")
    idle = float(os.environ.get("COR066_IDLE", "60"))
    for lister in listers:
        lister.step = "idle"
    time.sleep(3)
    before = {m: sorted(r[0] for r in docker_list(m)) for m in MACHINES}
    mark("idle-start")
    time.sleep(idle)
    mark("idle-end")
    after = {m: sorted(r[0] for r in docker_list(m)) for m in MACHINES}
    record("idle.jsonl", {"seconds": idle, "before": before, "after": after})
    done.set()
    for lister in listers:
        lister.done.set()
    for lister in listers + api:
        lister.join(timeout=30)


def adoption(cluster, machine):
    """The listed container of one anchor slot is taken away and a created container with the
    labels of an older allocation of that slot and generation is left in its place."""
    rows = [r for r in docker_list(machine) if r[2].startswith("anchor/") and r[1] == "running"]
    listed_id, _, alloc, generation, allocated_at = sorted(rows, key=lambda r: r[2])[0]
    other = str(int(allocated_at) - 1)
    name = f"cor066-stray-{machine}"
    live.mx(machine, "systemctl", "stop", "nca")
    live.mx(machine, "docker", "create", "--name", name, "--network", "nca",
            "--label", f"nca.alloc={alloc}", "--label", f"nca.generation={generation}",
            "--label", f"nca.allocated_at={other}", "--label", "nca.op=instance",
            IMAGE, "sleep", "600")
    stray = live.mx(machine, "docker", "inspect", "-f", "{{.Id}}", name).strip()[:12]
    live.mx(machine, "docker", "rm", "-f", listed_id)
    t0 = now()
    live.mx(machine, "systemctl", "start", "nca")

    def replaced():
        held = docker_list(machine)
        return (not any(r[0] == stray for r in held) and any(
            r[2:5] == [alloc, generation, allocated_at] and r[1] == "running" and r[0] != listed_id
            for r in held))

    try:
        live.wait_until("adoption", replaced, 90, every=1)
    except TimeoutError:
        pass
    time.sleep(10)
    held = docker_list(machine)
    record("adoption.jsonl", {
        "machine": machine, "alloc": alloc, "generation": generation, "listed_at": allocated_at,
        "stray_at": other, "listed_before": listed_id, "stray": stray, "t0": t0, "t1": now(),
        "of_slot_after": [r for r in held if r[2] == alloc]})


def main():
    global out_dir
    out_dir = os.path.abspath(sys.argv[1])
    os.makedirs(out_dir, exist_ok=True)
    first, last = os.environ.get("COR066_SEEDS", "1-100").split("-")
    seeds = list(range(int(first), int(last) + 1))
    parallel = int(os.environ.get("COR066_PARALLEL", "10"))
    target = int(os.environ.get("COR066_STARTS", "50"))
    stop_file = os.path.join(out_dir, "observe.stop")

    record("meta.json", {"seeds": seeds, "parallel": parallel, "starts_per_seed": target,
                         "machines": MACHINES, "live_steps": LIVE_STEPS})
    log_start_requests()
    events = [Events(m) for m in MACHINES] + [Requests(m) for m in MACHINES]
    observers = [subprocess.Popen(
        [sys.executable, os.path.join(HERE, "observe.py"), live.container(m),
         os.path.join(out_dir, f"views-{m}.jsonl"), stop_file]) for m in MACHINES]
    cluster = client()
    try:
        time.sleep(2)
        mark("seeds-start")
        deploy_anchor(cluster)
        with ThreadPoolExecutor(parallel) as pool:
            for f in [pool.submit(run_seed, s, target) for s in seeds]:
                f.result()
        state = wait_drain_end(cluster)
        mark("seeds-end", drain=state)
        time.sleep(5)
        mark("live-start")
        live_part(cluster)
        mark("live-end")
        if os.environ.get("COR066_ADOPT", "1") == "1":
            drained = [m for m in MACHINES if drain_state(cluster, m) == "completed"]
            mark("adoption-start", drained=drained)
            for machine in [m for m in MACHINES if m not in drained]:
                adoption(cluster, machine)
            mark("adoption-end")
        time.sleep(5)
        # What is there at the end, to compare with what the events add up to.
        record("final.jsonl", {m: docker_list(m) for m in MACHINES})
    finally:
        open(stop_file, "w").close()
        for o in observers:
            o.wait(timeout=30)
        for e in events:
            e.stop()
        record("retries.jsonl", {"retries": retries})
        os.remove(stop_file)


if __name__ == "__main__":
    main()
