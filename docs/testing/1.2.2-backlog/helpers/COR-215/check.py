#!/usr/bin/env python3
"""COR-215 on a live cluster: a new secret version rolls out exactly the apps that reference it.

Runs on the host against a cluster made by ``~/nca123/bin/live`` (see run.sh). Standard library and the
SDK of the checkout (PYTHONPATH). Never prints or stores a secret value: the values are made-up strings
held in memory; the machines' sampler keeps only the first 12 hex characters of the SHA-256 of each
container's variable ``S``, and every log line names a value by its label (``s.v2``), never by its text.

The record asks for an in-process cluster with a fake runtime (part 1 to 5) and a live cluster (part 6). Both
run on the live cluster here (decided for the run). Readings, fixed before the run (evidence/COR-215.md):

  PodSpec.env                      -> the flat ``env`` of ``App`` and ``Job``; a reference is ``Secret("name")``
  cron                             -> ``Job(schedule=...)``; "the cron's next run" is the first scheduled run
                                      created after the write returned
  persistent volume (local)        -> ``Volume(type="local")``, a persistent pod-scoped volume on the local driver
  fake runtime, recording env      -> the Docker of each of the four machines: ``docker ps -a`` every 0.5 s with the
                                      hash of each container's ``S``, and ``docker events`` (sampler.sh)
  secrets.rotate                   -> there is none on 1.2.2 (README, SEC-022): a rotation is a ``set`` with a new
                                      value. A rotation with the SAME value (a new version for an unchanged value)
                                      has no equivalent and is not observed; a raw ``POST /v3/secrets/{name}:rotate``
                                      and ``nca secret rotate`` are tried once and reported
  "no event"                       -> the cluster event head (``nca events``) and the cluster revision do not move
  controller of a call             -> drawn from the seed among m1, m2 and m4; every read goes round the three
  secret names                     -> ``s`` and ``t`` for parts 1 to 5, ``s-live`` for part 6 (a fresh v1)

Usage: check.py OUT_DIR      (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX, optional COR215_SEED)
Writes OUT_DIR/results.json and OUT_DIR/raw/*.log.gz; prints one CHECK line per judged fact. Exit status 1 when a
required check fails.
"""
import bisect
import concurrent.futures
import dataclasses
import gzip
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Job, Secret, Volume  # noqa: E402
from nabedra_container_apps import errors as sdk_errors  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m4"]
REG = f"{live.SUBNET}.29:5000"
IMG = f"{REG}/live/busybox:stable"
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
JOB_CMD = 'printf "H=%s\\n" "$(printf %s "$S" | sha256sum | cut -c1-12)"'
SEED = int(os.environ.get("COR215_SEED") or random.SystemRandom().randrange(1, 10**9))
SETTLE_BOUND = 60.0     # record (2): every pod's env holds the value within 60 s
LIVE_BOUND = 180.0      # record (6): all show v2 within 180 s
WAIT_CAP = 240.0        # the harness never waits longer than this for a rollout
EXIST = {"created", "running", "restarting", "paused"}
EMPTY = hashlib.sha256(b"").hexdigest()[:12]
RESULTS = {"checks": [], "timeline": [], "steps": {}, "writes": []}
T0 = time.monotonic()
LOCK = threading.Lock()
RNG = random.Random(SEED)
VALUES = {}      # label -> value (memory only)
LABELS = {EMPTY: "none"}   # hash -> label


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
    say(f"{name} {json.dumps(data, default=jdefault)[:400]}")


def value(label):
    """A made-up secret value for ``label`` (memory only)."""
    if label not in VALUES:
        VALUES[label] = f"cor215-{RNG.getrandbits(80):020x}"
        LABELS[hashlib.sha256(VALUES[label].encode()).hexdigest()[:12]] = label
    return VALUES[label]


def hlabel(h):
    return LABELS.get(h, "unknown:" + (h or "?")[:4])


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


def nca(m, *args, input=None):
    r = subprocess.run(["docker", "exec", "-i", live.container(m), "nca", *args], capture_output=True, text=True, input=input, timeout=120)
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


def pick():
    return RNG.choice(CONTROLLERS)


# ------------------------------------------------------------------------------ the machines' own Docker

def parallel(fn, items):
    with concurrent.futures.ThreadPoolExecutor(len(items)) as ex:
        return dict(zip(items, ex.map(fn, items)))


def inspect_machine(m):
    script = ("ids=$(docker ps -a -q --no-trunc); [ -z \"$ids\" ] || docker inspect --format "
              "'{{.Id}}|{{index .Config.Labels \"nca.alloc\"}}|{{.State.Status}}|{{.Name}}|{{json .Config.Env}}' $ids")
    rows = []
    for line in live.mx(m, "sh", "-c", script).splitlines():
        cid, alloc, state, name, env = line.split("|", 4)
        alloc = "" if alloc == "<no value>" else alloc
        s = ""
        for item in json.loads(env) or []:
            if item.startswith("S="):
                s = item[2:]
        h = hashlib.sha256(s.encode()).hexdigest()[:12]
        rows.append({"id": cid, "app": alloc.split("/")[0] if alloc else None, "state": state, "name": name.lstrip("/"), "hash": h})
    return rows


def containers_of(app, states=EXIST):
    """Containers of ``app`` on the four machines, host-side: {machine: [row]}."""
    snap = parallel(inspect_machine, MACHINES)
    return {m: [r for r in rows if r["app"] == app and (states is None or r["state"] in states)] for m, rows in snap.items()}


