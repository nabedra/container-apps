#!/usr/bin/env python3
"""COR-043 on a live cluster: app generation numbers are never reused.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). The expectations are in
expectations.md, written before the first run. Parts (``PARTS`` environment variable, default all):

  S   100 seeds x 30 random operations (deploy, update, restart, rollback, rotate, remove) on 3 app ids, scale 0,
      sent to the three controllers in turn; after every operation the generation of every id is read from the
      API of each controller and from the stored state (state.db) of each controller.
  L   the record's own sequence with app ``web`` (2 real pods): deploy, update twice, remove, deploy again,
      remove, deploy again; the ``nca.generation`` labels of every container created are recorded.
  R   5 seeds x 30 operations with one real pod per app (same generator).
  X1  5 seeds x 30 operations with the leader's daemon stopped before operation 8 and started before operation 22.
  X2  6 rounds: deploy, update twice, remove, restart of the daemons, deploy again, remove, restart, deploy again.

Usage: check.py OUT_DIR      (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Writes OUT_DIR/results.json, ops.jsonl.gz (one row per operation), events.jsonl.gz (containers created) and prints one
CHECK line per judged fact. Exit status 1 when a required check fails. The admin key is read by live.py and is never
printed; secret values are random, are never logged, and only their versions are.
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

from nabedra_container_apps import (  # noqa: E402
    App, Cluster, ContainerAppsError, NotFoundError, Secret, UnavailableError, TransportError, UnknownOutcomeError,
)

OUT = sys.argv[1]
PARTS = os.environ.get("PARTS", "S,L,R,X1,X2").split(",")
SEEDS_S = int(os.environ.get("SEEDS_S", "100"))
OPS_N = 30
SEEDS_R = int(os.environ.get("SEEDS_R", "5"))
SEEDS_X1 = int(os.environ.get("SEEDS_X1", "5"))
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
REG = f"{live.SUBNET}.29:5000"
IMAGE = f"{REG}/live/busybox:stable"
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
OPS = ["deploy", "update", "restart", "rollback", "rotate", "remove"]
WEIGHTS = [3, 3, 2, 2, 2, 3]
CONVERGE_WITHIN = 10.0
SETTLE_WITHIN = 60.0
RESULTS = {"checks": [], "timeline": [], "parts": {}}
OPLOG = []
T0 = time.monotonic()
DOWN = set()  # controllers stopped on purpose


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def jdefault(v):
    return str(v)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=jdefault), flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": loadavg(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:500]}")


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=jdefault)
    with gzip.open(os.path.join(OUT, "ops.jsonl.gz"), "wt") as f:
        for row in OPLOG:
            f.write(json.dumps(row, sort_keys=True, default=jdefault) + "\n")


# ------------------------------------------------------------------------------ clients and reads
KEY = live.api_key()
_local = threading.local()


def client(m):
    if not hasattr(_local, "c"):
        _local.c = {}
    if m not in _local.c:
        _local.c[m] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="8s")
    return _local.c[m]


def live_ctrls():
    return [m for m in CTRL if m not in DOWN]


def sh(*cmd, timeout=120):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def mkey(app):
    return f"pod_generation/{app}/main"


def read_stored(machine, ids):
    """Pod row generation and the stored mark of each id, from the machine's state.db."""
    apps = ",".join(f"'{i}'" for i in ids)
    keys = ",".join(f"'{mkey(i)}'" for i in ids)
    q = (f"select 'row|'||app||'|'||generation from resource where kind='pod' and name='main' and app in ({apps}); "
         f"select 'mark|'||key||'|'||value from state_meta where key in ({keys});")
    rc, out, err = sh("docker", "exec", live.container(machine), "sqlite3", "-readonly", "/var/lib/nca/state.db", q, timeout=60)
    if rc:
        raise RuntimeError(f"sqlite3 on {machine}: {err.strip()[:200]}")
    rows = {i: None for i in ids}
    marks = {i: None for i in ids}
    for line in out.splitlines():
        kind, a, b = line.split("|")
        if kind == "row":
            rows[a] = int(b)
        else:
            marks[a.split("/")[1]] = int(b)
    return {"row": rows, "mark": marks}


def read_stored_all(ids, machines):
    with concurrent.futures.ThreadPoolExecutor(len(machines)) as ex:
        futs = {m: ex.submit(read_stored, m, ids) for m in machines}
        return {m: f.result() for m, f in futs.items()}


def converge(ids, machines, within=CONVERGE_WITHIN):
    """Read the stored state of the machines until all are equal. Returns (stored, seconds, converged)."""
    t0 = time.monotonic()
    while True:
        stored = read_stored_all(ids, machines)
        vals = [json.dumps(stored[m], sort_keys=True) for m in machines]
        if len(set(vals)) == 1:
            return stored, time.monotonic() - t0, True
        if time.monotonic() - t0 > within:
            return stored, time.monotonic() - t0, False
        time.sleep(0.1)


def api_gen(m, app_id):
    """AppStatus.generation of the app through controller m; None when the app does not exist; 'ERR:...' otherwise."""
    try:
        return client(m).apps.status(app_id).generation
    except NotFoundError:
        return None
    except Exception as e:  # noqa: BLE001
        return f"ERR:{type(e).__name__}"


