#!/usr/bin/env python3
"""COR-310: drive a live cluster through the record's fixtures and random clusters and write down what the
cluster reports. See expectations.md. It judges nothing: analyze.py does, from the raw files.

Run on the WSL host after `fleet.sh up` with the config files in place (run.sh does all three).

    python3 check.py --out DIR [--parts a,b,d,e,arm,random] [--first 1] [--seeds 20]

`--first` and `--seeds` give the first seed and how many follow it: a run split in two keeps every seed's plan.

Writes samples.jsonl.gz (a sample of the cluster every 0.5 s), events.jsonl.gz (every machine.idle event),
marks.jsonl (the windows) and meta.json. No key is printed or written outside the fixture's work folder.
"""
import argparse
import gzip
import json
import os
import random
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE.parents[4] / "sdk" / "python" / "src"))
import live  # noqa: E402
from nabedra_container_apps import App, Cluster, Job, Volume  # noqa: E402

MIB = 1024 * 1024
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
STAY = ["sh", "-c", "trap 'exit 0' TERM; sleep 100000 & wait"]
CONTROLLERS = ["m1", "m2", "m3"]
FIXTURE_WORKERS = ["m4", "m5", "m6"]
RANDOM_WORKERS = ["m4", "m5", "m6", "m7"]
FIXTURE_ZONES = {"m1": "a", "m2": "a", "m3": "a", "m4": "a", "m5": "b", "m6": "a"}
MIN_WINDOW, MAX_WINDOW = 10.0, 30.0

OUT = None
CLIENT = None
SAMPLER = None
HANDLER = None
MEMBERS = []
IDS, NAMES = {}, {}  # m<n> <-> machine id
APPS = {}  # app id -> {"requires": {...}, "disk": bool}
EVENTS = {}  # event id -> event
META = {"retries": [], "uptime": [], "sampler_errors": [], "handler_errors": [], "handler_answers": 0,
        "rejoins": 0, "errors": []}
MARKS = None
T0 = time.time()


def say(*a):
    print(f"[{time.time() - T0:7.1f}s]", *a, flush=True)


def uptime(where):
    line = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    META["uptime"].append([round(time.time(), 3), where, line])
    say("uptime", where, "|", line)


def mark(**row):
    row.setdefault("t", round(time.time(), 3))
    MARKS.write(json.dumps(row) + "\n")
    MARKS.flush()


def retry(what, call):
    """A 503 that names no leader means an election: send again for up to 30 s, and count it."""
    start = time.time()
    while True:
        try:
            return call()
        except Exception as error:  # noqa: BLE001
            if "leader" in str(error).lower() and time.time() - start < 30:
                META["retries"].append({"what": what, "t": round(time.time(), 3), "error": str(error)[:200]})
                time.sleep(1)
                continue
            raise


def nca(machine, *args, stdin=None):
    def once():
        r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", "--json", *args], input=stdin,
                           capture_output=True, text=True, timeout=300)
        if r.returncode:
            raise RuntimeError(f"{args[0]} {args[1] if len(args) > 1 else ''} on {machine} exited {r.returncode}: "
                               f"{r.stderr.strip()[-300:]}")
        return json.loads(r.stdout) if r.stdout.strip() else None
    return retry(f"nca {args[0]} on {machine}", once)


def wait_for(what, predicate, cap=60.0, every=0.2):
    deadline = time.time() + cap
    last = None
    while True:
        try:
            value = predicate()
            if value:
                return value
        except Exception as error:  # noqa: BLE001
            last = repr(error)[:300]
        if time.time() > deadline:
            raise RuntimeError(f"not within {cap:.0f} s: {what}; last error: {last}")
        time.sleep(every)


def name_of_address(address):
    return "m" + str(int(address.split(":")[0].rsplit(".", 1)[1]) - 10)


def machines():
    out = {}
    for m in retry("machines.list", CLIENT.machines.list):
        name = name_of_address(m.address)
        NAMES[m.id], IDS[name] = name, m.id
        out[name] = m
    return out


# ───────────────────────────── the sampler ─────────────────────────────