def ids_of(app):
    return sorted(r["id"][:12] for rows in containers_of(app).values() for r in rows)


def start_samplers():
    src = open(os.path.join(HERE, "sampler.sh")).read()
    for m in MACHINES:
        live.mx(m, "sh", "-c", "cat > /tmp/c215-sampler.sh", input=src)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/tmp/c215-sampler.sh"], check=True)


def stop_samplers():
    for m in MACHINES:
        live.mx(m, "sh", "-c", "kill $(cat /tmp/c215.pid) $(cat /tmp/c215-ev.pid)", check=False)


def fetch_raw():
    ps = parallel(lambda m: live.mx(m, "cat", "/tmp/c215-ps.log", timeout=120), MACHINES)
    ev = parallel(lambda m: live.mx(m, "cat", "/tmp/c215-events.log", timeout=120), MACHINES)
    env = parallel(lambda m: live.mx(m, "cat", "/tmp/c215-env.log", timeout=120), MACHINES)
    return ps, ev, env


# ------------------------------------------------------------------------------ what the API says

def status_row(st):
    return {"stopped": st.stopped, "running_pods": st.running_pods, "desired_pods": st.desired_pods, "ready_pods": st.ready_pods,
            "pending_pods": st.pending_pods, "generation": st.generation, "revision": st.revision, "state": st.state}


RR = {"i": 0}


def rr():
    RR["i"] += 1
    return CONTROLLERS[RR["i"] % 3]


def app_view(app, m=None):
    c = client(m or rr())
    st = c.apps.status(app)
    pods = c.apps.pods(app)
    return {**status_row(st), "listed_pods": len(pods), "pod_ready": sum(1 for p in pods if p.ready),
            "pod_generations": sorted({p.generation for p in pods})}


def settled(app, scale, generation):
    v = app_view(app)
    ok = (v["generation"] == generation and v["ready_pods"] == scale and v["listed_pods"] == scale
          and v["pod_ready"] == scale and v["pod_generations"] == [generation])
    return ok, v


def wait_settled(apps, t_call, cap=WAIT_CAP):
    """``apps``: {app: (scale, generation)}. Poll once a second round the controllers; {app: seconds from t_call}."""
    done = {}
    last = {}
    while time.time() - t_call < cap and len(done) < len(apps):
        for app, (scale, gen) in apps.items():
            if app in done:
                continue
            try:
                ok, v = settled(app, scale, gen)
            except Exception as e:  # noqa: BLE001
                last[app] = f"{type(e).__name__}"
                continue
            last[app] = v
            if ok:
                done[app] = round(time.time() - t_call, 2)
        time.sleep(1.0)
    return done, last


def wait_ready(app, n, timeout=120):
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        try:
            ok, _ = settled(app, n, app_view(app)["generation"])
            if ok:
                return round(time.monotonic() - t, 2)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
    return None


def wait_gone(apps, timeout=120):
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        if all(sum(len(r) for r in containers_of(a).values()) == 0 for a in apps):
            return round(time.monotonic() - t, 2)
        time.sleep(1.0)
    return None


class ApiPoller(threading.Thread):
    """Reads the status and the pod list of some apps once a second, round the three controllers."""

    def __init__(self, apps):
        super().__init__(daemon=True)
        self.apps, self.samples, self.halt = apps, [], threading.Event()

    def run(self):
        while not self.halt.is_set():
            t = time.time()
            m = rr()
            for app in self.apps:
                rec = {"t0": t, "app": app, "via": m}
                try:
                    rec.update(app_view(app, m))
                except Exception as e:  # noqa: BLE001
                    rec["error"] = f"{type(e).__name__}"
                rec["t1"] = time.time()
                self.samples.append(rec)
            self.halt.wait(max(0.05, 1.0 - (time.time() - t)))


def write_secret(step, name, label):
    """One ``secrets.set`` through a controller drawn from the seed; the record keeps labels, never a value."""
    v = value(label)
    m = pick()
    t_call = time.time()
    info = client(m).secrets.set(name, v)
    t_ret = time.time()
    rec = {"step": step, "secret": name, "label": label, "via": m, "t_call": round(t_call, 3), "t_ret": round(t_ret, 3),
           "version": info.version, "updated_at": info.updated_at.timestamp(), "name_returned": info.id}
    RESULTS["writes"].append(rec)
    note(f"set {name}", step=step, label=label, via=m, version=info.version)
    return info, rec


def avoid_minute_boundary(seconds):
    """Wait so that the next ``seconds`` do not contain a full minute (a scheduled run is an event)."""
    while True:
        s = time.time() % 60
        if 10 <= s <= 55 - seconds:
            return
        time.sleep(1)


def wait_cron_run(job, after, timeout=150):
    """The first run of ``job`` created after ``after``, finished; (run, hash label of the value it printed)."""
    t = time.time()
    c = client("m1")
    run = None
    while time.time() - t < timeout:
        runs = [r for r in c.jobs.runs.list(job) if r.created_at.timestamp() > after]
        if runs:
            run = sorted(runs, key=lambda r: r.created_at)[0]
            break
        time.sleep(2)
    if run is None:
        return None, None
    try:
        run = c.jobs.runs.wait(run.id, timeout=90)
    except Exception as e:  # noqa: BLE001
        note("run wait failed", error=type(e).__name__)
    return run, run_hash(run)


