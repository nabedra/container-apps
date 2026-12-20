#!/usr/bin/env python3
"""COR-038 on a live cluster: scale changes add and release the highest slots.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). Standard library and the SDK of
this clone. Usage:  check.py OUT_DIR [--batches N] [--budget-min 45]

What it does (everything below is fixed before the run; see the evidence note):

1. Directed part (the record's PASS text), app ``web``: ``scale=2`` ready at generation g, then ``scale=5`` (120 s),
   ``scale=1`` (60 s), ``scale=0`` (60 s), ``scale=3`` (120 s), ``apps.restart``, then a redeploy that changes ``env``
   (a rollout). Then app ``lv`` (3 pods, HTTP health): the health file of slot 1 is deleted so that its live check
   fails and the pod is restarted by the platform.
2. Sequences: batches of 21 apps (20 stateless apps and 1 app with a ``local`` volume), each app with its own seed
   (seeds 1, 2, 3, ... in order of the batches). Seed s gives ``random.Random(s)``: 20 values ``randint(0, 8)``
   (impatient apps, seed divisible by 4 and not the volume app: 40 values, applied two at a time, the second one
   sent right after the first returned, judged only after the second settled). All apps of a batch change scale in
   the same round (20 rounds); every round is judged for every app once its state has settled.
3. After batch 1, the volume app is brought to scale 3, restarted and rolled out (env change); slots and volume
   ids must stay.

A "settled" state of an app: the API says ``desired_pods == N``, exactly the slots 0..N-1 each with one pod that is
``ready`` at one generation, AND the machines' Docker lists exactly N containers of the app (any state), one per
``nca.alloc`` label ``<app>/main/<k>`` for k in 0..N-1, all ``running``; both on two polls in a row (2 s apart).
The hard limit for settling is 300 s (a failure when missed). The bounds of the record (120 s up, 60 s down) are
judged for ``web`` and reported for the sequences.

Writes OUT_DIR/results.json, rounds.jsonl, events-<machine>.log and prints one CHECK line per judged sentence.
The admin key is read by live.py and never printed.
"""
import concurrent.futures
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

from nabedra_container_apps import App, Cluster, NotFoundError, Volume  # noqa: E402

OUT = sys.argv[1]
ARGS = sys.argv[2:]
BATCHES = int(ARGS[ARGS.index("--batches") + 1]) if "--batches" in ARGS else 5
BUDGET_MIN = float(ARGS[ARGS.index("--budget-min") + 1]) if "--budget-min" in ARGS else 45.0
FIRST_BATCH = int(ARGS[ARGS.index("--first-batch") + 1]) if "--first-batch" in ARGS else 0  # continue a run: batches before it are skipped
SKIP_DIRECTED = "--skip-directed" in ARGS  # continue a run: the directed part of the first run is not repeated
SMOKE = "--smoke" in ARGS  # harness shake-down only: 3 apps, 3 rounds, shorter directed plan; never used as evidence
MACHINES = ["m1", "m2", "m3", "m4"]
ENDPOINTS = ["m2", "m4", "m1"]
REG = f"{live.SUBNET}.29:5000"
IMG = f"{REG}/live/busybox:stable"
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
VOL_PREP = ('[ -f /data/token ] || head -c 12 /dev/urandom | od -An -tx1 | tr -d " \\n" > /data/token; '
            '[ -f /data/slot ] || echo "$NCA_SLOT" > /data/slot; date +%s >> /data/starts; ')
HTTP = ('mkdir -p /www; echo ok > /www/health; httpd -f -p 8080 -h /www & '
        'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done')
RES = dict(reserved_cpu=0.02, reserved_memory="16Mi")
HARD_LIMIT = 300.0
BOUND_UP, BOUND_DOWN = 120.0, 60.0
BATCH_SIZE = 3 if SMOKE else 21
MAX_SEEDS = 3 if SMOKE else 100
ROUNDS = 3 if SMOKE else 20
RESULTS = {"checks": [], "timeline": [], "meta": {}}
T0 = time.monotonic()
KEY = None
CLIENTS = {}
ALLOC_RE = re.compile(r"^([^/]+)/([^/]+)/(\d+)$")
EVENT_ACTIONS = {"die", "kill", "stop", "start", "restart", "oom", "destroy"}


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=str)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str), flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": loadavg(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:500]}")


def client(m):
    k = (threading.get_ident(), m)
    if k not in CLIENTS:
        CLIENTS[k] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="8s")
    return CLIENTS[k]


def api(fn, tries=2):
    err = None
    for attempt in range(tries):
        for m in ENDPOINTS:
            try:
                return fn(client(m))
            except NotFoundError:
                raise
            except Exception as e:  # noqa: BLE001
                err = e
        time.sleep(1.0)
    raise err


POOL = concurrent.futures.ThreadPoolExecutor(24)  # threads are reused, so each keeps its API clients