class Sampler(threading.Thread):
    """Every 0.5 s: the machines, the pods on them and the volumes, as the API reports them."""

    def __init__(self, client):
        super().__init__(daemon=True)
        self.client, self.stop = client, threading.Event()
        self.file = gzip.open(OUT / "samples.jsonl.gz", "at")
        self.latest = None
        self.count = 0

    def take(self):
        t = time.time()
        ms, pods = {}, []
        listed = self.client.machines.list()
        for m in listed:
            name = name_of_address(m.address)
            r = m.resources
            ms[name] = {"id": m.id, "state": m.state, "role": m.role, "zone": m.zone, "arch": m.architecture,
                        "idle_since": None if m.idle_since is None else m.idle_since.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "cpu": round(r.allocatable.cpu * 1000), "mem": r.allocatable.memory,
                        "used_cpu": round(r.allocated.cpu * 1000), "used_mem": r.allocated.memory,
                        "labels": dict(m.labels)}
        for name, m in ms.items():
            for p in self.client.machines.pods(m["id"]):
                if p.app_id is None:
                    continue  # a handler's run: on a controller, in the handler reservation
                pods.append([name, p.app_id, p.slot, round(p.reserved_cpu * 1000), p.reserved_memory, p.state,
                             p.ready, APPS.get(p.app_id, {}).get("requires", {})])
        by_id = {v["id"]: k for k, v in ms.items()}
        volumes = [[v.app_id, v.backing, v.zone, v.state, by_id.get(v.machine_id), v.slot]
                   for v in self.client.volumes.list()]
        return {"t": round(t, 3), "t_end": round(time.time(), 3), "m": ms, "p": pods, "v": volumes}

    def run(self):
        while not self.stop.is_set():
            start = time.time()
            try:
                sample = self.take()
                self.file.write(json.dumps(sample, separators=(",", ":")) + "\n")
                self.latest = sample
                self.count += 1
            except Exception as error:  # noqa: BLE001 - counted; the next sample asks again
                META["sampler_errors"].append({"t": round(start, 3), "error": repr(error)[:160]})
            self.stop.wait(max(0.0, 0.5 - (time.time() - start)))

    def fresh(self):
        """A sample that began after this call."""
        t = time.time()
        return wait_for("a fresh sample", lambda: self.latest if self.latest and self.latest["t"] >= t else None,
                        30, 0.05)

    def close(self):
        self.stop.set()
        self.join(30)
        self.file.close()


def poll_events():
    cursor = max(EVENTS, default=0)
    while True:
        page = nca("m1", "events", "--cursor", str(cursor), "--limit", "1000")["items"]
        if not page:
            return
        for e in page:
            EVENTS[e["id"]] = e
        cursor = max(e["id"] for e in page)


def idle_events():
    return [EVENTS[i] for i in sorted(EVENTS) if EVENTS[i]["type"] == "machine.idle"]


def emitted(name, since):
    return any(NAMES.get(e["data"]["machine_id"]) == name and e["data"]["idle_since"] == since for e in idle_events())


def window(kind, seed, **info):
    """One judged window: see expectations.md."""
    t0 = time.time()
    while True:
        time.sleep(0.5)
        sample = SAMPLER.fresh()
        poll_events()
        held = {n: m["idle_since"] for n, m in sample["m"].items() if m["idle_since"]}
        waiting = [n for n, since in held.items() if not emitted(n, since)]
        age = time.time() - t0
        if (age >= MIN_WINDOW and not waiting) or age >= MAX_WINDOW:
            break
    sample = SAMPLER.fresh()
    poll_events()
    held = {n: m["idle_since"] for n, m in sample["m"].items() if m["idle_since"]}
    reported = sorted(n for n, since in held.items() if emitted(n, since))
    mark(kind=kind, seed=seed, t=round(t0, 3), t1=round(time.time(), 3), held=sorted(held), reported=reported, **info)
    say(f"seed {seed} {kind}: idle_since {sorted(held)}, with event {reported}")
    return sorted(held), reported


# ───────────────────────────── the volume handler ─────────────────────────────