def attempt(fn, retry=True):
    """(kind, value): kind is ok, not_found, unknown or the error class name."""
    for k in range(2 if retry else 1):
        try:
            return "ok", fn()
        except NotFoundError as e:
            return "not_found", e
        except UnknownOutcomeError as e:
            return "unknown", e
        except (UnavailableError, TransportError) as e:
            if k == 0 and retry:
                time.sleep(2.0)
                continue
            return type(e).__name__, e
        except ContainerAppsError as e:
            return type(e).__name__, e
    return "unreachable", None


def short(e):
    return str(e).replace("\n", " ")[:160] if e is not None else ""


# ------------------------------------------------------------------------------ the definition of the record
class Track:
    """Definition 1: skipping None and repeats of the previous value, every value is above all before it."""

    def __init__(self):
        self.last = None
        self.M = None
        self.bad = []
        self.seq = []

    def see(self, v, where):
        if v is None or isinstance(v, str):
            return
        if self.M is None:
            self.M = self.last = v
            self.seq.append(v)
        elif v == self.last:
            return
        elif v > self.M:
            self.M = self.last = v
            self.seq.append(v)
        else:
            self.bad.append({"where": where, "value": v, "highest_before": self.M})
            self.last = v
            self.seq.append(v)


# ------------------------------------------------------------------------------ container recorder
EVENTS = []
EV_LOCK = threading.Lock()
RECORDERS = []