def parallel(fn, items, workers=None):
    items = list(items)
    if not items:
        return {}
    return dict(zip(items, POOL.map(fn, items)))


# ----------------------------------------------------------------------------------- the machines' Docker

def inspect_machine(m):
    script = ("ids=$(docker ps -a -q --no-trunc); [ -z \"$ids\" ] || docker inspect --format "
              "'{{.Id}}|{{index .Config.Labels \"nca.alloc\"}}|{{index .Config.Labels \"nca.generation\"}}|{{.State.Status}}|"
              "{{.State.StartedAt}}|{{.RestartCount}}|{{.Name}}|{{.Image}}' $ids")
    rows = []
    for line in live.mx(m, "sh", "-c", script, check=False, timeout=60).splitlines():
        parts = line.split("|")
        if len(parts) != 8:
            continue
        cid, alloc, gen, state, started, restarts, name, image = parts
        mt = ALLOC_RE.match(alloc)
        if not mt:
            continue
        rows.append({"machine": m, "id": cid, "alloc": alloc, "app": mt.group(1), "pod": mt.group(2), "slot": int(mt.group(3)),
                     "gen": gen, "state": state, "started": started, "restarts": int(restarts), "name": name, "image": image})
    return rows


def snapshot():
    got = parallel(inspect_machine, MACHINES, 4)
    return [r for m in MACHINES for r in got[m]]


def rows_of(snap, app):
    return sorted((r for r in snap if r["app"] == app), key=lambda r: (r["slot"], r["id"]))


def key_of(r):
    return (r["id"], r["started"], r["restarts"], r["state"])