class Handler(threading.Thread):
    """Answers the volume requests with loop devices of the machine containers (as REC-009 does)."""

    def __init__(self, client):
        super().__init__(daemon=True)
        self.client, self.stop = client, threading.Event()
        self.answered, self.device, self.created, self.formatted = set(), {}, set(), set()

    def attach(self, vid, m):
        img = f"/var/lib/nca/cor310-{vid}.img"
        if vid in self.device:
            return self.device[vid][2]
        out = live.mx(m, "sh", "-ec", f"test -f {img} || truncate -s 64M {img}; losetup --find --show {img}").strip()
        if not out.startswith("/dev/loop"):
            raise RuntimeError(f"loop device on {m}: {out[:100]}")
        self.device[vid] = (m, img, out)
        self.created.add((m, img))
        # The machine image has no mkfs.ext4; the disk is formatted from the host, on the loop device just made.
        if img not in self.formatted:
            subprocess.run(["sudo", "mkfs.ext4", "-q", "-F", out], check=True, capture_output=True, timeout=60)
            self.formatted.add(img)
        return out

    def answer(self, row):
        m = NAMES.get(row.machine_id)
        if row.state in ("creating", "attaching"):
            node = self.attach(row.id, m)
            self.client.volumes.done(row.request_id, external_id=f"cor310-{row.id}", device=node)
        elif row.state == "detaching":
            if row.id in self.device:
                mm, _, node = self.device.pop(row.id)
                live.mx(mm, "losetup", "-d", node, check=False)
            self.client.volumes.done(row.request_id)
        else:  # deleting
            for mm, img in [c for c in self.created if c[1].endswith(f"cor310-{row.id}.img")]:
                live.mx(mm, "rm", "-f", img, check=False)
                self.created.discard((mm, img))
            self.client.volumes.done(row.request_id)
        META["handler_answers"] += 1

    def run(self):
        while not self.stop.is_set():
            try:
                for row in self.client.volumes.list():
                    if (row.backing == "external" and row.state in ("creating", "attaching", "detaching", "deleting")
                            and row.request_id and row.request_id not in self.answered):
                        self.answered.add(row.request_id)
                        try:
                            self.answer(row)
                        except Exception:  # noqa: BLE001 - not answered: ask again in the next round
                            self.answered.discard(row.request_id)
                            raise
            except Exception as error:  # noqa: BLE001
                META["handler_errors"].append({"t": round(time.time(), 3), "error": repr(error)[:200]})
            self.stop.wait(0.4)

    def close(self):
        self.stop.set()
        self.join(30)
        for vid, (m, _, node) in list(self.device.items()):
            live.mx(m, "losetup", "-d", node, check=False)
            self.device.pop(vid)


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
    if machine not in MEMBERS:
        MEMBERS.append(machine)


def wait_members(zones, cap=180.0):
    def ok():
        ms = machines()
        return (sorted(ms) == sorted(MEMBERS) and all(ms[m].state == "active" for m in MEMBERS)
                and all(ms[m].zone == zones.get(m) for m in MEMBERS)) and ms
    return wait_for(f"{len(MEMBERS)} active machines in their zones", ok, cap, 0.5)


def home_labels(m):
    return {"wide": "1", "pin": m, **({} if m in CONTROLLERS else {"pool": "work"})}


def label_all():
    for m in MEMBERS:
        have = machines()[m].labels
        want = home_labels(m)
        if have != want:
            retry("label", lambda: CLIENT.machines.label(IDS[m], want))


# ───────────────────────────── apps ─────────────────────────────

def app(app_id, cpu, mem_mib=32, requires=None, scale=1, volume=None):
    """An app whose pods reserve `cpu` cores; `volume`: None, "disk" (external), "local" or "retained"."""
    requires = dict(requires or {"pool": "work"})
    APPS[app_id] = {"requires": requires, "disk": volume == "disk"}
    extra = {}
    if volume == "disk":
        extra["volumes"] = {"/data": Volume("d", type="persistent", size="64Mi", retain=False)}
    elif volume:
        extra["volumes"] = {"/data": Volume("d", type="local", size="64Mi", retain=volume == "retained")}
    return App(app_id, image=IMG, command=STAY, port=None, scale=scale, reserved_cpu=cpu,
               reserved_memory=f"{mem_mib}Mi", max_cpu=max(1.0, cpu), max_memory=f"{max(64, mem_mib)}Mi",
               stop_timeout="1s", requires=requires, **extra)


