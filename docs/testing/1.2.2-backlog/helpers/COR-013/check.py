#!/usr/bin/env python3
"""COR-013 Label sets one machine label. Usage: check.py OUT_DIR   (cluster up and enrolled: enroll.sh)

Expectations are in expectations.md, written before the first run. Part L: the live cluster of 3 controllers
(m1, m2, m3) with real pods; part S: seeds 1..20 on the same cluster (the "simulated cluster" of the record, run
live as the run rules say). Raw data in OUT_DIR, exit 1 when a required check fails.

Draw order of a seed (random.Random(seed)): pre-state of m2 (zone present, value; tier present, value; number of
extras; extras), of m1 and m3 (zone, tier, number of extras, extras), then for each of 4 steps: write
endpoint, write interface, order of the three reading machines, parallel or sequential reads.
"""
import concurrent.futures as cf
import dataclasses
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

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
CTRL = ["m1", "m2", "m3"]
MID = {m: "%016d" % int(m[1:]) for m in CTRL}
TARGET = "m2"
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
IDLE = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
SEEDS = list(range(1, 21))
FIELDS = ("state", "role", "ingress", "address", "zone", "cloud", "instance_id", "instance_type", "architecture",
          "daemon_version")
LIFECYCLE = {"create", "start", "die", "kill", "stop", "restart", "destroy", "oom", "pause", "unpause"}
BASE_M2 = {"ingress": "true", "pin": "m2", "rack": "r2"}
RESULTS = {"checks": [], "notes": []}
T0 = time.monotonic()
RAW = {"live_steps": [], "seed_steps": [], "seeds": [], "snapshots": [], "extras": []}
KEY = live.api_key()
CL = {m: Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="20s") for m in CTRL}


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s load {open('/proc/loadavg').read().split()[0]}] {text}", flush=True)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str), flush=True)


def note(name, **data):
    RESULTS["notes"].append({"note": name, "uptime": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip(), **data})
    say(f"{name} {json.dumps(data, default=str)[:600]}")


# ---------------------------------------------------------------- reads (each returns a dict, never raises)
def view_of(d):
    return {k: d.get(k) for k in FIELDS}


def cli_get(host, machine):
    t0 = time.time()
    try:
        d = live.cli(host, "machine", "get", MID[machine])
        return {"via": host, "kind": "cli_get", "t0": t0, "t1": time.time(), "labels": dict(d["labels"]), "view": view_of(d)}
    except Exception as e:  # noqa: BLE001
        return {"via": host, "kind": "cli_get", "t0": t0, "t1": time.time(), "error": repr(e)[:300]}


def sdk_get(host, machine):
    t0 = time.time()
    try:
        m = CL[host].machines.get(MID[machine])
        d = dataclasses.asdict(m)
        return {"via": host, "kind": "sdk_get", "t0": t0, "t1": time.time(), "labels": dict(m.labels), "view": view_of(d)}
    except Exception as e:  # noqa: BLE001
        return {"via": host, "kind": "sdk_get", "t0": t0, "t1": time.time(), "error": repr(e)[:300]}


def cli_all(host, filters=None):
    t0 = time.time()
    args = ["machines"]
    for k, v in (filters or {}).items():
        args += ["--label", f"{k}={v}"]
    try:
        items = live.cli(host, *args)["items"]
        return {"via": host, "kind": "cli_all", "filters": filters, "t0": t0, "t1": time.time(),
                "machines": {i["id"]: {"labels": dict(i["labels"]), "state": i["state"]} for i in items}}
    except Exception as e:  # noqa: BLE001
        return {"via": host, "kind": "cli_all", "filters": filters, "t0": t0, "t1": time.time(), "error": repr(e)[:300]}


def sdk_all(host, filters=None):
    t0 = time.time()
    try:
        items = CL[host].machines.list(labels=filters) if filters else CL[host].machines.list()
        return {"via": host, "kind": "sdk_all", "filters": filters, "t0": t0, "t1": time.time(),
                "machines": {i.id: {"labels": dict(i.labels), "state": i.state} for i in items}}
    except Exception as e:  # noqa: BLE001
        return {"via": host, "kind": "sdk_all", "filters": filters, "t0": t0, "t1": time.time(), "error": repr(e)[:300]}


