#!/usr/bin/env python3
"""RES-301 on a live cluster made by ``up.sh``. The expectations are in ``expectations.md``.

    check.py fixtures OUT            the five fixture volumes one app, the handler pool, run attempts
    check.py main OUT FIRST LAST     seeds FIRST..LAST of 30 operations: deploy, scale, stop, remove, volume add
    check.py shrink OUT              m3 comes back with half its memory and disk
    check.py release OUT FIRST LAST  seeds FIRST..LAST of 30 deploys, scales and removals, removal delayed 2 s
    check.py twice OUT               not part of the record: a stopped app with a 50Gi local volume is started again

Exit status 0 when every check of the part holds. The admin key is read from ``$LIVE_WORK/key-main`` and never printed.
"""
import gzip
import json
import os
import random
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
PART, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)

import restore_lib as R  # noqa: E402
from nabedra_container_apps import App, Cluster, ContainerAppsError, Job, UnavailableError, Volume  # noqa: E402

KEY = R.read_key("main")
IMG = f"{R.REGISTRY}/live/busybox:stable"
MACHINES = ["m1", "m2", "m3", "m4"]
SHRINK = "m3"
API = R.Api(R.ip("m1"), KEY)
CL = Cluster(f"https://{R.ip('m1')}:7400", api_key=KEY)
NFS = f"{R.P}-nfs"
GI, MI = 1 << 30, 1 << 20
EPH_BYTES = 2 * GI
# A process that exits at once, with status 0, on SIGTERM.
CMD = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done"]
MOUNT = {"loc": "/loc", "eph": "/eph", "tmp": "/tmpv", "ext": "/ext", "shr": "/shr", "big": "/big",
         "v50": "/v50", "v40": "/v40"}
ALL_VOLUMES = ["loc", "eph", "tmp", "ext", "shr"]  # the record's fixtures; "big" fills the shrunk machine's disk
BLOCKS = ("capacity", "allocatable", "allocated", "available", "responder_reserved", "responder_allocated")
DIMS = ("cpu", "memory", "disk")
ZERO = (0, 0, 0)

APPS = {}        # app id -> {cpu, mem, scale, vols (set), stopped, alive, gens {generation: frozenset}, retain}
NAMES = {}       # machine name -> machine id
IDS = {}         # machine id -> machine name
VIOLATIONS = []
RESULTS = []
RETRIES = []
TOTAL = {"samples": 0, "unstable": 0, "single_reads": 0, "releasing_samples": 0, "pods_released": 0,
         "with_external": 0, "with_shared": 0, "with_unsized": 0, "with_local": 0, "with_ephemeral": 0,
         "with_run_pod": 0, "with_responder_pod": 0, "negative": 0, "surge": 0, "settle_timeouts": 0,
         "op_errors": 0, "added_ephemeral_old_pod_only": 0}
STATES_SEEN, VOLUME_STATES = {}, {}
ROWS = None
SEEN_PODS = {}


def say(text):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}", flush=True)


def load():
    return " ".join(open("/proc/loadavg").read().split()[:3])


def check(cid, ok, detail):
    RESULTS.append({"id": cid, "ok": bool(ok), "detail": detail, "t": time.time(), "load": load()})
    say(f"{'PASS' if ok else 'FAIL'} {cid}: {detail}")
    return bool(ok)


def violation(kind, detail, context):
    VIOLATIONS.append({"kind": kind, "detail": detail, "context": context, "t": time.time()})
    if sum(1 for v in VIOLATIONS if v["kind"] == kind) <= 5:
        say(f"VIOLATION {kind}: {detail} [{context}]")


def resend(what, fn):
    end = None
    while True:
        try:
            return fn()
        except UnavailableError as exc:
            end = end or time.time() + 30
            RETRIES.append({"t": time.time(), "what": what, "answer": str(exc)[:160]})
            if time.time() >= end:
                raise
            time.sleep(1)


def get(path):
    end = time.time() + 30
    while True:
        st, out = API.call("GET", path)
        if st == 200:
            return out
        if st == 503 and "leader" in json.dumps(out) and time.time() < end:
            RETRIES.append({"t": time.time(), "what": f"GET {path}", "answer": str(out)[:160]})
            time.sleep(0.5)
            continue
        raise RuntimeError(f"GET {path} -> {st} {str(out)[:200]}")


def items(path):
    out = get(path + ("&" if "?" in path else "?") + "limit=1000")
    if out.get("next_page_token"):
        raise RuntimeError(f"{path}: more than one page")
    return out["items"]


# ----- reading the figures -------------------------------------------------------------------------------------

def millis(cores):
    value = cores * 1000
    if abs(value - round(value)) > 1e-6:
        raise RuntimeError(f"cpu {cores!r} is not a whole number of millicores")
    return int(round(value))


def integer(value):
    if not isinstance(value, int):
        raise RuntimeError(f"{value!r} is not an integer number of bytes")
    return value


def figures(res):
    """A ``ClusterResources`` body as {block: (millicores, bytes, bytes)}; a missing block is zero."""
    out = {}
    for block in BLOCKS:
        q = res.get(block)
        out[block] = ZERO if q is None else (millis(q["cpu"]), integer(q["memory"]), integer(q["disk"]))
    return out


def sdk_figures(r):
    out = {}
    for block in BLOCKS:
        q = getattr(r, block)
        out[block] = ZERO if q is None else (millis(q.cpu), integer(q.memory), integer(q.disk))
    return out


def add(a, b):
    return tuple(x + y for x, y in zip(a, b))


def sub(a, b):
    return tuple(x - y for x, y in zip(a, b))


BUNDLE = None


def bundle():
    """``nca cluster resources``, ``nca machine get`` of every machine, ``nca cluster resources`` again, on m1."""
    script = "set -e; nca --json cluster resources; echo @@@; " + "".join(
        f"nca --json machine get {NAMES[m]}; echo @@@; " for m in MACHINES) + "nca --json cluster resources"
    rc, out, err = R.mx("m1", "sh", "-c", script, timeout=60)
    if rc:
        raise RuntimeError(f"nca reads on m1 exited {rc}: {err.decode(errors='replace')[:200]}")
    parts = [json.loads(p) for p in out.decode().split("@@@")]
    return {"first": figures(parts[0]), "last": figures(parts[-1]),
            "machines": {m: figures(p["resources"]) for m, p in zip(MACHINES, parts[1:-1])}}


def pods():
    out = {}
    for m in MACHINES:
        for p in items(f"/v3/machines/{NAMES[m]}/pods"):
            out[p["id"]] = dict(p, machine=m)
    return out


def volumes():
    return {v["volume_id"]: v for v in items("/v3/volumes")}


def pod_key(ps):
    return sorted((i, p["machine"], p["reserved_cpu"], p["reserved_memory"], p.get("app_id") or "",
                   p.get("generation"), p.get("run_id") or "") for i, p in ps.items())