def place(target, apps):
    """Deploy `apps` so that their pods go to `target`: the labels they require are taken from every other machine
    for the time of the deploy. Returns when every pod is ready there."""
    needed = set()
    for a in apps:
        needed |= set(APPS[a.id]["requires"])
    taken = []
    now = machines()
    for m in MEMBERS:
        if m == target:
            continue
        drop = {k: None for k in ("pool", "wide") if k in needed and k in now[m].labels}
        if drop:
            retry("label", lambda: CLIENT.machines.label(IDS[m], drop))
            taken.append((m, {k: "1" if k == "wide" else "work" for k in drop}))
    try:
        retry("deploy", lambda: CLIENT.deploy(*apps))

        def there():
            for a in apps:
                got = retry("pods", lambda: CLIENT.apps.pods(a.id))
                if len(got) != a.scale or not all(p.ready and p.machine_id == IDS[target] for p in got):
                    return False
                if APPS[a.id]["disk"]:
                    vs = retry("volumes", lambda: CLIENT.volumes.list(app_id=a.id))
                    if not vs or any(v.state != "available" for v in vs):
                        return False
            return True
        wait_for(f"{[a.id for a in apps]} ready on {target}", there, 90)
    finally:
        for m, give in taken:
            retry("label", lambda: CLIENT.machines.label(IDS[m], give))


def pods_of(app_ids):
    sample = SAMPLER.fresh()
    return [p for p in sample["p"] if p[1] in app_ids]


def remove(app_ids):
    for app_id in app_ids:
        retry("remove", lambda: CLIENT.apps.remove(app_id))
    wait_for(f"the pods of {app_ids} gone", lambda: not pods_of(app_ids), 90)


def clear():
    """No app, no volume, nothing allocated, every machine with its own labels."""
    ids = [a.id for a in retry("apps.list", CLIENT.apps.list)]
    for app_id in ids:
        retry("remove", lambda: CLIENT.apps.remove(app_id))

    def empty():
        for v in retry("volumes", CLIENT.volumes.list):
            if v.state == "retained":
                retry("volumes.remove", lambda: CLIENT.volumes.remove(v.id))
        sample = SAMPLER.fresh()
        return (not sample["p"] and not sample["v"]
                and all(m["used_cpu"] == 0 and m["used_mem"] == 0 for n, m in sample["m"].items()
                        if n not in CONTROLLERS))
    wait_for("an empty cluster", empty, 120, 0.3)
    APPS.clear()
    label_all()


# ───────────────────────────── fixtures ─────────────────────────────

def fixture_a(seed, rng):
    clear()
    order = rng.sample(FIXTURE_WORKERS, 3)
    for w in order:
        place(w, [app(f"a-{w}", 1.0, scale=2)])
    held, reported = window("a1", seed, order=order)
    gone = (reported or held or order)[0]
    started = time.time()
    retry("drain", lambda: CLIENT.machines.drain(IDS[gone], timeout="3m"))
    old = IDS[gone]
    retry("machines.remove", lambda: CLIENT.machines.remove(old))
    MEMBERS.remove(gone)
    wait_for(f"{gone} removed", lambda: sorted(machines()) == sorted(MEMBERS) or gone not in
             [name_of_address(m.address) for m in CLIENT.machines.list()], 90, 0.5)
    ids = sorted({p[1] for p in SAMPLER.fresh()["p"]})
    wait_for("every pod ready on the machines left", lambda: (lambda ps: len(ps) == 6 and all(
        p[6] and p[0] != gone and p[5] == "ready" for p in ps))(pods_of(ids)), 90, 0.5)
    window("a2", seed, removed=gone, drain_s=round(time.time() - started, 1),
           left=[w for w in FIXTURE_WORKERS if w != gone])

    def again():
        join(gone, "worker")
        return True
    wait_for(f"{gone} joins again", again, 90, 3)
    META["rejoins"] += 1
    wait_members(FIXTURE_ZONES)
    label_all()


def fixture_b(seed, rng):
    clear()
    order = rng.sample(FIXTURE_WORKERS, 3)
    for w in order:
        place(w, [app(f"b-{w}", 1.0)])
    window("b", seed, order=order)


