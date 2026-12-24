#!/usr/bin/env python3
"""COR-044, live part: placement honours every reserved resource (memory, CPU, disk).

Runs on the host against a cluster made by ``~/nca123/bin/live`` (see run.sh). The expectations L0 to L6 are in
expectations.md, written before the first run. The cluster has 4 machines; m1, m3 and m4 get the machine label
``cor044=on`` and every app of the check has ``requires={"cor044": "on"}``, so the scheduler sees 3 machines. Every request
is sized from what those machines report (``machines.list()`` ``available``), never from fixed numbers.

Usage: live_check.py OUT_DIR       (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; DIMS=memory,cpu,disk)
Writes OUT_DIR/results.json and prints one CHECK line per judged fact. Exit status 1 when a required check fails, 98 when
the machines report values the sizing cannot use (a fault of the harness, not of the product). The check sends no traffic
between machines, so the WireGuard identity of the overlay is not looked for. The admin key is read by live.py and never
printed.
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, ContainerAppsError, Volume  # noqa: E402

OUT = sys.argv[1]
DIMS = os.environ.get("DIMS", "memory,cpu,disk").split(",")
TARGETS = ["m1", "m3", "m4"]
LABEL = {"cor044": "on"}
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
WAIT = 300      # harness wait for a state to come; judges nothing
DWELL = 30      # seconds a pod is watched while it must stay pending; judges nothing about time
T0 = time.monotonic()
RESULTS = {"checks": [], "sizing": {}, "timeline": [], "uptime_start": open("/proc/loadavg").read().strip()}


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str), flush=True)


def note(event, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "event": event, **data})
    say(f"{event} {json.dumps(data, default=str)[:600]}")


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=str)


os.makedirs(OUT, exist_ok=True)
CL = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=live.api_key(), timeout="30s")
IDMAP = {}


def sh(*cmd, timeout=60):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def build_idmap():
    for m in CL.machines.list():
        host = m.address.rsplit(":", 1)[0] if m.address.count(":") == 1 else m.address
        for name in ("m1", "m2", "m3", "m4"):
            if live.ip_of(name) == host:
                IDMAP[m.id] = name
    if len(IDMAP) != 4:
        raise SystemExit(f"cannot map machine ids to names: {len(IDMAP)} of 4")


def avail():
    """available per target machine and dimension: cpu in millicores, memory and disk in bytes (may be negative)."""
    out = {}
    for m in CL.machines.list():
        name = IDMAP.get(m.id)
        if name in TARGETS:
            a = m.resources.available
            out[name] = {"cpu": round(a.cpu * 1000), "memory": a.memory, "disk": a.disk}
    return out


def alloc():
    out = {}
    for m in CL.machines.list():
        name = IDMAP.get(m.id)
        if name in TARGETS:
            a = m.resources.allocatable
            out[name] = {"cpu": round(a.cpu * 1000), "memory": a.memory, "disk": a.disk}
    return out


def app_of(app_id, scale, dim=None, amount=0):
    kw = dict(image=IMAGE, command=["sh", "-c", LOOP], port=None, scale=scale, requires=LABEL, stop_timeout="2s",
              reserved_cpu=0.05, reserved_memory="16Mi")
    volumes = {}
    if dim == "memory":
        kw["reserved_memory"] = int(amount)
    elif dim == "cpu":
        kw["reserved_cpu"] = int(amount) / 1000
    elif dim == "disk":
        volumes = {"/data": Volume("data", type="local", size=int(amount), retain=False)}
    return App(app_id, volumes=volumes, **kw)


def pods(app_id):
    """[(slot, state, ready, machine name or None, message)] sorted by slot; [] while the app has no pod row."""
    try:
        rows = CL.apps.pods(app_id)
    except ContainerAppsError:
        return []
    return sorted(((p.slot, p.state, p.ready, IDMAP.get(p.machine_id) if p.machine_id else None,
                    (p.message or "")[:200]) for p in rows), key=lambda r: (r[0] is None, r[0]))


def wait(what, pred, timeout=WAIT, every=2):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = pred()
        except ContainerAppsError as e:
            last = f"{type(e).__name__}"
        if last is True:
            return True
        time.sleep(every)
    note("wait failed", what=what, last=str(last)[:300])
    return False


def ready(app_id, n):
    return lambda: (lambda p: len(p) == n and all(r[2] for r in p))(pods(app_id))


def containers_on(machine, app_id, slot):
    rc, out, err = sh("docker", "exec", live.container(machine), "docker", "ps", "--filter",
                      f"label=nca.alloc={app_id}/main/{slot}", "--format", "{{.ID}} {{.Status}}")
    return [line for line in out.splitlines() if line.strip()] if rc == 0 else None


def remove(app_id):
    try:
        CL.apps.remove(app_id)
    except ContainerAppsError as e:
        note("remove", app=app_id, error=type(e).__name__)


def gone(app_id):
    def predicate():
        try:
            CL.apps.get(app_id)
            return False
        except ContainerAppsError as e:
            return type(e).__name__ == "NotFoundError"
    return predicate


def scenario(dim):
    tag = {"memory": "mem", "cpu": "cpu", "disk": "disk"}[dim]
    fill, t1, t2 = f"c44-{tag}-fill", f"c44-{tag}-t1", f"c44-{tag}-t2"
    a0 = avail()
    free = {m: a0[m][dim] for m in TARGETS}
    f = sorted(free.values())
    margin = max(f[0] // 100, 1)
    amount = f[0] - margin
    RESULTS["sizing"][dim] = {"available": a0, "allocatable": alloc(), "request": amount, "margin": margin}
    note(f"{dim} sizing", free=free, request=amount, load=open("/proc/loadavg").read().split()[0])
    if amount <= 0 or not f[-1] < 2 * amount:
        note("cannot size", dim=dim, free=free, request=amount)
        check(f"L0 {dim}: the three machines report values the sizing can use (largest < 2 x request)", False,
              free=free, request=amount, harness=True)
        save()
        sys.exit(98)
    check(f"L0 {dim}: sized from the report (largest free < 2 x request)", True, free=free, request=amount)

    # L1
    CL.deploy(app_of(fill, 2, dim, amount))
    wait(f"{dim} filler ready", ready(fill, 2))
    fp = pods(fill)
    fm = sorted(r[3] for r in fp if r[3])
    check(f"L1 {dim}: filler (scale 2) lands on 2 different machines of the 3", len(fm) == 2 and len(set(fm)) == 2
          and set(fm) <= set(TARGETS), machines=fm, pods=fp)
    third = [m for m in TARGETS if m not in fm]
    third = third[0] if len(third) == 1 else None

    # L2
    a1 = avail()
    other = {"memory": ("cpu", 0.05 * 1000, "disk", 0), "cpu": ("memory", 16 << 20, "disk", 0),
             "disk": ("cpu", 0.05 * 1000, "memory", 16 << 20)}[dim]
    short = all(a1[m][dim] < amount for m in fm)
    room = third is not None and a1[third][dim] >= amount
    others_free = all(a1[m][other[0]] >= other[1] and a1[m][other[2]] >= other[3] for m in fm)
    check(f"L2 {dim}: both filler machines are short of the test request, the third has room, the other two dimensions are free",
          short and room and others_free, request=amount, available=a1, filler=fm, third=third,
          short_in_dim=short, third_has_room=room, others_free=others_free)

    # L3
    CL.deploy(app_of(t1, 1, dim, amount))
    wait(f"{dim} test ready", ready(t1, 1))
    tp = pods(t1)
    tm = tp[0][3] if tp else None
    docker = containers_on(tm, t1, 0) if tm else None
    check(f"L3 {dim}: the test pod lands on the third machine, whatever pack would prefer", tm == third and tm is not None
          and bool(docker), machine=tm, third=third, filler=fm, pods=tp, container=docker)

    # L4
    CL.deploy(app_of(t2, 1, dim, amount))
    seen = []
    t_end = time.monotonic() + DWELL
    while time.monotonic() < t_end:
        seen.append([r[1:4] for r in pods(t2)])
        time.sleep(2)
    placed_now = [r for r in seen if r and any(x[2] for x in r)]
    pending_n = sum(1 for r in seen if r and all(x[0] == "pending" and x[2] is None for x in r))
    check(f"L4 {dim}: with no machine holding room the next test pod stays pending, never placed", not placed_now and pending_n >= 5,
          readings=len(seen), pending_readings=pending_n, placed_readings=len(placed_now), last=seen[-1] if seen else None)

    # L5
    remove(fill)
    wait(f"{dim} filler gone", gone(fill))
    wait(f"{dim} second test ready", ready(t2, 1))
    p2 = pods(t2)
    m2 = p2[0][3] if p2 else None
    check(f"L5 {dim}: after the filler app is removed the next pod lands on a machine that held a filler pod",
          m2 in fm and m2 != third and bool(p2 and p2[0][2]), machine=m2, filler=fm, third=third, pods=p2,
          container=containers_on(m2, t2, 0) if m2 else None)

    # L6
    remove(t1)
    remove(t2)
    wait(f"{dim} apps gone", lambda: gone(t1)() and gone(t2)() and gone(fill)())
    back = wait(f"{dim} available back to the first reading", lambda: avail() == a0, timeout=120)
    note(f"{dim} cleaned", back_to_first_reading=back, available=avail())


def main():
    build_idmap()
    for m in TARGETS:
        mid = next(k for k, v in IDMAP.items() if v == m)
        CL.machines.label(mid, LABEL)
    labelled = sorted(IDMAP[m.id] for m in CL.machines.list(labels=LABEL))
    check("setup: m1, m3 and m4 carry the label cor044=on", labelled == sorted(TARGETS), machines=labelled)
    leader = CL.status().leader_id
    note("start", targets=TARGETS, leader=IDMAP.get(leader) if leader else None, dims=DIMS, host_load=RESULTS["uptime_start"])
    for dim in DIMS:
        scenario(dim)
    RESULTS["uptime_end"] = open("/proc/loadavg").read().strip()
    save()


try:
    main()
finally:
    for dim, tag in (("memory", "mem"), ("cpu", "cpu"), ("disk", "disk")):
        for suffix in ("fill", "t1", "t2"):
            try:
                CL.apps.remove(f"c44-{tag}-{suffix}")
            except Exception:
                pass
    save()
bad = [c for c in RESULTS["checks"] if c["required"] and not c["ok"]]
print(f"SUMMARY {len(RESULTS['checks'])} checks, {len(bad)} failed: {[c['check'] for c in bad]}", flush=True)
sys.exit(1 if bad else 0)