def volume_key(vs):
    return sorted((i, v.get("machine_id") or "", v.get("size_bytes") or 0, v.get("backing") or "") for i, v in vs.items())


def releasing_ids(ps):
    return {i for i, p in ps.items() if p["state"] in ("draining", "stopped")}


def check_identity(f, who, context):
    """available == allocatable - allocated, on one response."""
    TOTAL["single_reads"] += 1
    want = sub(f["allocatable"], f["allocated"])
    if f["available"] != want:
        violation("available", f"{who}: available {f['available']} != allocatable - allocated {want}", context)
    if min(f["available"]) < 0:
        TOTAL["negative"] += 1


def snapshot(context):
    """One stable reading of every surface, or None when the cluster changed while it was read."""
    t0 = time.time()
    b1 = resend("nca reads", bundle)
    p1, v1 = pods(), volumes()
    raw = figures(get("/v3/cluster/resources"))
    sdk = sdk_figures(resend("sdk cluster.resources", CL.resources))
    sdk_machines = {IDS[m.id]: sdk_figures(m.resources) for m in resend("sdk machines.list", CL.machines.list)}
    p2, v2 = pods(), volumes()
    b2 = resend("nca reads", bundle)
    t1 = time.time()
    for b in (b1, b2):
        check_identity(b["first"], "nca cluster resources", context)
        check_identity(b["last"], "nca cluster resources", context)
        for m in MACHINES:
            check_identity(b["machines"][m], f"nca machine get {m}", context)
    check_identity(raw, "GET /v3/cluster/resources", context)
    check_identity(sdk, "cluster.resources()", context)
    for m, f in sdk_machines.items():
        check_identity(f, f"machines.list() {m}", context)
    stable = (b1["first"] == b1["last"] == b2["first"] == b2["last"] and b1["machines"] == b2["machines"]
              and pod_key(p1) == pod_key(p2) and volume_key(v1) == volume_key(v2))
    if not stable:
        TOTAL["unstable"] += 1
        return None
    return {"t0": t0, "t1": t1, "cluster": b1["first"], "raw": raw, "sdk": sdk, "machines": b1["machines"],
            "sdk_machines": sdk_machines, "pods": p2, "volumes": v2,
            "releasing": releasing_ids(p1) & releasing_ids(p2)}


def stored(v):
    """A local volume that keeps disk on a machine whatever its pods do. An ephemeral volume is listed too, but its
    disk is its pod's (counted from the pod list: a surge pod has its own)."""
    return v["backing"] == "local" and v.get("type") != "ephemeral" and bool(v.get("machine_id"))


def expected(snap, context):
    """What the pod lists and the volume list say each machine must have allocated."""
    exp = {m: {"allocated": ZERO, "responder": ZERO} for m in MACHINES}
    local = {m: 0 for m in MACHINES}
    for v in snap["volumes"].values():
        VOLUME_STATES[v["state"]] = VOLUME_STATES.get(v["state"], 0) + 1
        if stored(v):
            local[IDS[v["machine_id"]]] += v["size_bytes"]
    for m in MACHINES:
        exp[m]["allocated"] = (0, 0, local[m])
    for p in snap["pods"].values():
        m = p["machine"]
        cpu, memory = millis(p["reserved_cpu"]), integer(p["reserved_memory"])
        app = p.get("app_id")
        STATES_SEEN[p["state"]] = STATES_SEEN.get(p["state"], 0) + 1
        run = p.get("run_id")
        if run and run.startswith("hr-"):
            exp[m]["responder"] = add(exp[m]["responder"], (cpu, memory, 0))
            continue
        disk = 0
        if app:
            spec = APPS.get(app)
            if spec is None:
                violation("harness", f"pod of unknown app {app}", context)
            else:
                if (cpu, memory) != (spec["cpu"], spec["mem"] * MI):
                    violation("pod-reservation", f"{p['id']}: {cpu}m {memory} B, declared {spec['cpu']}m {spec['mem']}Mi", context)
                vols = spec["gens"].get(p["generation"])
                if vols is None:
                    violation("harness", f"{app}: unknown generation {p['generation']}", context)
                elif "eph" in vols:
                    disk = EPH_BYTES
        exp[m]["allocated"] = add(exp[m]["allocated"], (cpu, memory, disk))
    return exp


def evaluate(snap, context):
    """Every equality of the record on one stable reading. Returns the expectation."""
    TOTAL["samples"] += 1
    exp = expected(snap, context)
    machines, cluster = snap["machines"], snap["cluster"]
    for name, other in (("GET /v3/cluster/resources", snap["raw"]), ("cluster.resources()", snap["sdk"])):
        if other != cluster:
            violation("surfaces", f"{name} {other} != nca cluster resources {cluster}", context)
    if snap["sdk_machines"] != machines:
        violation("surfaces", f"machines.list() {snap['sdk_machines']} != nca machine get {machines}", context)
    for block in BLOCKS:
        total = ZERO
        for m in MACHINES:
            total = add(total, machines[m][block])
        if cluster[block] != total:
            violation("sum", f"{block}: cluster {cluster[block]} != sum of machines {total}", context)
    total_alloc, total_resp = ZERO, ZERO
    for m in MACHINES:
        got, want = machines[m]["allocated"], exp[m]["allocated"]
        total_alloc = add(total_alloc, want)
        if got[:2] != want[:2]:
            violation("allocated-cpu-memory", f"{m}: {got[:2]} != pod list {want[:2]}", context)
        if got[2] != want[2]:
            violation("allocated-disk", f"{m}: {got[2]} != local volumes and ephemeral sizes {want[2]} (diff {got[2] - want[2]})", context)
        resp, resp_want = machines[m]["responder_allocated"], exp[m]["responder"]
        total_resp = add(total_resp, resp_want)
        if resp != resp_want:
            violation("responder-allocated", f"{m}: {resp} != responder pods {resp_want}", context)
    if cluster["allocated"] != total_alloc:
        violation("cluster-allocated", f"{cluster['allocated']} != pod lists and volumes {total_alloc}", context)
    if cluster["available"] != sub(cluster["allocatable"], total_alloc):
        violation("cluster-available", f"{cluster['available']} != allocatable - pod lists {sub(cluster['allocatable'], total_alloc)}", context)
    ps, vs = snap["pods"], snap["volumes"]
    TOTAL["releasing_samples"] += bool(snap["releasing"])
    TOTAL["with_external"] += any(v["backing"] == "external" and v.get("type") == "persistent" and v.get("machine_id") for v in vs.values())
    TOTAL["with_shared"] += any(v.get("type") == "shared" and v["state"] == "available" for v in vs.values())
    TOTAL["with_local"] += any(stored(v) for v in vs.values())
    TOTAL["with_unsized"] += any("tmp" in APPS.get(p.get("app_id"), {}).get("gens", {}).get(p.get("generation"), ()) for p in ps.values())
    TOTAL["with_ephemeral"] += any("eph" in APPS.get(p.get("app_id"), {}).get("gens", {}).get(p.get("generation"), ()) for p in ps.values())
    TOTAL["with_run_pod"] += any((p.get("run_id") or "").startswith("r-") for p in ps.values())
    TOTAL["with_responder_pod"] += any((p.get("run_id") or "").startswith("hr-") for p in ps.values())
    for a, s in APPS.items():
        mine = [p for p in ps.values() if p.get("app_id") == a]
        if (s["alive"] and "eph" in s["vols"] and mine and any(v["app_id"] == a and stored(v) for v in vs.values())
                and all("eph" not in s["gens"].get(p["generation"], ()) for p in mine)):
            TOTAL["added_ephemeral_old_pod_only"] += 1
    per_app = {}
    for p in ps.values():
        if p.get("app_id"):
            per_app[p["app_id"]] = per_app.get(p["app_id"], 0) + 1
    TOTAL["surge"] += any(n > APPS[a]["scale"] and not APPS[a]["stopped"] and APPS[a]["alive"] and
                          any(p["state"] not in ("draining", "stopped") for p in ps.values() if p.get("app_id") == a)
                          for a, n in per_app.items() if a in APPS)
    # "releases show once the pod is gone": pods seen before and no longer listed; the equalities above, computed
    # from the present pod list only, hold without them.
    TOTAL["pods_released"] += len(set(SEEN_PODS) - set(ps))
    SEEN_PODS.clear()
    SEEN_PODS.update(dict.fromkeys(ps))
    return exp