def run_hash(run):
    c = client("m1")
    text = []
    try:
        with c.jobs.runs.logs(run.id) as s:
            for line in s:
                text.append(line.message)
    except Exception as e:  # noqa: BLE001
        note("run logs failed", error=type(e).__name__)
    for line in text:
        if line.startswith("H="):
            return line[2:].strip()
    return None


# ------------------------------------------------------------------------------ the parts

def mk_app(app, scale, secret=None, volumes=None):
    env = {"PLAIN": "1"}
    if secret:
        env["S"] = Secret(secret)
    return App(app, image=IMG, port=None, command=["sh", "-c", LOOP], reserved_cpu=0.1, reserved_memory="32Mi", scale=scale,
               env=env, volumes=volumes, stop_timeout="5s")


def mk_job(job, secret, schedule):
    return Job(job, image=IMG, command=["sh", "-c", JOB_CMD], reserved_cpu=0.1, reserved_memory="32Mi", env={"S": Secret(secret)},
               schedule=schedule)


def end_hashes():
    """{container id: hash of its S} of every existing app container, read host side now."""
    snap = parallel(inspect_machine, MACHINES)
    return {r["id"]: r["hash"] for rows in snap.values() for r in rows if r["app"] and r["state"] in EXIST}


def baseline(apps):
    out = {}
    for app in apps:
        v = app_view(app, "m1")
        out[app] = {"generation": v["generation"], "revision": v["revision"], "state": v["state"], "ids": ids_of(app)}
    out["_cluster"] = {"revision": client("m1").status().revision, "event_head": event_head()}
    return out


PART_A = {"app-a": ("s", 2), "app-b": ("s", 2), "app-c": ("t", 1), "app-d": (None, 1)}


