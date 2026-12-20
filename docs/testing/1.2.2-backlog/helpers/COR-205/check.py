#!/usr/bin/env python3
"""COR-205 on a live cluster: runtime state (an app's stopped flag, a job's paused flag) is separate from the declaration.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh).

Reading of the record (fixed before the run, see evidence/COR-205.md):
  cron -> ``Job(schedule="1m")`` (an interval schedule, epoch grid: occurrences at every full minute of UTC);
  ``crons.resume`` -> ``cluster.jobs.resume``; a cron "run" -> a ``JobRun`` of ``cluster.jobs.runs.list(job_id)``;
  "redeploy" -> ``cluster.deploy`` of the same declaration (identical) or with one field changed;
  "pods running" -> containers of the app in ``docker ps -a`` of the four machines (sampler.sh) and ``AppStatus.running_pods``;
  "fake runtime start counters" -> ``create``/``start`` events of the machines' Docker (sampler.sh);
  "daemon timers shortened by configuration" -> none: the cron pass of the daemon is every 1 s by default
  (``NodeConfig::cron_interval``), the real clock is waited through.

Part A (apps ``a1`` scale 3 and ``a2`` scale 3, portless busybox workers that exit on SIGTERM):
  a1: stop; 3 identical redeploys; 1 redeploy with a changed ``env``; start.
  a2 (spec sentence "a fixed scale changes only by deploying a new value", not in the pass criteria): stop, redeploy with
  ``scale=2``, start.
Part B (job ``c1``, ``schedule="1m"``, run after part A: a job deploy moves the cluster revision that part A compares): deploy, ``jobs.pause`` at once; an identical
redeploy before the first occurrence; a redeploy with ``timeout`` changed ("1h" -> "30m") before the second; three
occurrences (B1, B2, B3) pass with no run; ``jobs.resume`` between B3 and B4; the next occurrence is B4.

Each redeploy, the pause and the resume go through a controller picked by the seed (m1, m2 or m4); every read of the
poller goes round the three controllers. Seed: ``COR205_SEED`` or the second argument of run.sh, else drawn and printed.

Usage: check.py OUT_DIR      (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Writes OUT_DIR/results.json and OUT_DIR/raw/*.log.gz, prints one CHECK line per judged fact. Exit status 1 when a required
check fails. The admin key is read by live.py and never printed.
"""
import concurrent.futures
import gzip
import json
import os
import random
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Job  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m4"]
REG = f"{live.SUBNET}.29:5000"
IMG = f"{REG}/live/busybox:stable"
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
GONE_WITHIN = 30.0
READY_WITHIN = 120.0
HOLD_AFTER_ENV = 30.0  # a1 stays stopped this long after the changed redeploy
SEED = int(os.environ.get("COR205_SEED") or random.SystemRandom().randrange(1, 10**9))
RESULTS = {"checks": [], "timeline": [], "cases": {}}
T0 = time.monotonic()
LOCK = threading.Lock()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def jdefault(v):
    return str(v)


def save():
    with LOCK, open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=jdefault)


def check(name, ok, required=True, **data):
    with LOCK:
        RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
        print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=jdefault), flush=True)


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def note(name, **data):
    with LOCK:
        RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": loadavg(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:500]}")


def sh(*cmd, input=None, timeout=120):
    r = subprocess.run(list(cmd), capture_output=True, text=True, input=input, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


# ------------------------------------------------------------------------------ API clients

KEY = None
CLIENTS = {}


def client(m):
    k = (threading.get_ident(), m)
    if k not in CLIENTS:
        CLIENTS[k] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="20s")
    return CLIENTS[k]