def sample(context, tries=20):
    """A stable, evaluated reading (retried while the cluster changes under it); None after ``tries``."""
    for _ in range(tries):
        snap = snapshot(context)
        if snap:
            snap["expected"] = evaluate(snap, context)
            return snap
    return None


def row(snap, context):
    if ROWS is None or snap is None:
        return
    ROWS.write(json.dumps({
        **context, "t": round(snap["t0"], 3), "read_s": round(snap["t1"] - snap["t0"], 3),
        "releasing": len(snap["releasing"]), "pods": len(snap["pods"]),
        "cluster": {b: snap["cluster"][b] for b in BLOCKS},
        "machines": {m: {"allocated": snap["machines"][m]["allocated"], "expected": snap["expected"][m]["allocated"],
                         "available": snap["machines"][m]["available"],
                         "responder_allocated": snap["machines"][m]["responder_allocated"],
                         "pods": sum(1 for p in snap["pods"].values() if p["machine"] == m)} for m in MACHINES},
    }) + "\n")


# ----- operations ------------------------------------------------------------------------------------------------

def volume(key, retain):
    if key == "big":
        return Volume("big", type="local", size="12Gi", retain=False)
    if key in ("v50", "v40"):
        return Volume(key, type="local", size=f"{key[1:]}Gi", retain=False)
    if key == "loc":
        return Volume("loc", type="local", size="10Gi", retain=retain)
    if key == "eph":
        return Volume("eph", size="2Gi")
    if key == "tmp":
        return Volume("tmp")
    if key == "ext":
        return Volume("ext", type="persistent", size="50Gi", retain=False)
    return Volume("shr", type="shared", size="20Gi", retain=False)


def declaration(app):
    s = APPS[app]
    return App(app, image=IMG, command=CMD, port=None, reserved_cpu=s["cpu"] / 1000, reserved_memory=f"{s['mem']}Mi",
               stop_timeout="5s", scale=s["scale"], env={"REV": str(s["rev"])}, requires=s["requires"],
               volumes={MOUNT[k]: volume(k, s["retain"]) for k in sorted(s["vols"])})


def note_generation(app):
    s = APPS[app]
    status = resend("apps.status", lambda: CL.apps.status(app))
    have = s["gens"].setdefault(status.generation, frozenset(s["vols"]))
    if have != frozenset(s["vols"]):
        violation("harness", f"{app}: generation {status.generation} has two volume sets {have} {s['vols']}", "deploy")
    s["stopped"] = status.state == "stopped"


def new_app(app, *, cpu, mem, scale, vols, retain=False, requires=None):
    APPS[app] = {"cpu": cpu, "mem": mem, "scale": scale, "vols": set(vols), "retain": retain, "rev": 0,
                 "stopped": False, "alive": True, "gens": {}, "requires": requires}
    deploy(app)


def deploy(app):
    resend("deploy", lambda: CL.deploy(declaration(app)))
    note_generation(app)


def redeploy(app):
    APPS[app]["rev"] += 1
    deploy(app)


def start(app):
    resend("apps.start", lambda: CL.apps.start(app))
    note_generation(app)


def stop(app):
    resend("apps.stop", lambda: CL.apps.stop(app))
    APPS[app]["stopped"] = True


def remove(app):
    resend("apps.remove", lambda: CL.apps.remove(app))
    APPS[app]["alive"] = False


def unsettled():
    """Why the cluster is not at rest, or None: every live app has its pods ready, nothing else runs, every volume is at rest."""
    ps, vs = pods(), volumes()
    want = {a: (0 if s["stopped"] else s["scale"]) for a, s in APPS.items() if s["alive"]}
    have = {}
    for p in ps.values():
        app = p.get("app_id")
        if app is None:
            return f"run pod {p['id']} {p['state']}"
        if p["state"] != "ready":
            return f"{p['id']} {p['state']} {p.get('message')}"
        have[app] = have.get(app, 0) + 1
    for app in set(want) | set(have):
        if want.get(app, 0) != have.get(app, 0):
            return f"{app}: {have.get(app, 0)} pods, wants {want.get(app, 0)}"
    for v in vs.values():
        if v["state"] not in ("available", "retained", "detached", "attached"):
            return f"volume {v['app_id']}/{v['name']} {v['state']} {v.get('message')}"
    return None


def settle(context, timeout=90):
    end = time.time() + timeout
    why = None
    while time.time() < end:
        why = unsettled()
        if why is None:
            return True
        time.sleep(0.3)
    TOTAL["settle_timeouts"] += 1
    say(f"not at rest after {timeout} s [{context}]: {why}")
    return False


# ----- the fake providers ----------------------------------------------------------------------------------------