def part_a():
    c = client("m1")
    st = c.status()
    RESULTS["meta"]["leader_id"] = st.leader_id
    A = RESULTS["steps"]["A"] = {}
    # secrets first: v1 of s and of t
    _, rec = write_secret("setup", "s", "s.v1")
    write_secret("setup", "t", "t.v1")
    A["setup_version"] = rec["version"]
    c.deploy(*[mk_app(a, n, s) for a, (s, n) in PART_A.items()], mk_job("cron-s", "s", "1m"))
    for a, (s, n) in PART_A.items():
        A.setdefault("ready_after", {})[a] = wait_ready(a, n, 150)
    time.sleep(12)  # the deployment's ten healthy seconds, and a quiet baseline
    base = A["base"] = baseline(PART_A)
    note("part A ready", base={k: (v if k == "_cluster" else (v["generation"], len(v["ids"]))) for k, v in base.items()})
    gens = {a: base[a]["generation"] for a in PART_A}

    # ---- (1) set of s with the same value, 3 times
    avoid_minute_boundary(20)
    pre1 = A["pre_identical"] = baseline(PART_A)   # taken just before: the cron may have run since the first baseline
    t_i0 = time.time()
    same = []
    for i in range(3):
        info, rec = write_secret("1", "s", "s.v1")
        same.append(rec)
    time.sleep(8)
    t_i1 = time.time()
    A["identical"] = {"t0": t_i0, "t1": t_i1, "writes": same}
    after = baseline(PART_A)
    A["after_identical"] = after
    check("(1) three identical sets of s answer version 1 and the same updated_at as the first set",
          all(w["version"] == 1 and w["updated_at"] == RESULTS["writes"][0]["updated_at"] for w in same),
          versions=[w["version"] for w in same], updated_at_equal=[w["updated_at"] == RESULTS["writes"][0]["updated_at"] for w in same])
    check("(1) after them every app has the same generation, revision and container ids, and the cluster revision and the event head are unchanged",
          all(after[a][k] == pre1[a][k] for a in PART_A for k in ("generation", "revision", "ids"))
          and after["_cluster"] == pre1["_cluster"],
          generations={a: (pre1[a]["generation"], after[a]["generation"]) for a in PART_A},
          cluster=(pre1["_cluster"], after["_cluster"]))
    info = c.secrets.get("s")
    check("(1) secrets.get(s) reads version 1 and the updated_at of the first set", info.version == 1 and info.updated_at.timestamp() == RESULTS["writes"][0]["updated_at"],
          version=info.version)

    # ---- (2) and (3): a new value is a new version, same pattern
    for step, label, expect_version in (("2", "s.v2", 2), ("3", "s.v3", 3)):
        # the first window of the step ends when the next run of the cron has been read
        for a in ("app-a", "app-b"):
            gens[a] += 1
        info, rec = write_secret(step, "s", label)
        S = A.setdefault("steps", {}).setdefault(step, {})
        S.update({"t_call": rec["t_call"], "t_ret": rec["t_ret"], "version": rec["version"], "label": label})
        done, last = wait_settled({a: (PART_A[a][1], gens[a]) for a in ("app-a", "app-b")}, rec["t_call"])
        S["api_settled_s"] = done
        S["api_last"] = {a: (v if isinstance(v, str) else {k: v[k] for k in ("generation", "ready_pods", "listed_pods", "state")}) for a, v in last.items()}
        time.sleep(3)
        run, h = wait_cron_run("cron-s", rec["t_ret"])
        S["cron_run"] = {"id": run.id if run else None, "created_at": run.created_at.timestamp() if run else None,
                         "state": run.state if run else None, "printed": hlabel(h) if h else None,
                         "scheduled_at": run.scheduled_at.timestamp() if run and run.scheduled_at else None}
        S["t_end"] = time.time()
        S["statuses"] = {a: app_view(a, "m1") for a in PART_A}
        S["cd_ids_equal"] = all(ids_of(a) == base[a]["ids"] for a in ("app-c", "app-d"))
        note(f"step {step} done", version=rec["version"], settled=done, cron=S["cron_run"]["printed"])
        check(f"({step}) the {'rotation' if step == '2' else 'set'} with a new value ({'a second value for s, the reading of rotate' if step == '2' else 'a third value'}) answers version {expect_version}",
              rec["version"] == expect_version, version=rec["version"])
        check(f"({step}) generation of app-a and app-b is exactly one higher; app-c and app-d keep theirs",
              all(S["statuses"][a]["generation"] == gens[a] for a in ("app-a", "app-b"))
              and all(S["statuses"][a]["generation"] == base[a]["generation"] for a in ("app-c", "app-d")),
              statuses={a: S["statuses"][a]["generation"] for a in PART_A}, expected_ab=gens["app-a"])
        check(f"({step}) the next run of the cron after the write printed the value of {label}", S["cron_run"]["printed"] == label,
              printed=S["cron_run"]["printed"], run_state=S["cron_run"]["state"])

    # ---- (4) 5 rotations back to back
    writes4 = []
    t4 = time.time()
    for i in range(5):
        info, rec = write_secret("4", "s", f"s.r{i + 1}")
        writes4.append(rec)
        for a in ("app-a", "app-b"):
            gens[a] += 1
        time.sleep(RNG.uniform(0, 0.2))
    S = A["steps"]["4"] = {"t_call": writes4[0]["t_call"], "t_ret": writes4[-1]["t_ret"], "label": "s.r5",
                           "versions": [w["version"] for w in writes4], "via": [w["via"] for w in writes4]}
    done, last = wait_settled({a: (PART_A[a][1], gens[a]) for a in ("app-a", "app-b")}, writes4[0]["t_call"])
    S["api_settled_s"] = done
    time.sleep(3)
    S["t_end"] = time.time()
    S["statuses"] = {a: app_view(a, "m1") for a in PART_A}
    A["cd_ids_after_4"] = all(ids_of(a) == base[a]["ids"] for a in ("app-c", "app-d"))
    allv = [w["version"] for w in RESULTS["writes"] if w["secret"] == "s"]
    distinct = sorted(set(allv))
    S["all_versions"] = allv
    note("step 4 done", versions=S["versions"], settled=done)
    check("(4) five back-to-back rotations answer 4 to 8 and the versions of all writes of s are 1 to 8 without a gap",
          S["versions"] == [4, 5, 6, 7, 8] and distinct == list(range(1, 9)), versions=S["versions"], distinct=distinct, via=S["via"])
    check("(4) generation of app-a and app-b rises by exactly one for each of the 5 versions (spec sentence); app-c and app-d keep theirs",
          all(S["statuses"][a]["generation"] == gens[a] for a in ("app-a", "app-b"))
          and all(S["statuses"][a]["generation"] == base[a]["generation"] for a in ("app-c", "app-d")),
          statuses={a: S["statuses"][a]["generation"] for a in PART_A}, expected_ab=gens["app-a"])

    # ---- (5) get and list return metadata only
    meta = A["metadata"] = {}
    sdk_get = c.secrets.get("s")
    sdk_list = c.secrets.list()
    texts = [repr(sdk_get), repr(sdk_list), repr(c.secrets)]
    rc_g, out_g, _ = nca(pick(), "--json", "secret", "get", "s")
    rc_l, out_l, _ = nca(pick(), "--json", "secret", "list")
    rc_s, out_s, _ = nca(pick(), "--json", "secret", "set", "s", "--value-stdin", input=value("s.r5") + "\n")
    allvals = list(VALUES.values())
    meta["cli_rc"] = [rc_g, rc_l, rc_s]
    keys_g = sorted(json.loads(out_g)) if rc_g == 0 else None
    parsed_l = json.loads(out_l) if rc_l == 0 else {}
    items_l = parsed_l.get("items", [])
    keys_l = sorted({k for i in items_l for k in i})
    parsed_s = json.loads(out_s) if rc_s == 0 else {}
    keys_s = sorted(parsed_s) if rc_s == 0 else None
    meta.update(keys_get=keys_g, keys_list=keys_l, keys_set=keys_s, list_names=sorted(i.get("name") for i in items_l),
                set_version=parsed_s.get("version"), sdk_fields=sorted(f.name for f in dataclasses.fields(sdk_get)))
    allowed = {"name", "version", "updated_at"}
    leak = any(v in t for v in allvals for t in [out_g, out_l, out_s, *texts])
    check("(5) get and list return metadata only: keys of the daemon's answers (CLI --json) are within name, version, updated_at, and no value appears in them or in the SDK objects",
          rc_g == 0 and rc_l == 0 and set(keys_g) <= allowed and set(keys_l) <= allowed and not leak and sorted(meta["sdk_fields"]) == ["id", "updated_at", "version"],
          keys_get=keys_g, keys_list=keys_l, sdk_fields=meta["sdk_fields"], leak=leak)
    check("(5) a write answers SecretInfo (name, version, updated_at) without the value: the CLI set of the current value answers version 8 and the same keys",
          rc_s == 0 and set(keys_s) <= allowed and parsed_s.get("version") == 8 and not any(v in out_s for v in allvals), keys=keys_s, version=parsed_s.get("version"))

    # ---- extra (not in the pass criteria): the secret of app-c only moves app-c
    gens["app-c"] += 1
    info, rec = write_secret("x", "t", "t.v2")
    done, last = wait_settled({"app-c": (1, gens["app-c"])}, rec["t_call"])
    time.sleep(10)
    S = A["steps"]["x"] = {"t_call": rec["t_call"], "t_end": time.time(), "version": rec["version"], "api_settled_s": done,
                           "statuses": {a: app_view(a, "m1") for a in PART_A}}
    check("(extra) a new version of t moves app-c (generation +1, answer version 2) and nothing else: app-a, app-b, app-d keep their generation",
          rec["version"] == 2 and S["statuses"]["app-c"]["generation"] == gens["app-c"]
          and all(S["statuses"][a]["generation"] == gens[a] for a in ("app-a", "app-b")) and S["statuses"]["app-d"]["generation"] == base["app-d"]["generation"],
          required=False, statuses={a: S["statuses"][a]["generation"] for a in PART_A}, settled=done)

    # ---- secrets.rotate: tried once (informational; the record's rotate with the same value has no equivalent)
    write_secret("rotate-probe", "sx", "sx.v1")
    probe = A["rotate_probe"] = {"sdk_has_rotate": hasattr(c.secrets, "rotate")}
    try:
        c.secrets._transport.request("POST", "/v3/secrets/sx:rotate", {"value": value("sx.v1")})
        probe["raw_post"] = "answered"
    except sdk_errors.ContainerAppsError as e:
        probe["raw_post"] = type(e).__name__
        probe["raw_status"] = getattr(e, "status", None)
    rc, so, se = nca("m1", "secret", "rotate", "sx", "--value-stdin", input=value("sx.v1") + "\n")
    probe["cli_rc"], probe["cli_stderr_head"] = rc, se.strip().splitlines()[0][:80] if se.strip() else ""
    probe["version_after"] = c.secrets.get("sx").version
    c.secrets.remove("sx")
    check("(2) a rotation with the SAME value (rotate) is not available on 1.2.2: no SDK method, the CLI refuses, the raw :rotate action answers an error and the version stays 1",
          not probe["sdk_has_rotate"] and probe["cli_rc"] != 0 and probe["raw_post"] != "answered" and probe["version_after"] == 1, required=False, **probe)

    # ---- tidy: the apps of part A go, so that part 6 starts alone
    A["end_hashes"] = end_hashes()
    c.jobs.remove("cron-s")
    for a in PART_A:
        c.apps.remove(a)
    A["gone_after_s"] = wait_gone(list(PART_A), 120)
    return gens, base