def start_recorders():
    for m in MACHINES:
        p = subprocess.Popen(["docker", "exec", live.container(m), "docker", "events", "--filter", "type=container",
                              "--filter", "event=create", "--format", "{{json .}}"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        RECORDERS.append(p)

        def pump(p=p, m=m):
            for line in p.stdout:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                at = ev.get("Actor", {}).get("Attributes", {})
                if "nca.alloc" not in at:
                    continue
                with EV_LOCK:
                    EVENTS.append({"machine": m, "timeNano": ev.get("timeNano"), "alloc": at.get("nca.alloc"),
                                   "generation": int(at["nca.generation"]) if "nca.generation" in at else None,
                                   "op": at.get("nca.op"), "allocated_at": at.get("nca.allocated_at"), "name": at.get("name")})
        threading.Thread(target=pump, daemon=True).start()
    time.sleep(1.0)


def stop_recorders():
    time.sleep(1.5)
    for p in RECORDERS:
        p.terminate()
    with gzip.open(os.path.join(OUT, "events.jsonl.gz"), "wt") as f:
        for ev in sorted(EVENTS, key=lambda e: e["timeNano"] or 0):
            f.write(json.dumps(ev, sort_keys=True) + "\n")


def containers_now(prefix):
    """Containers (any state) of the machines whose nca.alloc starts with prefix: list of dicts."""
    out = []
    for m in MACHINES:
        rc, so, se = sh("docker", "exec", live.container(m), "docker", "ps", "-a", "--no-trunc", "--filter", "label=nca.alloc", "--format",
                        '{{.Names}}|{{.State}}|{{.Label "nca.alloc"}}|{{.Label "nca.generation"}}|{{.Label "nca.op"}}')
        if rc:
            continue
        for line in so.splitlines():
            name, state, alloc, gen, op = line.split("|")
            if alloc.startswith(prefix):
                out.append({"machine": m, "name": name, "state": state, "alloc": alloc, "generation": int(gen) if gen else None, "op": op})
    return out


def wait_no_containers(app_id, within=SETTLE_WITHIN):
    t0 = time.monotonic()
    while time.monotonic() - t0 < within:
        if not containers_now(app_id + "/"):
            return True, time.monotonic() - t0
        time.sleep(0.5)
    return False, time.monotonic() - t0


def settle(app_id, want_pods, within=SETTLE_WITHIN):
    """Wait until the app is ready with want_pods pods, all of the app's current generation."""
    t0 = time.monotonic()
    last = None
    while time.monotonic() - t0 < within:
        try:
            st = client("m2").apps.status(app_id)
            pods = client("m2").apps.pods(app_id)
            last = (st.state, st.ready_pods, [p.generation for p in pods], st.generation)
            if st.state == "ready" and st.ready_pods == want_pods and len(pods) == want_pods and all(
                    p.generation == st.generation and p.ready for p in pods):
                return True, time.monotonic() - t0, last
        except NotFoundError:
            last = "not_found"
        except Exception as e:  # noqa: BLE001
            last = f"ERR:{type(e).__name__}"
        time.sleep(0.5)
    return False, time.monotonic() - t0, last


WAITS = []  # every wait_ready of parts L and L5: (label, ready or the error text)


def ready_or_note(d, label):
    """wait_ready that records a deployment which does not become ready instead of ending the run (needed by the control)."""
    try:
        d.wait_ready(timeout="3m")
        WAITS.append({"label": label, "ready": True})
        return True
    except ContainerAppsError as e:
        WAITS.append({"label": label, "ready": False, "error": f"{type(e).__name__}: {short(e)}"})
        say(f"wait_ready failed {label}: {type(e).__name__}")
        return False


# ------------------------------------------------------------------------------ declarations
def app_of(app_id, token, secret, scale, port=None):
    return App(app_id, image=IMAGE, command=["sh", "-c", LOOP], env={"V": token, "S": Secret(secret)}, reserved_cpu=0.1,
              reserved_memory="32Mi", stop_timeout="2s", port=port, scale=scale)


class IdState:
    def __init__(self, app_id, secret):
        self.id = app_id
        self.secret = secret
        self.present = False
        self.token = None
        self.gen = None          # stored row generation after the previous operation (None when absent)
        self.tokens_by_rev = {}  # cluster revision -> token of the declaration committed there
        self.stored = Track()
        self.api = Track()


def predict(st, op, rev_token):
    """Expectation M: ('gen', value) | ('same',) | ('absent',) | ('unknown',)."""
    M = st.stored.M or 0
    if op == "deploy":
        if not st.present:
            return ("gen", M + 1)
        return ("same",) if st.token == "base" else ("gen", st.gen + 1)
    if op == "update":
        return ("gen", M + 1) if not st.present else ("gen", st.gen + 1)
    if op in ("restart", "rotate"):
        return ("gen", st.gen + 1) if st.present else ("same",)
    if op == "rollback":
        if not st.present:
            return ("same",)
        if rev_token is None:
            return ("unknown",)
        return ("same",) if rev_token == st.token else ("gen", st.gen + 1)
    if op == "remove":
        return ("absent",)
    raise AssertionError(op)


def do_op(c, st, op, n, u, scale, seed):
    """Run one operation through controller client c. Returns (outcome kind, detail, rev_token, deployment revision)."""
    app_id = st.id
    rev_token = None
    if op in ("deploy", "update"):
        token = "base" if op == "deploy" else f"u{seed}x{n}"
        kind, d = attempt(lambda: c.deploy(app_of(app_id, token, st.secret, scale)))
        if kind == "ok":
            return "ok", d.action, token, d.revision
        return kind, short(d), token, None
    if op == "restart":
        kind, d = attempt(lambda: c.apps.restart(app_id), retry=False)
        return (kind, d.action if kind == "ok" else short(d), None, None)
    if op == "rotate":
        kind, d = attempt(lambda: c.secrets.set(st.secret, os.urandom(12).hex()))
        return (kind, f"version {d.version}" if kind == "ok" else short(d), None, None)
    if op == "remove":
        kind, d = attempt(lambda: c.apps.remove(app_id))
        return kind, "removed" if kind == "ok" else short(d), None, None
    if op == "rollback":
        kind, hist = attempt(lambda: c.apps.history(app_id))
        revs = [r.id for r in hist] if kind == "ok" else []
        if not revs:
            return "skipped", "no history", None, None
        r = revs[int(u * len(revs))]
        rev_token = st.tokens_by_rev.get(r)
        kind, d = attempt(lambda: c.apps.rollback(app_id, r), retry=False)
        return (kind, d.action if kind == "ok" else short(d), rev_token, d.revision if kind == "ok" else None) + ((r,),)
    raise AssertionError(op)


# ------------------------------------------------------------------------------ a seed
def run_seed(part, seed, prefix, scale, real, hooks=None):
    """30 random operations on 3 ids. Returns a summary dict; appends one row per operation to OPLOG."""
    rng = random.Random(seed)
    ids = [f"{prefix}{seed:03d}{x}" for x in "abc"]
    sts = {i: IdState(i, f"{prefix}{seed:03d}x{'abc'[k]}-sec") for k, i in enumerate(ids)}
    admin = client("m1")
    for st in sts.values():
        admin.secrets.set(st.secret, os.urandom(12).hex())
    summary = {"part": part, "seed": seed, "ids": ids, "ops": 0, "s1_bad": [], "s2_bad": [], "s3_bad": [], "model_diff": [],
               "unknown": 0, "refused": [], "skipped": 0, "not_converged": 0, "converge_ms": [], "op_ms": [], "kinds": {}}
    for n in range(OPS_N):
        i = rng.choice(ids)
        op = rng.choices(OPS, WEIGHTS)[0]
        u = rng.random()
        if hooks:
            hooks(n, summary)
        st = sts[i]
        order = [CTRL[(seed + n + k) % 3] for k in range(3)]
        ctrl = next(m for m in order if m not in DOWN)
        pred_pre = None
        t0 = time.monotonic()
        res = do_op(client(ctrl), st, op, n, u, scale, seed)
        kind, detail, rev_token, drev = res[0], res[1], res[2], res[3]
        op_ms = (time.monotonic() - t0) * 1000
        # the prediction uses the state before the operation
        pred = None if kind in ("unknown", "skipped") else predict(st, op, rev_token)
        before_gen, before_present, before_M = st.gen, st.present, st.stored.M
        # state after: wait for the three controllers, then read
        ms = live_ctrls()
        stored, conv_s, conv_ok = converge(ids, ms)
        if real:
            # a pod must settle before the next operation: ready with one pod of the current generation
            wm = stored[ctrl]["row"][i]
            if wm is not None and op != "remove":
                want = 1
                ok, secs, last = settle(i, want)
                if not ok:
                    summary.setdefault("settle_fail", []).append({"n": n, "op": op, "id": i, "last": str(last)})
            if op == "remove":
                ok, secs = wait_no_containers(i)
                if not ok:
                    summary.setdefault("gone_fail", []).append({"n": n, "id": i})
            stored, conv_s2, conv_ok2 = converge(ids, ms)
            conv_ok = conv_ok and conv_ok2
        api = {m: {x: api_gen(m, x) for x in ids} for m in ms}
        w = stored[ctrl]
        after = w["row"][i]
        # S1: Definition 1 on the writer's stored rows and on the writer's API reads, for every id
        for x in ids:
            sts[x].stored.see(w["row"][x], f"seed {seed} op {n} {op} {i}")
            sts[x].api.see(api[ctrl][x], f"seed {seed} op {n} {op} {i}")
        # S2: a deploy/update of an absent id reads M+1 exactly
        if op in ("deploy", "update") and kind == "ok" and not before_present and before_M:
            if after != before_M + 1 or api[ctrl][i] != before_M + 1:
                summary["s2_bad"].append({"n": n, "op": op, "id": i, "before_M": before_M, "stored": after, "api": api[ctrl][i]})
        # S3: every controller agrees (stored and API), the mark equals the highest generation read
        for x in ids:
            for m in ms:
                if api[m][x] != stored[m]["row"][x]:
                    summary["s3_bad"].append({"n": n, "what": "api vs stored", "id": x, "machine": m, "api": api[m][x], "stored": stored[m]["row"][x]})
                mk = stored[m]["mark"][x]
                if mk != sts[x].stored.M:
                    summary["s3_bad"].append({"n": n, "what": "mark vs highest read", "id": x, "machine": m, "mark": mk, "highest": sts[x].stored.M})
        if not conv_ok:
            summary["not_converged"] += 1
            summary["s3_bad"].append({"n": n, "what": "not converged", "within": CONVERGE_WITHIN})
        # model M
        if pred is not None:
            if pred[0] == "gen":
                good = after == pred[1]
            elif pred[0] == "same":
                good = after == before_gen
            elif pred[0] == "absent":
                good = after is None
            else:
                good = True
            if not good:
                summary["model_diff"].append({"n": n, "op": op, "id": i, "pred": list(pred), "before": before_gen, "after": after, "outcome": kind, "detail": detail})
        else:
            summary["unknown"] += 1 if kind == "unknown" else 0
            summary["skipped"] += 1 if kind == "skipped" else 0
        if kind not in ("ok", "skipped", "unknown"):
            summary["refused"].append({"n": n, "op": op, "id": i, "kind": kind, "detail": detail})
        # update the model state from what is read
        st.present = after is not None
        st.gen = after
        if kind == "ok":
            if op in ("deploy", "update"):
                st.token = rev_token
                if detail != "unchanged":
                    st.tokens_by_rev[drev] = rev_token
            elif op == "rollback":
                if rev_token is not None:
                    st.token = rev_token
                if drev is not None and detail != "unchanged":
                    st.tokens_by_rev[drev] = rev_token
        if op == "remove" and kind == "ok":
            st.token = None
        summary["ops"] += 1
        summary["kinds"][f"{op}:{kind}"] = summary["kinds"].get(f"{op}:{kind}", 0) + 1
        summary["converge_ms"].append(round(conv_s * 1000))
        summary["op_ms"].append(round(op_ms))
        OPLOG.append({"part": part, "seed": seed, "n": n, "op": op, "id": i, "controller": ctrl, "down": sorted(DOWN), "kind": kind,
                      "detail": detail, "before": before_gen, "after": after, "pred": list(pred) if pred else None,
                      "api": api, "stored": {m: stored[m] for m in ms}, "converged": conv_ok, "converge_ms": round(conv_s * 1000),
                      "op_ms": round(op_ms)})
    summary["s1_bad"] = [b for x in ids for b in sts[x].stored.bad] + [dict(b, source="api") for x in ids for b in sts[x].api.bad]
    summary["sequences"] = {x: sts[x].stored.seq for x in ids}
    summary["api_sequences"] = {x: sts[x].api.seq for x in ids}
    # S5 (informational): the deployment table never goes down for an id
    try:
        summary["deployment_generations"] = deployment_gens(ids)
    except Exception as e:  # noqa: BLE001
        summary["deployment_generations"] = f"ERR {e}"
    # cleanup (not judged)
    for st in sts.values():
        attempt(lambda: client(CTRL[0] if CTRL[0] not in DOWN else live_ctrls()[0]).apps.remove(st.id))
    for st in sts.values():
        attempt(lambda: client(live_ctrls()[0]).secrets.remove(st.secret))
    if real:
        for st in sts.values():
            wait_no_containers(st.id)
    return summary


def deployment_gens(ids):
    out = {}
    m = live_ctrls()[0]
    apps = ",".join(f"'{i}'" for i in ids)
    rc, so, se = sh("docker", "exec", live.container(m), "sqlite3", "-readonly", "/var/lib/nca/state.db",
                    f"select seq||'|'||resource_id||'|'||targets from deployment where kind='app' and resource_id in ({apps}) order by seq;", timeout=60)
    for line in so.splitlines():
        seq, rid, targets = line.split("|", 2)
        for t in json.loads(targets):
            out.setdefault(t["app"], []).append(t.get("generation"))
    return out


def judge_part(name, summaries, required=True):
    s1 = sum(len(s["s1_bad"]) for s in summaries)
    s2 = sum(len(s["s2_bad"]) for s in summaries)
    s3 = sum(len(s["s3_bad"]) for s in summaries)
    md = sum(len(s["model_diff"]) for s in summaries)
    ops = sum(s["ops"] for s in summaries)
    ids = sum(len(s["ids"]) for s in summaries)
    kinds = {}
    for s in summaries:
        for k, v in s["kinds"].items():
            kinds[k] = kinds.get(k, 0) + v
    redeploys = sum(1 for r in OPLOG if r["part"] == name and r["op"] in ("deploy", "update") and r["kind"] == "ok" and r["before"] is None
                    and r["after"] is not None and r["after"] > 1)
    check(f"{name} S1: Definition 1 holds for every id (stored rows and API reads), {ids} ids, {ops} operations", s1 == 0, violations=s1,
          examples=[b for s in summaries for b in s["s1_bad"]][:5])
    check(f"{name} S2: every deploy of a removed id reads highest+1 ({redeploys} re-deploys above generation 1)", s2 == 0, violations=s2,
          examples=[b for s in summaries for b in s["s2_bad"]][:5])
    check(f"{name} S3: API of each controller equals its stored row, stored rows equal on controllers, mark equals highest read, all converged", s3 == 0,
          violations=s3, examples=[b for s in summaries for b in s["s3_bad"]][:5])
    check(f"{name} S4: model M (each operation's effect on the generation as the table says)", md == 0, required=False, differences=md,
          examples=[b for s in summaries for b in s["model_diff"]][:8], operations=kinds)
    dep_bad = [s["seed"] for s in summaries if isinstance(s["deployment_generations"], dict)
               and any(v != sorted(v) for v in s["deployment_generations"].values())]
    check(f"{name} S5: deployment table generations never go down (informational)", not dep_bad, required=False, seeds=dep_bad[:10])
    RESULTS["parts"][name] = {"seeds": [s["seed"] for s in summaries], "ops": ops, "kinds": kinds, "redeploys_above_1": redeploys,
                              "converge_ms_max": max((max(s["converge_ms"]) for s in summaries), default=0),
                              "converge_ms_mean": round(sum(sum(s["converge_ms"]) for s in summaries) / max(1, ops)),
                              "op_ms_mean": round(sum(sum(s["op_ms"]) for s in summaries) / max(1, ops)),
                              "unknown": sum(s["unknown"] for s in summaries), "skipped": sum(s["skipped"] for s in summaries),
                              "refused": [r for s in summaries for r in s["refused"]][:40],
                              "refused_count": sum(len(s["refused"]) for s in summaries),
                              "settle_fail": [r for s in summaries for r in s.get("settle_fail", [])],
                              "gone_fail": [r for s in summaries for r in s.get("gone_fail", [])],
                              "sequences": {s["seed"]: s["sequences"] for s in summaries}}
    return s1 == 0 and s2 == 0 and s3 == 0


# ------------------------------------------------------------------------------ part S
def part_s():
    summaries = []
    for seed in range(1, SEEDS_S + 1):
        s = run_seed("S", seed, "c43s", 0, False)
        summaries.append(s)
        if seed % 10 == 0 or s["s1_bad"] or s["s2_bad"]:
            note("S seed", seed=seed, s1=len(s["s1_bad"]), s2=len(s["s2_bad"]), s3=len(s["s3_bad"]), model_diff=len(s["model_diff"]),
                 ops_ms=round(sum(s["op_ms"]) / len(s["op_ms"])), conv_ms=round(sum(s["converge_ms"]) / len(s["converge_ms"])))
        save()
    judge_part("S", summaries)
    return summaries


# ------------------------------------------------------------------------------ part R
def part_r():
    summaries = []
    for seed in range(1, SEEDS_R + 1):
        s = run_seed("R", seed, "c43r", 1, True)
        summaries.append(s)
        note("R seed", seed=seed, s1=len(s["s1_bad"]), s2=len(s["s2_bad"]), s3=len(s["s3_bad"]), model_diff=len(s["model_diff"]),
             settle_fail=len(s.get("settle_fail", [])), gone_fail=len(s.get("gone_fail", [])))
        save()
    judge_part("R", summaries)
    # R1: container labels per id, from the create events
    bad = []
    n_containers = 0
    ids = [i for s in summaries for i in s["ids"]]
    with EV_LOCK:
        evs = sorted(EVENTS, key=lambda e: e["timeNano"] or 0)
    for i in ids:
        t = Track()
        for e in evs:
            if e["alloc"].startswith(i + "/") and e["op"] == "instance":
                n_containers += 1
                t.see(e["generation"], f"{e['machine']} {e['name']}")
        bad += [dict(b, id=i) for b in t.bad]
    check(f"R R1: labels nca.generation of the {n_containers} containers created for {len(ids)} ids follow Definition 1", not bad and n_containers > 0,
          violations=len(bad), examples=bad[:5], containers=n_containers)
    return summaries


# ------------------------------------------------------------------------------ part X1
def part_x1():
    summaries = []
    info = []
    for seed in range(1001, 1001 + SEEDS_X1):
        state = {}

        def hooks(n, summary, seed=seed, state=state):
            if n == 8:
                lid = live.cli("m1", "cluster", "status")["leader_id"]
                old = "m" + str(int(lid))
                state["old"] = old
                state["t_stop"] = time.monotonic()
                sh("docker", "exec", live.container(old), "systemctl", "stop", "nca", timeout=120)
                DOWN.add(old)
                note("X1 stopped leader", seed=seed, machine=old)
            if n == 10 and "old" in state:
                # the new leader, read through a controller that is up (after operations 8 and 9 were done)
                other = next(m for m in CTRL if m not in DOWN)
                try:
                    new = "m" + str(int(live.cli(other, "cluster", "status")["leader_id"]))
                except Exception as e:  # noqa: BLE001
                    new = f"ERR {e}"
                state["new"] = new
                note("X1 leader after stop", seed=seed, old=state["old"], new=new, seconds=round(time.monotonic() - state["t_stop"], 1))
            if n == 22 and "old" in state:
                sh("docker", "exec", live.container(state["old"]), "systemctl", "start", "nca", timeout=120)
                t0 = time.monotonic()
                while time.monotonic() - t0 < 60:
                    try:
                        client(state["old"]).status()
                        break
                    except Exception:  # noqa: BLE001
                        time.sleep(1)
                DOWN.discard(state["old"])
                note("X1 started again", seed=seed, machine=state["old"], seconds=round(time.monotonic() - t0, 1))

        try:
            s = run_seed("X1", seed, "c43x", 0, False, hooks=hooks)
        finally:
            DOWN.clear()
        s["leader"] = {k: state.get(k) for k in ("old", "new")}
        summaries.append(s)
        info.append({"seed": seed, **s["leader"]})
        save()
    ok = judge_part("X1", summaries)
    changed = all(i.get("new") and not str(i["new"]).startswith("ERR") and i["new"] != i["old"] for i in info)
    check("X1 X1a: a different controller leads after the stop of the leader, in every seed", changed, leaders=info)
    return summaries


# ------------------------------------------------------------------------------ part X2
def wait_cluster(machines, within=90):
    """Until every machine's API answers and names a leader."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < within:
        try:
            if all(client(m).status().leader_id for m in machines):
                return time.monotonic() - t0
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    return None


def mainpid(m):
    return sh("docker", "exec", live.container(m), "systemctl", "show", "-p", "MainPID", "--value", "nca")[1].strip()


def restart_daemons(which):
    """Restart the daemons of all 3 controllers at once, or of the leader only. Returns {machine: [pid before, pid after]}."""
    names = list(CTRL) if which == "all" else ["m" + str(int(live.cli("m1", "cluster", "status")["leader_id"]))]
    before = {m: mainpid(m) for m in names}
    with concurrent.futures.ThreadPoolExecutor(len(names)) as ex:
        list(ex.map(lambda m: sh("docker", "exec", live.container(m), "systemctl", "restart", "nca", timeout=180), names))
    return {m: [before[m], mainpid(m)] for m in names}


def part_x2():
    rows = []
    for r in range(1, 7):
        which = "all" if r <= 3 else "leader"
        i = f"c43x{r}"
        sec = f"c43x{r}-sec"
        admin = client("m1")
        admin.secrets.set(sec, os.urandom(12).hex())
        seq = []
        marks = []
        bad = []

        def read(label):
            stored, secs, ok = converge([i], CTRL)
            api = {m: api_gen(m, i) for m in CTRL}
            seq.append({"step": label, "row": stored["m1"]["row"][i], "mark": stored["m1"]["mark"][i], "api": api, "converged": ok})
            return stored, api, ok

        def deploy(token):
            return attempt(lambda: client(CTRL[len(seq) % 3]).deploy(app_of(i, token, sec, 0)))

        deploy("base"); read("deploy 1")
        deploy("v2"); read("update 2")
        deploy("v3"); read("update 3")
        attempt(lambda: client("m2").apps.remove(i)); read("removed")
        before = restart_daemons(which)
        waited = wait_cluster(CTRL)
        read("after restart 1")
        deploy("v3"); read("deploy again 4")
        attempt(lambda: client("m4").apps.remove(i)); read("removed again")
        before2 = restart_daemons(which)
        waited2 = wait_cluster(CTRL)
        read("after restart 2")
        deploy("v3"); read("deploy again 5")
        want = {"deploy 1": 1, "update 2": 2, "update 3": 3, "removed": None, "after restart 1": None, "deploy again 4": 4,
                "removed again": None, "after restart 2": None, "deploy again 5": 5}
        wmark = {"deploy 1": 1, "update 2": 2, "update 3": 3, "removed": 3, "after restart 1": 3, "deploy again 4": 4,
                 "removed again": 4, "after restart 2": 4, "deploy again 5": 5}
        for s in seq:
            if s["row"] != want[s["step"]] or any(v != want[s["step"]] for v in s["api"].values()) or s["mark"] != wmark[s["step"]] or not s["converged"]:
                bad.append(s)
        # the same on the other controllers' stored state
        attempt(lambda: client("m1").apps.remove(i))
        attempt(lambda: client("m1").secrets.remove(sec))
        pid_bad = [m for pids in (before, before2) for m, (a, b) in pids.items() if not a or not b or a == b]
        rows.append({"round": r, "restart": which, "restarted": [before, before2], "waited_s": [waited, waited2], "steps": seq, "bad": bad,
                     "pid_unchanged": pid_bad, "api_after_restart": [waited is not None, waited2 is not None]})
        note("X2 round", round=r, restart=which, bad=len(bad), waited=[waited, waited2])
        save()
    allbad = [b for r in rows for b in r["bad"]]
    check("X2 X2a: generation 1,2,3, removal keeps the stored mark 3, restart of the daemons keeps it, deploy again reads 4, then 5 (API and stored, 3 controllers)",
          not allbad, violations=len(allbad), examples=allbad[:4])
    pid_bad = [(r["round"], r["pid_unchanged"]) for r in rows if r["pid_unchanged"]]
    no_api = [r["round"] for r in rows if not all(r["api_after_restart"])]
    check("X2 X2b: every restart replaced the daemon's process (main pid differs on each restarted controller, 24 daemon restarts: rounds 1-3, 3 daemons x 2, rounds 4-6, the leader x 2) "
          "and the 3 APIs named a leader afterwards", not pid_bad and not no_api, pid_unchanged=pid_bad, no_api=no_api)
    RESULTS["parts"]["X2"] = rows
    return rows


# ------------------------------------------------------------------------------ part L
def part_l():
    app_id = "web"
    sec = "web-sec"
    admin = client("m1")
    admin.secrets.set(sec, os.urandom(12).hex())
    steps = []
    track_api = Track()
    track_stored = Track()

    def snapshot(label):
        stored, secs, ok = converge([app_id], CTRL)
        api = {m: api_gen(m, app_id) for m in CTRL}
        pods = []
        try:
            pods = [(p.slot, p.generation, p.ready, p.state) for p in client("m2").apps.pods(app_id)]
        except Exception:  # noqa: BLE001
            pass
        cont = containers_now("web/")
        s = {"step": label, "stored": {m: stored[m]["row"][app_id] for m in CTRL}, "marks": {m: stored[m]["mark"][app_id] for m in CTRL},
             "api": api, "pods": pods, "containers": cont, "converged": ok}
        steps.append(s)
        track_api.see(api["m2"], label)
        track_stored.see(stored["m1"]["row"][app_id], label)
        note("L step", step=label, stored=s["stored"], api=api, pod_generations=[p[1] for p in pods],
             container_labels=sorted((c["machine"], c["generation"], c["state"]) for c in cont))
        return s

    def dep(token, label, ctrl):
        d = client(ctrl).deploy(app_of(app_id, token, sec, 2))
        ready_or_note(d, "L " + label)
        t0 = time.monotonic()
        while time.monotonic() - t0 < SETTLE_WITHIN:  # the pods of the older generation have left
            running = [c for c in containers_now("web/") if c["state"] == "running"]
            if len(running) == 2 and len({c["generation"] for c in running}) == 1:
                break
            time.sleep(0.5)
        return snapshot(label)

    s1 = dep("v0", "deploy", "m1")
    s2 = dep("v1", "update 1", "m2")
    s3 = dep("v2", "update 2", "m4")
    client("m1").apps.remove(app_id)
    ok, secs = wait_no_containers(app_id)
    s4 = snapshot("removed")
    s5 = dep("v2", "deploy again 1", "m2")
    client("m4").apps.remove(app_id)
    ok2, secs2 = wait_no_containers(app_id)
    s6 = snapshot("removed again")
    s7 = dep("v2", "deploy again 2", "m1")
    client("m1").apps.remove(app_id)
    wait_no_containers(app_id)
    snapshot("removed last")
    attempt(lambda: client("m1").secrets.remove(sec))
    time.sleep(1.5)
    with EV_LOCK:
        evs = [e for e in sorted(EVENTS, key=lambda e: e["timeNano"] or 0) if e["alloc"].startswith("web/") and e["op"] == "instance"]

    def gens(s):
        return {"stored": set(s["stored"].values()), "api": set(s["api"].values()), "pods": {p[1] for p in s["pods"]}}

    g = s1["stored"]["m1"]
    check("L L1: deploy and two updates read g, g+1, g+2 (g = 1 for the fresh id) on API, 3 stored rows and every Pod.generation; 2 pods ready each time",
          [gens(x) for x in (s1, s2, s3)] == [{"stored": {k}, "api": {k}, "pods": {k}} for k in (1, 2, 3)] and all(len(x["pods"]) == 2 for x in (s1, s2, s3)),
          gens=[{k: sorted(v) for k, v in gens(x).items()} for x in (s1, s2, s3)])
    labels = lambda s: sorted(c["generation"] for c in s["containers"] if c["state"] == "running")  # noqa: E731
    check("L L1b: the running containers of g, g+1, g+2 carry nca.generation 1,1 / 2,2 / 3,3 (2 each)", [labels(x) for x in (s1, s2, s3)] == [[1, 1], [2, 2], [3, 3]],
          labels=[labels(x) for x in (s1, s2, s3)])
    check("L removal: no container of web and no pod row after each removal, the stored mark stays", ok and ok2 and all(v is None for v in s4["stored"].values())
          and set(s4["marks"].values()) == {3}, seconds=[round(secs, 1), round(secs2, 1)], marks=s4["marks"])
    ev_after = lambda lo, hi: sorted({e["generation"] for e in evs if lo <= (e["timeNano"] or 0) < hi})  # noqa: E731
    check("L L2: after the first re-deploy the generation (API, 3 stored rows, every Pod.generation) is above g+2 (=3) and every running container's label is the same",
          all(v > 3 for v in gens(s5)["stored"] | gens(s5)["api"] | gens(s5)["pods"]) and len(gens(s5)["stored"]) == 1
          and labels(s5) == [min(gens(s5)["stored"])] * 2 and min(gens(s5)["stored"]) > 3, stored=sorted(gens(s5)["stored"]), labels=labels(s5),
          pods=sorted(gens(s5)["pods"]))
    first_re = min(gens(s5)["stored"])
    check("L L3: after the second removal and deploy the generation and the labels are above the first re-deploy's",
          min(gens(s7)["stored"]) > first_re and labels(s7) == [min(gens(s7)["stored"])] * 2 and all(v > first_re for v in gens(s7)["pods"] | gens(s7)["api"]),
          stored=sorted(gens(s7)["stored"]), first_redeploy=first_re, labels=labels(s7))
    t = Track()
    for e in evs:
        t.see(e["generation"], f"{e['machine']} {e['name']}")
    check(f"L L4: the {len(evs)} containers created for web, by creation time, follow Definition 1 on nca.generation; stored and API sequences too",
          not t.bad and not track_api.bad and not track_stored.bad and len(evs) >= 10, label_sequence=t.seq, violations=t.bad[:5],
          api_seq=track_api.seq, stored_seq=track_stored.seq, containers=len(evs))
    RESULTS["parts"]["L"] = {"steps": steps, "events": evs}
    save()


def part_l2():
    """L5: restart, rotated secret and rollback with real pods (2) on the app web2, steps with the expected generation."""
    app_id = "web2"
    sec = "web2-sec"
    admin = client("m1")
    admin.secrets.set(sec, os.urandom(12).hex())
    steps = []

    def wait_pods(label):
        t0 = time.monotonic()
        while time.monotonic() - t0 < SETTLE_WITHIN:
            running = [c for c in containers_now("web2/") if c["state"] == "running"]
            if len(running) == 2 and len({c["generation"] for c in running}) == 1:
                ok, secs, last = settle(app_id, 2, SETTLE_WITHIN)
                break
            time.sleep(0.5)
        stored, secs, ok = converge([app_id], CTRL)
        api = {m: api_gen(m, app_id) for m in CTRL}
        pods = [(p.slot, p.generation) for p in client("m2").apps.pods(app_id)]
        cont = [c for c in containers_now("web2/") if c["state"] == "running"]
        s = {"step": label, "stored": {m: stored[m]["row"][app_id] for m in CTRL}, "marks": {m: stored[m]["mark"][app_id] for m in CTRL},
             "api": api, "pods": pods, "labels": sorted(c["generation"] for c in cont), "converged": ok}
        steps.append(s)
        note("L5 step", **{k: v for k, v in s.items() if k != "step"}, step=label)
        return s

    first = client("m1").deploy(app_of(app_id, "v0", sec, 2))
    ready_or_note(first, "L5 deploy")
    wait_pods("deploy")
    ready_or_note(client("m2").deploy(app_of(app_id, "v1", sec, 2)), "L5 update")
    wait_pods("update")
    client("m4").apps.restart(app_id)
    wait_pods("restart")
    client("m1").secrets.set(sec, os.urandom(12).hex())
    wait_pods("rotated secret")
    client("m2").apps.rollback(app_id, first.revision)
    wait_pods("rollback to the first revision")
    client("m4").apps.remove(app_id)
    wait_no_containers(app_id)
    steps.append({"step": "removed", "stored": read_stored("m1", [app_id])})
    ready_or_note(client("m1").deploy(app_of(app_id, "v1", sec, 2)), "L5 deploy again")
    wait_pods("deploy again")
    client("m1").apps.remove(app_id)
    wait_no_containers(app_id)
    attempt(lambda: client("m1").secrets.remove(sec))
    time.sleep(1.5)
    live_steps = [x for x in steps if "api" in x]
    want = [1, 2, 3, 4, 5, 6]
    got = [sorted(set(x["stored"].values())) for x in live_steps]
    ok = got == [[w] for w in want] and all(sorted(set(x["api"].values())) == [w] and {p[1] for p in x["pods"]} == {w} and x["labels"] == [w, w]
                                            for x, w in zip(live_steps, want)) and all(x["converged"] for x in live_steps)
    check("L L5: web2 with 2 real pods: deploy, update, restart, rotated secret, rollback, remove, deploy again read generations 1,2,3,4,5,6 on API, 3 stored rows, "
          "every Pod.generation, and the labels of the 2 running containers", ok, expected=want, stored=got,
          labels=[x["labels"] for x in live_steps])
    with EV_LOCK:
        evs = [e for e in sorted(EVENTS, key=lambda e: e["timeNano"] or 0) if e["alloc"].startswith("web2/") and e["op"] == "instance"]
    t = Track()
    for e in evs:
        t.see(e["generation"], f"{e['machine']} {e['name']}")
    check(f"L L5b: the {len(evs)} containers created for web2, by creation time, follow Definition 1 on nca.generation",
          not t.bad and len(evs) >= 12, label_sequence=t.seq, violations=t.bad[:5], containers=len(evs))
    RESULTS["parts"]["L5"] = {"steps": steps, "events": evs}
    check("L waits: every deployment of L and L5 became ready within 3 min", all(w["ready"] for w in WAITS), waits=len(WAITS),
          not_ready=[w for w in WAITS if not w["ready"]])
    save()


# ------------------------------------------------------------------------------ main
def main():
    os.makedirs(OUT, exist_ok=True)
    note("start", parts=PARTS, load=loadavg())
    start_recorders()
    try:
        for name, fns in (("S", [part_s]), ("L", [part_l, part_l2]), ("R", [part_r]), ("X1", [part_x1]), ("X2", [part_x2])):
            if name not in PARTS:
                continue
            for fn in fns:
                try:
                    fn()
                except Exception as e:  # noqa: BLE001
                    DOWN.clear()
                    check(f"{name} {fn.__name__}: the part ran to its end", False, error=f"{type(e).__name__}: {short(e)}")
    finally:
        stop_recorders()
        save()
    failed = [c for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    note("done", checks=len(RESULTS["checks"]), failed=len(failed))
    for c in failed:
        print("FAILED " + c["check"])
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