class Handler(threading.Thread):
    """Answers the requests for this check's external disks (a 64 MiB loop device on the pod's machine stands for the
    50 GiB disk) and shared volumes (a directory of the NFS server). Loop devices attached here are the only ones used."""

    def __init__(self):
        super().__init__(daemon=True)
        token = CL.tokens.create(scope="infrastructure", expires_in="12h")
        self.infra = Cluster(f"https://{R.ip('m1')}:7400", api_key=token.value)
        self.stop_flag = threading.Event()
        self.gate = threading.Event()  # clear: requests stay unanswered
        self.gate.set()
        self.answered = set()
        self.device = {}  # volume id -> (machine, image, loop device)
        self.counts = {}
        self.errors = []

    def sh(self, machine, script):
        rc, out, err = R.mx(machine, "sh", "-ec", script)
        if rc:
            raise RuntimeError(f"{machine}: {err.decode(errors='replace')[:200]}")
        return out.decode().strip()

    def detach(self, vid):
        if vid in self.device:
            machine, _, node = self.device.pop(vid)
            self.sh(machine, f"losetup -d {node}")

    def answer(self, row_):
        rid, vid, state = row_.request_id, row_.id, row_.state
        if row_.type == "shared" or (row_.backing == "external" and row_.slot is None):
            if state in ("creating", "attaching"):
                rc, _, err = R.run(["docker", "exec", NFS, "mkdir", "-p", f"/export/{vid}"])
                if rc:
                    raise RuntimeError(f"nfs mkdir: {err.decode(errors='replace')[:200]}")
                self.infra.volumes.done(rid, external_id=f"res301-{vid}", nfs=f"{R.SUBNET}.40:/{vid}")
            else:
                if state == "deleting":
                    R.run(["docker", "exec", NFS, "rm", "-rf", f"/export/{vid}"])
                self.infra.volumes.done(rid)
        else:
            if state in ("creating", "attaching"):
                machine = IDS[row_.machine_id]
                image = f"/var/lib/nca/res301-{vid}.img"
                if vid in self.device and self.device[vid][0] != machine:
                    self.detach(vid)
                if vid not in self.device:
                    node = self.sh(machine, f"test -f {image} || truncate -s 64M {image}; losetup --find --show {image}")
                    self.device[vid] = (machine, image, node)
                self.infra.volumes.done(rid, external_id=f"res301-{vid}", device=self.device[vid][2])
            else:
                self.detach(vid)
                if state == "deleting":
                    for m in MACHINES:
                        self.sh(m, f"rm -f /var/lib/nca/res301-{vid}.img")
                self.infra.volumes.done(rid)
        self.counts[state] = self.counts.get(state, 0) + 1

    def run(self):
        while not self.stop_flag.is_set():
            if not self.gate.is_set():
                time.sleep(0.3)
                continue
            try:
                for row_ in self.infra.volumes.list():
                    if row_.request_id and row_.request_id not in self.answered and row_.state in (
                            "creating", "attaching", "detaching", "deleting"):
                        self.answer(row_)
                        self.answered.add(row_.request_id)
            except Exception as exc:  # the next round retries what is unanswered
                self.errors.append(repr(exc)[:300])
            time.sleep(0.3)

    def finish(self):
        self.stop_flag.set()
        self.join(timeout=30)
        for vid in list(self.device):
            self.detach(vid)


def volume_job():
    CL.deploy(Job("res301-vh", image=IMG, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")],
                  infrastructure=True, command=["sh", "-c", "sleep 3"], reserved_cpu=0.1, reserved_memory="32Mi",
                  stop_timeout="1s", timeout="30s"))


# ----- parts --------------------------------------------------------------------------------------------------

def table(label, snap):
    for m in MACHINES:
        f = snap["machines"][m]
        say(f"  {label} {m}: allocated {f['allocated']} expected {snap['expected'][m]['allocated']} available "
            f"{f['available']} allocatable {f['allocatable']} responder reserved {f['responder_reserved']} allocated {f['responder_allocated']}")
    say(f"  {label} cluster: " + " ".join(f"{b}={snap['cluster'][b]}" for b in BLOCKS))


def disks(snap):
    return {m: snap["machines"][m]["allocated"][2] for m in MACHINES}


def take(label):
    settle(label)
    snap = sample(label)
    if snap is None:
        raise RuntimeError(f"{label}: no stable reading")
    row(snap, {"part": PART, "step": label})
    table(label, snap)
    return snap


def watch_runs(label, seconds, want_prefix):
    """Readings while a run attempt is listed; returns the first one that holds such a pod."""
    end = time.time() + seconds
    while time.time() < end:
        snap = sample(label)
        if snap and any((p.get("run_id") or "").startswith(want_prefix) for p in snap["pods"].values()):
            row(snap, {"part": PART, "step": label})
            table(label, snap)
            return snap
    return None


def fixtures(handler):
    empty = take("empty")
    check("fixtures-empty", all(empty["machines"][m]["allocated"] == ZERO for m in MACHINES), "nothing allocated on an empty cluster")
    volume_job()
    pooled = take("volume-job")
    before, after = empty["machines"]["m1"], pooled["machines"]["m1"]
    reserved = after["responder_reserved"]
    check("handler-room", reserved[0] > 0 and reserved[1] > 0 and sub(before["allocatable"], after["allocatable"]) == reserved
          and after["allocated"] == ZERO and all(pooled["machines"][m]["allocatable"] == empty["machines"][m]["allocatable"]
                                                 and pooled["machines"][m]["responder_reserved"] == ZERO for m in MACHINES[1:]),
          f"controller m1: reserved {reserved} = allocatable before {before['allocatable']} - after {after['allocatable']}, "
          f"allocated {after['allocated']}; workers unchanged")
    handler.gate.clear()
    new_app("fx", cpu=100, mem=64, scale=1, vols=ALL_VOLUMES, retain=True)
    hr = watch_runs("responder-run", 30, "hr-")
    handler.gate.set()
    check("responder-run", hr is not None, "a volume handler attempt was listed and counted in responder_allocated, not in allocated"
          if hr else "no handler attempt was caught")
    s = take("all-five")
    host = next((p["machine"] for p in s["pods"].values() if p.get("app_id") == "fx"), None)
    kinds = sorted((v["name"], v["type"], v["backing"], v.get("size_bytes"), v["state"]) for v in s["volumes"].values())
    say(f"  volumes: {kinds}")
    check("twelve-gib", host and disks(s) == {m: (12 * GI if m == host else 0) for m in MACHINES},
          f"one pod with all five volumes on {host}: allocated disk {disks(s)} (12 GiB = {12 * GI})")
    stop("fx")
    s = take("stopped")
    check("stopped", disks(s) == {m: (10 * GI if m == host else 0) for m in MACHINES}
          and all(s["machines"][m]["allocated"][:2] == (0, 0) for m in MACHINES),
          f"app stopped: allocated disk {disks(s)}, no cpu or memory")
    start("fx")
    s = take("started")
    check("started", disks(s)[host] == 12 * GI and s["machines"][host]["allocated"][:2] == (100, 64 * MI),
          f"started again: {host} {s['machines'][host]['allocated']}")
    remove("fx")
    s = take("removed-retained")
    check("removed-retained", disks(s) == {m: (10 * GI if m == host else 0) for m in MACHINES},
          f"app removed, local volume retained: allocated disk {disks(s)}")
    kept = [v for v in volumes().values() if v["app_id"] == "fx" and v["backing"] == "local"]
    for v in kept:
        resend("volumes.remove", lambda: CL.volumes.remove(v["volume_id"]))
    end = time.time() + 60
    while time.time() < end and any(v["app_id"] == "fx" for v in volumes().values()):
        time.sleep(0.3)
    s = take("volume-deleted")
    check("volume-deleted", len(kept) == 1 and disks(s) == {m: 0 for m in MACHINES}, f"retained volume deleted: allocated disk {disks(s)}")
    # An ordinary event job: its attempts are handler runs placed like any pod.
    new_app("trigger", cpu=50, mem=32, scale=0, vols=[])
    CL.deploy(Job("res301-ev", image=IMG, on=["app.deleted"], command=["sh", "-c", "sleep 15"], reserved_cpu=0.2,
                  reserved_memory="48Mi", stop_timeout="1s", timeout="60s"))
    remove("trigger")
    run = watch_runs("event-run", 40, "r-")
    if run:
        p = next(p for p in run["pods"].values() if (p.get("run_id") or "").startswith("r-"))
        f = run["machines"][p["machine"]]
        check("event-run", f["allocated"] == (200, 48 * MI, 0) and f["responder_allocated"] == ZERO,
              f"event job attempt on {p['machine']} ({p['state']}): allocated {f['allocated']}")
    else:
        check("event-run", False, "no attempt of the event job was caught")
    s = take("event-run-over")
    check("event-run-over", all(s["machines"][m]["allocated"] == ZERO for m in MACHINES), "attempt over: nothing allocated")
    CL.jobs.remove("res301-ev")