PART_L = {"api": 3, "db": 2, "web": 2}


def part_live():
    c = client("m1")
    L = RESULTS["steps"]["L"] = {}
    write_secret("L0", "s-live", "L.v1")
    c.deploy(mk_app("api", 3, "s-live"),
             mk_app("db", 2, "s-live", volumes={"/data": Volume("data", type="local", size="64Mi")}),
             mk_app("web", 2),
             mk_job("report", "s-live", "0 3 * * *"))
    L["ready_after"] = {a: wait_ready(a, n, 180) for a, n in PART_L.items()}
    time.sleep(12)
    base = L["base"] = baseline(PART_L)
    note("part L ready", ready=L["ready_after"], base={k: (v if k == "_cluster" else (v["generation"], len(v["ids"]))) for k, v in base.items()})
    # a run before the rotation prints v1 (sanity for the reader of the run's log)
    pre = c.jobs.run("report")
    pre = c.jobs.runs.wait(pre.id, timeout=90)
    L["pre_run"] = {"state": pre.state, "printed": hlabel(run_hash(pre) or "")}
    poller = ApiPoller(list(PART_L))
    poller.start()
    time.sleep(3)
    info, rec = write_secret("L1", "s-live", "L.v2")
    run = c.jobs.run("report")
    L["run_after"] = {"id": run.id, "created_at": run.created_at.timestamp(), "t_after_write_s": round(time.time() - rec["t_ret"], 2)}
    run = c.jobs.runs.wait(run.id, timeout=120)
    L["run_after"].update(state=run.state, printed=hlabel(run_hash(run) or ""))
    gens = {"api": base["api"]["generation"] + 1, "db": base["db"]["generation"] + 1, "web": base["web"]["generation"]}
    done, last = wait_settled({"api": (3, gens["api"]), "db": (2, gens["db"])}, rec["t_call"], cap=WAIT_CAP)
    L["api_settled_s"] = done
    time.sleep(6)
    poller.halt.set()
    poller.join(5)
    L.update(t_call=rec["t_call"], t_ret=rec["t_ret"], t_end=time.time(), version=rec["version"], samples=len(poller.samples))
    L["poller"] = [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in s.items()} for s in poller.samples]
    L["statuses"] = {a: app_view(a, "m1") for a in PART_L}
    L["final_ids"] = {a: ids_of(a) for a in PART_L}
    L["end_hashes"] = end_hashes()
    note("part L done", version=rec["version"], settled=done, printed=L["run_after"]["printed"])
    check("(6) rotating s-live from v1 to v2 answers version 2", rec["version"] == 2, version=rec["version"])
    check("(6) generation of api and db rises by exactly 1; web keeps its generation and its container ids",
          L["statuses"]["api"]["generation"] == gens["api"] and L["statuses"]["db"]["generation"] == gens["db"]
          and L["statuses"]["web"]["generation"] == base["web"]["generation"] and L["final_ids"]["web"] == base["web"]["ids"],
          generations={a: (base[a]["generation"], L["statuses"][a]["generation"]) for a in PART_L})
    check("(6) a run of report triggered after the rotation prints v2", L["run_after"]["printed"] == "L.v2" and L["run_after"]["state"] == "succeeded",
          printed=L["run_after"]["printed"], state=L["run_after"]["state"])
    check("(6) a run of report before the rotation printed v1 (sanity)", L["pre_run"]["printed"] == "L.v1", required=False, printed=L["pre_run"]["printed"])
    c.jobs.remove("report")
    return gens, base