def nca(m, *args):
    r = subprocess.run(["docker", "exec", live.container(m), "nca", *args], capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout, r.stderr


def events_after(cursor):
    out = []
    while True:
        rc, so, se = nca("m1", "--json", "events", "--cursor", str(cursor), "--limit", "500")
        if rc:
            raise RuntimeError(f"nca events: {se[-200:]}")
        items = json.loads(so)["items"]
        out += items
        if len(items) < 500:
            return out
        cursor = items[-1]["id"]


def event_head():
    ev = events_after(0)
    return ev[-1]["id"] if ev else 0


# ------------------------------------------------------------------------------ the machines' own Docker

def parallel(fn, items):
    with concurrent.futures.ThreadPoolExecutor(len(items)) as ex:
        return dict(zip(items, ex.map(fn, items)))


def inspect_machine(m):
    script = ("ids=$(docker ps -a -q --no-trunc); [ -z \"$ids\" ] || docker inspect --format "
              "'{{.Id}}|{{index .Config.Labels \"nca.alloc\"}}|{{.State.Status}}|{{.State.StartedAt}}|{{.Name}}|{{json .Config.Env}}' $ids")
    rows = []
    for line in live.mx(m, "sh", "-c", script).splitlines():
        cid, alloc, state, started, name, env = line.split("|", 5)
        alloc = "" if alloc == "<no value>" else alloc
        rows.append({"id": cid, "app": alloc.split("/")[0] if alloc else None, "alloc": alloc, "state": state,
                     "started_at": started, "name": name, "env": json.loads(env) or []})
    return sorted(rows, key=lambda r: r["id"])


def containers_of(app):
    """Containers of ``app`` in every state on the four machines: {machine: [row]}."""
    snap = parallel(inspect_machine, MACHINES)
    return {m: [r for r in rows if r["app"] == app] for m, rows in snap.items()}


def total(per_machine, states=None):
    return sum(1 for rows in per_machine.values() for r in rows if states is None or r["state"] in states)


def parse_ps(text):
    """The complete samples of a sampler log: [(start, end, [(container id, state, app or None)])]."""
    blocks, rows = [], {}
    for line in text.splitlines():
        parts = line.split(" ", 3)
        if len(parts) < 3:
            continue
        t = parts[0]
        if parts[1] == "END":
            try:
                blocks.append((float(t), float(parts[2]), rows.pop(t, [])))
            except ValueError:
                pass
            continue
        alloc = parts[3].strip() if len(parts) > 3 else ""
        rows.setdefault(t, []).append((parts[1], parts[2], alloc.split("/")[0] if alloc else None))
    return sorted(blocks)


def parse_events(text):
    out = []
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("Type") != "container":
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        alloc = a.get("nca.alloc", "")
        out.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "id": e["Actor"]["ID"],
                    "app": alloc.split("/")[0] if alloc else None, "alloc": alloc, "name": a.get("name", ""), "image": a.get("image", "")})
    return sorted(out, key=lambda x: x["t"])


def start_samplers():
    src = open(os.path.join(HERE, "sampler.sh")).read()
    for m in MACHINES:
        live.mx(m, "sh", "-c", "cat > /tmp/c205-sampler.sh", input=src)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/tmp/c205-sampler.sh"], check=True)


def stop_samplers():
    for m in MACHINES:
        live.mx(m, "sh", "-c", "kill $(cat /tmp/c205.pid) $(cat /tmp/c205-ev.pid)", check=False)


def fetch_raw():
    ps = parallel(lambda m: live.mx(m, "cat", "/tmp/c205-ps.log", timeout=60), MACHINES)
    ev = parallel(lambda m: live.mx(m, "cat", "/tmp/c205-events.log", timeout=60), MACHINES)
    return ps, ev


def listed_between(ps_logs, app, ta, tb):
    """Samples that START in [ta, tb] and list a container of ``app``: [(machine, start after ta, [container ids])]."""
    out = []
    for m, text in ps_logs.items():
        for s, e, rows in parse_ps(text):
            if ta <= s <= tb:
                ids = [r[0][:12] for r in rows if r[2] == app]
                if ids:
                    out.append((m, round(s - ta, 2), ids))
    return out


def sample_counts(ps_logs, ta, tb):
    return {m: sum(1 for s, e, rows in parse_ps(text) if ta <= s <= tb) for m, text in ps_logs.items()}


def events_between(ev_logs, ta, tb, app=None, actions=("create", "start", "restart")):
    out = []
    for m, text in ev_logs.items():
        for e in parse_events(text):
            if ta <= e["t"] <= tb and e["action"] in actions and (app is None or e["app"] == app):
                out.append({"machine": m, "after_ta": round(e["t"] - ta, 2), "action": e["action"], "app": e["app"], "name": e["name"], "alloc": e["alloc"]})
    return out


# ------------------------------------------------------------------------------ what the API says