def cleanup_seed(prefix, label):
    """Removes every app of the seed and every retained volume; checks that nothing stays allocated."""
    for app, s in APPS.items():
        if app.startswith(prefix) and s["alive"]:
            remove(app)
    end = time.time() + 120
    while time.time() < end:
        left = [v for v in volumes().values() if v["app_id"].startswith(prefix)]
        for v in left:
            if v["state"] == "retained":
                try:
                    CL.volumes.remove(v["volume_id"])
                except ContainerAppsError as exc:
                    say(f"  remove retained volume: {str(exc)[:160]}")
        if not left and not pods():
            break
        time.sleep(0.5)
    snap = sample(label)
    zero = snap is not None and all(snap["machines"][m]["allocated"] == ZERO and snap["machines"][m]["responder_allocated"] == ZERO
                                    for m in MACHINES)
    if not zero:
        violation("not-released", f"after removal of everything: "
                  f"{None if snap is None else {m: snap['machines'][m]['allocated'] for m in MACHINES}}", label)
    row(snap, {"part": PART, "step": label})
    return zero


def main_seed(seed):
    rng = random.Random(f"res301-main-{seed}")
    prefix = f"s{seed}-"
    mine, done, errors, count, serial = [], [], 0, {}, 0
    before_v = len(VIOLATIONS)
    while len(done) < 30 and errors < 10:
        alive = [a for a in mine if APPS[a]["alive"]]
        running = [a for a in alive if not APPS[a]["stopped"]]
        addable = [a for a in alive if len(APPS[a]["vols"]) < len(ALL_VOLUMES)]
        choices = ["deploy"] + (["scale"] if alive else []) + (["stop"] if running else []) + (
            ["remove"] if alive else []) + (["volume-add"] if addable else [])
        op = rng.choice(choices)
        step = len(done)
        try:
            if op == "deploy":
                if len(alive) < 4:
                    app = f"{prefix}a{serial}"
                    serial += 1
                    mine.append(app)
                    new_app(app, cpu=rng.choice((50, 100, 150)), mem=rng.choice((32, 64, 96)), scale=rng.choice((1, 1, 2)),
                            vols=[k for k in ALL_VOLUMES if rng.random() < 0.35], retain=rng.random() < 0.3)
                    what = f"deploy {app} scale={APPS[app]['scale']} vols={sorted(APPS[app]['vols'])}"
                else:
                    app = rng.choice(alive)
                    redeploy(app)
                    what = f"redeploy {app}"
            elif op == "scale":
                app = rng.choice(alive)
                APPS[app]["scale"] = rng.choice([n for n in (0, 1, 2, 3) if n != APPS[app]["scale"]])
                was = APPS[app]["stopped"]
                deploy(app)
                if was:
                    start(app)
                what = f"scale {app} to {APPS[app]['scale']}" + (" and start" if was else "")
            elif op == "stop":
                app = rng.choice(running)
                stop(app)
                what = f"stop {app}"
            elif op == "remove":
                app = rng.choice(alive)
                remove(app)
                what = f"remove {app}"
            else:
                app = rng.choice(addable)
                added = rng.choice([k for k in ALL_VOLUMES if k not in APPS[app]["vols"]])
                APPS[app]["vols"].add(added)
                redeploy(app)
                what = f"volume-add {app} {added}"
        except ContainerAppsError as exc:
            errors += 1
            TOTAL["op_errors"] += 1
            say(f"seed {seed} {op} refused: {type(exc).__name__}: {str(exc)[:200]}")
            continue
        context = {"part": "main", "seed": seed, "step": step, "op": what}
        label = f"seed {seed} step {step} {what}"
        snap = sample(label)
        row(snap, dict(context, phase="after"))
        rest = settle(label)
        snap = sample(label)
        if snap is None:
            violation("no-stable-reading", label, label)
        row(snap, dict(context, phase="settled", at_rest=rest))
        done.append(what)
        count[op] = count.get(op, 0) + 1
    zero = cleanup_seed(prefix, f"seed {seed} cleanup")
    new = VIOLATIONS[before_v:]
    check(f"main-seed-{seed}", len(done) == 30 and not new and zero,
          f"{len(done)} operations {count}, {len(new)} violations {sorted({v['kind'] for v in new})}, "
          f"refused {errors}, all released {zero}")