def nca(*args):
    for m in ("m1", "m2", "m4"):
        r = subprocess.run(["docker", "exec", live.container(m), "nca", *args], capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            return r.stdout
    return None


# ----------------------------------------------------------------------------------- one app and its settled state

class AppRun:
    def __init__(self, app_id, seed=None, vol=False, impatient=False, scale=2):
        self.id, self.seed, self.vol, self.impatient = app_id, seed, vol, impatient
        self.cur = scale
        self.g = None
        self.rows = []
        self.base_image = None
        self.dead = None
        self.vol_ids = {}  # slot -> volume id first seen
        self.tokens = {}   # slot -> token first read
        self.env = None
        if seed is not None:
            rng = random.Random(seed)
            self.values = [rng.randint(0, 8) for _ in range(40 if impatient else ROUNDS)]
        else:
            self.values = []

    def decl(self, scale, env=None):
        kw = dict(RES)
        if self.vol:
            return App(self.id, image=IMG, port=None, command=["sh", "-c", VOL_PREP + LOOP], scale=scale, env=env or {},
                       volumes={"/data": Volume("data", type="local", size="64Mi")}, **{**kw, "reserved_memory": "16Mi"})
        return App(self.id, image=IMG, port=None, command=["sh", "-c", LOOP], scale=scale, env=env or {}, **kw)


def read_app(app):
    def f(c):
        return c.apps.status(app), c.apps.pods(app)
    return api(f)


def settled_api(st, pods, n, g=None, gmin=None):
    slots = sorted(p.slot for p in pods)
    if st.desired_pods != n or slots != list(range(n)):
        return False
    if any(not (p.ready and p.state == "ready") for p in pods):
        return False
    gens = {p.generation for p in pods}
    if g is not None:
        return st.generation == g and gens <= {g}
    if gmin is not None:
        return st.generation > gmin and gens <= {st.generation}
    return True


def settled_docker(rows, n, gen):
    if [r["slot"] for r in rows] != list(range(n)):
        return False
    if any(r["state"] != "running" for r in rows):
        return False
    return gen is None or all(r["gen"] == str(gen) for r in rows)


def settle_all(expects, hard=HARD_LIMIT):
    """expects: {app: {"n": N, "g": g or None, "gmin": g or None}}. Polls every 2 s, API first then the machines'
    Docker. An app is settled when both agree on two polls in a row; the time is that of the first of the two.
    Returns {app: {"t": wall time of first poll, "st", "pods", "rows"} or None (not settled in ``hard`` s, with "last")}."""
    pending = dict(expects)
    streak, out, last = {}, {}, {}
    t_start = time.monotonic()
    while pending and time.monotonic() - t_start < hard:
        t_poll = time.time()
        reads = parallel(lambda a: _safe_read(a), list(pending))
        snap = snapshot()
        for a in list(pending):
            e = pending[a]
            rd = reads[a]
            if rd is None:
                streak.pop(a, None)
                continue
            st, pods = rd
            rows = rows_of(snap, a)
            gen_for_docker = e["g"] if e["g"] is not None else (st.generation if e["gmin"] is not None else None)
            ok = settled_api(st, pods, e["n"], e["g"], e["gmin"]) and settled_docker(rows, e["n"], gen_for_docker)
            last[a] = {"status": st_row(st), "pods": [pod_row(p) for p in pods], "rows": [slim(r) for r in rows]}
            if ok:
                if a in streak:
                    out[a] = {"t": streak[a], "st": st, "pods": pods, "rows": rows}
                    del pending[a]
                else:
                    streak[a] = t_poll
            else:
                streak.pop(a, None)
        if pending:
            time.sleep(max(0.2, 2.0 - (time.time() - t_poll)))
    for a in pending:
        out[a] = None
        RESULTS.setdefault("unsettled", {})[a] = last.get(a)
    return out


def _safe_read(a):
    try:
        return read_app(a)
    except Exception:  # noqa: BLE001
        return None


def slim(r):
    return {k: r[k] for k in ("machine", "id", "alloc", "slot", "gen", "state", "started", "restarts")}


def st_row(st):
    return {"desired_pods": st.desired_pods, "ready_pods": st.ready_pods, "running_pods": st.running_pods,
            "pending_pods": st.pending_pods, "generation": st.generation, "state": st.state, "stopped": st.stopped}


def pod_row(p):
    return {"id": p.id, "slot": p.slot, "state": p.state, "ready": p.ready, "machine": p.machine_id, "generation": p.generation,
            "addresses": p.addresses}


def deployment_apps(did):
    d = api(lambda c: c._transport.request("GET", f"/v3/deployments/{did}"))
    return {a["app_id"]: (a["generation"], a["state"]) for a in d["apps"]}


def read_volumes(app):
    rows = api(lambda c: c.volumes.list(app_id=app))
    return [{"id": v.id, "slot": v.slot, "machine": v.machine_id, "state": v.state, "name": v.name, "size": v.size_bytes}
            for v in sorted(rows, key=lambda v: (v.slot if v.slot is not None else -1, v.id))]


def read_token(row):
    if row is None:
        return None
    out = live.mx(row["machine"], "docker", "exec", row["id"], "sh", "-c", "cat /data/token; echo; cat /data/slot", check=False, timeout=30)
    parts = out.split()
    return tuple(parts) if len(parts) == 2 else None


# ----------------------------------------------------------------------------------- scale rounds

AGG = {}
ROUND_LOG = []
WINDOWS = []  # (app, container id, t_from, t_to): no docker event may touch a kept container


def agg(name, ok, who):
    a = AGG.setdefault(name, {"evaluated": 0, "failed": 0, "examples": []})
    a["evaluated"] += 1
    if not ok:
        a["failed"] += 1
        if len(a["examples"]) < 6:
            a["examples"].append(who)


def do_round(runs, steps_of, round_no, label, bounds_required=False, expect_override=None):
    """One lockstep round. ``steps_of(run)`` gives the list of scales to send (1 or 2). Returns {app: record}."""
    live_runs = [r for r in runs if r.dead is None]
    pre = snapshot()
    recs = {}
    for r in live_runs:
        pre_rows = rows_of(pre, r.id)
        spont = [s["slot"] for s in r.rows if s["slot"] not in {p["slot"] for p in pre_rows}]
        same = [key_of(a) for a in r.rows] == [key_of(b) for b in pre_rows]
        agg("idle_stable: containers unchanged between a settled state and the next round", same, f"{r.id} round {round_no}")
        recs[r.id] = {"app": r.id, "seed": r.seed, "round": round_no, "label": label, "m": r.cur, "steps": steps_of(r),
                      "pre_rows": [slim(x) for x in pre_rows], "idle_changed": not same, "spont": spont}

    def issue(r):
        rec = recs[r.id]
        sent = []
        for s in rec["steps"]:
            t_call = time.time()
            for attempt in range(3):
                try:
                    d = api(lambda c: c.deploy(r.decl(s, r.env)))
                    break
                except Exception as e:  # noqa: BLE001
                    rec.setdefault("deploy_errors", []).append(f"{type(e).__name__}: {str(e)[:150]}")
                    time.sleep(2)
            else:
                rec["deploy_failed"] = True
                return
            sent.append({"scale": s, "t_call": t_call, "t_return": time.time(), "deployment": d.id, "action": d.action,
                         "changes": [str(c)[:160] for c in d.changes]})
        rec["sent"] = sent

    parallel(issue, live_runs)
    exp = {}
    for r in live_runs:
        rec = recs[r.id]
        if rec.get("deploy_failed"):
            continue
        exp[r.id] = {"n": rec["steps"][-1], "g": r.g, "gmin": None}
    t_first = min([x["sent"][0]["t_call"] for x in recs.values() if "sent" in x] or [time.time()])
    res = settle_all(exp)
    for r in live_runs:
        rec = recs[r.id]
        if rec.get("deploy_failed"):
            agg("deploys accepted", False, f"{r.id} round {round_no}")
            r.dead = "deploy failed"
            continue
        judge(r, rec, res[r.id], bounds_required)
        ROUND_LOG.append(rec)
    return recs


def judge(r, rec, res, bounds_required):
    who = f"{r.id} seed {r.seed} round {rec['round']} {rec['m']}->{rec['steps']}"
    n, m = rec["steps"][-1], rec["m"]
    agg("settled within 300 s", res is not None, who)
    if res is None:
        r.dead = "not settled"
        rec["settled"] = False
        return
    rec["settled"] = True
    t_ret = rec["sent"][-1]["t_return"]
    rec["settle_s"] = round(res["t"] - t_ret, 2)
    bound = BOUND_UP if (n > m or len(rec["steps"]) > 1) else BOUND_DOWN
    rec["bound"] = bound
    rec["within_bound"] = rec["settle_s"] <= bound
    agg("bound of the record (120 s up, 60 s down)", rec["within_bound"], who + f" took {rec['settle_s']}")
    rows, st, pods = res["rows"], res["st"], res["pods"]
    rec["post_rows"] = [slim(x) for x in rows]
    rec["status"] = st_row(st)
    rec["pods"] = [pod_row(p) for p in pods]
    # slots
    agg("slots are exactly 0..N-1 (API pods and nca.alloc labels, one container per slot, none of slots N..M-1 on any machine)",
        sorted(p.slot for p in pods) == list(range(n)) and [x["slot"] for x in rows] == list(range(n)), who)
    if n < m:
        agg("released slots N..M-1 are listed on no machine (docker ps -a)", all(x["slot"] < n for x in rows), who)
    agg("desired_pods equals N", st.desired_pods == n, who)
    declared = api(lambda c: c.apps.get(r.id).scale)
    rec["declared_scale"] = declared
    agg("declaration keeps scale N (apps.get)", declared == n, who)
    if n == 0:
        agg("scale 0: nothing runs and the declaration is kept", not rows and not pods and declared == 0, who)
    # generation
    if r.g is None:
        r.g = st.generation
    gens_ok = st.generation == r.g and all(p.generation == r.g for p in pods) and all(x["gen"] == str(r.g) for x in rows)
    dep_gens = []
    for s in rec["sent"]:
        try:
            dg = deployment_apps(s["deployment"]).get(r.id)
        except Exception:  # noqa: BLE001
            dg = None
        s["deployment_app"] = dg
        dep_gens.append(dg[0] if dg else None)
    rec["generation"] = st.generation
    agg("the generation does not change (status, pods, nca.generation labels, deployment receipts)",
        gens_ok and all(dg == r.g for dg in dep_gens), who + f" status {st.generation} g {r.g} receipts {dep_gens}")
    agg("a scale-only deploy is not a rollout (receipt action updated or unchanged)", all(s["action"] in ("updated", "unchanged") for s in rec["sent"]), who)
    # kept containers
    before = {x["slot"]: x for x in rec["pre_rows"]}
    after = {x["slot"]: x for x in rows}
    keep = min([m] + rec["steps"])
    rec["keep"] = keep
    for k in range(keep):
        b, a = before.get(k), after.get(k)
        ok = bool(b and a and b["id"] == a["id"] and b["started"] == a["started"] and b["restarts"] == a["restarts"])
        agg("remaining pods' containers untouched: same id, StartedAt, RestartCount", ok, who + f" slot {k}")
        if b:
            WINDOWS.append((r.id, b["id"], rec["sent"][0]["t_call"] - 0.5, res["t"] + 1.0, k))
    if r.base_image is None and rows:
        r.base_image = rows[0]["image"]
    for x in rows:
        agg("every container runs the app's image (same image id as the first)", x["image"] == r.base_image, who + f" slot {x['slot']}")
    for k in range(max(keep, 0), n):
        x = after.get(k)
        agg("added pods are at the current generation and image digest", bool(x and x["gen"] == str(r.g) and x["image"] == r.base_image), who + f" slot {k}")
    # volumes
    if r.vol:
        judge_volumes(r, rec, rows, pods, n, who)
    r.cur = n
    r.rows = rows


def judge_volumes(r, rec, rows, pods, n, who):
    vols = []
    for _ in range(12):
        vols = read_volumes(r.id)
        bys = {}
        for v in vols:
            if v["slot"] is not None and v["slot"] < n:
                bys.setdefault(v["slot"], []).append(v)
        if all(len(bys.get(k, [])) == 1 for k in range(n)):
            break
        time.sleep(1)
    rec["volumes"] = vols
    bys = {}
    for v in vols:
        if v["slot"] is not None and v["slot"] < n:
            bys.setdefault(v["slot"], []).append(v)
    agg("volume app: volumes list has exactly one row per slot 0..N-1", all(len(bys.get(k, [])) == 1 for k in range(n)), who)
    pod_machine = {p.slot: p.machine_id for p in pods}
    tok = {}
    for x in rows:
        tok[x["slot"]] = read_token(x)
    rec["tokens"] = {str(k): v for k, v in tok.items()}
    for k in range(n):
        row = (bys.get(k) or [None])[0]
        if row:
            first = r.vol_ids.setdefault(k, row["id"])
            agg("volume app: a slot's volume id never changes", row["id"] == first, who + f" slot {k} {first}->{row['id']}")
            agg("volume app: a slot's pod runs on its volume's machine", pod_machine.get(k) == row["machine"], who + f" slot {k}")
        t = tok.get(k)
        agg("volume app: a slot's data (token) and slot file are intact after every change", bool(t) and t[1] == str(k) and r.tokens.setdefault(k, t[0]) == t[0],
            who + f" slot {k} {t}")


# ----------------------------------------------------------------------------------- directed part

def deploy_initial(runs, scale=2):
    def go(r):
        return api(lambda c: c.deploy(r.decl(scale)))
    # one deploy of all apps (one commit) for the start; the scale changes below are one deploy per app
    d = api(lambda c: c.deploy(*[r.decl(scale) for r in runs]))
    exp = {r.id: {"n": scale, "g": None, "gmin": None} for r in runs}
    # first settled state defines g
    res = settle_all(exp)
    snap_rows = {}
    for r in runs:
        x = res[r.id]
        if x is None:
            r.dead = "initial not settled"
            check(f"{r.id}: initial {scale} pods ready", False, last=RESULTS.get("unsettled", {}).get(r.id))
            continue
        r.g = x["st"].generation
        r.rows = x["rows"]
        r.base_image = x["rows"][0]["image"] if x["rows"] else None
        r.cur = scale
        snap_rows[r.id] = [slim(y) for y in x["rows"]]
    return d, res


def directed_web(web):
    d, res = deploy_initial([web])
    x = res[web.id]
    check("web scale=2 ready at generation g, one pod in each of slots 0 and 1",
          x is not None and sorted(p.slot for p in x["pods"]) == [0, 1], g=web.g, deployment=d.id)
    note("web ready", g=web.g)
    plan = [(5, BOUND_UP), (1, BOUND_DOWN), (0, BOUND_DOWN), (3, BOUND_UP)]
    if SMOKE:
        plan = [(3, BOUND_UP), (1, BOUND_DOWN), (0, BOUND_DOWN), (2, BOUND_UP)]
    for i, (n, bound) in enumerate(plan):
        m = web.cur
        recs = do_round([web], lambda r, n=n: [n], i, f"web {m}->{n}", bounds_required=True)
        rec = recs[web.id]
        if rec.get("settled"):
            check(f"web scale {m}->{n}: slots exactly 0..{n - 1} ready at generation g within {int(bound)} s",
                  sorted(p["slot"] for p in rec["pods"]) == list(range(n)) and rec["generation"] == web.g and rec["settle_s"] <= bound,
                  settle_s=rec["settle_s"], bound=bound, generation=rec["generation"], g=web.g)
            keep = min(m, n)
            kept_ok = all(rec["pre_rows"][k]["id"] == rec["post_rows"][k]["id"] and rec["pre_rows"][k]["started"] == rec["post_rows"][k]["started"]
                          for k in range(keep))
            if keep:
                check(f"web scale {m}->{n}: slots 0..{keep - 1} keep their container ids and start times", kept_ok,
                      before=[(x["alloc"], x["id"][:12], x["started"]) for x in rec["pre_rows"][:keep]],
                      after=[(x["alloc"], x["id"][:12], x["started"]) for x in rec["post_rows"][:keep]])
            if n < m:
                check(f"web scale {m}->{n}: no machine lists slots {n}..{m - 1}", all(x["slot"] < n for x in rec["post_rows"]),
                      remaining=[x["alloc"] for x in rec["post_rows"]])
        else:
            check(f"web scale {m}->{n} settled", False, last=RESULTS.get("unsettled", {}).get(web.id))
            return
        if n == 0:
            check("web scale 0: nothing runs (no pod, no container on any machine), desired_pods 0, declaration kept",
                  rec["pods"] == [] and rec["post_rows"] == [] and rec["status"]["desired_pods"] == 0 and rec["declared_scale"] == 0,
                  status=rec["status"], declared=rec["declared_scale"])


def rollout_checks(r, label, action):
    """action(): starts a rollout (returns nothing). Judges slots, new containers, generation."""
    before_rows = {x["slot"]: x for x in r.rows}
    gprev = r.g
    t_call = time.time()
    action()
    n = r.cur
    res = settle_all({r.id: {"n": n, "g": None, "gmin": gprev}})[r.id]
    if res is None:
        check(f"{r.id} {label}: settled", False, last=RESULTS.get("unsettled", {}).get(r.id))
        return False
    rows, st, pods = res["rows"], res["st"], res["pods"]
    gnew = st.generation
    slots = sorted(p.slot for p in pods)
    replaced = all(before_rows[k]["id"] != x["id"] for k, x in ((x["slot"], x) for x in rows) if k in before_rows)
    ok = slots == list(range(n)) and [x["slot"] for x in rows] == list(range(n)) and gnew > gprev
    check(f"{r.id} {label}: the replaced pods keep slots 0..{n - 1}, one running container per slot, new generation",
          ok and replaced, settle_s=round(res["t"] - t_call, 1), generation_before=gprev, generation_after=gnew,
          alloc_before=[(x["alloc"], x["id"][:12]) for x in before_rows.values()], alloc_after=[(x["alloc"], x["id"][:12]) for x in rows])
    if r.vol:
        vols = read_volumes(r.id)
        by = {v["slot"]: v for v in vols if v["slot"] is not None and v["slot"] < n}
        same_ids = all(by.get(k, {}).get("id") == r.vol_ids.get(k) for k in range(n))
        toks = {x["slot"]: read_token(x) for x in rows}
        same_data = all(toks[k] and toks[k][0] == r.tokens.get(k) and toks[k][1] == str(k) for k in range(n))
        check(f"{r.id} {label}: each slot keeps its volume id and its data", same_ids and same_data,
              volume_ids={k: v["id"] for k, v in by.items()}, expected=dict(r.vol_ids), tokens_equal=same_data)
    r.g, r.rows = gnew, rows
    return True


def directed_rollouts(web):
    if web.dead or web.cur < 1:
        return
    rollout_checks(web, "after apps.restart", lambda: api(lambda c: c.apps.restart(web.id)))
    web.env = {"COR038": "rolled"}

    def redeploy():
        api(lambda c: c.deploy(web.decl(web.cur, web.env)))
    rollout_checks(web, "after a rollout (env change)", redeploy)


def directed_liveness():
    lv = AppRun("lv")
    lv.decl = lambda scale, env=None: App("lv", image=IMG, port=8080, health="/health", command=["sh", "-c", HTTP], scale=scale,
                                          env=env or {}, stop_timeout="2s", **RES)
    d, res = deploy_initial([lv], 3)
    x = res["lv"]
    if x is None:
        check("lv scale 3 ready", False)
        return lv
    pods0 = {p.slot: p for p in x["pods"]}
    rows0 = {r["slot"]: r for r in x["rows"]}
    victim = rows0[1]
    note("lv ready", g=lv.g, victim=victim["id"][:12], machine=victim["machine"])
    t_del = time.time()
    live.mx(victim["machine"], "docker", "exec", victim["id"], "rm", "/www/health", check=False)
    deadline = time.time() + 240
    changed = None
    while time.time() < deadline and changed is None:
        time.sleep(3)
        try:
            rows = {r["slot"]: r for r in rows_of(snapshot(), "lv")}
        except Exception:  # noqa: BLE001
            continue
        v = rows.get(1)
        if v and (v["id"] != victim["id"] or v["started"] != victim["started"] or v["restarts"] != victim["restarts"]):
            changed = round(time.time() - t_del, 1)
    check("lv: a failing live check restarts the pod's container (observed)", changed is not None, seconds_after_deleting_health_file=changed)
    if changed is None:
        return lv
    res = settle_all({"lv": {"n": 3, "g": lv.g, "gmin": None}})["lv"]
    if res is None:
        check("lv: settled after the liveness restart", False, last=RESULTS.get("unsettled", {}).get("lv"))
        return lv
    rows1 = {r["slot"]: r for r in res["rows"]}
    pods1 = {p.slot: p for p in res["pods"]}
    same_others = all(key_of(rows0[k]) == key_of(rows1[k]) for k in (0, 2))
    check("lv after a liveness restart: slots exactly 0..2, the restarted pod keeps slot 1, its machine, address and the generation",
          sorted(pods1) == [0, 1, 2] and rows1[1]["alloc"] == "lv/main/1" and pods1[1].machine_id == pods0[1].machine_id
          and pods1[1].addresses == pods0[1].addresses and res["st"].generation == lv.g and all(p.generation == lv.g for p in pods1.values()),
          generation=res["st"].generation, g=lv.g, machine_before=pods0[1].machine_id, machine_after=pods1[1].machine_id,
          addr_before=pods0[1].addresses, addr_after=pods1[1].addresses, container_before=victim["id"][:12], container_after=rows1[1]["id"][:12],
          restarts_before=victim["restarts"], restarts_after=rows1[1]["restarts"], started_before=victim["started"], started_after=rows1[1]["started"])
    check("lv after a liveness restart: the containers of slots 0 and 2 are untouched", same_others,
          slot0=(key_of(rows0[0]) == key_of(rows1[0])), slot2=(key_of(rows0[2]) == key_of(rows1[2])))
    return lv


# ----------------------------------------------------------------------------------- sequences

def remove_apps(runs):
    for r in runs:
        try:
            api(lambda c: c.apps.remove(r.id))
        except Exception as e:  # noqa: BLE001
            note("remove failed", app=r.id, error=str(e)[:120])
    ids = {r.id for r in runs}
    t = time.time()
    while time.time() - t < 120:
        if not [x for x in snapshot() if x["app"] in ids]:
            return
        time.sleep(3)


def run_batch(b, first_seed):
    runs = []
    for j in range(BATCH_SIZE):
        seed = first_seed + j
        if seed > MAX_SEEDS:
            break
        vol = j == BATCH_SIZE - 1
        runs.append(AppRun(f"b{b}-v" if vol else f"b{b}-s{j:02d}", seed=seed, vol=vol, impatient=(seed % 4 == 0 and not vol)))
    note("batch start", batch=b, seeds=[r.seed for r in runs], impatient=[r.seed for r in runs if r.impatient], load=loadavg())
    d, res = deploy_initial(runs, 2)
    for r in runs:
        if r.dead is None:
            judge_initial(r, res[r.id])
    for rn in range(ROUNDS):
        t = time.time()
        steps = lambda r, rn=rn: r.values[2 * rn:2 * rn + 2] if r.impatient else [r.values[rn]]
        recs = do_round(runs, steps, rn, f"batch {b}")
        ok = sum(1 for rec in recs.values() if rec.get("settled"))
        worst = max([rec.get("settle_s", 0) for rec in recs.values()] or [0])
        note("round done", batch=b, round=rn, settled=ok, of=len(recs), slowest_s=worst, round_s=round(time.time() - t, 1), load=loadavg())
        save()
    return runs


def judge_initial(r, res):
    if res is None:
        return
    who = f"{r.id} seed {r.seed} initial"
    agg("initial deploy at scale 2: slots exactly 0..1 ready", sorted(p.slot for p in res["pods"]) == [0, 1], who)
    if r.vol:
        for x in res["rows"]:
            tok = read_token(x)
            r.tokens[x["slot"]] = tok[0] if tok else None
        for v in read_volumes(r.id):
            if v["slot"] is not None:
                r.vol_ids.setdefault(v["slot"], v["id"])


def vol_tail(v):
    if v.dead is not None:
        check("volume app tail", False, error=v.dead)
        return
    rec = do_round([v], lambda r: [3], 99, "volume tail scale->3")[v.id]
    rollout_checks(v, "after apps.restart", lambda: api(lambda c: c.apps.restart(v.id)))
    v.env = {"COR038": "rolled"}
    rollout_checks(v, "after a rollout (env change)", lambda: api(lambda c: c.deploy(v.decl(3, v.env))))


# ----------------------------------------------------------------------------------- docker events

def start_event_logs():
    for m in MACHINES:
        live.mx(m, "sh", "-c", "pkill -f 'docker events' ; rm -f /tmp/c38-events.log", check=False)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "-c",
                        "docker events --filter type=container --format '{{json .}}' > /tmp/c38-events.log 2>&1"], check=True)