def filter_sets(model):
    """The filters read after each step, with the machines each must return (from the model)."""
    zs = {v for lab in model.values() for k, v in lab.items() if k == "zone"}
    fl = [{"zone": "a"}, {"zone": "b"}, {"tier": "db"}, {"rack": "r2"}, {"zone": "b", "tier": "db"}]
    for z in sorted(zs):
        if {"zone": z} not in fl:
            fl.append({"zone": z})
    return fl


def expected_ids(model, flt):
    return sorted(MID[m] for m, lab in model.items() if all(lab.get(k) == v for k, v in flt.items()))


def reads_through(host, model, flts):
    """All reads through one machine; returns list of result dicts."""
    out = [cli_get(host, TARGET), sdk_get(host, TARGET), cli_all(host), sdk_all(host)]
    for f in flts:
        out.append(cli_all(host, f))
        out.append(sdk_all(host, f))
    return out


def judge(rows, model, base_view, flts):
    """Compare the reads with the model. Returns dict of counters and the list of mismatches."""
    mism = []
    n = {"get": 0, "get_ok": 0, "all": 0, "all_ok": 0, "filter": 0, "filter_ok": 0, "view": 0, "view_ok": 0}
    for r in rows:
        tag = f"{r['via']}:{r['kind']}:{json.dumps(r.get('filters'), sort_keys=True)}"
        if "error" in r:
            mism.append({"read": tag, "error": r["error"]})
            if r["kind"].endswith("get"):
                n["get"] += 1
                n["view"] += 1
            elif r.get("filters"):
                n["filter"] += 1
            else:
                n["all"] += 1
            continue
        if r["kind"] in ("cli_get", "sdk_get"):
            n["get"] += 1
            ok = r["labels"] == model[TARGET]
            n["get_ok"] += ok
            if not ok:
                mism.append({"read": tag, "got": r["labels"], "expected": model[TARGET]})
            n["view"] += 1
            vok = r["view"] == base_view
            n["view_ok"] += vok
            if not vok:
                mism.append({"read": tag, "view_got": r["view"], "view_expected": base_view})
        elif not r.get("filters"):
            n["all"] += 1
            exp = {MID[m]: model[m] for m in CTRL}
            got = {i: v["labels"] for i, v in r["machines"].items()}
            ok = got == exp and all(v["state"] == "active" for v in r["machines"].values())
            n["all_ok"] += ok
            if not ok:
                mism.append({"read": tag, "got": got, "expected": exp})
        else:
            n["filter"] += 1
            exp = expected_ids(model, r["filters"])
            got = sorted(r["machines"])
            ok = got == exp
            n["filter_ok"] += ok
            if not ok:
                mism.append({"read": tag, "got": got, "expected": exp})
    return n, mism


# ---------------------------------------------------------------- docker side
def inner(host, *cmd, timeout=60):
    return subprocess.run(["docker", "exec", live.container(host), *cmd], capture_output=True, text=True, timeout=timeout).stdout


def snapshot(host):
    fmt = "{{.Id}}|{{.Name}}|{{.State.Status}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.State.Pid}}"
    out = inner(host, "sh", "-c", f"ids=$(docker ps -aq --no-trunc); [ -n \"$ids\" ] && docker inspect --format '{fmt}' $ids | sort")
    return sorted(line for line in out.splitlines() if line)


def pods_view(host="m1"):
    """API pods of machine 2 and of both apps: id, state, generation, machine."""
    out = {}
    cl = CL[host]
    out["machine2"] = sorted((p.id, p.state, p.generation, p.machine_id) for p in cl.machines.pods(MID[TARGET]))
    for app in ("lab-pin", "lab-all"):
        out[app] = sorted((p.id, p.state, p.generation, p.machine_id, p.ready) for p in cl.apps.pods(app))
    return out