def release_seed(seed):
    rng = random.Random(f"res301-release-{seed}")
    prefix = f"r{seed}-"
    mine, serial, count = [], 0, {}
    before_v, during, reads, steps_releasing, errors = len(VIOLATIONS), 0, 0, 0, 0
    step = 0
    while step < 30 and errors < 10:
        alive = [a for a in mine if APPS[a]["alive"]]
        op = rng.choices(["deploy", "scale", "remove"], weights=[35, 40, 25])[0] if alive else "deploy"
        if op == "deploy" and len(alive) >= 4:
            op = "remove"
        try:
            if op == "deploy":
                app = f"{prefix}a{serial}"
                serial += 1
                mine.append(app)
                new_app(app, cpu=rng.choice((50, 100, 150)), mem=rng.choice((32, 64, 96)), scale=rng.choice((1, 2, 2, 3)),
                        vols=[k for k in ("loc", "eph", "tmp") if rng.random() < 0.4])
                what = f"deploy {app} scale={APPS[app]['scale']} vols={sorted(APPS[app]['vols'])}"
            elif op == "scale":
                app = rng.choice(alive)
                APPS[app]["scale"] = rng.choice([n for n in (0, 1, 2, 3) if n != APPS[app]["scale"]])
                deploy(app)
                what = f"scale {app} to {APPS[app]['scale']}"
            else:
                app = rng.choice(alive)
                remove(app)
                what = f"remove {app}"
        except ContainerAppsError as exc:
            errors += 1
            TOTAL["op_errors"] += 1
            say(f"seed {seed} {op} refused: {type(exc).__name__}: {str(exc)[:200]}")
            continue
        label = f"seed {seed} step {step} {what}"
        context = {"part": "release", "seed": seed, "step": step, "op": what}
        # At least one reading after every step; while a release is in progress, up to three of them.
        in_step, taken = 0, 0
        for _ in range(12):
            snap = snapshot(label)
            if snap is None:
                continue
            snap["expected"] = evaluate(snap, label)
            row(snap, dict(context, phase="after"))
            taken += 1
            reads += 1
            if not snap["releasing"]:
                break
            in_step += 1
            if in_step >= 3:
                break
        if not taken:
            snap = sample(label)
            if snap is None:
                violation("no-stable-reading", label, label)
            else:
                row(snap, dict(context, phase="after-late"))
                reads += 1
        during += in_step
        steps_releasing += in_step > 0
        count[op] = count.get(op, 0) + 1
        step += 1
    zero = cleanup_seed(prefix, f"seed {seed} cleanup")
    new = VIOLATIONS[before_v:]
    check(f"release-seed-{seed}", step == 30 and not new and zero and during >= 10,
          f"{step} steps {count}, {reads} readings, {during} while a release was in progress (in {steps_releasing} steps), "
          f"{len(new)} violations {sorted({v['kind'] for v in new})}, refused {errors}, all released {zero}")
    return {"seed": seed, "reads": reads, "during_release": during, "steps_releasing": steps_releasing,
            "violations": len(new), "ops": count, "refused": errors}


def set_delay(seconds):
    for m in MACHINES:
        rc, _, _ = R.mx(m, "sh", "-ec", f"echo {seconds} > /run/res301/delay")
        if rc:
            raise RuntimeError(f"delay on {m}")


def proxy_log():
    out = {}
    for m in MACHINES:
        _, text, _ = R.mx(m, "sh", "-c", "cat /var/log/res301-proxy.log 2>/dev/null || true")
        out[m] = text.decode().splitlines()
    return out


def containers(machine):
    """{alloc label: (container id, started at)} of the machine's running pod containers."""
    out = {}
    for line in R.inner(machine, "ps", "--no-trunc", "--format", '{{.ID}}\t{{.Label "nca.alloc"}}').splitlines():
        cid, _, alloc = line.partition("\t")
        if alloc:
            started = R.inner(machine, "inspect", "-f", "{{.State.StartedAt}}|{{.RestartCount}}", cid).strip()
            out[alloc] = (cid, started)
    return out


