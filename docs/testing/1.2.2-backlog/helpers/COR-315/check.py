#!/usr/bin/env python3
"""COR-315 on a live cluster: volume growth resizes online.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (SDK of this clone, machines reached
with ``docker exec``). Expectations are in ``expectations.md`` (fixed before the first run). Two parts:

  A  external backing: ``Volume(type="persistent")`` 1Gi -> 2Gi -> 3Gi on a loop device in the machine
     container whose backing file lies on the WSL disk. The volume handler is a job subscribed to
     ``volume.*`` (infrastructure) that is deployed, and a thread of this script answers its requests with an
     infrastructure key: ``truncate`` + ``losetup -c`` and then ``volumes.done`` for ``volume.resize``.
     Growth 1 holds the answer 25 s before touching the backing, growth 2 grows the backing first and
     holds the answer 25 s. A writer process in the pod appends to a file every 50 ms throughout.
  B  local backing: ``Volume(type="local")`` 1Gi -> 2Gi -> 3Gi, no handler.

Nothing is judged while collecting; every ``check(...)`` call at the end of a part reads what was recorded.
Exit 0 when every check holds.

Usage: check.py OUT_DIR   (needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Environment: COR315_LABEL (text kept in raw.json). The admin key is read by live.py and never printed.
Only the loop devices this script attached itself are ever used, by their exact names, and they are detached
by the handler (detach/delete) or at the end.
"""
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Job, Volume  # noqa: E402

OUT = sys.argv[1]
LABEL = os.environ.get("COR315_LABEL", "product")
MI = 1 << 20
GI = 1 << 30
MACHINES = ["m1", "m2", "m3", "m4"]
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
EXT = "cor315-ext"
LOC = "cor315-loc"
C_FLOOR = 38 * GI  # stop when C: has less free space than this (38 GiB, PowerShell's GB; the owner's floor is 40 GB, the guard is set 2 GiB below it)
HOLD_S = 25
RAW = {"label": LABEL, "meta": {}, "ext": {}, "loc": {}, "handler": [], "events": [], "c_free": [], "errors": []}
CHECKS = []
T0 = time.monotonic()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": str(detail)[:1500]})
    say(f"{'PASS' if ok else 'FAIL'} {name} {str(detail)[:300]}")


def uptime_s():
    """The kernel clock the pods share with the host (``/proc/uptime``), in seconds."""
    return float(open("/proc/uptime").read().split()[0])


def c_free():
    out = subprocess.run(["df", "-B1", "--output=avail", "/mnt/c"], capture_output=True, text=True).stdout
    return int(out.strip().splitlines()[-1])


def guard(where):
    free = c_free()
    RAW["c_free"].append({"t": round(time.monotonic() - T0, 1), "where": where, "avail": free})
    if free < C_FLOOR:
        raise SystemExit(f"C: has {free} bytes free at {where}, below {C_FLOOR}: stopped")