def read_events():
    out = {}
    for m in MACHINES:
        text = live.mx(m, "cat", "/tmp/c38-events.log", check=False, timeout=120)
        with open(os.path.join(OUT, f"events-{m}.log"), "w") as f:
            f.write(text)
        evs = []
        for line in text.splitlines():
            if not line.startswith("{"):
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            a = e.get("Actor", {}).get("Attributes", {})
            evs.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "id": e["Actor"]["ID"],
                        "alloc": a.get("nca.alloc", ""), "signal": a.get("signal"), "exit": a.get("exitCode"), "name": a.get("name")})
        out[m] = sorted(evs, key=lambda x: x["t"])
    return out


def judge_events(evs):
    by_id = {}
    for m, lst in evs.items():
        for e in lst:
            by_id.setdefault(e["id"], []).append(e)
    for app, cid, t0, t1, k in WINDOWS:
        bad = [e for e in by_id.get(cid, []) if t0 <= e["t"] <= t1 and e["action"] in EVENT_ACTIONS]
        agg("remaining pods' containers untouched: no docker die, kill, stop, start, restart or oom event in the change window", not bad,
            f"{app} slot {k} {cid[:12]} {[(b['action'], round(b['t'] - t0, 1)) for b in bad]}")
    # SIGTERM to exit time of every container of an nca app
    gaps = []
    for cid, lst in by_id.items():
        if not lst[0]["alloc"]:
            continue
        kills = [e for e in lst if e["action"] == "kill" and str(e["signal"]) == "15"]
        later = [e["t"] for e in lst if e["action"] == "die" and kills and e["t"] >= kills[0]["t"] - 0.01]
        if kills and later:
            gaps.append((round(min(later) - kills[0]["t"], 3), lst[0]["alloc"]))
    vals = [g for g, _ in gaps]
    RESULTS["sigterm_to_die"] = {"containers": len(vals), "max_s": max(vals) if vals else None,
                                 "over_2s": [x for x in gaps if x[0] is not None and x[0] > 2.0][:20]}
    check("fixture: every stopped container exits within 2 s of SIGTERM (kill event with signal 15 to die event)",
          bool(vals) and max(vals) <= 2.0, containers=len(vals), max_s=max(vals) if vals else None)


