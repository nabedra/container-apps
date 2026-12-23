#!/usr/bin/env python3
"""COR-307: drive a live cluster through the record's cases and write down every placement. See expectations.md.

Run on the WSL host after `fleet.sh up` (run.sh does both). The machines are idle; this script inits the first,
joins the others as the phases need them, sets zones, fills machines, deploys apps and records where their pods
went. It judges nothing: analyze.py does, from steps.jsonl.gz. No key is printed or written outside the
fixture's work folder.

    python3 check.py --out DIR --mode product|shake|emptiest|zonefirst|nozone [--phases live,n3,z31,z6,sz,n7]
                     [--range FIRST-LAST]      the seeds of n3 and n7 to run
"""
import argparse
import gzip
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE.parents[4] / "sdk" / "python" / "src"))
sys.path.insert(0, str(HERE))
import live  # noqa: E402
import oracle  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402

MIB = 1024 * 1024
UNIT_CPU, UNIT_MIB = 5, 6  # one unit of room: 5 millicores and 6 MiB
REAL = f"{live.SUBNET}.29:5000/live/busybox:stable"
GHOST = f"{live.SUBNET}.29:5000/live/cor307-ghost:1"
STAY = ["sh", "-c", "trap 'exit 0' TERM; sleep 100000 & wait"]
ZONES = {
    "none": {},
    "z31": {"m1": "a", "m2": "a", "m3": "a", "m4": "b"},
    "z6": {"m1": "a", "m2": "a", "m3": "b", "m4": "b", "m5": "c", "m6": "c"},
}
SEEDS = {"n3": 1000, "n7": 1000, "z31": 20, "z6": 20, "sz": 20}
SHAKE_SEEDS = {"n3": 1, "n7": 1, "z31": 1, "z6": 1, "sz": 2}
# CPUs and GiB of each machine container in phase sz; everywhere else every machine has EVEN.
SIZES = {"m1": (4, 6), "m2": (3, 5), "m3": (2, 4), "m4": (2, 3), "m5": (1, 2), "m6": (1, 2)}
EVEN = (2, 3)

META = {"retries": [], "uptime": [], "phases": {}}
OUT = None
RAW = None
CLIENT = None
NAMES = {}  # machine id -> m<n>
IDS = {}  # m<n> -> machine id
MEMBERS = []  # joined machines, m<n>
T0 = time.time()


def say(*a):
    print(f"[{time.time() - T0:7.1f}s]", *a, flush=True)


def uptime(where):
    line = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    META["uptime"].append([round(time.time(), 3), where, line])
    say("uptime", where, "|", line)


def record(row):
    row["t"] = round(time.time(), 3)
    RAW.write(json.dumps(row, separators=(",", ":")) + "\n")


def retry(what, call):
    """A 503 that names no leader means an election: send again for up to 30 s, and count it."""
    start = time.time()
    while True:
        try:
            return call()
        except Exception as error:
            if "leader" in str(error).lower() and time.time() - start < 30:
                META["retries"].append({"what": what, "t": round(time.time(), 3), "error": str(error)[:200]})
                time.sleep(1)
                continue
            raise


def nca(machine, *args, stdin=None):
    """`nca --json args` on a machine; the parsed answer. Retries an election for 30 s."""
    def once():
        r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", "--json", *args], input=stdin,
                           capture_output=True, text=True, timeout=300)
        if r.returncode:
            raise RuntimeError(f"{args[0]} {args[1] if len(args) > 1 else ''} on {machine} exited {r.returncode}: "
                               f"{r.stderr.strip()[-300:]}")
        return json.loads(r.stdout) if r.stdout.strip() else None
    return retry(f"nca {args[0]} on {machine}", once)


# ───────────────────────────── the cluster ─────────────────────────────

def set_zones(zones):
    path = Path(live.WORK) / "signals" / "zones.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({str(10 + int(m[1:])): z for m, z in zones.items()}))
    os.replace(tmp, path)