def status_row(st):
    return {"stopped": st.stopped, "running_pods": st.running_pods, "desired_pods": st.desired_pods, "ready_pods": st.ready_pods,
            "pending_pods": st.pending_pods, "generation": st.generation, "revision": st.revision, "state": st.state}


def app_view(m, app):
    """What controller ``m`` says of ``app``: status row, number of listed pods, cluster revision, history length."""
    c = client(m)
    st = c.apps.status(app)
    return {"via": m, **status_row(st), "listed_pods": len(c.apps.pods(app)), "cluster_revision": c.status().revision,
            "history": len(c.apps.history(app))}


def views(app):
    return {m: app_view(m, app) for m in CONTROLLERS}


def spec_of(app):
    return client("m1").apps.get(app).to_dict()


class Poller(threading.Thread):
    """Reads ``apps.status`` of one app every second, round the three controllers; keeps every answer with its times."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.samples, self.halt = app, [], threading.Event()

    def run(self):
        i = 0
        while not self.halt.is_set():
            t = time.time()
            m = CONTROLLERS[i % 3]
            i += 1
            rec = {"t0": t, "via": m}
            try:
                c = client(m)
                rec.update(status=status_row(c.apps.status(self.app)), pods=len(c.apps.pods(self.app)))
            except Exception as e:  # noqa: BLE001
                rec["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            rec["t1"] = time.time()
            self.samples.append(rec)
            self.halt.wait(max(0.05, 1.0 - (time.time() - t)))


# ------------------------------------------------------------------------------ part A: the app

def make_app(app, scale, env=None):
    return App(app, image=IMG, port=None, command=["sh", "-c", LOOP], reserved_cpu=0.1, reserved_memory="32Mi", scale=scale,
               env=env or {})


def wait_ready(app, n, timeout):
    t = time.monotonic()
    c = client("m1")
    while time.monotonic() - t < timeout:
        try:
            st = c.apps.status(app)
            pods = c.apps.pods(app)
            if st.ready_pods == n and len(pods) == n and all(p.ready and p.state == "ready" for p in pods):
                return round(time.monotonic() - t, 2)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    return None


def wait_gone(app, timeout):
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        if total(containers_of(app)) == 0:
            return round(time.monotonic() - t, 2)
        time.sleep(0.5)
    return None


def redeploy(rng, spec, label, case, expect_action):
    """Deploy ``spec`` through a seeded controller; record the receipt and return it."""
    m = rng.choice(CONTROLLERS)
    t = time.time()
    d = client(m).deploy(spec)
    row = {"label": label, "via": m, "at": round(t, 3), "action": d.action, "revision": d.revision, "deployment": d.id,
           "changes": [str(x) for x in d.changes][:3]}
    case.setdefault("redeploys", []).append(row)
    check(f"{case['app']}: {label} through {m} answers action {expect_action!r}", d.action == expect_action, receipt=row)
    return d, row


def part_a(rng, ps_holder):
    """a1 (the criteria) and a2 (the spec sentence on scale). Returns the case dicts."""
    case = {"app": "a1", "scale": 3, "seed": SEED}
    RESULTS["cases"]["a1"] = case
    app = "a1"
    base_spec = lambda: make_app(app, 3)  # noqa: E731
    ready_s = wait_ready(app, 3, 180)
    check("a1: 3 pods ready before the stop", ready_s is not None, ready_after_s=ready_s)
    time.sleep(5)
    cont0 = containers_of(app)
    case["containers_before"] = {m: [r["name"] for r in rows] for m, rows in cont0.items()}
    check("a1: 3 containers of a1 run before the stop", total(cont0, ("running",)) == 3, per_machine={m: len(rows) for m, rows in cont0.items()})
    spec0 = spec_of(app)
    ev0 = event_head()

    # ---- stop
    poller = Poller(app)
    poller.start()
    t_stop = time.time()
    client(rng.choice(CONTROLLERS)).apps.stop(app)
    case["t_stop"] = t_stop
    note("a1 stop called", load=loadavg())
    gone_s = wait_gone(app, GONE_WITHIN + 5)
    t_gone = time.time()
    case["gone_after_stop_s"] = gone_s
    check(f"a1: within {GONE_WITHIN:.0f} s of the stop no machine lists a container of a1 in any state", gone_s is not None and gone_s <= GONE_WITHIN,
          gone_after_s=gone_s)
    time.sleep(3)
    base = views(app)
    case["views_after_stop"] = base
    b = next(iter(base.values()))
    check("a1: after the stop every controller reads stopped true, running_pods 0, desired_pods 3",
          all(v["stopped"] is True and v["running_pods"] == 0 and v["desired_pods"] == 3 for v in base.values()), views=base)
    check("a1: all three controllers read the same revision, generation and history after the stop",
          len({(v["revision"], v["generation"], v["cluster_revision"], v["history"]) for v in base.values()}) == 1, views=base)
    case["base"] = {k: b[k] for k in ("revision", "generation", "cluster_revision", "history", "desired_pods")}
    declared_stopped = spec_of(app)
    check("a1: the declaration read after the stop equals the declaration before it", declared_stopped == spec0)

    # ---- 3 identical redeploys
    for i in range(1, 4):
        time.sleep(rng.uniform(2, 6))
        d, row = redeploy(rng, base_spec(), f"identical redeploy {i}", case, "unchanged")
        check(f"a1: identical redeploy {i} keeps the cluster revision ({case['base']['cluster_revision']})", d.revision == case["base"]["cluster_revision"], receipt_revision=d.revision)
        time.sleep(4)
        v = views(app)
        row["views_after"] = v
        check(f"a1: after identical redeploy {i} every controller reads stopped true, running_pods 0, same revision, generation, history",
              all(x["stopped"] is True and x["running_pods"] == 0 and x["revision"] == case["base"]["revision"] and x["generation"] == case["base"]["generation"]
                  and x["cluster_revision"] == case["base"]["cluster_revision"] and x["history"] == case["base"]["history"] for x in v.values()), views=v)
        c = containers_of(app)
        row["containers"] = total(c)
        check(f"a1: after identical redeploy {i} no container of a1 exists on any machine", total(c) == 0, count=total(c))
        check(f"a1: after identical redeploy {i} the declaration equals the one before the stop", spec_of(app) == spec0)

    # ---- redeploy with a changed env
    time.sleep(rng.uniform(2, 6))
    t_env = time.time()
    d, row = redeploy(rng, make_app(app, 3, env={"V": "2"}), "redeploy with env V=2", case, "updated")
    check("a1: the redeploy with a changed env moves the cluster revision by exactly 1", d.revision == case["base"]["cluster_revision"] + 1,
          before=case["base"]["cluster_revision"], after=d.revision)
    time.sleep(4)
    v = views(app)
    row["views_after"] = v
    case["views_after_env"] = v
    check("a1: after the changed-env redeploy every controller reads stopped true, running_pods 0, ready_pods 0, desired_pods 3, listed pods 0",
          all(x["stopped"] is True and x["running_pods"] == 0 and x["ready_pods"] == 0 and x["desired_pods"] == 3 and x["listed_pods"] == 0 for x in v.values()), views=v)
    check("a1: after the changed-env redeploy the app revision is not the one before and equals on every controller",
          len({x["revision"] for x in v.values()}) == 1 and next(iter(v.values()))["revision"] != case["base"]["revision"],
          before=case["base"]["revision"], after=sorted({x["revision"] for x in v.values()}))
    check("a1: the declaration now carries env V=2 and the same scale", spec_of(app).get("env") == {"V": "2"} and spec_of(app).get("scale") == 3, env=spec_of(app).get("env"))
    note("a1 holding after the env redeploy", seconds=HOLD_AFTER_ENV)
    time.sleep(HOLD_AFTER_ENV)
    c = containers_of(app)
    check(f"a1: {HOLD_AFTER_ENV:.0f} s after the changed-env redeploy no container of a1 exists", total(c) == 0, count=total(c))
    v = views(app)
    check("a1: and every controller still reads stopped true, running_pods 0", all(x["stopped"] is True and x["running_pods"] == 0 for x in v.values()), views=v)
    ev_hold = [e for e in events_after(ev0)]
    case["events_between_stop_and_start"] = sorted({e["type"] for e in ev_hold if e.get("app_id") == app})
    bad_ev = [(e["id"], e["type"]) for e in ev_hold if e["type"] in ("pod.scheduled", "pod.started", "pod.ready", "app.ready") and e.get("app_id") == app]
    check("a1: the event log holds no pod.scheduled, pod.started, pod.ready or app.ready of a1 between the stop and the start", not bad_ev, events=bad_ev[:6])

    # ---- start
    t_start = time.time()
    case["t_start"] = t_start
    client(rng.choice(CONTROLLERS)).apps.start(app)
    note("a1 start called", load=loadavg())
    ready_s = wait_ready(app, 3, READY_WITHIN)
    case["ready_after_start_s"] = ready_s
    check(f"a1: apps.start gives 3 ready pods within {READY_WITHIN:.0f} s", ready_s is not None, ready_after_s=ready_s)
    time.sleep(3)
    st = client("m1").apps.status(app)
    c = containers_of(app)
    envs = [r["env"] for rows in c.values() for r in rows]
    check("a1: after the start status says stopped false, desired_pods 3, ready_pods 3, running_pods 3 and 3 containers run",
          st.stopped is False and st.desired_pods == 3 and st.ready_pods == 3 and st.running_pods == 3 and total(c, ("running",)) == 3 and total(c) == 3,
          status=status_row(st), containers=total(c))
    check("a1: the 3 containers started by apps.start carry the changed env V=2", len(envs) == 3 and all("V=2" in e for e in envs))
    poller.halt.set()
    case["t_end"] = time.time()
    case["poller"] = poller.samples
    ps_holder["a1_window"] = (t_stop, t_gone, t_env, t_start)
    ps_holder["a1_poller"] = poller.samples

    # ---- a2: the declared scale changes only by deploying a new value
    case2 = {"app": "a2", "scale": 3}
    RESULTS["cases"]["a2"] = case2
    app = "a2"
    ready_s = wait_ready(app, 3, 120)
    check("a2: 3 pods ready before the stop", ready_s is not None, required=False, ready_after_s=ready_s)
    client("m1").apps.stop(app)
    gone = wait_gone(app, GONE_WITHIN + 5)
    time.sleep(2)
    d, row = redeploy(rng, make_app(app, 2), "redeploy with scale 2", case2, "updated")
    time.sleep(4)
    v = views(app)
    case2["views_after_scale"] = v
    check("a2: after a redeploy with scale 2 the app is still stopped, 0 pods run, desired_pods is 2", gone is not None and
          all(x["stopped"] is True and x["running_pods"] == 0 and x["desired_pods"] == 2 for x in v.values()) and total(containers_of(app)) == 0,
          required=False, views=v)
    client("m1").apps.start(app)
    ready_s = wait_ready(app, 2, READY_WITHIN)
    time.sleep(3)
    check("a2: apps.start gives exactly 2 ready pods and 2 containers (the declared scale 2, not 3)", ready_s is not None and total(containers_of(app), ("running",)) == 2
          and total(containers_of(app)) == 2, required=False, ready_after_s=ready_s)
    save()


# ------------------------------------------------------------------------------ part B: the job

def make_job(timeout):
    return Job("c1", image=IMG, command=["sh", "-c", "echo tick"], reserved_cpu=0.1, reserved_memory="32Mi", schedule="1m", timeout=timeout)


class RunPoller(threading.Thread):
    """Lists the runs of ``c1`` every second, round the three controllers."""

    def __init__(self):
        super().__init__(daemon=True)
        self.samples, self.halt = [], threading.Event()

    def run(self):
        i = 0
        while not self.halt.is_set():
            t = time.time()
            m = CONTROLLERS[i % 3]
            i += 1
            rec = {"t0": t, "via": m}
            try:
                runs = client(m).jobs.runs.list("c1")
                rec["runs"] = [(r.id, r.scheduled_at.timestamp() if r.scheduled_at else None, r.state) for r in runs]
            except Exception as e:  # noqa: BLE001
                rec["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            rec["t1"] = time.time()
            self.samples.append(rec)
            self.halt.wait(max(0.05, 1.0 - (time.time() - t)))


def sleep_until(t):
    d = t - time.time()
    if d > 0:
        time.sleep(d)


def job_view(m):
    j = client(m).jobs.get("c1")
    return {"via": m, "paused": j.paused, "version": j.version, "incarnation": j.incarnation, "timeout": j.to_dict().get("timeout"),
            "schedule": j.to_dict().get("schedule")}


def part_b(rng):
    case = {"job": "c1", "seed": SEED}
    RESULTS["cases"]["c1"] = case
    # Start the deploy 3 to 6 s after a full minute, so that no occurrence is near the deploy.
    now = time.time()
    sleep_until((int(now // 60) + 1) * 60 + rng.uniform(3, 6))
    ev0 = event_head()
    t_dep = time.time()
    b0 = int(t_dep // 60) * 60
    B = [b0 + 60 * k for k in range(0, 6)]
    case["occurrences"] = B
    rp = RunPoller()
    rp.start()
    m = rng.choice(CONTROLLERS)
    d = client(m).deploy(make_job("1h"))
    case["deploy"] = {"via": m, "action": d.action, "revision": d.revision, "at": t_dep}
    check("c1: the deploy of the job creates it", d.action == "created", receipt=case["deploy"])
    m = rng.choice(CONTROLLERS)
    t_pause = time.time()
    client(m).jobs.pause("c1")
    case["pause"] = {"via": m, "at": t_pause, "after_B0_s": round(t_pause - b0, 2)}
    v0 = {x: job_view(x) for x in CONTROLLERS}
    case["views_after_pause"] = v0
    check("c1: after jobs.pause every controller reads paused true", all(x["paused"] is True for x in v0.values()), views=v0)
    check("c1: the pause was made before the first occurrence B1", t_pause < B[1] - 20, after_B0_s=round(t_pause - b0, 2))
    note("c1 paused", after_B0_s=round(t_pause - b0, 2), schedule=v0["m1"]["schedule"], b1=B[1])

    # identical redeploy between B0 and B1
    sleep_until(b0 + 20 + rng.uniform(0, 10))
    m = rng.choice(CONTROLLERS)
    t = time.time()
    d = client(m).deploy(make_job("1h"))
    row = {"via": m, "at": t, "after_B0_s": round(t - b0, 2), "action": d.action, "revision": d.revision}
    case["identical_redeploy"] = row
    check("c1: the identical redeploy answers action 'unchanged'", d.action == "unchanged", receipt=row)
    check("c1: the identical redeploy comes before B1", t < B[1], after_B0_s=row["after_B0_s"])
    v1 = {x: job_view(x) for x in CONTROLLERS}
    case["views_after_identical"] = v1
    check("c1: after the identical redeploy every controller reads paused true and the same version as after the pause",
          all(x["paused"] is True and x["version"] == v0[k]["version"] for k, x in v1.items()), views=v1)

    # changed-timeout redeploy between B1 and B2
    sleep_until(B[1] + 20 + rng.uniform(0, 10))
    m = rng.choice(CONTROLLERS)
    t = time.time()
    d = client(m).deploy(make_job("30m"))
    row = {"via": m, "at": t, "after_B1_s": round(t - B[1], 2), "action": d.action, "revision": d.revision}
    case["timeout_redeploy"] = row
    check("c1: the redeploy with timeout 30m answers action 'updated'", d.action == "updated", receipt=row)
    check("c1: that redeploy comes after B1 and before B2", B[1] < t < B[2], after_B1_s=row["after_B1_s"])
    time.sleep(3)
    v2 = {x: job_view(x) for x in CONTROLLERS}
    case["views_after_timeout"] = v2
    check("c1: after the changed-timeout redeploy every controller reads paused true, timeout 1800000 ms and a newer version",
          all(x["paused"] is True and x["timeout"] == 1_800_000 and x["version"] > v1[k]["version"] for k, x in v2.items()), views=v2)

    # B2 and B3 pass
    sleep_until(B[3] + 10)
    runs_now = client("m1").jobs.runs.list("c1")
    v3 = {x: job_view(x) for x in CONTROLLERS}
    case["views_at_B3_plus_10"] = v3
    seen = [s for s in rp.samples if "runs" in s and s["t0"] >= t_pause]
    n_seen = sum(len(s["runs"]) for s in seen)
    case["polls_while_paused"] = len(seen)
    check("c1: no run exists at B3+10 s: the three occurrences B1, B2, B3 created none (every poll since the pause listed 0 runs)",
          not runs_now and n_seen == 0 and len(seen) >= 150, runs_now=len(runs_now), runs_in_polls=n_seen, polls=len(seen),
          errors=[s["error"] for s in rp.samples if "error" in s][:3])
    check("c1: the job is still paused at B3+10 s on every controller", all(x["paused"] is True for x in v3.values()), views=v3)
    ev = [e for e in events_after(ev0) if e["type"].startswith("job.") or e["type"].startswith("run.") or e.get("job_id") == "c1"]
    case["events_paused_window"] = [(e["id"], e["type"]) for e in ev]

    # resume between B3 and B4
    sleep_until(B[3] + 25 + rng.uniform(0, 10))
    m = rng.choice(CONTROLLERS)
    t_res = time.time()
    client(m).jobs.resume("c1")
    case["resume"] = {"via": m, "at": t_res, "after_B3_s": round(t_res - B[3], 2), "before_B4_s": round(B[4] - t_res, 2)}
    note("c1 resumed", **case["resume"])
    v4 = {x: job_view(x) for x in CONTROLLERS}
    check("c1: after jobs.resume every controller reads paused false", all(x["paused"] is False for x in v4.values()), views=v4)
    check("c1: the resume comes after B3 and before B4", B[3] < t_res < B[4] - 10, after_B3_s=case["resume"]["after_B3_s"])
    sleep_until(B[4] - 1.5)
    before = [s for s in rp.samples if "runs" in s and s["t0"] >= t_res and s["t1"] < B[4] - 0.5]
    check("c1: no run is created between the resume and B4 (no run replays an occurrence missed while paused)",
          all(not s["runs"] for s in before) and len(before) >= 20, polls=len(before), runs=sum(len(s["runs"]) for s in before))
    sleep_until(B[4] + 20)
    runs = client("m1").jobs.runs.list("c1")
    case["runs_at_B4_plus_20"] = [{"id": r.id, "scheduled_at": r.scheduled_at.timestamp() if r.scheduled_at else None, "state": r.state, "trigger": r.trigger,
                                   "created_at": r.created_at.timestamp()} for r in runs]
    first = next((s for s in rp.samples if "runs" in s and s["runs"]), None)
    case["first_run_seen_after_B4_s"] = None if first is None else round(first["t1"] - B[4], 2)
    check("c1: exactly one run exists at B4+20 s and its scheduled time is B4",
          len(runs) == 1 and runs[0].scheduled_at is not None and runs[0].scheduled_at.timestamp() == B[4], runs=case["runs_at_B4_plus_20"], B4=B[4])
    check("c1: the run was first seen in a poll that ended at or after B4 (not before)", first is not None and first["t1"] >= B[4],
          first_seen_after_B4_s=case["first_run_seen_after_B4_s"])
    check("c1: the run trigger is the schedule", len(runs) == 1 and runs[0].trigger == "schedule" or (len(runs) == 1 and "sched" in runs[0].trigger), required=False,
          trigger=[r.trigger for r in runs])
    rp.halt.set()
    case["run_polls"] = [(round(s["t0"], 2), s["via"], len(s.get("runs", [])), s.get("error")) for s in rp.samples][::5]
    case["ps_window"] = (t_pause, t_res, B[4])
    save()
    return case


# ------------------------------------------------------------------------------ main

def main():
    global KEY
    os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
    KEY = live.api_key()
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "load_start": open("/proc/loadavg").read().strip(),
                       "start_wall": time.time(), "seed": SEED, "image": IMG}
    print(f"seed {SEED}", flush=True)
    c = client("m1")
    st = c.status()
    RESULTS["meta"]["leader_id"] = st.leader_id
    RESULTS["meta"]["machines"] = [{"id": m.id, "role": m.role, "raft_role": m.raft_role} for m in c.machines.list()]
    note("cluster", leader=st.leader_id, revision=st.revision, voters=st.voter_ids)
    # the three declarations of a1, a2 and the sampler first, so that part A and B start together
    c.deploy(make_app("a1", 3), make_app("a2", 3))
    start_samplers()
    time.sleep(3)
    holder = {}
    errors = {}
    rng_a, rng_b = random.Random(SEED * 2 + 1), random.Random(SEED * 2 + 2)

    def guarded(name, fn, *args):
        try:
            return fn(*args)
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            errors[name] = f"{type(e).__name__}: {e}"
            check(f"part {name} ran to its end", False, error=errors[name])

    ta = threading.Thread(target=guarded, args=("A", part_a, rng_a, holder))
    tb = threading.Thread(target=guarded, args=("B", part_b, rng_b))
    ta.start()
    ta.join()  # one part after the other: a deploy of part B moves the cluster revision that part A compares
    tb.start()
    tb.join()

    ps, ev = fetch_raw()
    for m in MACHINES:
        for kind, text in (("ps", ps[m]), ("events", ev[m])):
            with gzip.open(os.path.join(OUT, "raw", f"{m}-{kind}.log.gz"), "wt") as f:
                f.write(text)
    stop_samplers()

    # ---- what the machines' Docker says (the "fake runtime counters")
    if "a1_window" in holder:
        t_stop, t_gone, t_env, t_start = holder["a1_window"]
        listed = listed_between(ps, "a1", t_gone + 1.7, t_start)
        creates = events_between(ev, t_stop, t_start, app="a1")
        counts = sample_counts(ps, t_gone + 1.7, t_start)
        RESULTS["cases"]["a1"]["docker"] = {"listed_while_stopped": listed[:10], "creates_while_stopped": creates[:10], "samples": counts,
                                            "window_s": [round(t_gone + 1.7 - t_stop, 1), round(t_start - t_stop, 1)]}
        check(f"a1: no sample of any machine's docker ps -a lists a container of a1 from {t_gone - t_stop + 1.7:.1f} s to {t_start - t_stop:.1f} s after the stop "
              f"({sum(counts.values())} samples)", not listed and min(counts.values()) >= 40, listed=listed[:5], samples=counts)
        check("a1: Docker logged no create, start or restart of a container of a1 between the stop call and the start call", not creates, events=creates[:5])
        t_stop_end = t_env
        envs = events_between(ev, t_env, t_start, app="a1")
        check("a1: Docker logged no create, start or restart of a container of a1 between the changed-env redeploy and the start call", not envs, events=envs[:5])
        polls = [s for s in holder["a1_poller"] if s["t0"] >= t_gone + 1.5]
        bad = [(round(s["t0"] - t_stop, 1), s.get("status") or s.get("error")) for s in polls
               if "status" not in s or s["status"]["stopped"] is not True or s["status"]["running_pods"] != 0 or s["status"]["ready_pods"] != 0 or s["pods"] != 0]
        RESULTS["cases"]["a1"]["poll_violations"] = bad[:10]
        # the poller runs till the end of the start wait: judge only reads taken before the start call
        polls = [s for s in polls if s["t1"] < t_start]
        bad = [(round(s["t0"] - t_stop, 1), s.get("status") or s.get("error")) for s in polls
               if "status" not in s or s["status"]["stopped"] is not True or s["status"]["running_pods"] != 0 or s["status"]["ready_pods"] != 0 or s["pods"] != 0]
        check(f"a1: every status read from {t_gone - t_stop + 1.5:.1f} s after the stop to the start call ({len(polls)} reads, round the three controllers) "
              "has stopped true, running_pods 0, ready_pods 0 and no listed pod", len(polls) >= 40 and not bad, reads=len(polls), violations=bad[:6])
        del t_stop_end
    if "c1" in RESULTS["cases"] and "ps_window" in RESULTS["cases"]["c1"]:
        t_pause, t_res, b4 = RESULTS["cases"]["c1"]["ps_window"]
        created = events_between(ev, t_pause, t_res, actions=("create",))
        others = [e for e in created if e["app"] not in ("a1", "a2")]
        RESULTS["cases"]["c1"]["docker_creates_in_paused_window"] = created[:20]
        check("c1: Docker logged no container create that is not of a1 or a2 from the pause to the resume (a run's container would be one)",
              not others, required=False, events=others[:5])
        after = events_between(ev, b4, b4 + 20, actions=("create",))
        RESULTS["cases"]["c1"]["docker_creates_after_B4"] = after[:20]
    RESULTS["meta"]["load_end"] = open("/proc/loadavg").read().strip()
    bad = [x for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    n = sum(1 for x in RESULTS["checks"] if x["required"])
    print(f"SUMMARY required checks failing {len(bad)} of {n}")
    for x in bad:
        print("FAILED " + x["check"])
    RESULTS["summary"] = {"failing_required": len(bad), "required": n, "errors": errors}
    save()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
