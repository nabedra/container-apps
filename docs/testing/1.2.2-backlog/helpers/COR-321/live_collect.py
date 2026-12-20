#!/usr/bin/env python3
"""COR-321, live half: the same timeline as `cor321_collect.rs` on the Docker machines of `~/nca123/bin/live`.
Judges nothing: writes OUT_DIR/raw.jsonl in the format `analyze.py` reads (meta, phase, sample, log, pods,
handler, usage_api).

Usage: live_collect.py OUT_DIR [--shared | --short-only | --log-only]
Needs: the cluster up (`live prepare`, `live enroll`, `nfs-up.sh` of COR-089: the NFS server container
`$LIVE_PREFIX-nfs`, and e2fsprogs on the machines for the loop devices), PYTHONPATH=<clone>/sdk/python/src,
LIVE_PREFIX, LIVE_SUBNET_PREFIX.
Environment: COR321_SETTLE_MS (default 5000): `usage_settle` of every machine, written into /etc/nca/config.json
before the run (one machine at a time, each restarted). The admin key is read by live.py and never printed.

Two runs, on two fresh clusters (the shared volume is measured about every 10 s, an interval that does not
scale with `usage_settle`, so it is run at a settle of 30 s):

- default, 5 s settle (hour = 12 settle periods = 60 s; T0 = both slots of `c321`, `pend`, `eph` and `hper`
  ready): the timeline of `cor321_collect.rs` plus `hper`, an app with a persistent volume (128 MiB,
  `retain=False`) that a handler makes: it is stopped with `c321` at T0 + 2h, started at T0 + 3h and its volume
  leaves its declaration at T0 + 5h. The handler of this script answers the volume operations of `hper`
  (infrastructure token): a 128 MiB ext4 image attached as a loop device on the machine the cluster names.
- `--shared`, 30 s settle (hour = 360 s): only `shr`, a shared volume without a size (`retain=False`, one pod),
  stopped at T0 + 2h, started at T0 + 3h, its volume leaving the declaration at T0 + 5h. The handler answers
  its operations: create makes /export/<volume_id> in the NFS server, writes COR321_SHARED_MIB (default 100)
  MiB of zeros into it and measures it with `du -sb` before it answers; delete removes the directory, then
  answers (the order of `plans/1.1.0/cluster/app/volumes.md`).
"""
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Job, Volume  # noqa: E402

OUT = sys.argv[1]
S = int(os.environ.get("COR321_SETTLE_MS", "5000"))
HOUR = 12 * S / 1000.0
SHARED_MIB = int(os.environ.get("COR321_SHARED_MIB", "100"))
SHARED_SRC = os.environ.get("COR321_SHARED_SRC", "/dev/zero")  # the 3 GiB run: /dev/urandom (incompressible)
FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
NFS_CTR = f"{live.PREFIX}-nfs"
NFS_IP = f"{live.SUBNET}.40"
os.makedirs(OUT, exist_ok=True)
# --log-only: append the log of m1 to an existing raw.jsonl (the log can be read again at any time)
RAW = open(os.path.join(OUT, "raw.jsonl"), "a" if sys.argv[2:] == ["--log-only"] else "w")
LOCK = threading.Lock()
T0 = time.monotonic()


def now_ms():
    return int(time.time() * 1000)


def emit(kind, data):
    with LOCK:
        RAW.write(json.dumps({"kind": kind, "data": data}, sort_keys=True, default=str) + "\n")
        RAW.flush()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def phase(name, **extra):
    emit("phase", {"name": name, "t": now_ms(), **extra})
    say(name)


def run(argv, timeout=120, input=None):
    r = subprocess.run(argv, capture_output=True, timeout=timeout, input=input)
    return r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace").strip()


# ── the scaled settle period ────────────────────────────────────────────────────────────────────
def machines_ok(via):
    items = live.cli(via, "machines")["items"]
    st = live.cli(via, "cluster", "status")
    return len(items) == 4 and all(m["state"] == "active" for m in items) and len(st["voter_ids"]) == 3