def fixture_d(seed, rng):
    clear()
    holder = rng.choice(FIXTURE_WORKERS)
    place(holder, [app("d-vol", 1.0, volume="retained")])
    window("d0", seed, holder=holder)
    remove(["d-vol"])
    vol = wait_for("the volume retained", lambda: [v for v in CLIENT.volumes.list() if v.state == "retained"], 90)[0]
    window("d1", seed, holder=holder, volume={"backing": vol.backing, "state": vol.state,
                                              "machine": NAMES.get(vol.machine_id)})
    retry("volumes.remove", lambda: CLIENT.volumes.remove(vol.id))
    wait_for("the volume gone", lambda: not CLIENT.volumes.list(), 90, 0.5)
    window("d2", seed, holder=holder)


def fixture_e(seed, rng):
    clear()
    w1, w3 = rng.sample(["m4", "m6"], 2)
    w2 = "m5"
    place(w2, [app("e-pin2", 0.25, requires={"pin": w2})])
    place(w3, [app("e-pin3", 0.25, requires={"pin": w3})])
    free = machines()[w3].resources.available.cpu
    place(w3, [app("e-full", round(free - 0.5, 3), requires={"pin": w3})])
    place(w1, [app("e-disk", 1.0, volume="disk")])
    vol = retry("volumes", lambda: CLIENT.volumes.list(app_id="e-disk"))[0]
    disk = {"zone": vol.zone, "backing": vol.backing, "state": vol.state, "machine": NAMES.get(vol.machine_id)}
    roles = {"w1": w1, "w2": w2, "w3": w3}
    window("e1", seed, disk=disk, **roles)
    remove(["e-full"])
    window("e2", seed, disk=disk, **roles)


# ───────────────────────────── the arm64-only image (not fixture f) ─────────────────────────────

def arm_only_image():
    """An image index in the fixture registry that names linux/arm64 only (its manifest is busybox's)."""
    port = subprocess.run(["docker", "port", f"{live.PREFIX}-registry", "5000/tcp"], capture_output=True,
                          text=True).stdout.split()[0]
    base = f"http://{port}/v2/live/busybox/manifests/"
    accept = ", ".join("application/vnd." + t for t in (
        "oci.image.index.v1+json", "oci.image.manifest.v1+json", "docker.distribution.manifest.list.v2+json",
        "docker.distribution.manifest.v2+json"))

    def get(ref):
        with urllib.request.urlopen(urllib.request.Request(base + ref, headers={"Accept": accept})) as r:
            return r.read(), r.headers["Content-Type"], r.headers["Docker-Content-Digest"]
    body, kind, digest = get("stable")
    if "manifests" in json.loads(body):
        amd = [x for x in json.loads(body)["manifests"] if x["platform"]["architecture"] == "amd64"][0]
        body, kind, digest = get(amd["digest"])
    index = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [
        {"mediaType": kind, "digest": digest, "size": len(body),
         "platform": {"architecture": "arm64", "os": "linux"}}]}).encode()
    req = urllib.request.Request(base + "armonly", data=index, method="PUT",
                                 headers={"Content-Type": "application/vnd.oci.image.index.v1+json"})
    urllib.request.urlopen(req).close()
    return f"{live.SUBNET}.29:5000/live/busybox:armonly"


def arm_note():
    clear()
    image = arm_only_image()
    APPS["arm"] = {"requires": {"pool": "work"}, "disk": False}
    retry("deploy", lambda: CLIENT.deploy(App("arm", image=image, command=STAY, port=None, reserved_cpu=0.25,
                                             reserved_memory="32Mi", stop_timeout="1s", requires={"pool": "work"})))
    time.sleep(10)
    pods = retry("pods", lambda: CLIENT.apps.pods("arm"))
    row = [{"state": p.state, "machine": NAMES.get(p.machine_id), "message": p.message} for p in pods]
    window("arm", 0, pods=row, arch={n: m.architecture for n, m in machines().items()})
    say("arm64-only app:", row)
    clear()


# ───────────────────────────── random clusters ─────────────────────────────