# ------------------------------------------------------------------------------ what the machines' Docker says

def parse_ps(text):
    """The complete samples of a sampler log: [(start, end, [(container id, state, name, app)])]."""
    blocks, rows = [], {}
    for line in text.splitlines():
        parts = line.split(" ", 4)
        if len(parts) < 3:
            continue
        t = parts[0]
        if parts[1] == "END":
            try:
                blocks.append((float(t), float(parts[2]), rows.pop(t, [])))
            except ValueError:
                pass
            continue
        if len(parts) < 4:
            continue
        alloc = parts[4].strip() if len(parts) > 4 else ""
        rows.setdefault(t, []).append((parts[1], parts[2], parts[3], alloc.split("/")[0] if alloc else None))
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
                    "app": alloc.split("/")[0] if alloc else None, "name": a.get("name", "")})
    return sorted(out, key=lambda x: x["t"])


class Runtime:
    """The runtime of the four machines as the samplers saw it."""

    def __init__(self, ps, ev, env):
        self.blocks = {m: parse_ps(t) for m, t in ps.items()}
        self.ends = {m: [b[1] for b in bl] for m, bl in self.blocks.items()}
        self.events = {m: parse_events(t) for m, t in ev.items()}
        self.env = {}
        for text in env.values():
            for line in text.splitlines():
                p = line.split()
                if len(p) == 2:
                    self.env[p[0]] = p[1]
        self.all_events = sorted((dict(e, machine=m) for m, es in self.events.items() for e in es), key=lambda x: x["t"])

    def view(self, t):
        rows = []
        for m, bl in self.blocks.items():
            i = bisect.bisect_right(self.ends[m], t) - 1
            if i >= 0:
                rows += [(m, *r) for r in bl[i][2]]
        return rows

    def grid(self, ta, tb):
        pts = sorted({e for ends in self.ends.values() for e in ends if ta <= e <= tb})
        return pts

    def series(self, app, ta, tb):
        """[(t, exist ids, running ids, {id: hash})] for the samples in [ta, tb]."""
        out = []
        for t in self.grid(ta, tb):
            rows = [r for r in self.view(t) if r[4] == app]
            exist = [r for r in rows if r[2] in EXIST]
            running = [r for r in rows if r[2] == "running"]
            out.append((t, [r[1] for r in exist], [r[1] for r in running], {r[1]: self.env.get(r[1]) for r in exist}, [r[0] for r in exist]))
        return out

    def app_events(self, apps, ta, tb, actions=("create", "start", "restart", "die", "kill", "stop", "destroy")):
        return [e for e in self.all_events if ta <= e["t"] <= tb and e["app"] in apps and e["action"] in actions]


def settle_from_samples(series, scale, want_hash, ta):
    """Seconds from ta to the first sample after which, to the end of the series, every existing container of the app holds
    ``want_hash`` and ``scale`` of them run; None when that never holds."""
    ok = []
    for t, exist, running, hashes, _ in series:
        good = (len(running) == scale and all(hashes.get(i) == want_hash for i in exist) and len(exist) == scale)
        ok.append(good)
    k = None
    for i in range(len(ok) - 1, -1, -1):
        if ok[i]:
            k = i
        else:
            break
    if k is None:
        return None
    return round(series[k][0] - ta, 2)


def step_series(rt, app, ta, tb):
    """(samples of the app in [ta - 1, tb], the existing container ids of the last sample before ta)."""
    ser = rt.series(app, ta - 1.0, tb)
    pre = rt.series(app, ta - 3.0, ta)
    return ser, (set(pre[-1][1]) if pre else set())