def set_settle():
    d = {"secs": S // 1000, "nanos": (S % 1000) * 1_000_000}
    for m in ["m3", "m4", "m2", "m1"]:
        cfg = json.loads(live.mx(m, "cat", "/etc/nca/config.json"))
        cfg["usage_settle"] = d
        live.mx(m, "sh", "-c", "cat > /etc/nca/config.json.new && mv /etc/nca/config.json.new /etc/nca/config.json",
                input=json.dumps(cfg))
        live.mx(m, "systemctl", "restart", "nca")
        via = "m2" if m == "m1" else "m1"
        time.sleep(3)
        live.wait_until(f"cluster whole after restarting {m}", lambda: machines_ok(via), 180, every=3)
        emit("config", {"machine": m, "usage_settle": d, "t": now_ms()})
    time.sleep(15)


# ── the sampler: state.db of m1, read in the machine ────────────────────────────────────────────
SQL = """SELECT json_object(
 'usage',(SELECT json_group_array(json_array(day,resource_id,machine_id,labels,disk_mib_ms,updated_at_ms)) FROM (SELECT * FROM usage_days WHERE kind='volume' ORDER BY day,resource_id,machine_id,labels)),
 'app_disk',(SELECT json_array(COALESCE(SUM(disk_mib_ms),0)) FROM usage_days WHERE kind!='volume'),
 'home',(SELECT json_group_array(json_array(instance,scope,volume,machine)) FROM (SELECT * FROM volume_home ORDER BY instance)),
 'disk',(SELECT json_group_array(json_array(volume_id,instance,app,name,machine,removed_at,deleting)) FROM (SELECT * FROM local_disk ORDER BY volume_id)),
 'alloc',(SELECT json_group_array(json_array(instance,machine)) FROM (SELECT * FROM allocation ORDER BY instance,machine)),
 'v2',(SELECT json_group_array(json_array(volume_id,app,name,slot,type,state,machine,pending_op,size_bytes)) FROM (SELECT * FROM volume_v2 ORDER BY volume_id)),
 'bytes',(SELECT json_group_array(json_array(volume_id,bytes,measured_ms,machine)) FROM (SELECT * FROM usage_volume_bytes ORDER BY volume_id)),
 'ops',(SELECT json_group_array(json_array(request_id,volume_id,op,current)) FROM (SELECT * FROM volume_operation ORDER BY request_id)));"""
SQL = " ".join(SQL.split())


class Sampler(threading.Thread):
    def __init__(self, machine):
        super().__init__(daemon=True)
        self.machine = machine
        self.proc = None
        self.stop_flag = False

    def run(self):
        loop = f'while :; do sqlite3 -readonly /var/lib/nca/state.db "{SQL}"; sleep 0.1; done'
        self.proc = subprocess.Popen(["docker", "exec", live.container(self.machine), "sh", "-c", loop],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        last = None
        for line in self.proc.stdout:
            t = now_ms()
            if self.stop_flag:
                break
            try:
                snap = json.loads(line)
            except ValueError:
                continue
            # a subquery loses the JSON subtype: the values arrive as text
            for k in ("usage", "home", "disk", "alloc", "v2", "bytes", "ops", "app_disk"):
                v = snap.get(k)
                snap[k] = json.loads(v) if isinstance(v, str) else (v or [])
            snap["app_disk"] = [snap["app_disk"]]  # rows of one column, as the in-process sampler writes it
            if snap != last:
                emit("sample", {**snap, "t": t})
                last = snap

    def finish(self):
        self.stop_flag = True
        if self.proc:
            self.proc.kill()


# ── the handler of the shared volume (NFS directory) and of the persistent volume (loop device) ─
class Handler(threading.Thread):
    """Answers the volume operations of the apps in `apps`, in the order the plan documents
    (`plans/1.1.0/cluster/app/volumes.md`, volume.delete: "Delete it, then volumes.deleted"): the
    export or image is removed first and the answer follows at once. A row is acted on only when the
    cluster has issued its request id: the first attempt's handler acted on a `deleting` row that had
    no request yet, removed the export, and its answer then waited 16.6 s for the request."""

    def __init__(self, infra, apps):
        super().__init__(daemon=True)
        self.infra = infra
        self.apps = set(apps)
        self.stop = threading.Event()
        self.answered = set()
        self.device = {}  # persistent: volume id -> (machine, image path, loop device)

    def log(self, **kw):
        emit("handler", {"t": now_ms(), **kw})

    def nfsx(self, *cmd, timeout=120):
        return run(["docker", "exec", NFS_CTR, *cmd], timeout=timeout)

    def block_device(self, vid, machine):
        if vid in self.device:
            return self.device[vid][2]
        img = f"/var/lib/nca/cor321-{vid}.img"
        rc, out, err = run(["docker", "exec", live.container(machine), "sh", "-ec",
                            f"test -f {img} || (truncate -s 128M {img} && mkfs.ext4 -q -F -L cor321 {img}); losetup --find --show {img}"])
        node = out.strip()
        if rc or not node.startswith("/dev/loop"):
            raise RuntimeError(f"loop device on {machine}: rc {rc} {err} {node}")
        self.device[vid] = (machine, img, node)
        return node

    def answer(self, row):
        rid, vid = row.request_id, row.id
        m = f"m{int(row.machine_id)}" if row.machine_id else None
        if row.state in ("creating", "attaching") and row.type == "shared":
            d = f"/export/{vid}"
            self.nfsx("mkdir", "-p", d)
            self.nfsx("chmod", "0755", d)
            dd_t0 = now_ms()
            self.nfsx("dd", f"if={SHARED_SRC}", f"of={d}/data.bin", "bs=1M", f"count={SHARED_MIB}", "conv=fsync", timeout=900)
            dd_ms = now_ms() - dd_t0
            rc, out, err = self.nfsx("du", "-sb", d)
            du = int(out.split()[0]) if out.split() else None
            self.log(op=row.state, request_id=rid, volume=vid, app=row.app_id, type="shared", du_sb=du, before_done=True, dd_src=SHARED_SRC, dd_ms=dd_ms)
            self.infra.volumes.done(rid, external_id=f"cor321-{vid}", nfs=f"{NFS_IP}:/{vid}")
            self.log(op=row.state, request_id=rid, volume=vid, answered=True)
        elif row.state in ("creating", "attaching"):
            node = self.block_device(vid, m)
            self.log(op=row.state, request_id=rid, volume=vid, app=row.app_id, type=row.type, machine=m, device=node, before_done=True)
            self.infra.volumes.done(rid, external_id=f"cor321-{vid}", device=node)
            self.log(op=row.state, request_id=rid, volume=vid, answered=True)
        elif row.state == "detaching":
            if vid in self.device:
                machine, img, node = self.device.pop(vid)
                run(["docker", "exec", live.container(machine), "losetup", "-d", node])
                self.device[vid] = (machine, img, None)  # the image stays until the volume is deleted
            self.infra.volumes.done(rid)
            self.log(op="detach", request_id=rid, volume=vid, answered=True)
        elif row.state == "deleting":
            if row.type == "shared":
                rc, out, err = self.nfsx("du", "-sb", f"/export/{vid}")
                self.log(op="delete", request_id=rid, volume=vid, type="shared", du_sb=int(out.split()[0]) if out.split() else None, before_done=True)
                self.nfsx("rm", "-rf", f"/export/{vid}")
            else:
                machine, img, node = self.device.pop(vid, (m, f"/var/lib/nca/cor321-{vid}.img", None))
                self.log(op="delete", request_id=rid, volume=vid, type=row.type, machine=machine, before_done=True)
                if machine:
                    run(["docker", "exec", live.container(machine), "rm", "-f", img])
            self.infra.volumes.done(rid)
            self.log(op="delete", request_id=rid, volume=vid, answered=True)
        else:  # resize: nothing to prepare
            self.infra.volumes.done(rid)
            self.log(op=row.state, request_id=rid, volume=vid, answered=True)

    def run(self):
        while not self.stop.is_set():
            try:
                for row in self.infra.volumes.list():
                    # no request id yet: the cluster has not asked for anything, nothing is done
                    if row.app_id not in self.apps or not row.request_id or row.request_id in self.answered:
                        continue
                    if row.state in ("creating", "attaching", "detaching", "deleting", "resizing"):
                        self.answered.add(row.request_id)
                        try:
                            self.answer(row)
                        except Exception:
                            self.answered.discard(row.request_id)  # the next round tries again
                            raise
            except Exception as exc:  # the next round retries what is still open
                self.log(error=repr(exc)[:300])
            time.sleep(0.2)


# ── the scenario ────────────────────────────────────────────────────────────────────────────────
LABELS = lambda tier: {"team": "cor321", "tier": tier}  # noqa: E731


def app(id, scale, requires=None, volumes=None, stop="2s"):
    return App(id, image=FIX, port=None, command=["sleep", "3600"], scale=scale, requires=requires or {},
               labels=LABELS(id), reserved_cpu=0.05, reserved_memory="16Mi", max_cpu=1, max_memory="256Mi",
               stop_timeout=stop, volumes=volumes or {})


def local(name, size):
    return Volume(name, type="local", size=size, retain=False)


def pods_of(CL, ids, tag):
    apps = {}
    for a in ids:
        try:
            apps[a] = [[p.id, p.state, p.machine_id] for p in CL.apps.pods(a)]
        except Exception as exc:
            apps[a] = repr(exc)[:100]
    emit("pods", {"tag": tag, "t": now_ms(), "apps": apps})
    return apps


def ready_count(CL, a):
    try:
        return sum(1 for p in CL.apps.pods(a) if p.state == "ready")
    except Exception:
        return 0


def sql_scalar(machine, db, sql):
    rc, out, err = run(["docker", "exec", live.container(machine), "sqlite3", "-readonly", f"/var/lib/nca/{db}", sql])
    try:
        return int(out.strip() or 0)
    except ValueError:
        return 0


def sleep_until(t):
    d = t - time.monotonic()
    if d > 0:
        time.sleep(d)


def dump_log():
    """The raft log of m1: every entry with its time, the commands of a batch listed."""
    rc, out, err = run(["docker", "exec", live.container("m1"), "sqlite3", "-readonly", "/var/lib/nca/raft.db",
                        "SELECT json_object('idx',idx,'entry',json(CAST(entry AS TEXT))) FROM log ORDER BY idx;"], timeout=300)
    n = 0
    for line in out.splitlines():
        row = json.loads(line)
        entry = json.loads(row["entry"]) if isinstance(row["entry"], str) else row["entry"]
        payload = entry.get("payload")
        normal = payload.get("Normal") if isinstance(payload, dict) else None  # "Blank" is a plain string
        if not normal:
            continue
        cmd = normal["command"]
        holds = [cmd] + list(cmd.get("commands") or [])
        ops = [{k: c.get(k) for k in ("type", "instance", "machine", "volume_id", "request_id", "id", "answer")} for c in holds]
        small = len(json.dumps(cmd)) < 700 and cmd.get("type") != "batch"
        # the volume measurements a usage report carries (`kind: "volume"` meters): the entry that records
        # the first measurement of a shared volume without a size is the start of its charge
        meas = [[m.get("resource_id"), m.get("measured_bytes"), m.get("settled_ms"), rep.get("machine"), rep.get("seq")]
                for c in holds if c.get("type") == "record_usage"
                for rep in (c.get("reports") or []) for m in (rep.get("meters") or [])
                if m.get("kind") == "volume" and m.get("measured_bytes") is not None]
        emit("log", {"idx": row["idx"], "at": normal["at"], "type": cmd.get("type"), "ops": ops, "meas": meas, "cmd": cmd if small else None})
        n += 1
    emit("log_done", {"entries": n, "rc": rc, "err": err[:200]})


def short_only():
    """`--short-only`: on a cluster that is up and has the scaled settle already, the case of a volume that lives
    less than one settle period but longer than its cleanup: `short3` is removed 0.3 settle periods after it is
    placed, with a stop_timeout of 500 ms, so that its whole life (placement to cleanup) is below one period."""
    emit("meta", {"settle_ms": S, "hour_ms": int(HOUR * 1000), "started": now_ms(), "prefix": live.PREFIX,
                  "nca_bin": os.environ.get("NCA_BIN", ""), "loadavg_start": open("/proc/loadavg").read().strip(),
                  "shared": False, "mode": "short-only"})
    CL = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    sampler = Sampler("m1")
    sampler.start()
    try:
        time.sleep(2)
        for name in ("short3", "short4"):
            last = sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days")
            live.wait_until("a usage entry", lambda: sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days") > last, 60, every=0.05)
            phase(f"tick seen before {name}")
            retry(CL.deploy, app(name, 1, volumes={"/data": local("data", "512Mi")}, stop="500ms"))
            phase(f"deploy {name}")
            live.wait_until(f"{name} placed", lambda: sql_scalar("m1", "state.db", f"SELECT COUNT(*) FROM volume_home WHERE scope='{name}'") > 0, 60, every=0.05)
            phase(f"{name} placed seen")
            time.sleep((0.3 if name == "short3" else 0.0) * S / 1000.0)
            remove_app(CL, name); phase(f"remove {name}")
            live.wait_until(f"{name} cleaned", lambda: sql_scalar("m1", "state.db", f"SELECT COUNT(*) FROM local_disk WHERE app='{name}'") == 0
                            and sql_scalar("m1", "state.db", f"SELECT COUNT(*) FROM volume_home WHERE scope='{name}'") == 0, 120, every=0.2)
            phase(f"{name} cleaned seen")
        time.sleep(4 * S / 1000.0)
        phase("end of watch")
    finally:
        sampler.finish()
        dump_log()
        emit("end", {"loadavg_end": open("/proc/loadavg").read().strip(), "t": now_ms()})
        RAW.close()


def retry(fn, *args, **kw):
    """A call of the harness is repeated when the cluster answers an error (a forwarded proposal that timed out
    on a loaded host); every failed try is written down. Used for idempotent calls only."""
    errors = []
    for _ in range(6):
        try:
            r = fn(*args, **kw)
            if errors:
                emit("retry", {"t": now_ms(), "errors": errors})
            return r
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc)[:300])
            time.sleep(1)
    emit("retry", {"t": now_ms(), "errors": errors, "gave_up": True})
    raise RuntimeError(f"gave up: {errors[-1]}")


def remove_app(CL, name):
    """DELETE of an app; a try that timed out may have committed, so a later `not found` is success."""
    errors = []
    for _ in range(6):
        try:
            CL.apps.remove(name)
            if errors:
                emit("retry", {"t": now_ms(), "errors": errors, "call": f"remove {name}"})
            return
        except Exception as exc:  # noqa: BLE001
            text = repr(exc)
            if errors and ("NotFound" in text or "not_found" in text or "404" in text):
                emit("retry", {"t": now_ms(), "errors": errors, "call": f"remove {name}", "gone_on_retry": text[:200]})
                return
            errors.append(text[:300])
            time.sleep(1)
    raise RuntimeError(f"remove {name}: {errors[-1]}")


def main(mode):
    """mode `persistent` (default): the local volumes and the persistent volume of a handler, at the scaled
    settle (5 s). mode `shared`: only the shared volume without a size, at COR321_SETTLE_MS (30 s or more)."""
    shared_mode = mode == "shared"
    emit("meta", {"settle_ms": S, "hour_ms": int(HOUR * 1000), "started": now_ms(), "prefix": live.PREFIX,
                  "nca_bin": os.environ.get("NCA_BIN", ""), "loadavg_start": open("/proc/loadavg").read().strip(),
                  "mode": mode, "shared": shared_mode, "shared_mib": SHARED_MIB})
    set_settle()
    CL = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    sampler = Sampler("m1")
    sampler.start()
    handler = None
    try:
        handled = ["shr"] if shared_mode else ["hper"]
        token = CL.tokens.create(scope="infrastructure", expires_in="150m")
        infra = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=token.value)
        handler = Handler(infra, handled)
        handler.start()
        job = Job("cor321-vh", image=FIX, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")],
                  infrastructure=True, command=["sh", "-c", "sleep 1"], reserved_cpu=0.05, reserved_memory="16Mi",
                  stop_timeout="1s", timeout="30s")
        retry(CL.deploy, job)
        phase("handler job deployed")
        hper = lambda: app("hper", 1, volumes={"/data": Volume("per", type="persistent", size="128Mi", retain=False)})  # noqa: E731
        if shared_mode:
            decls = [app("shr", 1, volumes={"/data": Volume("sh", type="shared", retain=False)})]
            watch = ["shr"]
        else:
            decls = [app("c321", 2, volumes={"/data": local("data", "10Gi"), "/scratch": Volume("scratch", type="ephemeral", size="1Gi")}),
                     app("eph", 1, volumes={"/scratch": Volume("scratch", type="ephemeral", size="1Gi")}),
                     app("pend", 1, volumes={"/data": local("data", "1Gi")}),
                     app("unplaced", 1, requires={"gpu": "yes"}, volumes={"/data": local("data", "1Gi")}),
                     hper()]
            watch = ["c321", "eph", "pend", "unplaced", "hper"]
        retry(CL.deploy, *decls)
        phase("deploy " + " ".join(watch))
        time.sleep(10)
        pods_of(CL, watch, "10 s after the first deploy")
        if shared_mode:
            want = lambda: ready_count(CL, "shr") == 1  # noqa: E731
        else:
            want = lambda: ready_count(CL, "c321") == 2 and ready_count(CL, "pend") == 1 and ready_count(CL, "eph") == 1 \
                and ready_count(CL, "hper") == 1  # noqa: E731
        live.wait_until("apps ready", want, 300, every=1)
        t0 = time.monotonic()
        phase("T0")
        pods_of(CL, watch, "T0")
        if not shared_mode:
            # directory birth time of the slots of c321 (the moment the directory was made), for the other reading
            for m in ("m1", "m2", "m3", "m4"):
                rc, out, err = run(["docker", "exec", live.container(m), "sh", "-c",
                                    "find /var/lib/nca/volumes/c321 -mindepth 3 -maxdepth 3 -exec stat -c '%n %W %w' {} + 2>/dev/null"])
                if out.strip():
                    emit("dirs", {"machine": m, "t": now_ms(), "stat": out.strip().splitlines()})

        if not shared_mode:
            sleep_until(t0 + HOUR)
            retry(CL.apps.stop, "pend"); phase("stop pend")
            retry(CL.deploy, app("pend", 1, requires={"gpu": "yes"}, volumes={"/data": local("data", "1Gi")})); phase("redeploy pend requires gpu")
            retry(CL.apps.start, "pend"); phase("start pend")
            time.sleep(3)
            pods_of(CL, ["pend"], "pend pending")

        sleep_until(t0 + 2 * HOUR)
        if shared_mode:
            retry(CL.apps.stop, "shr"); phase("stop shr")
        else:
            retry(CL.apps.stop, "c321"); phase("stop c321")
            retry(CL.apps.stop, "hper"); phase("stop hper")
        time.sleep(3)
        pods_of(CL, watch, "stopped")

        sleep_until(t0 + 3 * HOUR)
        if shared_mode:
            retry(CL.apps.start, "shr"); phase("start shr")
        else:
            retry(CL.deploy, app("c321", 1, volumes={"/data": local("data", "10Gi"), "/scratch": Volume("scratch", type="ephemeral", size="1Gi")}))
            phase("redeploy c321 scale 1")
            retry(CL.apps.start, "c321"); phase("start c321")
            retry(CL.apps.start, "hper"); phase("start hper")
            remove_app(CL, "pend"); phase("remove pend")
        time.sleep(3)
        pods_of(CL, watch, "restarted")

        sleep_until(t0 + 5 * HOUR)
        if shared_mode:
            retry(CL.deploy, app("shr", 1))
            phase("redeploy shr without its volume")
            live.wait_until("shr volume gone", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_v2 WHERE app='shr'") == 0, 300, every=0.5)
            phase("shr volume gone seen")
        else:
            retry(CL.deploy, app("c321", 1, volumes={"/scratch": Volume("scratch", type="ephemeral", size="1Gi")}))
            phase("redeploy c321 without data")
            retry(CL.deploy, app("hper", 1))
            phase("redeploy hper without its volume")
            live.wait_until("c321 volumes cleaned", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM local_disk WHERE app='c321'") == 0
                            and sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='c321'") == 0, 180, every=0.5)
            phase("c321 cleaned seen")
            live.wait_until("hper volume gone", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_v2 WHERE app='hper'") == 0, 300, every=0.5)
            phase("hper volume gone seen")

            # `short`: created right after a RecordUsage entry, removed as soon as it is placed
            last = sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days")
            live.wait_until("a usage entry", lambda: sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days") > last, 60, every=0.05)
            phase("tick seen before short")
            retry(CL.deploy, app("short", 1, volumes={"/data": local("data", "512Mi")}))
            phase("deploy short")
            live.wait_until("short placed", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='short'") > 0, 60, every=0.05)
            phase("short placed seen")
            remove_app(CL, "short"); phase("remove short")
            live.wait_until("short cleaned", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM local_disk WHERE app='short'") == 0
                            and sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='short'") == 0, 120, every=0.2)
            phase("short cleaned seen")

            # `short2`: as `short`, but removed 0.6 settle periods after it is placed (it lives longer than the cleanup takes)
            last = sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days")
            live.wait_until("a usage entry", lambda: sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days") > last, 60, every=0.05)
            phase("tick seen before short2")
            retry(CL.deploy, app("short2", 1, volumes={"/data": local("data", "512Mi")}))
            phase("deploy short2")
            live.wait_until("short2 placed", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='short2'") > 0, 60, every=0.05)
            phase("short2 placed seen")
            time.sleep(0.6 * S / 1000.0)
            remove_app(CL, "short2"); phase("remove short2")
            live.wait_until("short2 cleaned", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM local_disk WHERE app='short2'") == 0
                            and sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='short2'") == 0, 120, every=0.2)
            phase("short2 cleaned seen")

        sleep_until(max(t0 + 6 * HOUR, time.monotonic() + 4 * S / 1000.0))
        phase("end of watch")
        pods_of(CL, [a for a in watch if a not in ("pend",)], "end")
        import datetime
        today = datetime.datetime.now(datetime.timezone.utc).date()
        a, b = (today - datetime.timedelta(days=1)).isoformat(), (today + datetime.timedelta(days=1)).isoformat()
        for group in ("kind,volume,machine_id", "kind,volume,label:team,label:tier", "kind,app_id"):
            try:
                emit("usage_api", {"group_by": group, "t": now_ms(), "response": live.cli("m1", "usage", "--start", a, "--end", b, "--group-by", group)})
            except Exception as exc:
                emit("usage_api", {"group_by": group, "t": now_ms(), "error": repr(exc)[:300]})
    finally:
        sampler.finish()
        if handler:
            handler.stop.set()
        dump_log()
        emit("end", {"loadavg_end": open("/proc/loadavg").read().strip(), "t": now_ms()})
        RAW.close()


if __name__ == "__main__":
    if sys.argv[2:] == ["--log-only"]:
        dump_log()
        RAW.close()
    elif sys.argv[2:] == ["--short-only"]:
        short_only()
    elif sys.argv[2:] == ["--shared"]:
        main("shared")
    else:
        main("persistent")