def random_plan(seed):
    rng = random.Random(f"COR-310/random/{seed}")
    zones = {w: rng.choice("ab") for w in RANDOM_WORKERS}
    controllers = {c: rng.choice([0.0, 0.5, 1.5, None]) for c in CONTROLLERS}  # cores left free; None: all
    workers = {}
    for w in RANDOM_WORKERS:
        r = rng.random()
        if r < 0.10:
            workers[w] = {"kind": "empty"}
            continue
        if r < 0.16:
            workers[w] = {"kind": "retained"}
            continue
        pods, cpu_left, mem_left = [], 3.5, 2048
        for _ in range(rng.randint(1, 3)):
            cpu = rng.choice([0.25, 0.5, 1.0, 1.5, 2.0])
            mem = rng.choices([32, 512, 1024], [70, 20, 10])[0]
            kind = rng.choices(["plain", "wide", "disk", "local", "pinned"], [48, 15, 22, 7, 8])[0]
            scale = 2 if kind in ("plain", "wide") and rng.random() < 0.15 else 1
            if cpu * scale > cpu_left or mem * scale > mem_left:
                continue
            cpu_left -= cpu * scale
            mem_left -= mem * scale
            pods.append([kind, cpu, mem, scale, rng.choice(["pool", "wide"])])
        workers[w] = {"kind": "pods", "pods": pods}
    order = rng.sample(RANDOM_WORKERS, len(RANDOM_WORKERS))
    return {"zones": zones, "controllers": controllers, "workers": workers, "order": order}


def apply_zones(zones):
    """Give the workers their zones: their daemons read the zone when they start."""
    now = machines()
    full = {**FIXTURE_ZONES, "m7": "a", **zones}
    changed = [w for w in RANDOM_WORKERS if now[w].zone != full[w]]
    set_zones(full)
    for w in changed:
        live.mx(w, "systemctl", "restart", "nca")
    wait_members(full)
    return full


def random_seed(seed):
    clear()
    plan = random_plan(seed)
    zones = apply_zones(plan["zones"])
    now = machines()
    for c, free in plan["controllers"].items():
        if free is None:
            continue
        take = round(now[c].resources.available.cpu - free, 3)
        if take >= 0.1:
            place(c, [app(f"r-fill-{c}", take, requires={"pin": c})])
    retained = []
    for w in plan["order"]:
        spec = plan["workers"][w]
        apps = []
        if spec["kind"] == "retained":
            apps.append(app(f"r-kept-{w}", 0.25, volume="retained"))
            retained.append(f"r-kept-{w}")
        for k, (kind, cpu, mem, scale, label) in enumerate(spec.get("pods", [])):
            app_id = f"r-{w}-{k}"
            wide = {"wide": "1"}
            pool = {"pool": "work"}
            if kind == "plain":
                apps.append(app(app_id, cpu, mem, pool, scale))
            elif kind == "wide":
                apps.append(app(app_id, cpu, mem, wide, scale))
            elif kind == "disk":
                apps.append(app(app_id, cpu, mem, wide if label == "wide" else pool, volume="disk"))
            elif kind == "local":
                apps.append(app(app_id, cpu, mem, pool, volume="local"))
            else:
                apps.append(app(app_id, cpu, mem, {"pin": w}))
        if apps:
            place(w, apps)
    if retained:
        remove(retained)
        wait_for("the volumes retained",
                 lambda: len([v for v in CLIENT.volumes.list() if v.state == "retained"]) == len(retained), 90)
    window("random", seed, plan=plan, zones=zones)


# ───────────────────────────── main ─────────────────────────────