class Events:
    def __init__(self):
        self.procs = {}
        self.files = {}

    def start(self):
        for m in CTRL:
            path = os.path.join(OUT, f"docker-events-{m}.jsonl")
            f = open(path, "w")
            self.files[m] = path
            self.procs[m] = (subprocess.Popen(
                ["docker", "exec", live.container(m), "docker", "events", "--format", "{{json .}}", "--filter", "type=container"],
                stdout=f, stderr=subprocess.DEVNULL), f)
        time.sleep(2)

    def stop(self):
        time.sleep(2)
        res = {}
        for m in CTRL:
            p, f = self.procs[m]
            subprocess.run(["docker", "exec", live.container(m), "sh", "-c", "pkill -f 'docker events' || true"], capture_output=True)
            p.terminate()
            f.close()
            acts = {}
            life = 0
            for line in open(self.files[m]):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                a = e.get("Action", "").split(":")[0]
                acts[a] = acts.get(a, 0) + 1
                if a in LIFECYCLE:
                    life += 1
            res[m] = {"actions": acts, "lifecycle": life}
        return res


# ---------------------------------------------------------------- writes
def write_label(form, endpoint, change):
    """One label change on machine 2 through `endpoint`. form 'sdk' or 'cli'. Returns timing."""
    t0 = time.time()
    if form == "sdk":
        CL[endpoint].machines.label(MID[TARGET], change)
    else:
        args = [f"{k}={v}" if v is not None else f"{k}-" for k, v in change.items()]
        live.cli(endpoint, "machine", "label", MID[TARGET], *args)
    return {"form": form, "endpoint": endpoint, "change": change, "t0": t0, "t1": time.time()}


def apply_model(model, change):
    for k, v in change.items():
        if v is None:
            model[TARGET].pop(k, None)
        else:
            model[TARGET][k] = v


def run_step(tag, form, endpoint, change, model, base_view, order, parallel, base_snap, store):
    """One label step: write, then (no wait) the reads through the 3 machines, then docker snapshots."""
    apply_model(model, change)
    w = write_label(form, endpoint, change)
    flts = filter_sets(model)
    rows = []
    t_read0 = time.time()
    if parallel:
        with cf.ThreadPoolExecutor(3) as ex:
            for part in ex.map(lambda h: reads_through(h, model, flts), order):
                rows += part
    else:
        for h in order:
            rows += reads_through(h, model, flts)
    n, mism = judge(rows, model, base_view, flts)
    z_a = {r["via"]: sorted(r["machines"]) for r in rows if r["kind"] == "sdk_all" and r.get("filters") == {"zone": "a"} and "machines" in r}
    snaps = {m: snapshot(m) for m in CTRL}
    snap_same = {m: snaps[m] == base_snap[m] for m in CTRL}
    rec = {"tag": tag, "write": w, "read_start": t_read0, "order": order, "parallel": parallel, "counts": n,
           "mismatches": mism[:12], "n_mismatch": len(mism), "zone_a_by_machine": z_a, "snapshot_same": snap_same,
           "expected_m2": dict(model[TARGET]), "reads": rows}
    store.append(rec)
    return rec


def new_model(extra=None):
    return {"m1": dict(MODEL0["m1"]), "m2": dict(MODEL0["m2"]), "m3": dict(MODEL0["m3"])}


MODEL0 = {}


def read_baseline(model_hint=None):
    """Labels of all three machines through each of the 3 machines (SDK list) and state/view of m2."""
    seen = {h: sdk_all(h) for h in CTRL}
    return seen


def set_labels(machine, target, protected=("ingress",)):
    """Setup call(s): bring `machine`'s labels (read through m1) to `target` with label calls through m1."""
    cur = dict(CL["m1"].machines.get(MID[machine]).labels)
    change = {}
    for k, v in target.items():
        if cur.get(k) != v:
            change[k] = v
    for k in cur:
        if k not in target and k not in protected:
            change[k] = None
    if change:
        CL["m1"].machines.label(MID[machine], change)
    return change


def wait_same(model):
    """After setup writes, the reads must already agree; if one machine lags, wait up to 10 s (setup only)."""
    deadline = time.time() + 10
    first = None
    while True:
        rows = [sdk_all(h) for h in CTRL]
        ok = all("machines" in r and {i: v["labels"] for i, v in r["machines"].items()} == {MID[m]: model[m] for m in CTRL} for r in rows)
        first = ok if first is None else first
        if ok or time.time() > deadline:
            return first