def judge_runtime(rt, hashes):
    A = RESULTS["steps"]["A"]
    h = hashes
    for step, label, prevlabel, allowed in (("2", "s.v2", "s.v1", ["s.v2"]), ("3", "s.v3", "s.v2", ["s.v3"]),
                                            ("4", "s.r5", "s.v3", ["s.r1", "s.r2", "s.r3", "s.r4", "s.r5"])):
        S = A["steps"][step]
        ta, tb = S["t_call"], S["t_end"]
        facts = {}
        for app in ("app-a", "app-b"):
            scale = PART_A[app][1]
            ser, old_ids = step_series(rt, app, ta, tb)
            seen = {}
            for t, exist, running, hs, _ in ser:
                for i in exist:
                    seen.setdefault(i, set()).add(hs.get(i))
            new_ids = {i for i in seen if i not in old_ids}
            facts[app] = {
                "settle_s": settle_from_samples([x for x in ser if x[0] >= ta], scale, h[label], ta),
                "max_exist": max((len(x[1]) for x in ser), default=0),
                "min_running": min((len(x[2]) for x in ser if x[0] >= ta), default=0),
                "old": len(old_ids), "new": len(new_ids),
                "old_hash_ok": bool(old_ids) and all(seen[i] == {h[prevlabel]} for i in old_ids if i in seen),
                "new_hash_ok": bool(new_ids) and all(len(seen[i]) == 1 and next(iter(seen[i])) in {h[l] for l in allowed} for i in new_ids),
                "final_all_last": bool(ser) and all(ser[-1][3].get(i) == h[label] for i in ser[-1][1]),
                "samples": len(ser),
            }
        S["runtime"] = facts
        bound = SETTLE_BOUND if step in ("2", "3") else LIVE_BOUND
        what = "within 60 s" if step in ("2", "3") else f"within {int(LIVE_BOUND)} s (the record gives no bound for 4; the harness cap)"
        check(f"({step}) every pod of app-a and app-b holds the value of {label} {what} of the first write of the step, and stays so",
              all(f["settle_s"] is not None and f["settle_s"] <= bound for f in facts.values()),
              settle={a: f["settle_s"] for a, f in facts.items()}, api_settled=S.get("api_settled_s"))
        check(f"({step}) roll-out under surge rules: at most scale + 1 containers of an app exist in any sample, and one is always running",
              all(f["max_exist"] <= PART_A[a][1] + 1 and f["min_running"] >= 1 for a, f in facts.items()),
              max_exist={a: f["max_exist"] for a, f in facts.items()}, min_running={a: f["min_running"] for a, f in facts.items()},
              samples={a: f["samples"] for a, f in facts.items()})
        check(f"({step}) every old container holds the previous value, every container made by the roll-out holds one of the values of the step, the last ones that of {label}",
              all(f["old_hash_ok"] and f["new_hash_ok"] and f["final_all_last"] for f in facts.values()),
              detail={a: (f["old"], f["new"], f["old_hash_ok"], f["new_hash_ok"], f["final_all_last"]) for a, f in facts.items()})
        if step in ("2", "3"):
            cd = rt.app_events({"app-c", "app-d"}, ta - 0.5, tb)
            check(f"({step}) app-c and app-d keep their containers: 0 container events of them during the step, same container ids at its end",
                  not cd and S["cd_ids_equal"], events=len(cd), ids_equal=S["cd_ids_equal"])


def judge_end(rt, hashes):
    A = RESULTS["steps"].get("A", {})
    L = RESULTS["steps"]["L"]
    if "steps" in A and "4" in A["steps"]:
        cd = rt.app_events({"app-c", "app-d"}, A["identical"]["t0"] - 0.5, A["steps"]["4"]["t_end"])
        check("(1)-(4) over the three identical sets and the 7 new versions of s, app-c and app-d had 0 container events and kept their container ids",
              not cd and A["cd_ids_after_4"], events=[(e["machine"], e["action"], e["app"], e["name"]) for e in cd[:6]], total=len(cd))
    ta, tb = L["t_call"], L["t_end"]
    h2, h1 = hashes["L.v2"], hashes["L.v1"]
    res = {}
    for app, scale, stateful in (("api", 3, False), ("db", 2, True)):
        ser, old_ids = step_series(rt, app, ta, tb)
        seen = {}
        for t, exist, running, hs, _ in ser:
            for i in exist:
                seen.setdefault(i, set()).add(hs.get(i))
        new_ids = {i for i in seen if i not in old_ids}
        cap = 4 if app == "api" else 2
        poll = [s for s in L["poller"] if s["app"] == app and "error" not in s and s["t0"] >= ta - 1]
        res[app] = {
            "old": len(old_ids), "new": len(new_ids),
            "old_hashes": sorted({hlabel(x) for i in old_ids for x in seen.get(i, ())}),
            "new_hashes": sorted({hlabel(x) for i in new_ids for x in seen[i]}),
            "max_exist": max((len(x[1]) for x in ser), default=0),
            "max_all_states": max((len(rt_all(rt, app, x[0])) for x in ser), default=0),
            "min_running": min((len(x[2]) for x in ser if x[0] >= ta), default=0),
            "max_api_pods": max((s["listed_pods"] for s in poll), default=0),
            "api_samples": len(poll), "api_errors": sum(1 for s in L["poller"] if s["app"] == app and "error" in s),
            "settle_s": settle_from_samples([x for x in ser if x[0] >= ta], scale, h2, ta),
            "cap": cap, "container_samples": len(ser),
        }
        if stateful:
            res[app]["slots"] = stateful_slots(rt, app, ta, tb)
    L["runtime"] = res
    check("(6) sampled every second, at most 4 pods of api and at most 2 of db exist (containers in each 0.5 s sample, and the API's pod list each second)",
          all(r["max_exist"] <= r["cap"] and r["max_api_pods"] <= r["cap"] and r["api_samples"] >= 20 for r in res.values()),
          detail={a: (r["max_exist"], r["max_api_pods"], r["cap"], r["api_samples"], r["container_samples"]) for a, r in res.items()},
          max_with_exited_containers={a: r["max_all_states"] for a, r in res.items()})
    check("(6) every old container shows v1 and every new one v2",
          all(r["old"] > 0 and r["new"] > 0 and r["old_hashes"] == ["L.v1"] and r["new_hashes"] == ["L.v2"] for r in res.values()),
          detail={a: (r["old"], r["old_hashes"], r["new"], r["new_hashes"]) for a, r in res.items()})
    check(f"(6) all pods of api and db show v2 within {int(LIVE_BOUND)} s of the write and stay so",
          all(r["settle_s"] is not None and r["settle_s"] <= LIVE_BOUND for r in res.values()),
          settle={a: r["settle_s"] for a, r in res.items()}, api_settled=L["api_settled_s"])
    sl = res["db"]["slots"]
    check("(6) db restarts its slots one at a time, stop then start: in each slot the old container died before the new one was created, and the windows of the two slots do not overlap",
          sl["ok"] is True, **{k: v for k, v in sl.items() if k != "ok"})
    web = rt.app_events({"web"}, ta - 0.5, tb)
    check("(6) web had 0 container events during the rotation", not web, events=len(web))
    api_slots = surge_order(rt, "api", ta, tb)
    L["api_surge"] = api_slots
    check("(6) api rolled out by surge: for each slot the new container started before the old one died (informational)", api_slots["all_surge"] is True,
          required=False, **{k: v for k, v in api_slots.items() if k != "all_surge"})
    # each container sees one version for its whole life: the environment read again at the end of a part
    # equals the hash the sampler took when it first saw the container
    for part, data in (("A", A), ("L", L)):
        end = data.get("end_hashes") or {}
        diff = [i for i, hs in end.items() if rt.env.get(i) is not None and rt.env[i] != hs]
        known = [i for i in end if rt.env.get(i) is not None]
        check(f"each container's environment read at the end of part {part} equals the one the sampler hashed when it first saw the container ({len(known)} containers)",
              len(known) > 0 and not diff, containers=len(known), differing=len(diff))
    return res