def init():
    out = nca("m1", "init", "--name", live.PREFIX, "--advertise", f"{live.ip_of('m1')}:7400")
    fd = os.open(os.path.join(live.WORK, "api_key"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(out["api_key"])
    del out
    MEMBERS.append("m1")


def join(machine, role):
    token = nca("m1", "machine", "invite", "--role", role)["value"]
    nca(machine, "join", "--peer", f"{live.ip_of('m1')}:7400", "--token-stdin", "--advertise",
        f"{live.ip_of(machine)}:7400", stdin=token + "\n")
    del token
    MEMBERS.append(machine)


def machines():
    """{m<n>: facts} from GET /v3/machines. cpu in millicores, memory in bytes."""
    out = {}
    for m in retry("machines.list", CLIENT.machines.list):
        name = "m" + str(int(m.address.split(":")[0].rsplit(".", 1)[1]) - 10)
        NAMES[m.id], IDS[name] = name, m.id
        r = m.resources
        out[name] = {
            "zone": m.zone, "state": m.state, "role": m.role, "labels": dict(m.labels),
            "allocatable": (round(r.allocatable.cpu * 1000), r.allocatable.memory),
            "allocated": (round(r.allocated.cpu * 1000), r.allocated.memory),
            "available": (round(r.available.cpu * 1000), r.available.memory),
        }
    return out


def form(members, zones, label):
    """Bring the cluster to `members` with `zones`; restart daemons so that they read their zone."""
    set_zones(zones)
    for name in members:
        if name not in MEMBERS:
            join(name, "controller" if name in ("m2", "m3") else "worker")
    if label != "n3":
        for name in members:
            live.mx(name, "systemctl", "restart", "nca")
    deadline = time.time() + 120
    while True:
        try:
            now = machines()
            if (sorted(now) == sorted(members) and all(now[m]["state"] == "active" for m in members)
                    and all(now[m]["zone"] == zones.get(m) for m in members)):
                break
        except Exception as error:  # the daemons are coming back
            now = str(error)[:200]
        if time.time() > deadline:
            raise RuntimeError(f"cluster not formed for {label}: {now}")
        time.sleep(1)
    for name in members:
        if now[name]["labels"].get("pin") != name:
            if label != "n3":
                nca("m1", "machine", "label", IDS[name], f"pin={name}")
    META["phases"][label] = {"machines": now}
    say(f"cluster for {label}:", {m: (v["zone"], v["role"], v["allocatable"]) for m, v in sorted(now.items())})


def pin_labels(members):
    now = machines()
    for name in members:
        if now[name]["labels"].get("pin") != name:
            nca("m1", "machine", "label", IDS[name], f"pin={name}")


# ───────────────────────────── apps and fillers ─────────────────────────────

def app(app_id, scale, cpu_m, mem_mib, image=REAL, pin=None):
    return App(app_id, image=image, command=STAY, port=None, reserved_cpu=cpu_m / 1000, reserved_memory=f"{mem_mib}Mi",
               scale=scale, stop_timeout="1s", max_cpu=max(1.0, cpu_m / 1000), max_memory=f"{max(64, mem_mib)}Mi",
               **({"requires": {"pin": pin}} if pin else {}))


def deploy(*apps):
    retry("deploy", lambda: CLIENT.deploy(*apps))


def pods(app_id):
    return retry("pods", lambda: CLIENT.apps.pods(app_id))


def wait_pods(app_id, n, placed, ready=False, cap=20.0):
    """The app's pods once it lists `n` of them and `placed` have a machine (and, with `ready`, all are ready);
    the last answer when `cap` seconds pass first."""
    deadline = time.time() + (90.0 if ready else cap)
    while True:
        now = pods(app_id)
        done = len(now) == n and sum(1 for p in now if p.machine_id) >= placed
        if done and (not ready or all(p.ready for p in now)):
            return now, True
        if time.time() > deadline:
            return now, False
        time.sleep(0.02)


def remove(app_ids):
    for app_id in app_ids:
        retry("remove", lambda: CLIENT.apps.remove(app_id))


def wait_allocated(want, cap=120.0):
    """Wait until every machine's allocated (cpu, memory) is `want` (missing: zero)."""
    deadline = time.time() + cap
    while True:
        now = machines()
        if all(tuple(v["allocated"]) == tuple(want.get(m, (0, 0))) for m, v in now.items()):
            return now
        if time.time() > deadline:
            raise RuntimeError("the state did not settle: allocated "
                               f"{ {m: v['allocated'] for m, v in now.items()} } wanted {want}")
        time.sleep(0.03)


class Fillers:
    """Apps pinned to one machine each that reserve room and run nothing (their image cannot be pulled)."""

    def __init__(self):
        self.want = {}  # machine -> (cpu_m, bytes) allocated by fillers
        self.ids = []

    def add(self, items):
        """items: (app id, machine, pods, cpu_m per pod, MiB per pod)."""
        items = [i for i in items if i[3] > 0]
        if not items:
            return
        deploy(*[app(a, n, c, mm, image=GHOST, pin=m) for a, m, n, c, mm in items])
        for a, m, n, c, mm in items:
            now, ok = wait_pods(a, n, n)
            self.ids.append(a)
            if not ok or any(NAMES.get(p.machine_id) != m for p in now):
                raise RuntimeError(f"filler {a} not placed on {m}: {[NAMES.get(p.machine_id) for p in now]}")
            cpu, mem = self.want.get(m, (0, 0))
            self.want[m] = (cpu + n * c, mem + n * mm * MIB)
        wait_allocated(self.want)

    def units(self, used):
        """One filler per machine of `used` units."""
        self.add([(f"fill-{m}", m, 1, u * UNIT_CPU, u * UNIT_MIB) for m, u in sorted(used.items())])

    def drop(self, ids=None):
        ids = self.ids if ids is None else ids
        remove(ids)
        self.ids = [i for i in self.ids if i not in ids]


class Seed:
    """One run of one seed: its fillers, the apps it has deployed, and the rows it writes."""

    def __init__(self, phase, seed, leg):
        self.tag = {"phase": phase, "seed": seed, "leg": leg}
        self.fill = Fillers()
        self.apps = []

    def step(self, case, app_id, n, size, ready=False, **more):
        """Deploy one app of `n` pods of `size` units and write down the state before and the pods after."""
        before = machines()
        q = (size * UNIT_CPU, size * UNIT_MIB * MIB)
        fit = min(n, sum(oracle.capacity(v["available"], q) for v in before.values()))
        self.apps.append(app_id)
        deploy(app(app_id, n, q[0], size * UNIT_MIB))
        now, ok = wait_pods(app_id, n, fit, ready=ready)
        if fit < n:
            time.sleep(0.3)  # nothing else may be placed: no machine fits
            now = pods(app_id)
        record({**self.tag, "case": case, "app": app_id, "n": n, "q": list(q),
                "room": {m: list(v["available"]) for m, v in before.items()},
                "zone": {m: v["zone"] for m, v in before.items()},
                "alloc": {m: list(v["allocatable"]) for m, v in before.items()},
                "labels": sorted(m for m, v in before.items() if "tier" in v["labels"]),
                "slots": {str(p.slot): NAMES.get(p.machine_id) for p in now},
                "listed": len(now), "waited_out": not ok,
                "ready": sum(1 for p in now if p.ready), **more})
        return now

    def clear_apps(self):
        """Remove the case's apps; back to the fillers alone."""
        remove(self.apps)
        self.apps = []
        wait_allocated(self.fill.want)

    def end(self):
        remove(self.apps)
        self.fill.drop()
        self.apps = []
        self.fill.want = {}
        wait_allocated({})


# ───────────────────────────── phases ─────────────────────────────

def no_zones(phase, seeds, members):
    """3 or 7 machines without zones: random free room, several apps of 1 to 20 pods."""
    for seed in seeds:
        rng = random.Random(f"COR-307/{phase}/{seed}")
        tight = rng.random() < 0.25
        allocatable = 350  # units of CPU on a machine; checked against the API in analyze.py
        used = {m: (rng.randint(allocatable - 60, allocatable) if tight else rng.randint(0, 300)) for m in members}
        plan = [(rng.randint(1, 20), rng.randint(1, 4)) for _ in range(rng.randint(2, 4))]
        s = Seed(phase, seed, "A")
        s.fill.units(used)
        for k, (n, size) in enumerate(plan):
            s.step("N", f"n-{k}", n, size, tight=tight)
        s.end()
        if seed % 100 == 0 or seed == seeds[-1]:
            say(f"{phase}: seed {seed} (of {seeds[0]}-{seeds[-1]})")
            uptime(f"{phase} seed {seed}")


def z_plan(phase, seed, members):
    rng = random.Random(f"COR-307/{phase}/{seed}")
    size = lambda: rng.randint(1, 4)
    used = dict(zip(members, rng.sample(range(0, 281), len(members))))  # distinct: strictly less or more
    plan = {"used": used, "labelled": sorted(rng.sample(members, len(members) // 2))}
    if phase == "z31":
        plan.update(D2=size(), D4=size())
        return plan
    plan.update(C3=size(), C6=size(), C4=size(), PK=(size(), size()),
                MIX=[(rng.randint(8, 20), size()) for _ in range(3)],
                FZ=(rng.choice("abc"), rng.randint(5, 16), size()))
    a, b = rng.sample(members, 2)
    base = rng.randint(150, 200)
    others = dict(zip([m for m in members if m not in (a, b)], rng.sample(range(0, 101), len(members) - 2)))
    plan["NARROW"] = {"a": a, "b": b, "base": base, "others": others}
    return plan


def run_z(phase, seed, leg, plan, cases):
    s = Seed(phase, seed, leg)
    s.fill.units(plan["used"])
    for case, n in (("D2", 2), ("D4", 4), ("C3", 3), ("C6", 6), ("C4", 4)):
        if case in cases:
            s.step(case, f"s-{case.lower()}", n, plan[case])
            s.clear_apps()
    if "PK" in cases:
        s.step("PK", "s-p", 1, plan["PK"][0])
        s.step("PK", "s-q", 1, plan["PK"][1])
        s.clear_apps()
    if "MIX" in cases:
        for k, (n, size) in enumerate(plan["MIX"]):
            s.step("MIX", f"s-mix{k}", n, size)
        s.clear_apps()
    if "FZ" in cases:
        zone, n, size = plan["FZ"]
        full = sorted(m for m, z in ZONES[phase].items() if z == zone)
        before = machines()
        extra = [(f"full-{m}", m, 1, before[m]["available"][0],
                  before[m]["available"][0] // UNIT_CPU * UNIT_MIB) for m in full]
        s.fill.add(extra)
        s.step("FZ", "s-fz", n, size, ready=True, full=full)
        s.clear_apps()
    if "NARROW" in cases:
        s.fill.drop()
        s.fill.want = {}
        wait_allocated({})
        nw = plan["NARROW"]
        a, b, base = nw["a"], nw["b"], nw["base"]
        s.fill.units({**nw["others"], b: base})
        s.fill.add([("small-b", b, 40, 1, UNIT_MIB)])
        s.fill.add([("narrow-a", a, 1, base * UNIT_CPU + 41, base * UNIT_MIB + 241)])
        counts = {m: 0 for m in ZONES[phase]}
        counts[a], counts[b] = 1, 41
        s.step("NARROW", "s-narrow", 1, 1, a=a, b=b, other_pods=counts)
        s.clear_apps()
    s.end()


def zoned(phase, count, members, cases, legs):
    for seed in range(1, count + 1):
        plan = z_plan(phase, seed, members)
        for leg in legs:
            if leg == "C":
                for m in plan["labelled"]:
                    nca("m1", "machine", "label", IDS[m], "tier=gold")
            run_z(phase, seed, leg, plan, cases)
            if leg == "C":
                for m in plan["labelled"]:
                    nca("m1", "machine", "label", IDS[m], "tier-")
        say(f"{phase}: {seed}/{count} seeds")
    uptime(f"{phase} done")


def resize(members, sizes):
    """Give each machine container the CPUs and memory of `sizes`, restart its daemon so that it measures itself
    again, and wait until the API reports them."""
    for m in members:
        cpus, gib = sizes.get(m, EVEN)
        subprocess.run(["docker", "update", "--cpus", str(cpus), "--memory", f"{gib}g", "--memory-swap", f"{2 * gib}g",
                        live.container(m)], check=True, capture_output=True)
        live.mx(m, "systemctl", "restart", "nca")
    deadline = time.time() + 120
    while True:
        try:
            now = machines()
            if all(now[m]["state"] == "active" and now[m]["allocatable"][0] == sizes.get(m, EVEN)[0] * 1000 - 250
                   and abs(now[m]["allocatable"][1] - (sizes.get(m, EVEN)[1] * 1024 * 0.95 - 512) * MIB) < 2 * MIB
                   for m in members):
                return now
        except Exception as error:  # the daemons are coming back
            now = str(error)[:200]
        if time.time() > deadline:
            raise RuntimeError(f"machines not resized: {now}")
        time.sleep(1)


def sz_plan(seed, alloc):
    """Machines of different sizes. What each machine is to have left, as (millicores, MiB)."""
    rng = random.Random(f"COR-307/sz/{seed}")
    ms = sorted(alloc)
    cpu = {m: alloc[m][0] for m in ms}
    mib = {m: alloc[m][1] / MIB for m in ms}
    pairs = [(w, o) for w in ms for o in ms if cpu[w] < cpu[o] and mib[w] < mib[o]]

    def rest(taken, c, k):  # more CPU and more memory left than (c, k)
        return {m: (rng.randint(c + 5, cpu[m] - 5), rng.randint(k + 2, int(mib[m]) - 1)) for m in ms if m not in taken}

    plan = {}
    # SZ: W has less CPU and less memory left than every other machine; O is bigger in both, has more left than
    # W and a larger share of itself in use. W's left / W's size stays above O's left / O's size: g < c (Co/Cw - 1).
    w, o = rng.choice(pairs)
    c, k = rng.randrange(150, 455, 5), rng.randint(250, 850)
    g = rng.randint(5, int(0.7 * c * (cpu[o] / cpu[w] - 1)))
    h = rng.randint(3, int(0.7 * k * (mib[o] / mib[w] - 1)))
    plan["SZ"] = {"w": w, "o": o, "left": {w: (c, k), o: (c + g, k + h), **rest((w, o), c, k)},
                  "sizes": (rng.randint(1, 4), rng.randint(1, 4))}
    # SZN: the narrow margin with sizes: W has 1 millicore and 1 to 3 MiB less left than the bigger O, which holds
    # 40 small pods more.
    w, o = rng.choice(pairs)
    c, k = rng.randrange(150, 455, 5), rng.randint(250, 850)
    plan["SZN"] = {"w": w, "o": o, "left": {w: (c, k), o: (c + 1, k + 2), **rest((w, o), c, k)}}
    # XC: X has less CPU left than Y and Y less memory than X; both have less of both than every other machine.
    # By the shares of the largest, X is fuller in the odd seeds and Y in the even ones.
    x, y = rng.sample(ms, 2)
    c, k = rng.randrange(200, 455, 5), rng.randint(300, 700)
    dc = rng.randint(20, 150)
    factor = rng.uniform(0.3, 0.8) if seed % 2 else rng.uniform(1.3, 2.5)
    dm = max(3, round(dc * factor * max(mib.values()) / max(cpu.values())))
    plan["XC"] = {"x": x, "y": y, "left": {y: (c, k), x: (c - dc, k + dm), **rest((x, y), c, k + dm)},
                  "sizes": rng.randint(1, 4)}
    return plan


def fill_to(s, left, extra=None):
    """One filler per machine so that it has `left[m]` (millicores, MiB) left; the machines are empty before."""
    before = machines()
    items = []
    for m, (c, k) in sorted(left.items()):
        dc, dk = (extra or {}).get(m, (0, 0))
        items.append((f"fill-{m}", m, 1, before[m]["available"][0] - c - dc,
                      (before[m]["available"][1] - (k + dk) * MIB) // MIB))
    s.fill.add(items)


def unfill(s):
    s.clear_apps()
    s.fill.drop()
    s.fill.want = {}
    wait_allocated({})


def run_sz(seed, leg, plan, cases):
    s = Seed("sz", seed, leg)
    if "SZ" in cases:
        p = plan["SZ"]
        fill_to(s, p["left"])
        s.step("SZ", "s-p", 1, p["sizes"][0], w=p["w"], o=p["o"])
        s.step("SZ", "s-q", 1, p["sizes"][1], w=p["w"], o=p["o"])
        unfill(s)
    if "SZN" in cases:
        p = plan["SZN"]
        fill_to(s, p["left"], extra={p["o"]: (40, 40 * UNIT_MIB)})
        s.fill.add([("small-o", p["o"], 40, 1, UNIT_MIB)])
        s.step("SZN", "s-narrow", 1, 1, w=p["w"], o=p["o"])
        unfill(s)
    if "XC" in cases:
        p = plan["XC"]
        fill_to(s, p["left"])
        s.step("XC", "s-x", 1, p["sizes"], x=p["x"], y=p["y"])
        unfill(s)
    s.end()


def sized(count, members, legs):
    now = resize(members, SIZES)
    META["phases"]["sz-resized"] = {"machines": now}
    say("machines of different sizes:", {m: v["allocatable"] for m, v in sorted(now.items())})
    alloc = {m: now[m]["allocatable"] for m in members}
    for seed in range(1, count + 1):
        plan = sz_plan(seed, alloc)
        for leg in legs:
            run_sz(seed, leg, plan, ("SZ", "SZN", "XC"))
        say(f"sz: {seed}/{count} seeds")
    uptime("sz done")
    resize(members, {})


def containers(members):
    """{m: [alloc label of each running container]} from each machine's Docker."""
    return {m: sorted(live.mx(m, "docker", "ps", "--filter", "label=nca.alloc", "--format",
                              '{{.Label "nca.alloc"}}').split()) for m in members}


def live_part(members):
    """Sentences 13 and 19, on the new cluster: real images, pods waited until ready."""
    s = Seed("live", 0, "A")
    s.step("L1", "l1", 6, 1, ready=True)
    record({**s.tag, "case": "L1-docker", "docker": containers(members)})
    s.clear_apps()
    deadline = time.time() + 60
    while any(containers(members).values()) and time.time() < deadline:
        time.sleep(0.5)
    for app_id in ("l2a", "l2b", "l2c"):
        s.step("L2", app_id, 1, 1, ready=True)
    record({**s.tag, "case": "L2-docker", "docker": containers(members)})
    s.end()
    uptime("live done")


# ───────────────────────────── modes ─────────────────────────────

def main():
    global OUT, RAW, CLIENT
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--mode", default="product", choices=["product", "shake", "emptiest", "zonefirst", "nozone"])
    ap.add_argument("--phases", default="live,n3,z31,z6,sz,n7")
    ap.add_argument("--range", default=None)
    args = ap.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    RAW = gzip.open(OUT / "steps.jsonl.gz", "at")
    META["mode"] = args.mode
    seeds = SHAKE_SEEDS if args.mode == "shake" else SEEDS
    three = ["m1", "m2", "m3"]
    four, six, seven = three + ["m4"], three + ["m4", "m5", "m6"], three + ["m4", "m5", "m6", "m7"]
    first = {"product": "none", "shake": "none", "emptiest": "z6", "zonefirst": "z31", "nozone": "z31"}[args.mode]
    set_zones(ZONES[first])
    uptime("start")
    init()
    CLIENT = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=live.api_key())
    try:
        if args.mode in ("product", "shake"):
            phases = args.phases.split(",")
            join("m2", "controller")
            join("m3", "controller")
            form(three, {}, "n3")
            META["phases_run"], META["range"] = phases, args.range
            span = lambda phase: (range(*(int(x) + i for i, x in enumerate(args.range.split("-")))) if args.range
                                  else range(1, seeds[phase] + 1))
            if "live" in phases:
                uptime("live start")
                live_part(three)
            pin_labels(three)
            if "n3" in phases:
                uptime("n3 start")
                no_zones("n3", span("n3"), three)
            if "z31" in phases:
                form(four, ZONES["z31"], "z31")
                uptime("z31 start")
                zoned("z31", seeds["z31"], four, ("D2", "D4"), ("A", "B", "C"))
            if "z6" in phases:
                form(six, ZONES["z6"], "z6")
                uptime("z6 start")
                zoned("z6", seeds["z6"], six, ("C3", "C6", "C4", "PK", "MIX", "FZ", "NARROW"), ("A", "B", "C"))
            if "sz" in phases:
                form(six, {}, "sz")
                uptime("sz start")
                sized(seeds["sz"], six, ("A", "B"))
            if "n7" in phases:
                form(seven, {}, "n7")
                uptime("n7 start")
                no_zones("n7", span("n7"), seven)
        else:
            phase, members, cases = {
                "emptiest": ("z6", six, ("PK", "NARROW")),
                "zonefirst": ("z31", four, ("D4",)),
                "nozone": ("z31", four, ("D2",)),
            }[args.mode]
            join("m2", "controller")
            join("m3", "controller")
            form(members, ZONES[phase], phase)
            uptime(f"{phase} start")
            zoned(phase, seeds[phase], members, cases, ("A",))
            if args.mode == "emptiest":
                form(six, {}, "sz")
                sized(seeds["sz"], six, ("A",))
    finally:
        uptime("end")
        RAW.close()
        (OUT / "meta.json").write_text(json.dumps(META, indent=1))
    say("done; election retries:", len(META["retries"]))


if __name__ == "__main__":
    main()