# ---------------------------------------------------------------- part L
def part_live(events):
    status = live.cli("m1", "cluster", "status")
    leader = status.get("leader_id")
    note("start", leader_id=leader, voters=status.get("voter_ids"))
    ms = {m.id: m for m in CL["m1"].machines.list()}
    note("machines", machines={i: {"state": m.state, "role": m.role, "ingress": m.ingress, "labels": dict(m.labels)} for i, m in ms.items()})
    # setup label calls (not steps): m1 zone=c; m2 pin=m2, rack=r2; m3 zone=c, tier=web
    for m, lab in (("m1", {"zone": "c"}), ("m2", {"pin": "m2", "rack": "r2"}), ("m3", {"zone": "c", "tier": "web"})):
        CL["m1"].machines.label(MID[m], lab)
    time.sleep(1)
    model = {m: dict(CL["m1"].machines.get(MID[m]).labels) for m in CTRL}
    MODEL0.update({m: dict(v) for m, v in model.items()})
    note("model at start", model=model)
    check("L baseline: m2 label set is {ingress=true, pin=m2, rack=r2}", model[TARGET] == BASE_M2, got=model[TARGET])
    # apps with real pods
    cl = CL["m1"]
    dep = cl.deploy(
        App("lab-pin", image=IMG, port=None, scale=2, reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi", command=IDLE, requires={"pin": "m2"}),
        App("lab-all", image=IMG, port=None, scale=3, reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi", command=IDLE))
    dep.wait_ready(timeout="5m")
    pods0 = pods_view()
    note("pods placed", pods={k: [(p[0], p[3]) for p in v] for k, v in pods0.items()})
    check("L pods: lab-pin has 2 pods, both on m2; m2 holds at least 2 pods", len(pods0["lab-pin"]) == 2 and all(p[3] == MID[TARGET] for p in pods0["lab-pin"]) and len(pods0["machine2"]) >= 2,
          machine2=len(pods0["machine2"]))
    time.sleep(3)
    base_snap = {m: snapshot(m) for m in CTRL}
    RAW["snapshots"].append({"when": "live baseline", "snap": base_snap})
    events.start()
    # baseline read through each machine
    rows = []
    for h in CTRL:
        rows += [cli_get(h, TARGET), sdk_get(h, TARGET)]
    base_view = rows[0]["view"]
    check("L baseline: m2 get through m1, m2, m3 (CLI and SDK) shows the join set (6 of 6)", all(r.get("labels") == BASE_M2 for r in rows), n=sum(r.get("labels") == BASE_M2 for r in rows))
    check("L baseline: m2 is active, controller, ingress", base_view["state"] == "active" and base_view["role"] == "controller" and base_view["ingress"] is True, view=base_view)
    all0 = {h: sdk_all(h) for h in CTRL}
    check("L baseline: the 3 machines are active", all(all(v["state"] == "active" for v in r["machines"].values()) and len(r["machines"]) == 3 for r in all0.values()))
    # the four steps (write interface, endpoint through which it is sent, reading order)
    steps = [("1 set zone=a", "cli", "m3", {"zone": "a"}, ["m1", "m2", "m3"]),
             ("2 set tier=db", "sdk", "m1", {"tier": "db"}, ["m3", "m1", "m2"]),
             ("3 set zone=b", "cli", "m2", {"zone": "b"}, ["m2", "m3", "m1"]),
             ("4 delete tier", "sdk", "m3", {"tier": None}, ["m1", "m3", "m2"])]
    recs = []
    for tag, form, ep, change, order in steps:
        rec = run_step("live " + tag, form, ep, change, model, base_view, order, False, base_snap, RAW["live_steps"])
        recs.append(rec)
        n = rec["counts"]
        say(f"live step {tag}: write {form} via {ep} {rec['write']['t1'] - rec['write']['t0']:.3f}s; mismatches {rec['n_mismatch']}")
        check(f"L step {tag}: m2 label set exact in {n['get']} of {n['get']} gets (3 machines x CLI and SDK)", n["get_ok"] == n["get"] == 6,
              counts=n, expected=rec["expected_m2"], write_ms=round((rec["write"]["t1"] - rec["write"]["t0"]) * 1000))
        check(f"L step {tag}: all 3 machines' label sets exact in {n['all']} of {n['all']} list reads", n["all_ok"] == n["all"] == 6, counts=n)
        check(f"L step {tag}: filters return exactly the model's machines ({n['filter']} reads)", n["filter_ok"] == n["filter"] == 3 * 2 * len(filter_sets(model)), counts=n)
        check(f"L step {tag}: state, role, ingress, address, zone, cloud, instance and version of m2 equal baseline in 6 of 6 gets", n["view_ok"] == n["view"] == 6, counts=n)
        check(f"L step {tag}: container ids, start times, restart counts and pids on the 3 machines unchanged", all(rec["snapshot_same"].values()), same=rec["snapshot_same"])
    # the record's two filter sentences
    za = recs[0]["zone_a_by_machine"]
    check("L filter zone=a after step 1 returns only m2 through each of the 3 machines", za and all(v == [MID[TARGET]] for v in za.values()) and len(za) == 3, got=za)
    za3 = recs[2]["zone_a_by_machine"]
    check("L filter zone=a after step 3 returns no machine through each of the 3 machines", za3 and all(v == [] for v in za3.values()) and len(za3) == 3, got=za3)
    pods1 = pods_view()
    check("L pods in the API unchanged (id, state, generation, machine, ready) after 4 steps", pods1 == pods0, before=pods0, after=pods1)
    check("L final m2 label set is the join set plus zone=b", model[TARGET] == {**BASE_M2, "zone": "b"}, got=model[TARGET])
    # extras, observed (not required): CLI delete form, a no-op, a missing key, other machines unchanged
    ex = []
    for tag, form, ep, change in [("cli set tier=db", "cli", "m1", {"tier": "db"}), ("cli delete tier-", "cli", "m2", {"tier": None}),
                                  ("sdk delete missing key", "sdk", "m3", {"nokey": None}), ("sdk set same value", "sdk", "m1", {"zone": "b"})]:
        try:
            apply_model(model, change)
            w = write_label(form, ep, change)
            rows = [cli_get(h, TARGET) for h in CTRL]
            ok = all(r.get("labels") == model[TARGET] for r in rows)
            ex.append({"step": tag, "ok": ok, "write_ms": round((w["t1"] - w["t0"]) * 1000), "labels": [r.get("labels") for r in rows]})
        except Exception as e:  # noqa: BLE001
            ex.append({"step": tag, "error": repr(e)[:300]})
    RAW["extras"] = ex
    check("L extra (observed): CLI set, CLI delete `tier-`, delete of a missing key and a same-value set all leave the model's set in 3 of 3 gets", all(e.get("ok") for e in ex), required=False, extras=[{k: v for k, v in e.items() if k != "labels"} for e in ex])
    return model, base_view, base_snap, pods0


# ---------------------------------------------------------------- part S
POOL_EXTRA = ["env", "team", "k1", "k2", "k3"]
POOL_VAL = ["x", "y1", "v-2", "a.b", "0"]


def draw_pre(rng):
    m2 = dict(BASE_M2)
    if rng.random() < 0.5:
        m2["zone"] = rng.choice(["z0", "a2", "east"])
    if rng.random() < 0.5:
        m2["tier"] = rng.choice(["t0", "web", "cache"])
    for k in rng.sample(POOL_EXTRA, rng.randint(0, 3)):
        m2[k] = rng.choice(POOL_VAL)
    pre = {TARGET: m2}
    for m in ("m1", "m3"):
        lab = {}
        z = rng.choice([None, "c", "d", "b"])
        if z:
            lab["zone"] = z
        t = rng.choice([None, "web", "db"])
        if t:
            lab["tier"] = t
        for k in rng.sample(POOL_EXTRA, rng.randint(0, 2)):
            lab[k] = rng.choice(POOL_VAL)
        pre[m] = lab
    return pre


def part_seeds(base_view, base_snap, pods0):
    fixed = {m: {k: v for k, v in MODEL0[m].items() if k in ("ingress", "pin", "rack")} for m in CTRL}
    for seed in SEEDS:
        rng = random.Random(seed)
        pre = draw_pre(rng)
        target = {m: {**fixed[m], **pre[m]} for m in CTRL}
        if "pin" not in target["m1"]:
            pass
        setup = {m: set_labels(m, target[m]) for m in CTRL}
        model = {m: dict(target[m]) for m in CTRL}
        # ingress label is added by the daemon on ingress machines; read the real baseline set
        model = {m: dict(CL["m1"].machines.get(MID[m]).labels) for m in CTRL}
        synced = wait_same(model)
        steps = []
        for tag, change in [("1 set zone=a", {"zone": "a"}), ("2 set tier=db", {"tier": "db"}), ("3 set zone=b", {"zone": "b"}), ("4 delete tier", {"tier": None})]:
            form = rng.choice(["sdk", "cli"])
            ep = rng.choice(CTRL)
            order = rng.sample(CTRL, 3)
            parallel = rng.random() < 0.5
            steps.append((tag, form, ep, change, order, parallel))
        check_pre = [h for h in CTRL if (lambda r: "machines" in r and {i: v["labels"] for i, v in r["machines"].items()} == {MID[m]: model[m] for m in CTRL})(sdk_all(h))]
        recs = []
        for tag, form, ep, change, order, parallel in steps:
            recs.append(run_step(f"seed {seed} {tag}", form, ep, change, model, base_view, order, parallel, base_snap, RAW["seed_steps"]))
        # a seed passes when each step's reads all match
        bad = [r for r in recs if r["n_mismatch"] or not all(r["snapshot_same"].values())]
        zone_a_ok = (all(v == [MID[TARGET]] for v in recs[0]["zone_a_by_machine"].values()) and len(recs[0]["zone_a_by_machine"]) == 3
                     and all(v == [] for v in recs[2]["zone_a_by_machine"].values()) and len(recs[2]["zone_a_by_machine"]) == 3)
        reads = sum(sum(r["counts"][k] for k in ("get", "all", "filter")) for r in recs)
        okreads = sum(sum(r["counts"][k] for k in ("get_ok", "all_ok", "filter_ok")) for r in recs)
        RAW["seeds"].append({"seed": seed, "pre": pre, "setup_changes": setup, "synced_before": synced, "pre_read_ok_machines": check_pre,
                             "steps": [{"tag": s[0], "form": s[1], "endpoint": s[2], "change": s[3], "order": s[4], "parallel": s[5]} for s in steps],
                             "reads": reads, "reads_ok": okreads, "bad_steps": [r["tag"] for r in bad], "zone_a_ok": zone_a_ok,
                             "final_m2": model[TARGET]})
        check(f"S seed {seed}: 4 steps, {reads} reads all equal the model, filters zone=a right, containers unchanged", not bad and zone_a_ok and synced and len(check_pre) == 3,
              seed=seed, reads=reads, reads_ok=okreads, bad=[r["tag"] for r in bad])
        say(f"seed {seed}: reads {okreads}/{reads}; writes {[(s[1], s[2]) for s in steps]}; bad {len(bad)}")
    pods2 = pods_view()
    check("S pods in the API unchanged (id, state, generation, machine, ready) after 20 seeds", pods2 == pods0, before=pods0, after=pods2)


def main():
    events = Events()
    model, base_view, base_snap, pods0 = part_live(events)
    # restore the live part's final state to the seed start by the seed's own setup calls
    part_seeds(base_view, base_snap, pods0)
    ev = events.stop()
    RAW["events"] = ev
    note("docker events", events=ev)
    check("Docker events: 0 container lifecycle events on each of the 3 machines from before step 1 to the end of seed 20", all(v["lifecycle"] == 0 for v in ev.values()), events=ev)
    final_snap = {m: snapshot(m) for m in CTRL}
    RAW["snapshots"].append({"when": "end", "snap": final_snap})
    check("Containers (ids, start times, restarts, pids) on the 3 machines equal the baseline at the end", final_snap == base_snap)
    for app in ("lab-pin", "lab-all"):
        try:
            CL["m1"].apps.remove(app)
        except Exception as e:  # noqa: BLE001
            say(f"remove {app}: {e!r}"[:200])
    finish()


def finish():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=str)
    for name, data in RAW.items():
        with gzip.open(os.path.join(OUT, f"raw-{name}.json.gz"), "wt") as f:
            json.dump(data, f, default=str)
    failed = [c["check"] for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    say(f"checks {len(RESULTS['checks'])}, required failed {len(failed)}")
    for c in failed:
        say(f"FAILED {c}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        RESULTS["harness_error"] = repr(exc)
        finish()