def rt_all(rt, app, t):
    return [r for r in rt.view(t) if r[4] == app]


SLOT = re.compile(r"-(\d+)-g(\d+)$")


def slot_events(rt, app, ta, tb):
    out = {}
    for e in rt.all_events:
        if e["app"] != app or not (ta - 1 <= e["t"] <= tb + 1):
            continue
        m = SLOT.search(e["name"])
        if not m:
            continue
        slot, gen = int(m.group(1)), int(m.group(2))
        out.setdefault(slot, {}).setdefault(gen, {}).setdefault(e["action"], e["t"])
    return out


def stateful_slots(rt, app, ta, tb):
    sl = slot_events(rt, app, ta, tb)
    windows = []
    per = {}
    ok = True
    for slot, gens in sorted(sl.items()):
        gl = sorted(gens)
        if len(gl) < 2:
            ok = False
            per[slot] = {"generations": gl}
            continue
        old, new = gens[gl[0]], gens[gl[-1]]
        die, create, start = old.get("die"), new.get("create"), new.get("start")
        good = die is not None and create is not None and start is not None and die <= create
        ok = ok and good
        per[slot] = {"gens": [gl[0], gl[-1]], "die_to_create_s": None if not good else round(create - die, 3),
                     "die_to_start_s": None if die is None or start is None else round(start - die, 3)}
        if die is not None and start is not None:
            windows.append((die, start, slot))
    windows.sort()
    disjoint = all(windows[i][1] <= windows[i + 1][0] for i in range(len(windows) - 1)) and len(windows) == len(sl)
    return {"ok": bool(ok and disjoint and len(sl) == PART_L["db"]), "slots": per, "disjoint": disjoint,
            "gap_between_slots_s": [round(windows[i + 1][0] - windows[i][1], 3) for i in range(len(windows) - 1)]}


def surge_order(rt, app, ta, tb):
    sl = slot_events(rt, app, ta, tb)
    per = {}
    for slot, gens in sorted(sl.items()):
        gl = sorted(gens)
        if len(gl) < 2:
            per[slot] = None
            continue
        old, new = gens[gl[0]], gens[gl[-1]]
        per[slot] = round(old["die"] - new["start"], 2) if "die" in old and "start" in new else None
    return {"old_die_minus_new_start_s": per, "all_surge": bool(per) and all(v is not None and v >= 0 for v in per.values())}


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
    RESULTS["meta"]["machines"] = [{"id": m.id, "role": m.role, "raft_role": m.raft_role} for m in c.machines.list()]
    note("cluster", leader=st.leader_id, revision=st.revision, voters=st.voter_ids)
    for v in ("s.v1", "s.v2", "s.v3", "s.r1", "s.r2", "s.r3", "s.r4", "s.r5", "t.v1", "t.v2", "L.v1", "L.v2", "sx.v1"):
        value(v)
    start_samplers()
    time.sleep(2)
    errors = {}
    gens_a = gens_l = None
    try:
        gens_a, base_a = part_a()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        errors["A"] = f"{type(e).__name__}: {str(e)[:200]}"
        check("part A ran to its end", False, error=errors["A"])
    try:
        gens_l, base_l = part_live()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        errors["L"] = f"{type(e).__name__}: {str(e)[:200]}"
        check("part 6 ran to its end", False, error=errors["L"])
    ps, ev, env = fetch_raw()
    stop_samplers()
    for m in MACHINES:
        for kind, text in (("ps", ps[m]), ("events", ev[m]), ("env", env[m])):
            with gzip.open(os.path.join(OUT, "raw", f"{m}-{kind}.log.gz"), "wt") as f:
                f.write(text)
    rt = Runtime(ps, ev, env)
    hashes = {label: hashlib.sha256(VALUES[label].encode()).hexdigest()[:12] for label in VALUES}
    try:
        A = RESULTS["steps"].get("A", {})
        if "steps" in A and "4" in A["steps"]:
            judge_runtime(rt, hashes)
        if "t_end" in RESULTS["steps"].get("L", {}):
            judge_end(rt, hashes)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        errors["judge"] = f"{type(e).__name__}: {str(e)[:200]}"
        check("the judgement of the samples ran to its end", False, error=errors["judge"])
    RESULTS["meta"]["containers_hashed"] = len(rt.env)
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
