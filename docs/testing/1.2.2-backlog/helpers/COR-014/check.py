#!/usr/bin/env python3
"""COR-014, the live part: machine labels never stop, move or restart a running pod, and never steer a placement
(admin API v3, live cluster of ~/nca123/bin/live).

    LIVE_PREFIX=nca-bl-cor014 LIVE_SUBNET_PREFIX=172.31.236 python3 check.py OUT_DIR [--seeds 20] [--wave 5]
                                                                           [--first-seed 14001] [--churn 120]

Twenty seeds (14001..14020) in waves of 5, in parallel on separate app ids (apps `c014-sNN-a` of 4 pods and
`c014-sNN-b`). Per wave one churn of `--churn` seconds (120): every 5 s every machine gets a write that sets,
overwrites or deletes `zone`, `disk` and `tier`. The expectations are in expectations.md, committed before the
first run. The admin key is read from the cluster work folder and never printed. A control is the same check on
another daemon binary.
"""

from __future__ import annotations

import argparse
import json
import random
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App = nca.App

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--seeds", type=int, default=20)
ap.add_argument("--wave", type=int, default=5)
ap.add_argument("--first-seed", type=int, default=14001)
ap.add_argument("--churn", type=float, default=120.0)
ap.add_argument("--tick", type=float, default=5.0)
ap.add_argument("--no-extra", action="store_true")
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

KEY = live.api_key()
PREFIX, SUBNET = live.PREFIX, live.SUBNET
REG = f"{SUBNET}.29:5000"
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
IMAGE = f"{REG}/live/busybox:stable"
LOOP = ["sh", "-c", 'trap "exit 0" TERM; sleep 1000000 & wait $!']
CHURN_KEYS = ("zone", "disk", "tier")
VALUES = ["a", "b", "c", "ssd", "hdd", "gold", "silver", "1", "2", "eu", "us"]
GONE = {"create", "start", "stop", "kill", "die", "destroy", "restart", "pause", "unpause", "rename", "update", "oom"}

T0 = time.monotonic()
LOG = open(OUT / "check.log", "w")
FAILS: list[str] = []
TAGS: dict[str, list[int]] = {}
LOCK = threading.Lock()
RESULTS: dict = {"seeds": {}, "waves": {}, "extra": {}}


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(text: str) -> None:
    line = f"[{time.monotonic() - T0:7.1f}s load {load()}] " + text.replace(KEY, "<key>")
    with LOCK:
        print(line, flush=True)
        LOG.write(line + "\n")
        LOG.flush()


def expect(who: str, tag: str, cond: bool, what: str, detail: str = "") -> bool:
    with LOCK:
        TAGS.setdefault(tag, [0, 0])[0 if cond else 1] += 1
        if not cond:
            FAILS.append(f"{who} {tag} {what}")
    say(("ok   " if cond else "FAIL ") + f"[{who} {tag}] {what}" + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def info(who: str, what: str) -> None:
    say(f"info [{who}] {what}")


def client(m: str):
    return nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY)


def machine_of(machine_id: str) -> str:
    return f"m{int(machine_id, 16)}"


# -- Docker side ---------------------------------------------------------------------------------------------