def order_of_release(evs, app, slots):
    """Observation only: kill events of the given slots of an app, in time order."""
    rows = []
    for m, lst in evs.items():
        for e in lst:
            if e["action"] == "kill" and e["alloc"].startswith(app + "/main/"):
                rows.append((round(e["t"], 3), m, e["alloc"]))
    return sorted(rows)


# ----------------------------------------------------------------------------------- main

def main():
    global KEY
    os.makedirs(OUT, exist_ok=True)
    KEY = live.api_key()
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "load_start": open("/proc/loadavg").read().strip(),
                       "start_wall": time.time(), "image": IMG, "batches_max": BATCHES, "budget_min": BUDGET_MIN,
                       "constants": {"hard_limit_s": HARD_LIMIT, "bound_up_s": BOUND_UP, "bound_down_s": BOUND_DOWN, "rounds": ROUNDS,
                                     "batch_size": BATCH_SIZE, "max_seeds": MAX_SEEDS}}
    start_event_logs()
    time.sleep(2)
    web = lv = None
    if not SKIP_DIRECTED:
        web = AppRun("web")
        try:
            directed_web(web)
            directed_rollouts(web)
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check("directed web part ran to its end", False, error=f"{type(e).__name__}: {e}")
        save()
        try:
            lv = directed_liveness()
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check("directed liveness part ran to its end", False, error=f"{type(e).__name__}: {e}")
        save()
        remove_apps([a for a in (web, lv) if a is not None])
    seq_start = time.monotonic()
    seeds_run, batch_times = FIRST_BATCH * BATCH_SIZE, []  # seeds_run counts the seeds of the skipped batches too
    all_runs = []
    for b in range(FIRST_BATCH, BATCHES):
        first = seeds_run + 1
        if first > MAX_SEEDS:
            break
        elapsed = (time.monotonic() - seq_start) / 60.0
        est = batch_times[-1] if batch_times else 0.0
        if b > FIRST_BATCH and elapsed + est > BUDGET_MIN:
            note("budget reached", elapsed_min=round(elapsed, 1), last_batch_min=round(est, 1))
            break
        t = time.monotonic()
        try:
            runs = run_batch(b, first)
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check(f"batch {b} ran to its end", False, error=f"{type(e).__name__}: {e}")
            break
        batch_times.append((time.monotonic() - t) / 60.0)
        seeds_run += len(runs)
        all_runs += runs
        if b == 0:
            v = [r for r in runs if r.vol][0]
            try:
                vol_tail(v)
            except Exception as e:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                check("volume app tail ran to its end", False, error=f"{type(e).__name__}: {e}")
        # generation of every app at the end of its sequence equals the one at its start
        for r in runs:
            if r.dead is None and not (r.vol and b == 0):
                st = api(lambda c: c.apps.status(r.id))
                agg("the generation after the whole sequence equals the one before it", st.generation == r.g, f"{r.id} {st.generation} vs {r.g}")
        if b < BATCHES - 1:
            remove_apps(runs)
        save()
    RESULTS["sequences"] = {"seeds_run": seeds_run, "seeds": [r.seed for r in all_runs], "unsettled_apps": [r.id for r in all_runs if r.dead],
                            "impatient_seeds": [r.seed for r in all_runs if r.impatient], "batch_minutes": [round(x, 1) for x in batch_times],
                            "scale_changes_sent": sum(len(rec["steps"]) for rec in ROUND_LOG if rec["label"].startswith("batch")),
                            "rounds_judged": sum(1 for rec in ROUND_LOG if rec["label"].startswith("batch")),"sequence_minutes": round((time.monotonic() - seq_start) / 60, 1)}
    evs = read_events()
    judge_events(evs)
    RESULTS["release_kill_order_web"] = order_of_release(evs, "web", None)
    with open(os.path.join(OUT, "rounds.jsonl"), "w") as f:
        for rec in ROUND_LOG:
            f.write(json.dumps(rec, default=str, sort_keys=True) + "\n")
    RESULTS["aggregate"] = AGG
    for name, a in sorted(AGG.items()):
        required = not name.startswith("bound of the record")
        check(name, a["failed"] == 0, required=required, evaluated=a["evaluated"], failed=a["failed"], examples=a["examples"])
    RESULTS["meta"]["load_end"] = open("/proc/loadavg").read().strip()
    save()
    failed = [c for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    print(f"\nSUMMARY {len(RESULTS['checks'])} checks, {len(failed)} required failed")
    for c in failed:
        print("FAILED", c["check"])
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