def shrink():
    pin = {"res301": "shrink"}
    mem = [f"fm{i}" for i in range(4)]
    dsk = [f"fd{i}" for i in range(4)]
    for app in mem:
        new_app(app, cpu=100, mem=200, scale=1, vols=[], requires=pin)
    for app in dsk:
        new_app(app, cpu=100, mem=64, scale=1, vols=["big", "eph"], requires=pin)
    before = take("filled")
    f = before["machines"][SHRINK]
    check("shrink-filled", sum(p["machine"] == SHRINK for p in before["pods"].values()) == 8 and min(f["available"]) >= 0,
          f"8 pods on {SHRINK}: capacity {f['capacity']} allocatable {f['allocatable']} allocated {f['allocated']} available {f['available']}")
    start_ids = containers(SHRINK)
    events = open(os.path.join(OUT, f"docker-events-{SHRINK}.jsonl"), "w")
    watcher = subprocess.Popen(["docker", "exec", R.ctr(SHRINK), "docker", "events", "--format", "{{json .}}",
                                "--filter", "type=container"], stdout=events, stderr=subprocess.DEVNULL)
    time.sleep(1)
    half_memory, half_disk = 1536 * MI, 50 * GI
    subprocess.run(["docker", "update", "--memory", "1536m", "--memory-swap", "1536m", R.ctr(SHRINK)], check=True, capture_output=True)
    rc, _, err = R.mx(SHRINK, "mount", "-o", "remount,size=50g", "/var/lib/nca")
    if rc:
        raise RuntimeError(f"remount: {err.decode()[:200]}")
    rc, _, err = R.mx(SHRINK, "systemctl", "restart", "nca")
    if rc:
        raise RuntimeError(f"restart nca: {err.decode()[:200]}")
    t0 = time.time()
    say(f"{SHRINK} has 1536 MiB of memory and 50 GiB of disk; daemon restarted, load {load()}")
    end = time.time() + 60
    while time.time() < end:
        m = get(f"/v3/machines/{NAMES[SHRINK]}")
        if m["state"] == "active" and m["resources"]["capacity"]["disk"] == half_disk and m["resources"]["capacity"]["memory"] == half_memory:
            break
        time.sleep(0.5)
    small = sample("shrunk")
    row(small, {"part": PART, "step": "shrunk"})
    table("shrunk", small)
    f = small["machines"][SHRINK]
    check("shrink-capacity", f["capacity"][1:] == (half_memory, half_disk),
          f"capacity after the restart: {f['capacity']} (half: {half_memory}, {half_disk})")
    want = sub(f["allocatable"], f["allocated"])
    check("shrink-negative", f["available"][1] < 0 and f["available"][2] < 0 and f["available"] == want,
          f"{SHRINK} available {f['available']}; allocatable {f['allocatable']} - allocated {f['allocated']} = {want}")
    cluster = small["cluster"]
    check("shrink-cluster", cluster["available"] == sub(cluster["allocatable"], cluster["allocated"]),
          f"cluster available {cluster['available']} = allocatable {cluster['allocatable']} - allocated {cluster['allocated']}")
    new_app("pnew", cpu=50, mem=32, scale=1, vols=["eph"], requires=pin)
    new_app("qnew", cpu=50, mem=16, scale=1, vols=[], requires=pin)

    def placed(app):
        st, out = API.call("GET", f"/v3/apps/{app}/pods")
        return [(p.get("machine_id") and IDS[p["machine_id"]], p["state"], p.get("message")) for p in out.get("items", [])]

    timeline, changed, negative_wrong, pending_broken, n = [], [], 0, [], 0
    watch_s = float(os.environ.get("SHRINK_WATCH_S", "302"))
    while time.time() < t0 + watch_s:
        now_ids = containers(SHRINK)
        kept = {a: now_ids.get(a) for a in start_ids}
        if kept != start_ids or set(now_ids) != set(start_ids):
            changed.append((round(time.time() - t0, 1), sorted(now_ids)))
        snap = sample(f"shrunk +{time.time() - t0:.0f}s", tries=3)
        rec = {"t": round(time.time() - t0, 1), "load": load(), "containers": len(now_ids), "p": placed("pnew"), "q": placed("qnew")}
        if snap:
            f = snap["machines"][SHRINK]
            rec.update(available=f["available"], allocated=f["allocated"], allocatable=f["allocatable"])
            negative_wrong += not (f["available"][1] < 0 and f["available"][2] < 0 and f["available"] == sub(f["allocatable"], f["allocated"]))
            row(snap, {"part": PART, "step": f"watch {rec['t']}"})
            n += 1
        if any(x[0] == SHRINK for x in rec["p"] + rec["q"]):
            pending_broken.append(rec["t"])
        timeline.append(rec)
        time.sleep(8)
    last = containers(SHRINK)
    events.flush()
    actions = []
    with open(events.name) as fh:
        for line in fh:
            e = json.loads(line)
            action = e.get("Action", "")
            if not action.startswith("exec_"):
                actions.append((e.get("time"), action, e.get("Actor", {}).get("Attributes", {}).get("nca.alloc")))
    disruptive = [a for a in actions if a[1].split(":")[0] in ("create", "start", "die", "stop", "kill", "restart", "destroy", "oom")]
    check("shrink-unchanged", last == start_ids and not changed and not disruptive,
          f"{len(start_ids)} containers, {timeline[-1]['t']} s after the restart: same ids, start times and restart counts in "
          f"{len(timeline)} listings ({len(changed)} differed); Docker create/start/die/stop/kill/restart/destroy/oom events: {len(disruptive)}")
    check("shrink-watch-negative", n > 0 and not negative_wrong,
          f"{n} stable readings over {timeline[-1]['t']} s: memory and disk available negative and = allocatable - allocated in all but {negative_wrong}")
    check("shrink-pending", not pending_broken and timeline[-1]["p"] and timeline[-1]["q"]
          and all(x[0] is None for x in timeline[-1]["p"] + timeline[-1]["q"]),
          f"both new pods pinned to {SHRINK}: with disk {timeline[-1]['p']}, without {timeline[-1]['q']}")

    def watch(label, seconds):
        start_t, seen = time.time(), []
        while time.time() < start_t + seconds:
            seen.append((round(time.time() - start_t, 1), placed("pnew"), placed("qnew")))
            time.sleep(1)
        snap = sample(label)
        row(snap, {"part": PART, "step": label})
        table(label, snap)
        say(f"  {label}: pnew {seen[-1][1]} qnew {seen[-1][2]}")
        return snap, seen

    remove("fm0")
    end = time.time() + 30
    while time.time() < end and any(p.get("app_id") == "fm0" for p in pods().values()):
        time.sleep(0.3)
    snap, seen = watch("memory-fits", 45)
    f = snap["machines"][SHRINK]
    q_on = any(x[0] == SHRINK for _, _, q in seen for x in q)
    check("memory-fits-figures", f["available"][1] >= 0 and f["available"][2] < 0 and f["available"] == sub(f["allocatable"], f["allocated"]),
          f"one 200 MiB pod removed: {SHRINK} available {f['available']}")
    check("memory-fits-disk-pod", all(x[0] is None for _, p, _ in seen for x in p),
          f"the new pod with a 2 GiB volume stays pending while disk is negative: {seen[-1][1]}")
    check("no-new-pods-while-negative", not q_on,
          f"the new pod without disk while {SHRINK} available is {f['available']}: {seen[-1][2]}")
    removed = 1
    remove("fd0")
    t_fit = time.time()
    end, got = time.time() + 60, None
    while time.time() < end:
        got = placed("pnew")
        if got and got[0][0] == SHRINK and got[0][1] == "ready":
            break
        time.sleep(0.3)
    took = round(time.time() - t_fit, 1)
    final = take("fits")
    f = final["machines"][SHRINK]
    q_got = placed("qnew")
    check("placed-after-removal-diskless", bool(q_got) and q_got[0][0] == SHRINK and q_got[0][1] == "ready" and min(f["available"]) >= 0,
          f"the diskless pod once available is not negative: {q_got}")
    check("placed-after-removal", got and got[0][0] == SHRINK and got[0][1] == "ready" and min(f["available"]) >= 0,
          f"{removed + 1} pods removed (one of 200 MiB, one with 14 GiB of disk): new pod {got} after {took} s; "
          f"{SHRINK} allocatable {f['allocatable']} allocated {f['allocated']} available {f['available']}")
    check("kept-containers", all(containers(SHRINK).get(a) == v for a, v in start_ids.items() if not a.startswith(("fm0/", "fd0/"))),
          "the six filler pods that stayed keep their containers")
    # CPU and then memory as the one dimension that is short (the record's shrink leaves CPU whole).
    one_short("cpu", "cnew", ["--cpus", "0.75"], pin, placed)
    allocated = sample("before the memory shrink")["machines"][SHRINK]["allocated"][1]
    # allocatable = 95 % of capacity - 512 MiB: a limit that leaves about 40 MiB less than is allocated.
    limit = ((allocated - 40 * MI + 512 * MI) * 100 // 95) // MI
    one_short("memory", "mnew", ["--cpus", "2", "--memory", f"{limit}m", "--memory-swap", f"{limit}m"], pin, placed)
    watcher.terminate()
    events.close()
    with open(os.path.join(OUT, "shrink-timeline.json"), "w") as fh:
        json.dump({"restart_at": t0, "start_containers": start_ids, "end_containers": last, "timeline": timeline,
                   "events": actions}, fh)


def one_short(dim, app, limits, pin, placed):
    """``SHRINK`` comes back with only ``dim`` short: a new pod stays pending; pods are removed one by one, it stays
    pending while ``dim`` is negative, and it is placed there once it is not."""
    k = DIMS.index(dim)
    start_ids = containers(SHRINK)
    subprocess.run(["docker", "update", *limits, R.ctr(SHRINK)], check=True, capture_output=True)
    rc, _, err = R.mx(SHRINK, "systemctl", "restart", "nca")
    if rc:
        raise RuntimeError(f"restart nca: {err.decode()[:200]}")
    end = time.time() + 60
    while time.time() < end:
        m = get(f"/v3/machines/{NAMES[SHRINK]}")
        res = figures(m["resources"])
        if m["state"] == "active" and res["available"][k] < 0:
            break
        time.sleep(0.5)
    snap = take(f"{dim}-short")
    f = snap["machines"][SHRINK]
    check(f"{dim}-short-figures", f["available"] == sub(f["allocatable"], f["allocated"])
          and all((f["available"][j] < 0) == (j == k) for j in range(3)),
          f"docker update {' '.join(limits)}, daemon restarted: capacity {f['capacity']} allocatable {f['allocatable']} "
          f"allocated {f['allocated']} available {f['available']} (only {dim} negative)")
    new_app(app, cpu=50, mem=16, scale=1, vols=[], requires=pin)

    def stays(seconds):
        start_t, seen, landed = time.time(), [], 0
        while time.time() < start_t + seconds:
            got = placed(app)
            seen.append(got)
            landed += any(x[0] is not None for x in got) or any(a.startswith(app + "/") for a in containers(SHRINK))
            time.sleep(1)
        return landed == 0 and bool(seen[-1]), len(seen), seen[-1]

    ok, n, last = stays(45)
    check(f"{dim}-short-pending", ok, f"a new diskless pod of 50m and 16Mi pinned to {SHRINK}: {n} reads over 45 s, last {last}")
    check(f"{dim}-short-unchanged", containers(SHRINK) == start_ids,
          f"the {len(start_ids)} containers there keep id, start time and restart count through the restart")
    gone, need = [], (50, 16 * MI, 0)[k]
    victims = sorted({p["app_id"] for p in pods().values() if p["machine"] == SHRINK and p.get("app_id") != app},
                     key=lambda a: (not a.startswith(("qnew", "pnew", "cnew")), a))
    for victim in victims:
        if f["available"][k] >= need:
            break
        remove(victim)
        gone.append(victim)
        end = time.time() + 30
        while time.time() < end and any(p.get("app_id") == victim for p in pods().values()):
            time.sleep(0.3)
        snap = sample(f"{dim}-short without {victim}")
        row(snap, {"part": PART, "step": f"{dim}-short without {victim}"})
        f = snap["machines"][SHRINK]
        say(f"  removed {victim}: available {f['available']} allocated {f['allocated']} {app} {placed(app)}")
        if f["available"][k] < 0:
            ok, n, last = stays(8)
            check(f"{dim}-still-short-{len(gone)}", ok, f"after removing {victim}, {dim} still negative: {app} {last}")
    end, got = time.time() + 60, None
    while time.time() < end:
        got = placed(app)
        if got and got[0][0] == SHRINK and got[0][1] == "ready":
            break
        time.sleep(0.3)
    snap = take(f"{dim}-fits")
    f = snap["machines"][SHRINK]
    check(f"{dim}-placed", bool(got) and got[0][0] == SHRINK and got[0][1] == "ready" and min(f["available"]) >= 0,
          f"{len(gone)} pods removed {gone}: {app} {got}; available {f['available']}")


def twice():
    """Not part of the record: a slot that returns to its own local volume, 50Gi and then 40Gi, on a 90 GiB machine."""
    pin = {"res301": "shrink"}
    for key in ("v50", "v40"):
        app = f"tw-{key}"
        new_app(app, cpu=50, mem=32, scale=1, vols=[key], requires=pin)
        snap = take(f"{app} running")
        stop(app)
        snap = take(f"{app} stopped")
        start(app)
        ready, last, t = False, None, time.time()
        while time.time() < t + 60:
            st, out = API.call("GET", f"/v3/apps/{app}/pods")
            last = [(p.get("machine_id") and IDS[p["machine_id"]], p["state"], p.get("message")) for p in out.get("items", [])]
            if last and last[0][1] == "ready":
                ready = True
                break
            time.sleep(1)
        f = snap["machines"][SHRINK]
        say(f"TWICE {key[1:]}Gi: stopped app, allocatable disk {f['allocatable'][2]} allocated {f['allocated'][2]}; "
            f"started again: ready={ready} after {time.time() - t:.0f} s, pods {last}")
        remove(app)
        end = time.time() + 60
        while time.time() < end and (pods() or any(v["app_id"] == app for v in volumes().values())):
            time.sleep(0.5)


def run():
    global ROWS
    for m in get("/v3/machines")["items"]:
        name = "m" + str(int(m["address"].split(":")[0].rsplit(".", 1)[1]) - 10)
        NAMES[name], IDS[m["id"]] = m["id"], name
    ROWS = gzip.open(os.path.join(OUT, f"steps-{PART}{'-' + sys.argv[3] if len(sys.argv) > 3 else ''}.jsonl.gz"), "wt")
    say(f"part {PART} {sys.argv[3:]}: load {load()}, machines {NAMES}")
    handler, per_seed = None, []
    t0 = time.time()
    try:
        if PART == "fixtures":
            set_delay(0)
            handler = Handler()
            handler.start()
            fixtures(handler)
        elif PART == "main":
            set_delay(0)
            handler = Handler()
            handler.start()
            volume_job()
            for seed in range(int(sys.argv[3]), int(sys.argv[4]) + 1):
                main_seed(seed)
                say(f"  seed {seed} done: {TOTAL} load {load()}")
        elif PART == "twice":
            set_delay(0)
            twice()
        elif PART == "shrink":
            set_delay(0)
            shrink()
        elif PART == "release":
            set_delay(2)
            for seed in range(int(sys.argv[3]), int(sys.argv[4]) + 1):
                per_seed.append(release_seed(seed))
            set_delay(0)
        else:
            raise SystemExit("unknown part")
    except Exception:
        traceback.print_exc()
        check("part-ran-to-end", False, traceback.format_exc()[-600:])
    finally:
        if handler:
            handler.finish()
            say(f"handler answers {handler.counts}; errors {len(handler.errors)} {handler.errors[:3]}")
        ROWS.close()
    kinds = {}
    for v in VIOLATIONS:
        kinds[v["kind"]] = kinds.get(v["kind"], 0) + 1
    check("no-violations", not VIOLATIONS, f"{len(VIOLATIONS)} violations {kinds}")
    summary = {"part": PART, "args": sys.argv[3:], "seconds": round(time.time() - t0, 1), "totals": TOTAL,
               "pod_states_seen": STATES_SEEN, "volume_states_seen": VOLUME_STATES, "violation_kinds": kinds,
               "violations": VIOLATIONS[:100], "results": RESULTS, "retries": RETRIES, "per_seed": per_seed,
               "handler": None if handler is None else {"answers": handler.counts, "errors": handler.errors[:20]}}
    if PART == "release":
        log = proxy_log()
        summary["delayed_removals"] = {m: len(v) for m, v in log.items()}
        with gzip.open(os.path.join(OUT, f"proxy-{sys.argv[3]}.log.gz"), "wt") as fh:
            json.dump(log, fh)
        for m in MACHINES:
            R.mx(m, "sh", "-c", ": > /var/log/res301-proxy.log")
    name = f"summary-{PART}{'-' + sys.argv[3] if len(sys.argv) > 3 else ''}.json"
    with open(os.path.join(OUT, name), "w") as fh:
        json.dump(summary, fh, indent=1)
    failed = [r["id"] for r in RESULTS if not r["ok"]]
    say(f"totals {TOTAL}")
    say(f"part {PART} done in {time.time() - t0:.0f} s, load {load()}: {len(RESULTS) - len(failed)} held, {len(failed)} failed {failed[:20]}")
    sys.exit(1 if failed else 0)


run()