def main():
    global OUT, CLIENT, SAMPLER, HANDLER, MARKS
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--parts", default="arm,a,b,d,e,random")
    ap.add_argument("--first", type=int, default=1)
    ap.add_argument("--seeds", type=int, default=20)
    args = ap.parse_args()
    seeds = range(args.first, args.first + args.seeds)
    parts = args.parts.split(",")
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    MARKS = open(OUT / "marks.jsonl", "a")
    META["parts"], META["seeds"], META["first_seed"] = parts, args.seeds, args.first
    uptime("start")
    set_zones({**FIXTURE_ZONES, "m7": "a"})
    init()
    join("m2", "controller")
    join("m3", "controller")
    for w in FIXTURE_WORKERS:
        join(w, "worker")
    endpoint = f"https://{live.ip_of('m1')}:7400"
    CLIENT = Cluster(endpoint, api_key=live.api_key())
    wait_members(FIXTURE_ZONES)
    label_all()
    status = wait_for("three voters", lambda: (lambda st: len(st["voter_ids"]) == 3 and st)(
        nca("m1", "cluster", "status")), 120, 1.0)
    META["voters"] = sorted(NAMES.get(i, str(i)) for i in status["voter_ids"])
    META["machines"] = {n: {"role": m.role, "zone": m.zone, "arch": m.architecture,
                            "allocatable_cpu": m.resources.allocatable.cpu,
                            "allocatable_memory": m.resources.allocatable.memory} for n, m in machines().items()}
    say("voters", META["voters"], "machines", META["machines"])
    # Loop device nodes: a machine container has only those that existed when it started.
    for m in (RANDOM_WORKERS if "random" in parts else FIXTURE_WORKERS):  # the control's fleet has no m7
        live.mx(m, "sh", "-c", "for i in $(seq 0 127); do [ -e /dev/loop$i ] || mknod /dev/loop$i b 7 $i; done")
    HANDLER = Handler(Cluster(endpoint, api_key=live.api_key()))
    HANDLER.start()
    retry("deploy", lambda: CLIENT.deploy(Job(
        "vh", image=IMG, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")],
        infrastructure=True, command=["sh", "-c", "true"], reserved_cpu=0.05, reserved_memory="16Mi",
        stop_timeout="1s", timeout="30s")))
    SAMPLER = Sampler(Cluster(endpoint, api_key=live.api_key()))
    SAMPLER.start()
    try:
        if "arm" in parts:
            arm_note()
        fixtures = {"a": fixture_a, "b": fixture_b, "d": fixture_d, "e": fixture_e}
        for seed in seeds:
            for part in ("b", "d", "e", "a"):
                if part not in parts:
                    continue
                rng = random.Random(f"COR-310/fix/{seed}/{part}")
                try:
                    fixtures[part](seed, rng)
                except Exception as error:  # noqa: BLE001 - recorded; the next one starts from a cleared cluster
                    say(f"seed {seed} {part}: ERROR {error!r}"[:600])
                    META["errors"].append({"seed": seed, "part": part, "error": repr(error)[:600]})
                    mark(kind="error", seed=seed, part=part, error=repr(error)[:600])
                    if len(META["errors"]) > 3:
                        raise
                    recover()
            if seed % 5 == 0 or seed == seeds[-1]:
                uptime(f"fixtures seed {seed}")
        if "random" in parts:
            clear()
            if "m7" not in MEMBERS:
                join("m7", "worker")
                wait_members({**FIXTURE_ZONES, "m7": "a"})
                label_all()
            uptime("random start")
            for seed in seeds:
                try:
                    random_seed(seed)
                except Exception as error:  # noqa: BLE001
                    say(f"seed {seed} random: ERROR {error!r}"[:600])
                    META["errors"].append({"seed": seed, "part": "random", "error": repr(error)[:600]})
                    mark(kind="error", seed=seed, part="random", error=repr(error)[:600])
                    if len(META["errors"]) > 3:
                        raise
                    recover()
            clear()
    finally:
        uptime("end")
        SAMPLER.close()
        HANDLER.close()
        try:
            poll_events()
        except Exception as error:  # noqa: BLE001
            META["errors"].append({"part": "events", "error": repr(error)[:300]})
        with gzip.open(OUT / "events.jsonl.gz", "wt") as f:
            for e in idle_events():
                f.write(json.dumps({**e, "machine": NAMES.get(e["data"]["machine_id"], "?")}) + "\n")
        META["samples"] = SAMPLER.count
        META["event_types"] = {}
        for e in EVENTS.values():
            META["event_types"][e["type"]] = META["event_types"].get(e["type"], 0) + 1
        (OUT / "meta.json").write_text(json.dumps(META, indent=1))
    say("done; election retries", len(META["retries"]), "errors", len(META["errors"]))
    return 1 if META["errors"] else 0


def recover():
    """After a case that broke: give labels back and join a machine that is missing."""
    now = machines()
    for m in list(FIXTURE_WORKERS):
        if m not in now:
            if m in MEMBERS:
                MEMBERS.remove(m)
            join(m, "worker")
        elif now[m].state != "active":
            gone = IDS[m]
            retry("machines.remove", lambda: CLIENT.machines.remove(gone))
            MEMBERS.remove(m)
            join(m, "worker")
    time.sleep(3)
    label_all()


if __name__ == "__main__":
    sys.exit(main())