class Events:
    """Container events of the inner Docker of every machine, from now on, kept in memory."""

    def __init__(self):
        self.rows: list[dict] = []
        self.procs = []
        for m in MACHINES:
            p = subprocess.Popen(["docker", "exec", live.container(m), "timeout", "7000", "docker", "events", "--filter", "type=container",
                                  "--format", "{{json .}}"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.procs.append(p)
            threading.Thread(target=self._read, args=(m, p), daemon=True).start()

    def _read(self, m, p):
        for line in p.stdout:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            at = (e.get("Actor", {}).get("Attributes", {}) or {})
            self.rows.append({"m": m, "t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0],
                              "id": e.get("id", "")[:12], "name": at.get("name")})

    def of_ids(self, ids: set[str], t_from: float, t_to: float) -> list[dict]:
        return sorted((r for r in list(self.rows) if r["id"] in ids and r["action"] in GONE and t_from <= r["t"] <= t_to), key=lambda r: r["t"])

    def stop(self):
        for p in self.procs:
            p.terminate()


def all_containers(running_only: bool = False) -> list[dict]:
    """Every container of the check (names `nca-c014-*`) on the four machines, read in parallel."""
    rows: dict[str, list[dict]] = {}

    def one(m: str) -> None:
        args = ["docker", "ps", "--no-trunc", "--format", "{{.ID}}|{{.Names}}|{{.State}}"] + ([] if running_only else ["-a"])
        out = []
        for line in live.mx(m, *args).splitlines():
            cid, name, state = (line.split("|") + ["", "", ""])[:3]
            if name.startswith("nca-c014-"):
                out.append({"m": m, "id": cid, "name": name, "state": state})
        rows[m] = out

    ts = [threading.Thread(target=one, args=(m,)) for m in MACHINES]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return sorted((c for m in MACHINES for c in rows.get(m, [])), key=lambda c: (c["m"], c["name"]))


def containers(app: str, running_only: bool = False, allc: list[dict] | None = None) -> list[dict]:
    return [c for c in (allc if allc is not None else all_containers(running_only)) if c["name"].startswith(f"nca-{app}-main-")
            and (not running_only or c["state"] == "running")]


def wait_until(pred, timeout: float, every: float = 1.0):
    end = time.monotonic() + timeout
    while True:
        try:
            last = pred()
            if last:
                return last
        except Exception:  # noqa: BLE001
            pass
        if time.monotonic() >= end:
            return None
        time.sleep(every)


# -- the placement rules, as the record writes them (rules 1, 4 and 5; no label is read) ---------------------

class Sched:
    """The cluster as the API shows it: each machine's allocatable and allocated CPU and memory, and the pods of
    every app of the check per machine. `place` returns the machine the rules choose and the set of machines that
    the rules cannot tell from it: same pod counts and a utilisation within 5e-4 but not exactly equal (the
    scheduler adds 0.01 * (rows + 1) / addresses to the utilisation; the API does not show the block, a /24 is
    assumed, one row weighs about 4e-5). Machines with exactly equal counts and utilisation are decided by the
    lowest machine id, as `Index::best` does, and add nothing to the set."""

    ADDRESSES = 253

    def __init__(self, machines: list, pods_by_app: dict[str, list]):
        self.m = {}
        for x in machines:
            self.m[x.id] = {"active": x.state == "active", "zone": x.zone or x.id, "acpu": x.resources.allocatable.cpu,
                            "amem": x.resources.allocatable.memory, "ucpu": x.resources.allocated.cpu,
                            "umem": x.resources.allocated.memory, "rows": 0}
        self.count: dict[tuple[str, str], int] = {}
        self.zone: dict[tuple[str, str], int] = {}
        for app, pods in pods_by_app.items():
            for p in pods:
                if p.machine_id in self.m:
                    self._add_count(app, p.machine_id)
                    self.m[p.machine_id]["rows"] += 1

    def _add_count(self, app, mid):
        self.count[(app, mid)] = self.count.get((app, mid), 0) + 1
        z = (app, self.m[mid]["zone"])
        self.zone[z] = self.zone.get(z, 0) + 1

    def place(self, app: str, cpu: float, mem: int):
        cands = []
        for mid, x in self.m.items():
            if not x["active"]:
                continue
            if x["ucpu"] + cpu > x["acpu"] + 1e-9 or x["umem"] + mem > x["amem"]:
                continue
            util = (x["ucpu"] + cpu) / x["acpu"] + (x["umem"] + mem) / x["amem"] + 0.01 * (x["rows"] + 1) / self.ADDRESSES
            cands.append(((self.count.get((app, mid), 0), self.zone.get((app, x["zone"]), 0)), -util, mid))
        if not cands:
            return None, set()
        cands.sort(key=lambda c: (c[0], round(c[1], 12), c[2]))
        best = cands[0]
        mid = best[2]
        tie = {mid} | {c[2] for c in cands if c[0] == best[0] and 1e-12 < abs(c[1] - best[1]) < 5e-4}
        self.m[mid]["ucpu"] += cpu
        self.m[mid]["umem"] += mem
        self.m[mid]["rows"] += 1
        self._add_count(app, mid)
        return mid, tie

    def fits_all(self, cpu: float, mem: int, n: int) -> set[str]:
        return {mid for mid, x in self.m.items() if x["active"] and x["ucpu"] + n * cpu <= x["acpu"] and x["umem"] + n * mem <= x["amem"]}


# -- one wave ------------------------------------------------------------------------------------------------

def spec(seed: int) -> dict:
    r = random.Random(seed)
    return {"seed": seed,
            "a_cpu": r.choice([0.02, 0.05, 0.08]), "a_mem": r.choice([16, 32, 64]),
            "b_cpu": r.choice([0.02, 0.05, 0.08]), "b_mem": r.choice([16, 32, 64]),
            "nb": r.choice([1, 2]),
            "ctrl": [r.choice(CTRL) for _ in range(6)],
            "final": {m: {k: r.choice(VALUES) for k in CHURN_KEYS} for m in MACHINES},
            "pick": r.random()}


def decl(app: str, cpu: float, mem: int, scale: int, **extra):
    return App(app, image=IMAGE, scale=scale, reserved_cpu=cpu, reserved_memory=f"{mem}Mi", stop_timeout="2s", port=None, command=LOOP, **extra)


def pod_key(p) -> tuple:
    return (p.slot, p.id, p.machine_id, p.generation, p.ready)


def ctr_key(c) -> tuple:
    return (c["m"], c["id"], c["name"], c["state"])


def run_wave(w: int, seeds: list[int], ev: Events, MID: dict[str, str]) -> None:
    W = f"W{w + 1}"
    sp = {s: spec(s) for s in seeds}
    S = {s: f"S{s - ARGS.first_seed + 1:02d}" for s in seeds}
    A = {s: f"c014-s{s - ARGS.first_seed + 1:02d}-a" for s in seeds}
    B = {s: f"c014-s{s - ARGS.first_seed + 1:02d}-b" for s in seeds}
    cls = {m: client(m) for m in CTRL}
    rng = random.Random(seeds[0])
    wave_info = {"seeds": seeds, "churn_seed": seeds[0]}
    RESULTS["waves"][W] = wave_info
    for s in seeds:
        RESULTS["seeds"][S[s]] = {"seed": s, "wave": W, **{k: v for k, v in sp[s].items() if k != "final"}, "A": A[s], "B": B[s]}
        info(S[s], f"seed {s}: A={A[s]} reserved {sp[s]['a_cpu']} CPU {sp[s]['a_mem']} Mi x4, B={B[s]} {sp[s]['nb']} pods of {sp[s]['b_cpu']} CPU {sp[s]['b_mem']} Mi, "
                   f"write controllers {sp[s]['ctrl']}")
    info(W, f"wave {w + 1}: seeds {seeds}; churn seed {seeds[0]}; load {load()}")

    # -- A: 4 pods ready ------------------------------------------------------------------------------
    for s in seeds:
        cls[sp[s]["ctrl"][0]].deploy(decl(A[s], sp[s]["a_cpu"], sp[s]["a_mem"], 4))

    def a_ready(s):
        pods = sorted(cls["m1"].apps.pods(A[s]), key=lambda p: p.slot)
        cs = containers(A[s], running_only=True)
        return (pods, cs) if len(pods) == 4 and all(p.ready and p.machine_id for p in pods) and len(cs) == 4 else None

    base: dict[int, dict] = {}
    for s in seeds:
        got = wait_until(lambda s=s: a_ready(s), 300)
        ok = got is not None
        expect(S[s], "L0", ok, f"app {A[s]} with 4 pods is ready: 4 pods ready on machines, 4 running containers",
               "" if not ok else "pods on " + ",".join(machine_of(p.machine_id) for p in got[0]))
        if not ok:
            RESULTS["seeds"][S[s]]["ready"] = False
            continue
        base[s] = {"pods": [pod_key(p) for p in got[0]], "ctr": [ctr_key(c) for c in got[1]]}
        RESULTS["seeds"][S[s]]["baseline"] = {"pods": base[s]["pods"], "containers": base[s]["ctr"]}
    live_seeds = [s for s in seeds if s in base]
    if not live_seeds:
        return
    old_ids = {c[1][:12] for s in live_seeds for c in base[s]["ctr"]}

    # -- churn: every tick, every machine, set / overwrite / delete of zone, disk, tier -----------------
    ms = cls["m1"].machines.list()
    lab = {m.id: {k: v for k, v in m.labels.items() if k in CHURN_KEYS} for m in ms}
    kinds = {m: {"set": 0, "overwrite": 0, "delete": 0} for m in MACHINES}
    writes = {m: 0 for m in MACHINES}
    n_ticks = int(round(ARGS.churn / ARGS.tick))
    t_wall0 = time.time()
    t_start = time.monotonic()
    samples = 0
    bad_samples: list[str] = []
    label_bad: list[str] = []
    accepted = 0
    refused: list[str] = []
    info(W, f"churn starts: {n_ticks} ticks of {ARGS.tick:g} s over {ARGS.churn:g} s, labels {CHURN_KEYS}, start labels {json.dumps({machine_of(k): v for k, v in lab.items()})}")

    def sample(tag: str):
        nonlocal samples
        samples += 1
        allc = all_containers()
        for s in live_seeds:
            pods = sorted(cls["m2"].apps.pods(A[s]), key=lambda p: p.slot)
            cs = containers(A[s], allc=allc)
            if [pod_key(p) for p in pods] != [tuple(x) for x in base[s]["pods"]] or [ctr_key(c) for c in cs] != [tuple(x) for x in base[s]["ctr"]]:
                bad_samples.append(f"{S[s]} {tag}")

    sample("before")
    for tick in range(n_ticks):
        due = t_start + tick * ARGS.tick
        time.sleep(max(0.0, due - time.monotonic()))
        for m in MACHINES:
            mid = MID[m]
            change: dict[str, str | None] = {}
            kind_of: dict[str, str] = {}
            for k in CHURN_KEYS:
                cur = lab[mid].get(k)
                roll = rng.random()
                if cur is None:
                    if roll < 0.7:
                        change[k] = rng.choice(VALUES)
                        kind_of[k] = "set"
                elif roll < 0.5:
                    change[k] = rng.choice([v for v in VALUES if v != cur])
                    kind_of[k] = "overwrite"
                elif roll < 0.8:
                    change[k] = None
                    kind_of[k] = "delete"
            if not change:
                k = CHURN_KEYS[tick % 3]
                cur = lab[mid].get(k)
                change[k] = rng.choice([v for v in VALUES if v != cur])
                kind_of[k] = "set" if cur is None else "overwrite"
            ctl = rng.choice(CTRL)
            try:
                cls[ctl].machines.label(mid, change)
                accepted += 1
            except Exception as exc:  # noqa: BLE001
                refused.append(f"tick {tick} {m} via {ctl}: {type(exc).__name__}: {str(exc)[:100]}")
                continue
            for k, v in change.items():
                if v is None:
                    lab[mid].pop(k, None)
                else:
                    lab[mid][k] = v
                kinds[m][kind_of[k]] += 1
            writes[m] += 1

        def readback():
            got = {x.id: {k: v for k, v in x.labels.items() if k in CHURN_KEYS} for x in cls[rng.choice(CTRL)].machines.list()}
            return got == lab

        if not wait_until(readback, 6, 0.5):
            label_bad.append(f"tick {tick}")
        sample(f"tick {tick}")
    time.sleep(max(0.0, t_start + ARGS.churn - time.monotonic()))
    sample("end")
    t_wall1 = time.time()
    dur = time.monotonic() - t_start
    wave_info.update(churn_seconds=round(dur, 1), ticks=n_ticks, writes=writes, kinds=kinds, accepted=accepted, refused=refused, samples=samples,
                     bad_samples=bad_samples, label_readback_bad=label_bad)
    expect(W, "L1", not refused and accepted == n_ticks * len(MACHINES) and dur >= ARGS.churn,
           f"{n_ticks} ticks over {dur:.1f} s: every machine got a write at every tick, {accepted} of {n_ticks * len(MACHINES)} writes accepted",
           "; ".join(refused[:3]))
    expect(W, "L1", all(writes[m] == n_ticks for m in MACHINES) and all(all(kinds[m][k] >= 1 for k in kinds[m]) for m in MACHINES),
           "every machine had a set, an overwrite and a delete among its writes: " + ", ".join(f"{m} {kinds[m]['set']}/{kinds[m]['overwrite']}/{kinds[m]['delete']}" for m in MACHINES) + " (set/overwrite/delete key writes)")
    expect(W, "L1", not label_bad, f"after each of the {n_ticks} ticks the labels read through a random controller equal the labels written", ", ".join(label_bad[:5]))
    for s in live_seeds:
        mine = [b for b in bad_samples if b.startswith(S[s])]
        expect(S[s], "L2", not mine, f"over the churn, in {samples} samples (every {ARGS.tick:g} s) the 4 pods of {A[s]} keep ids, machines, generation, ready and the 4 container ids and states",
               ", ".join(mine[:4]))
        evs = ev.of_ids({c[1][:12] for c in base[s]["ctr"]}, t_wall0 - 1, t_wall1 + 1)
        expect(S[s], "L2", not evs, f"no create, start, stop, kill, die or destroy event of the 4 containers of {A[s]} during the churn", ", ".join(f"{e['action']}@{e['m']}" for e in evs[:4]))
        RESULTS["seeds"][S[s]]["events_in_churn"] = len(evs)

    # -- after the churn: scale A by 1 and deploy B, one seed after the other ------------------------------
    wave_apps = [x for s in seeds for x in (A[s], B[s])]
    for s in live_seeds:
        place_seed(s, S[s], sp[s], A[s], B[s], cls, MID, base[s], wave_apps)
    # the original 4 pods and containers of every A, and the events on them, after everything of the wave
    allc = all_containers()
    t_now = time.time()
    for s in live_seeds:
        pods = sorted(cls["m3" if "m3" in cls else "m1"].apps.pods(A[s]), key=lambda p: p.slot)[:4]
        cs = [c for c in containers(A[s], allc=allc) if c["id"][:12] in {x[1][:12] for x in base[s]["ctr"]}]
        evs = ev.of_ids({c[1][:12] for c in base[s]["ctr"]}, t_wall0 - 1, t_now)
        expect(S[s], "L2", [pod_key(p) for p in pods] == [tuple(x) for x in base[s]["pods"]] and [ctr_key(c) for c in cs] == [tuple(x) for x in base[s]["ctr"]] and not evs,
               f"after the churn, the scale and the deploy of {B[s]} the original 4 pods and 4 containers of {A[s]} are unchanged and have had no create, start, stop, kill, die or destroy event since the churn began",
               ", ".join(f"{e['action']}@{e['m']}" for e in evs[:4]))

    # -- remove the wave ---------------------------------------------------------------------------------
    for s in seeds:
        for app in (A[s], B[s]):
            try:
                cls["m1"].apps.remove(app)
            except Exception as exc:  # noqa: BLE001
                info(S[s], f"remove {app}: {type(exc).__name__}")
    gone = wait_until(lambda: not all_containers(), 240)
    info(W, f"apps of the wave removed, containers gone: {bool(gone)}")


def place_seed(s: int, who: str, sp: dict, a: str, b: str, cls, MID, base: dict, wave_apps: list[str]) -> None:
    cl = cls[sp["ctrl"][1]]
    R = RESULTS["seeds"][who]

    def state():
        pods_by_app = {}
        for app in wave_apps:
            try:
                pods_by_app[app] = cl.apps.pods(app)
            except Exception:  # noqa: BLE001  (an app that is not deployed yet)
                pods_by_app[app] = []
        return Sched(cl.machines.list(), pods_by_app)

    st = state()
    ea, tie_a = st.place(a, sp["a_cpu"], sp["a_mem"] * 1048576)
    eb, tie_b = [], []
    for _ in range(sp["nb"]):
        m_, t_ = st.place(b, sp["b_cpu"], sp["b_mem"] * 1048576)
        eb.append(m_)
        tie_b.append(t_)
    fits = state().fits_all(max(sp["a_cpu"], sp["b_cpu"]), max(sp["a_mem"], sp["b_mem"]) * 1048576, 1 + sp["nb"])
    avoid = {ea, *eb}
    pool = sorted(x for x in fits if x not in avoid) or sorted(x for x in MID.values() if x not in avoid)
    r = random.Random(s * 7 + 1)
    p_mid = pool[int(sp["pick"] * len(pool)) % len(pool)] if pool else None
    R.update(expected_a=machine_of(ea) if ea else None, expected_b=[machine_of(x) if x else None for x in eb],
             preferred=machine_of(p_mid) if p_mid else None, tie_a=sorted(machine_of(x) for x in tie_a), tie_b=[sorted(machine_of(x) for x in t) for t in tie_b])
    info(who, f"rules choose {R['expected_a']} for the 5th pod of {a} and {R['expected_b']} for the pods of {b}; preferred=true goes to {R['preferred']}; ties {R['tie_a']} {R['tie_b']}")
    if ea is None or any(x is None for x in eb) or p_mid is None:
        expect(who, "L3", False, "the rules found a machine for every new pod and a machine to label preferred", f"{ea} {eb} {p_mid}")
        return

    # the final labels: random zone/disk/tier everywhere, preferred=true on one machine, false or absent elsewhere
    final = {}
    for m in MACHINES:
        mid = MID[m]
        lab = dict(sp["final"][m])
        if mid == p_mid:
            lab["preferred"] = "true"
        elif r.random() < 0.5:
            lab["preferred"] = "false"
        final[mid] = lab
    for m in MACHINES:
        mid = MID[m]
        change = {k: final[mid].get(k) for k in (*CHURN_KEYS, "preferred")}
        cls[sp["ctrl"][2]].machines.label(mid, change)
    got = {x.id: {k: v for k, v in x.labels.items() if k in (*CHURN_KEYS, "preferred")} for x in cls[sp["ctrl"][3]].machines.list()}
    ok = got == final
    expect(who, "L5", ok, f"before the placements every machine carries zone, disk and tier, and only {R['preferred']} carries preferred=true (read back through another controller)",
           "" if ok else "mismatch")
    R["labels_at_placement"] = {machine_of(k): v for k, v in got.items()}

    # scale A by 1
    t_a = time.time()
    cl.deploy(decl(a, sp["a_cpu"], sp["a_mem"], 5))

    def a5():
        pods = sorted(cl.apps.pods(a), key=lambda p: p.slot)
        return pods if len(pods) == 5 and all(p.machine_id for p in pods) else None

    pods = wait_until(a5, 120)
    new = pods[-1] if pods else None
    actual_a = machine_of(new.machine_id) if new else None
    R["actual_a"] = actual_a
    old_same = bool(pods) and [pod_key(p)[:4] for p in pods[:4]] == [tuple(x[:4]) for x in base["pods"]]
    expect(who, "L3", new is not None and actual_a in ({machine_of(ea)} | {machine_of(x) for x in tie_a}) and new.machine_id != p_mid,
           f"the 5th pod of {a} is placed on {R['expected_a']} (the fewest pods of {a}, then the fullest), not on {R['preferred']}, the machine labelled preferred=true",
           f"actual {actual_a}; ties {R['tie_a']}")
    expect(who, "L3", old_same, f"the 4 pods of {a} keep their ids, machines and generation when scaled to 5", "")
    wait_until(lambda: all(p.ready for p in cl.apps.pods(a)) and len(containers(a, running_only=True)) == 5, 120)
    cs = containers(a)
    same_ctr = [ctr_key(c) for c in cs if c["id"][:12] in {x[1][:12] for x in base["ctr"]}] == [tuple(x) for x in base["ctr"]]
    expect(who, "L3", same_ctr, f"the 4 original containers of {a} are the same containers, running, after the scale", "")

    # deploy B
    cl.deploy(decl(b, sp["b_cpu"], sp["b_mem"], sp["nb"]))

    def bs():
        pods = sorted(cl.apps.pods(b), key=lambda p: p.slot)
        return pods if len(pods) == sp["nb"] and all(p.machine_id for p in pods) else None

    pb = wait_until(bs, 120)
    actual_b = [machine_of(p.machine_id) for p in pb] if pb else None
    R["actual_b"] = actual_b
    for i in range(sp["nb"]):
        exp_i = machine_of(eb[i])
        tie_i = {machine_of(x) for x in tie_b[i]}
        act = actual_b[i] if actual_b else None
        expect(who, "L4", act is not None and (act == exp_i or act in tie_i) and pb[i].machine_id != p_mid,
               f"pod {i} of {b} is placed on {exp_i} (no pod of {b} there yet or the fewest, then the fullest), not on {R['preferred']}",
               f"actual {act}; ties {sorted(tie_i)}")
    R["exact_a"] = actual_a == R["expected_a"]
    R["exact_b"] = actual_b == R["expected_b"]
    wait_until(lambda: all(p.ready for p in cl.apps.pods(b)), 120)


def extra_requires(MID: dict[str, str]) -> None:
    """Not judged: an app that declares `requires` is the one place the scheduler reads labels."""
    cl = client("m1")
    app = "c014-rq"
    X = RESULTS["extra"]
    for m in MACHINES:
        cl.machines.label(MID[m], {"disk": None})
    cl.deploy(decl(app, 0.02, 16, 1, requires={"disk": "ssd"}))
    time.sleep(12)
    pods = cl.apps.pods(app)
    X["before_label"] = [{"machine": machine_of(p.machine_id) if p.machine_id else None, "state": p.state, "message": p.message} for p in pods]
    cl.machines.label(MID["m3"], {"disk": "ssd"})
    got = wait_until(lambda: (lambda ps: ps if ps and ps[0].machine_id else None)(cl.apps.pods(app)), 60)
    X["after_label"] = [{"machine": machine_of(p.machine_id), "state": p.state} for p in got] if got else None
    info("X", f"extra, not judged: app with requires={{disk: ssd}} before any machine has the label: {X['before_label']}; after disk=ssd on m3: {X['after_label']}")
    cl.apps.remove(app)
    cl.machines.label(MID["m3"], {"disk": None})
    wait_until(lambda: not containers(app), 60)


def main() -> int:
    say(f"COR-014 live check; cluster {PREFIX}; seeds {ARGS.first_seed}..{ARGS.first_seed + ARGS.seeds - 1}; wave {ARGS.wave}; churn {ARGS.churn:g} s every {ARGS.tick:g} s")
    cl = client("m1")
    ms = cl.machines.list()
    MID = {machine_of(m.id): m.id for m in ms}
    expect("setup", "L0", sorted(MID) == MACHINES and all(m.state == "active" for m in ms), "4 machines active: m1 m2 m3 m4 (3 controllers and a worker)",
           ", ".join(f"{machine_of(m.id)} {m.role} {m.state} zone {m.zone}" for m in ms))
    for m in ms:
        info("setup", f"{machine_of(m.id)} allocatable {m.resources.allocatable.cpu} CPU {m.resources.allocatable.memory} B, allocated {m.resources.allocated.cpu} CPU {m.resources.allocated.memory} B, labels {m.labels}")
    ev = Events()
    time.sleep(1.0)
    seeds = list(range(ARGS.first_seed, ARGS.first_seed + ARGS.seeds))
    waves = [seeds[i:i + ARGS.wave] for i in range(0, len(seeds), ARGS.wave)]
    for w, group in enumerate(waves):
        try:
            run_wave(w, group, ev, MID)
        except Exception as exc:  # noqa: BLE001
            import traceback
            expect(f"W{w + 1}", "harness", False, f"the wave ran to its end: {type(exc).__name__}: {str(exc)[:200]}")
            say(traceback.format_exc())
    if not ARGS.no_extra:
        try:
            extra_requires(MID)
        except Exception as exc:  # noqa: BLE001
            info("X", f"extra step failed: {type(exc).__name__}: {str(exc)[:200]}")
    ev.stop()
    say("SUMMARY by tag (ok / fail): " + ", ".join(f"{t} {a}/{b}" for t, (a, b) in sorted(TAGS.items())))
    exact = [v for v in RESULTS["seeds"].values() if "exact_a" in v]
    say(f"placements equal to the rule's first choice: A {sum(1 for v in exact if v['exact_a'])} of {len(exact)}; B {sum(1 for v in exact if v.get('exact_b'))} of {len(exact)}; "
        f"seeds with a tie in the rule's choice: {sum(1 for v in exact if len(v.get('tie_a', [])) > 1 or any(len(t) > 1 for t in v.get('tie_b', [])))}")
    for f in FAILS:
        say("FAILED " + f)
    (OUT / "results.json").write_text(json.dumps(RESULTS, indent=1, default=str))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