# ── runners: (rc, stdout bytes, stderr text) ─────────────────────────────────────────────────────
def run(argv, timeout=300):
    try:
        r = subprocess.run(argv, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, b"", "timeout"
    return r.returncode, r.stdout, r.stderr.decode(errors="replace").strip()


def mx(m, *cmd, timeout=300):
    return run(["docker", "exec", live.container(m), *cmd], timeout)


def inner(m, *cmd, timeout=300):
    return mx(m, "docker", *cmd, timeout=timeout)


def txt(res):
    return res[1].decode(errors="replace").strip()


def mname(machine_id):
    return None if machine_id is None else f"m{int(machine_id)}"


def parse_size(s):
    for suffix, mult in (("Gi", GI), ("Mi", MI), ("Ki", 1024)):
        if s.endswith(suffix):
            return int(float(s[: -len(suffix)]) * mult)
    return int(s)


def wait_for(predicate, timeout, every=1.0):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            return None
        time.sleep(every)


# ── events ───────────────────────────────────────────────────────────────────────────────────────
def all_events(after=0):
    items, cursor = [], after
    while True:
        out = live.cli("m1", "events", "--cursor", str(cursor), "--limit", "1000")
        page = out["items"]
        if not page:
            return items
        items += page
        cursor = max(e["id"] for e in page)


def last_event_id():
    ev = all_events(0)
    return max((e["id"] for e in ev), default=0)


def volume_events(after, vid=None, app=None):
    out = []
    for e in all_events(after):
        if not e["type"].startswith("volume."):
            continue
        d = e.get("data") or {}
        if vid and d.get("volume_id") != vid:
            continue
        if app and e.get("app_id") != app and d.get("app_id") != app:
            continue
        out.append({"id": e["id"], "type": e["type"], "app_id": e.get("app_id"), "data": d})
    return out


# ── the handler ──────────────────────────────────────────────────────────────────────────────────
class Handler(threading.Thread):
    """Answers the volume requests of this check's apps. Loop devices attached here are the only ones used."""

    def __init__(self, infra):
        super().__init__(daemon=True)
        self.infra = infra
        self.stop = threading.Event()
        self.answered = set()
        self.device = {}  # volume id -> (machine, image path, loop device) while attached
        self.images = {}  # volume id -> (machine, image path) while detached
        self.attached_ever = []  # every loop device this script attached: (machine, device, image)
        self.plan = None  # dict for the next resize: stage, reached, release, done

    def log(self, **kw):
        RAW["handler"].append({"t": round(time.monotonic() - T0, 1), "up": uptime_s(), **kw})

    def attach(self, vid, machine, size):
        img = f"/var/lib/nca/cor315-{vid}.img"
        if vid in self.device:
            return self.device[vid][2]
        rc, out, err = mx(machine, "sh", "-ec", f"test -f {img} || truncate -s {size} {img}; losetup --find --show {img}")
        node = out.decode().strip()
        if rc or not node.startswith("/dev/loop"):
            raise RuntimeError(f"loop device on {machine}: rc {rc} {err} {node}")
        self.device[vid] = (machine, img, node)
        self.attached_ever.append((machine, node, img))
        return node

    def target_of(self, rid):
        def find():
            for e in volume_events(0):
                if e["type"] == "volume.resize" and e["data"].get("request_id") == rid:
                    return e
            return None
        e = wait_for(find, 30, 1.0)
        return parse_size(e["data"]["size"]) if e else None

    def answer(self, row):
        rid, vid = row.request_id, row.id
        m = mname(row.machine_id) if row.machine_id else None
        if row.state in ("creating", "attaching"):
            node = self.attach(vid, m, row.size_bytes or GI)
            self.infra.volumes.done(rid, external_id=f"cor315-{vid}", device=node)
            self.log(op=row.state, volume=vid, machine=m, device=node)
        elif row.state == "detaching":
            if vid in self.device:
                machine, img, node = self.device.pop(vid)
                mx(machine, "losetup", "-d", node)
                self.images[vid] = (machine, img)
            self.infra.volumes.done(rid)
            self.log(op="detach", volume=vid)
        elif row.state == "deleting":
            machine, img = self.images.pop(vid, (m, f"/var/lib/nca/cor315-{vid}.img"))
            if vid in self.device:
                machine, img, node = self.device.pop(vid)
                mx(machine, "losetup", "-d", node)
            if machine:
                mx(machine, "rm", "-f", img)
            self.infra.volumes.done(rid)
            self.log(op="delete", volume=vid)
        elif row.state == "resizing":
            plan = self.plan or {"stage": 0}
            machine, img, node = self.device[vid]
            plan.update(vid=vid, rid=rid, seen_up=uptime_s())
            target = self.target_of(rid)
            plan["target"] = target
            if plan.get("stage") == 2 and target:  # the backing grows first, the answer is held
                rc, out, err = mx(machine, "sh", "-ec", f"truncate -s {target} {img} && losetup -c {node} && blockdev --getsize64 {node}")
                plan["backing_before_answer"] = {"rc": rc, "bytes": txt((rc, out, err)), "err": err, "up": uptime_s()}
            if "reached" in plan:
                plan["reached"].set()
            if "release" in plan:
                plan["release"].wait(180)
            if plan.get("stage") == 1 and target:  # the backing grows only when the answer is released
                rc, out, err = mx(machine, "sh", "-ec", f"truncate -s {target} {img} && losetup -c {node} && blockdev --getsize64 {node}")
                plan["backing_before_answer"] = None
                plan["backing_at_release"] = {"rc": rc, "bytes": txt((rc, out, err)), "err": err, "up": uptime_s()}
            self.infra.volumes.done(rid)
            plan["done_up"] = uptime_s()
            plan["done_t"] = time.monotonic()
            self.log(op="resize", volume=vid, target=target, stage=plan.get("stage"))
            if "done" in plan:
                plan["done"].set()

    def run(self):
        while not self.stop.is_set():
            try:
                for row in self.infra.volumes.list():
                    if not row.app_id.startswith("cor315-") or row.request_id in self.answered:
                        continue
                    if row.state in ("creating", "attaching", "detaching", "deleting", "resizing"):
                        self.answered.add(row.request_id)
                        self.answer(row)
            except Exception as exc:  # the next round retries unanswered rows
                self.log(error=repr(exc)[:300])
            time.sleep(0.5)

    def detach_all(self):
        for vid, (machine, img, node) in list(self.device.items()):
            mx(machine, "losetup", "-d", node)
            mx(machine, "rm", "-f", img)
            self.device.pop(vid)
        for vid, (machine, img) in list(self.images.items()):
            mx(machine, "rm", "-f", img)
            self.images.pop(vid)


# ── observation ──────────────────────────────────────────────────────────────────────────────────
def seq_bytes(first, n):
    """What ``seq first N | head -c n`` writes."""
    out, size, i = [], 0, first
    while size < n:
        chunk = b"".join(b"%d\n" % x for x in range(i, i + 100000))
        out.append(chunk)
        size += len(chunk)
        i += 100000
    return b"".join(out)[:n]


def sha_of(data):
    return hashlib.sha256(data).hexdigest()


def find_container(app_id):
    """(machine, full container id) of the running container of the app, or None. Also counts all of its containers."""
    found, total = None, 0
    for m in MACHINES:
        rc, out, err = inner(m, "ps", "-a", "--no-trunc", "--filter", "label=nca.alloc", "--format",
                             '{{.ID}}\t{{.Label "nca.alloc"}}\t{{.State}}')
        for line in out.decode().splitlines():
            cid, alloc, state = (line.split("\t") + ["", ""])[:3]
            if alloc.startswith(app_id + "/"):
                total += 1
                if state == "running":
                    found = (m, cid)
    return found, total


def identity(m, cid, app_id):
    rc, out, err = inner(m, "inspect", "--format", "{{.Id}}|{{.State.Status}}|{{.State.StartedAt}}|{{.RestartCount}}", cid)
    cid_full, status, started, restarts = (txt((rc, out, err)).split("|") + ["", "", "", ""])[:4]
    pods = [p for p in CL.apps.pods(app_id)]
    p = pods[0] if pods else None
    return {"machine": m, "container": cid_full, "status": status, "started_at": started, "restarts": int(restarts or 0),
            "generation": p.generation if p else None, "pod_state": p.state if p else None,
            "ready": p.ready if p else None, "pod_machine": p.machine_id if p else None}


def pod(m, cid, *cmd, timeout=300):
    return inner(m, "exec", cid, *cmd, timeout=timeout)


def df_total(m, cid):
    rc, out, err = pod(m, cid, "df", "-P", "-k", "/data")
    lines = out.decode().strip().splitlines()
    if rc or len(lines) < 2:
        return None
    return int(lines[-1].split()[1]) * 1024


def vol_state(vid):
    g = CL.volumes.get(vid)
    return {"size_bytes": g.size_bytes, "state": g.state, "machine_id": g.machine_id, "backing": g.backing,
            "external_id": g.external_id, "message": g.message, "request_id": g.request_id}


def sha_pod(m, cid, path):
    rc, out, err = pod(m, cid, "sh", "-c", f"sha256sum {path}")
    return out.decode().split()[0] if rc == 0 and out.strip() else f"error rc={rc} {err[:80]}"


def sha_machine(m, path):
    rc, out, err = mx(m, "sh", "-c", f"sha256sum {path}")
    return out.decode().split()[0] if rc == 0 and out.strip() else f"error rc={rc} {err[:80]}"


def sha_device(m, dev, name):
    rc, out, err = mx(m, "sh", "-c", f"sync; debugfs -c -R 'cat /{name}' {dev} 2>/dev/null | sha256sum")
    return out.decode().split()[0] if out.strip() else f"error rc={rc} {err[:80]}"


def machine_disk():
    out = {}
    for it in live.cli("m1", "machines")["items"]:
        r = it["resources"]
        out[mname(it["id"])] = {"allocatable": r["allocatable"]["disk"], "allocated": r["allocated"]["disk"]}
    return out


def host_dir(m, cid):
    rc, out, err = inner(m, "inspect", "--format", '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}', cid)
    return txt((rc, out, err))


def write_file(m, cid, name, first, n):
    return pod(m, cid, "sh", "-c", f"seq {first} {first + 20000000} | head -c {n} > /data/{name} && sync", timeout=600)


# ── part A: external backing ─────────────────────────────────────────────────────────────────────
WRITER = ('mkdir -p /data/w; i=0; while :; do i=$((i+1)); read u _ < /proc/uptime; '
          '{ echo "$i $u" >> /data/w/stream; } 2>>/tmp/werr; sleep 0.05; done')


def app_ext(size):
    return App(EXT, image=IMG, port=None, command=["sh", "-c", WRITER],
               volumes={"/data": Volume("vol", type="persistent", size=size, retain=False)},
               reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def ext_snapshot(A, label, vid):
    m, cid = A["m"], A["cid"]
    s = {"label": label, "up": uptime_s(), "vol": vol_state(vid), "id": identity(m, cid, EXT),
         "df": df_total(m, cid), "containers_total": find_container(EXT)[1]}
    A["snaps"].append(s)
    return s


def hashes(A, stage, names):
    """sha256 of each file in the pod, on the machine and on the device, against the expected value."""
    m, cid, dev = A["m"], A["cid"], A["dev"]
    res = {}
    for name in names:
        exp = A["expected"][name]
        res[name] = {"expected": exp, "pod": sha_pod(m, cid, f"/data/{name}"),
                     "machine": sha_machine(m, f"{A['mount']}/{name}"), "device": sha_device(m, dev, name)}
    A["hashes"][stage] = res
    return res


def hashes_ok(res):
    return all(r["pod"] == r["expected"] and r["machine"] == r["expected"] and r["device"] == r["expected"] for r in res.values())


def growth(A, H, vid, size_label, size_bytes, stage, floor, previous_df):
    """One deploy with a larger size; the answer is held ``HOLD_S`` s. Returns the record of the step."""
    G = {"size": size_label, "stage": stage}
    G["cursor"] = last_event_id()
    G["pre"] = ext_snapshot(A, f"before-{size_label}", vid)
    plan = {"stage": stage, "reached": threading.Event(), "release": threading.Event(), "done": threading.Event()}
    H.plan = plan
    G["deploy_up"] = uptime_s()
    t = time.monotonic()
    CL.deploy(app_ext(size_label))
    G["deploy_s"] = round(time.monotonic() - t, 2)
    G["reached"] = plan["reached"].wait(90)
    G["reached_up"] = uptime_s()
    G["hold"] = []
    t_hold = time.monotonic()
    for k in range(5):  # samples at 0, 5, 10, 15, 20 s of the hold
        s = {"k": k, "hold_s": round(time.monotonic() - t_hold, 1), "vol": vol_state(vid), "df": df_total(A["m"], A["cid"]),
             "pod": identity(A["m"], A["cid"], EXT),
             "resize_events": len([e for e in volume_events(G["cursor"], vid=vid) if e["type"] == "volume.resize"])}
        if stage == 2:
            rc, out, err = mx(A["m"], "blockdev", "--getsize64", A["dev"])
            s["loop_bytes"] = int(txt((rc, out, err)) or 0)
        G["hold"].append(s)
        time.sleep(max(0, (k + 1) * 5 - (time.monotonic() - t_hold)))
    G["release_up"] = uptime_s()
    plan["release"].set()
    G["answered"] = plan["done"].wait(120)
    G["plan"] = {k: v for k, v in plan.items() if k not in ("reached", "release", "done")}
    done_t = plan.get("done_t", time.monotonic())
    # the file system as the pod sees it, once per second, up to 60 s after the answer returned
    G["df_series"] = []
    G["df_ok_after_s"] = None
    while time.monotonic() - done_t < 60:
        d = df_total(A["m"], A["cid"])
        G["df_series"].append([round(time.monotonic() - done_t, 1), d])
        if d is not None and d >= floor:
            G["df_ok_after_s"] = round(time.monotonic() - done_t, 1)
            G["df_ok_up"] = uptime_s()
            break
        time.sleep(1)
    time.sleep(15)  # a quiet period in which a second event would show
    G["end_up"] = uptime_s()
    G["post"] = ext_snapshot(A, f"after-{size_label}", vid)
    G["events"] = volume_events(G["cursor"], vid=vid)
    G["other_events"] = volume_events(G["cursor"])
    return G


def part_a(H):
    A = {"snaps": [], "hashes": {}, "expected": {}, "growth": {}, "same": {}}
    RAW["ext"] = A
    guard("A start")
    say("A: deploy the external app at 1Gi")
    dep = CL.deploy(app_ext("1Gi"))
    dep.wait_ready(timeout="300s")
    found = wait_for(lambda: find_container(EXT)[0], 120)
    if not found:
        raise RuntimeError("no running container of the external app")
    A["m"], A["cid"] = found
    vols = CL.volumes.list(app_id=EXT)
    vid = vols[0].id
    A["vid"] = vid
    A["mount"] = host_dir(A["m"], A["cid"])
    A["dev"] = H.device[vid][2]
    A["backing"] = {"machine": A["m"], "device": A["dev"], "image": H.device[vid][1]}
    def stream_ready():
        t = txt(pod(A["m"], A["cid"], "sh", "-c", "wc -l < /data/w/stream"))
        return t.isdigit() and int(t) >= 20

    wait_for(stream_ready, 60)
    A["pid1_start"] = txt(pod(A["m"], A["cid"], "sh", "-c", "cut -d' ' -f22 /proc/1/stat"))
    A["stream_start_up"] = uptime_s()
    s0 = ext_snapshot(A, "baseline-1Gi", vid)
    A["base_df"] = s0["df"]
    v = s0["vol"]
    check("X1 before growth: volumes.get state available, size_bytes 1Gi, backing external, external_id set",
          v["state"] == "available" and v["size_bytes"] == GI and v["backing"] == "external" and v["external_id"],
          f"{v} df={s0['df']}")
    # files
    A["expected"]["f1"] = sha_of(seq_bytes(1, 50 * MI))
    A["expected"]["f2"] = sha_of(seq_bytes(30000000, 50 * MI))
    rc, out, err = write_file(A["m"], A["cid"], "f1", 1, 50 * MI)
    A["write_f1"] = {"rc": rc, "err": err[:200]}
    res = hashes(A, "before-growth-1", ["f1"])
    check("X7 before growth 1: sha256 of f1 equals the expected value in pod, on machine and on device", hashes_ok(res), json.dumps(res)[:900])
    # redeploy of the same size, before any growth
    g_cursor = last_event_id()
    rev0 = CL.status().revision
    CL.deploy(app_ext("1Gi"))
    time.sleep(15)
    ev = volume_events(g_cursor)
    s = ext_snapshot(A, "same-size-1Gi", vid)
    A["same"]["1Gi"] = {"events": ev, "revision": [rev0, CL.status().revision], "id_before": s0["id"], "id_after": s["id"], "vol": s["vol"]}
    check("X2 redeploy at 1Gi: zero volume.* events in 15 s, volume and container unchanged",
          not ev and s["vol"] == s0["vol"] and s["id"] == s0["id"], f"events={len(ev)} revision {rev0}->{A['same']['1Gi']['revision'][1]}")
    # growth 1
    say("A: growth 1 -> 2Gi (answer held, backing untouched)")
    guard("A growth 1")
    G1 = growth(A, H, vid, "2Gi", 2 * GI, 1, 1.9 * GI, s0["df"])
    A["growth"]["g1"] = G1
    judge_growth(A, G1, "2Gi", 2 * GI, 1.9 * GI, base_df=s0["df"], first=s0, vid=vid, hold_old="1Gi")
    res = hashes(A, "after-growth-1", ["f1"])
    check("X7 after growth 1: sha256 of f1 equals the expected value in pod, on machine and on device", hashes_ok(res), json.dumps(res)[:900])
    # second file
    rc, out, err = write_file(A["m"], A["cid"], "f2", 30000000, 50 * MI)
    A["write_f2"] = {"rc": rc, "err": err[:200]}
    res = hashes(A, "f2-written", ["f1", "f2"])
    check("X7 after f2 was written (2Gi): f1 and f2 equal the expected values in pod, on machine and on device", hashes_ok(res), json.dumps(res)[:900])
    # same size at 2Gi
    g_cursor = last_event_id()
    CL.deploy(app_ext("2Gi"))
    time.sleep(15)
    ev = volume_events(g_cursor)
    s = ext_snapshot(A, "same-size-2Gi", vid)
    A["same"]["2Gi"] = {"events": ev, "vol": s["vol"], "id": s["id"]}
    check("X2 redeploy at 2Gi: zero volume.* events in 15 s, volume and container unchanged",
          not ev and s["vol"]["size_bytes"] == 2 * GI and s["id"]["container"] == s0["id"]["container"], f"events={len(ev)} {s['vol']}")
    # growth 2
    say("A: growth 2 -> 3Gi (backing grown first, answer held)")
    guard("A growth 2")
    G2 = growth(A, H, vid, "3Gi", 3 * GI, 2, 0.95 * 3 * GI, G1["post"]["df"])
    A["growth"]["g2"] = G2
    judge_growth(A, G2, "3Gi", 3 * GI, 0.95 * 3 * GI, base_df=G1["post"]["df"], first=s0, vid=vid, hold_old="2Gi")
    res = hashes(A, "after-growth-2", ["f1", "f2"])
    check("X7 after growth 2: sha256 of f1 and f2 equal the expected values in pod, on machine and on device",
          hashes_ok(res), json.dumps(res)[:900])
    g_cursor = last_event_id()
    CL.deploy(app_ext("3Gi"))
    time.sleep(15)
    ev = volume_events(g_cursor)
    s = ext_snapshot(A, "same-size-3Gi", vid)
    A["same"]["3Gi"] = {"events": ev, "vol": s["vol"]}
    check("X2 redeploy at 3Gi: zero volume.* events in 15 s, volume and container unchanged",
          not ev and s["vol"]["size_bytes"] == 3 * GI and s["id"]["container"] == s0["id"]["container"], f"events={len(ev)} {s['vol']}")
    # writer
    stream = txt(pod(A["m"], A["cid"], "cat", "/data/w/stream"))
    A["stream_end_up"] = uptime_s()
    rows = [l.split() for l in stream.splitlines() if l.strip()]
    nums = [int(r[0]) for r in rows if len(r) == 2]
    ups = [float(r[1]) for r in rows if len(r) == 2]
    A["stream"] = {"lines": len(rows), "first": nums[:1], "last": nums[-1:]}
    contiguous = nums == list(range(1, len(nums) + 1)) and len(nums) == len(rows)
    gaps = [(ups[i] - ups[i - 1], ups[i]) for i in range(1, len(ups))]
    max_gap = max((g for g, _ in gaps), default=0)
    A["stream"].update(contiguous=contiguous, max_gap_s=round(max_gap, 2),
                       median_gap_s=round(sorted(g for g, _ in gaps)[len(gaps) // 2], 3) if gaps else None)
    windows = {}
    for key, G in (("g1", G1), ("g2", G2)):
        lo, hi = G["deploy_up"], G.get("df_ok_up", G["end_up"]) + 5
        w = [g for g, u in gaps if lo <= u <= hi]
        windows[key] = {"records": len(w), "max_gap_s": round(max(w), 2) if w else None, "from_up": lo, "to_up": hi}
    A["stream"]["windows"] = windows
    werr = txt(pod(A["m"], A["cid"], "sh", "-c", "cat /tmp/werr 2>/dev/null; ls /tmp/fails 2>/dev/null"))
    logs = txt(inner(A["m"], "logs", A["cid"]))
    pid1 = txt(pod(A["m"], A["cid"], "sh", "-c", "cut -d' ' -f22 /proc/1/stat"))
    A["writer"] = {"werr": werr[:300], "logs": logs[:300], "pid1_start_before": A["pid1_start"], "pid1_start_after": pid1}
    check("X8 writer: numbers 1..N contiguous, no write error, logs empty, same process",
          contiguous and not werr and not logs and pid1 == A["pid1_start"] and len(nums) > 100,
          f"lines={len(nums)} contiguous={contiguous} werr={werr[:80]!r} logs={logs[:80]!r} pid1 {A['pid1_start']}->{pid1}")
    check("X8 writer: no two consecutive records more than 1 s apart over the run and inside both growth windows",
          max_gap <= 1.0 and all((w["max_gap_s"] or 0) <= 1.0 for w in windows.values()),
          f"max_gap={max_gap:.2f}s median={A['stream']['median_gap_s']}s windows={windows}")
    snaps = A["snaps"]
    ids = {(x["id"]["container"], x["id"]["started_at"], x["id"]["restarts"], x["id"]["generation"]) for x in snaps}
    ready = all(x["id"]["ready"] and x["id"]["pod_state"] == s0["id"]["pod_state"] for x in snaps)
    holds = [h["pod"] for G in (G1, G2) for h in G["hold"]]
    ids |= {(h["container"], h["started_at"], h["restarts"], h["generation"]) for h in holds}
    check("X6 same container id, StartedAt, RestartCount 0 and generation in every snapshot and hold sample; pod ready; one container",
          len(ids) == 1 and next(iter(ids))[2] == 0 and ready and all(x["containers_total"] == 1 for x in snaps) and all(h["ready"] for h in holds),
          f"identities={ids} containers={[x['containers_total'] for x in snaps]}")
    save()


def judge_growth(A, G, size_label, size_bytes, floor, base_df, first, vid, hold_old):
    key = size_label
    ext_id = G["pre"]["vol"]["external_id"]
    ev = [e for e in G["events"] if e["type"] == "volume.resize"]
    d = ev[0]["data"] if ev else {}
    check(f"X3 growth to {key}: exactly one volume.resize event, size {key}, external_id of the volume, one request id",
          len(ev) == 1 and d.get("size") == key and d.get("external_id") == ext_id and d.get("request_id"),
          f"count={len(ev)} data={json.dumps(d)[:300]} other_volume_events={[e['type'] for e in G['other_events']]}")
    hold = G["hold"]
    old_bytes = GI if hold_old == "1Gi" else 2 * GI
    ok = G["reached"] and len(hold) == 5 and all(
        h["vol"]["size_bytes"] == old_bytes and h["vol"]["state"] == "resizing" and h["df"] == base_df and h["resize_events"] == 1
        for h in hold)
    check(f"X{4 if key == '2Gi' else 9} hold before the answer ({key}): volumes.get still {hold_old} and resizing, pod df total unchanged, one event",
          ok, json.dumps([[h["hold_s"], h["vol"]["size_bytes"], h["vol"]["state"], h["df"], h["resize_events"]] + ([h["loop_bytes"]] if "loop_bytes" in h else []) for h in hold]))
    if key == "3Gi":
        check("X9 backing grown before the answer: loop device reports 3Gi in every hold sample while the file system has not grown",
              all(h.get("loop_bytes") == size_bytes for h in hold), f"{[h.get('loop_bytes') for h in hold]} plan={G['plan'].get('backing_before_answer')}")
    post = G["post"]
    check(f"X5 after the answer ({key}): pod df total at least {floor / GI:.2f} GiB within 60 s; volumes.get {key} and available",
          G["answered"] and G["df_ok_after_s"] is not None and post["vol"]["size_bytes"] == size_bytes and post["vol"]["state"] == "available",
          f"df_ok_after_s={G['df_ok_after_s']} df_after={post['df']} floor={floor:.0f} vol={post['vol']} backing={G['plan'].get('backing_at_release') or G['plan'].get('backing_before_answer')}")


# ── part B: local backing ────────────────────────────────────────────────────────────────────────
def app_loc(size):
    return App(LOC, image=IMG, port=None, command=["sleep", "3600"],
               volumes={"/data": Volume("vol", type="local", size=size, retain=False)},
               reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def part_b():
    B = {"steps": {}}
    RAW["loc"] = B
    guard("B start")
    say("B: deploy the local app at 1Gi")
    c0 = last_event_id()
    CL.deploy(app_loc("1Gi")).wait_ready(timeout="300s")
    found = wait_for(lambda: find_container(LOC)[0], 120)
    if not found:
        raise RuntimeError("no running container of the local app")
    m, cid = found
    B["m"], B["cid"] = m, cid
    vid = CL.volumes.list(app_id=LOC)[0].id
    B["vid"] = vid
    src = host_dir(m, cid)
    B["host_dir"] = src
    base = identity(m, cid, LOC)
    B["base"] = base
    B["state_1Gi"] = vol_state(vid)
    d0 = machine_disk()[m]["allocated"]
    B["allocated_1Gi"] = d0
    exp1 = sha_of(seq_bytes(1, 100 * MI))
    exp2 = sha_of(seq_bytes(30000000, 50 * MI))
    rc, out, err = write_file(m, cid, "f1", 1, 100 * MI)
    B["write_f1"] = {"rc": rc, "err": err[:200]}
    h1 = {"expected": exp1, "pod": sha_pod(m, cid, "/data/f1"), "machine": sha_machine(m, f"{src}/f1")}
    B["hash_before"] = h1
    check("L1 f1 of 104,857,600 bytes: sha256 equal to the expected value in the pod and on the machine",
          h1["pod"] == exp1 and h1["machine"] == exp1, json.dumps(h1)[:300])

    def step(size_label, size_bytes, name, files):
        S = {"size": size_label}
        S["allocated_before"] = machine_disk()[m]["allocated"]
        t = time.monotonic()
        CL.deploy(app_loc(size_label))
        S["deploy_s"] = round(time.monotonic() - t, 2)
        seen = None
        series = []
        while time.monotonic() - t < 30:
            sb = CL.volumes.get(vid).size_bytes
            series.append([round(time.monotonic() - t, 2), sb])
            if sb == size_bytes:
                seen = round(time.monotonic() - t, 2)
                break
            time.sleep(0.2)
        S["size_seen_after_s"] = seen
        S["series"] = series[-5:]
        S["allocated_at_seen"] = machine_disk()[m]["allocated"]
        time.sleep(10)
        S["allocated_10s_later"] = machine_disk()[m]["allocated"]
        S["identity"] = identity(m, cid, LOC)
        S["containers_total"] = find_container(LOC)[1]
        S["vol"] = vol_state(vid)
        S["hashes"] = {f: {"expected": e, "pod": sha_pod(m, cid, f"/data/{f}"), "machine": sha_machine(m, f"{src}/{f}")} for f, e in files.items()}
        S["load"] = open("/proc/loadavg").read().split()[0]
        B["steps"][name] = S
        return S

    s2 = step("2Gi", 2 * GI, "2Gi", {"f1": exp1})
    ident_same = lambda S: (S["identity"]["container"], S["identity"]["started_at"], S["identity"]["restarts"], S["identity"]["generation"]) == \
        (base["container"], base["started_at"], base["restarts"], base["generation"]) and S["containers_total"] == 1
    check("L2 deploy 2Gi: volumes.get reports 2Gi within 5.0 s of the start of the deploy call",
          s2["size_seen_after_s"] is not None and s2["size_seen_after_s"] <= 5.0, f"{s2['size_seen_after_s']} s (deploy call {s2['deploy_s']} s) load={s2['load']}")
    check("L2 deploy 2Gi: sha256 of f1, container id, StartedAt, restarts and generation unchanged",
          ident_same(s2) and all(h["pod"] == h["expected"] == h["machine"] for h in s2["hashes"].values()),
          f"{json.dumps(s2['hashes'])[:300]} {s2['identity']}")
    check("L2 deploy 2Gi: allocated disk of the machine grows by exactly 1 GiB (at the time of the size and 10 s later)",
          s2["allocated_at_seen"] - d0 == GI and s2["allocated_10s_later"] - d0 == GI,
          f"before={d0} at_seen={s2['allocated_at_seen']} later={s2['allocated_10s_later']} delta={s2['allocated_10s_later'] - d0}")
    rc, out, err = write_file(m, cid, "f2", 30000000, 50 * MI)
    B["write_f2"] = {"rc": rc, "err": err[:200]}
    s3 = step("3Gi", 3 * GI, "3Gi", {"f1": exp1, "f2": exp2})
    check("L3 deploy 3Gi: volumes.get reports 3Gi within 5.0 s of the start of the deploy call",
          s3["size_seen_after_s"] is not None and s3["size_seen_after_s"] <= 5.0, f"{s3['size_seen_after_s']} s (deploy call {s3['deploy_s']} s) load={s3['load']}")
    check("L3 deploy 3Gi: f1 and f2 keep their sha256 (pod and machine); container id and generation unchanged",
          ident_same(s3) and all(h["pod"] == h["expected"] == h["machine"] for h in s3["hashes"].values()),
          f"{json.dumps(s3['hashes'])[:400]}")
    check("L3 deploy 3Gi: allocated disk grows by exactly 1 GiB more, 2 GiB over the baseline",
          s3["allocated_10s_later"] - s2["allocated_10s_later"] == GI and s3["allocated_10s_later"] - d0 == 2 * GI,
          f"1Gi={d0} 2Gi={s2['allocated_10s_later']} 3Gi={s3['allocated_10s_later']}")
    s4 = step("3Gi", 3 * GI, "same-3Gi", {"f1": exp1, "f2": exp2})
    ev = volume_events(c0, app=LOC)
    B["events"] = ev
    check("L4 redeploy at 3Gi: allocated disk unchanged, volume unchanged; no volume.* event for the local app in any step",
          s4["allocated_10s_later"] == s3["allocated_10s_later"] and s4["vol"]["size_bytes"] == 3 * GI and not ev,
          f"allocated {s3['allocated_10s_later']}->{s4['allocated_10s_later']} events={[e['type'] for e in ev]}")
    save()


def main():
    global CL
    os.makedirs(OUT, exist_ok=True)
    guard("start")
    CL = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    token = CL.tokens.create(scope="infrastructure", expires_in="90m")
    infra = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=token.value)
    RAW["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "loadavg_start": open("/proc/loadavg").read().strip(),
                   "image": IMG, "c_free_start": c_free(), "up_start": uptime_s()}
    H = Handler(infra)
    H.start()
    CL.deploy(Job("cor315-vh", image=IMG, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")],
                  infrastructure=True, command=["sh", "-c", "printf '%s\\n' \"$NCA_EVENT\"; sleep 1"],
                  reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s", timeout="30s"))
    say("handler job deployed")
    try:
        for name, fn in (("A", lambda: part_a(H)), ("B", part_b)):
            try:
                fn()
            except SystemExit:
                raise
            except Exception:
                tb = traceback.format_exc()
                RAW["errors"].append({"part": name, "traceback": tb[-1500:]})
                check(f"part {name} ran to its end", False, tb[-400:])
            finally:
                try:
                    CL.apps.remove(EXT if name == "A" else LOC)
                except Exception as exc:
                    RAW["errors"].append({"remove": name, "error": repr(exc)[:200]})
                gone = wait_for(lambda: not [v for v in infra.volumes.list(app_id=EXT if name == "A" else LOC)], 120, 2)
                RAW[f"removed_{name}"] = bool(gone)
                save()
    finally:
        try:
            CL.jobs.remove("cor315-vh")
        except Exception as exc:
            RAW["errors"].append({"job remove": repr(exc)[:200]})
        time.sleep(2)
        H.stop.set()
        H.join(10)
        H.detach_all()
        try:
            CL.tokens.revoke(token.id)
        except Exception as exc:
            RAW["errors"].append({"token revoke": repr(exc)[:200]})
        RAW["devices_attached"] = H.attached_ever
        RAW["meta"].update(loadavg_end=open("/proc/loadavg").read().strip(), c_free_end=c_free())
        RAW["events"] = volume_events(0)
        RAW["checks"] = CHECKS
        save()
    bad = [c for c in CHECKS if not c["ok"]]
    say(f"{len(CHECKS) - len(bad)} of {len(CHECKS)} checks hold")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
