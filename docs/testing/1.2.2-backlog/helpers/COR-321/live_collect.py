#!/usr/bin/env python3
"""COR-321, live half: the same timeline as `cor321_collect.rs` on the Docker machines of `~/nca123/bin/live`,
and a shared volume without a size on an NFS export. Judges nothing: writes OUT_DIR/raw.jsonl in the format
`analyze.py` reads (meta, phase, sample, log, pods, handler, usage_api).

Usage: live_collect.py OUT_DIR
Needs: the cluster up (`live prepare`, `live enroll`), the NFS server container `$LIVE_PREFIX-nfs` (`nfs-up.sh` of
COR-089) unless COR321_NO_SHARED=1, PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX.
Environment: COR321_SETTLE_MS (default 5000): `usage_settle` of every machine, written into /etc/nca/config.json
before the run (one machine at a time, each restarted). The admin key is read by live.py and never printed.

Timeline (T0 = both slots of `c321` ready): see cor321_collect.rs; `shr` (shared volume, no size, `retain=False`,
one pod) is stopped with `c321` at T0 + 2h, started at T0 + 3h, and its volume leaves its declaration at T0 + 5h.
The handler of this script answers the volume operations of `shr` (infrastructure token): create makes
/export/<volume_id> in the NFS server, writes COR321_SHARED_MIB (default 100) MiB of zeros into it and measures it
with `du -sb` before it answers; delete removes the directory.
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
SHARED = os.environ.get("COR321_NO_SHARED") != "1"
SHARED_MIB = int(os.environ.get("COR321_SHARED_MIB", "100"))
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


# ── the handler of the shared volume ────────────────────────────────────────────────────────────
class Handler(threading.Thread):
    def __init__(self, infra):
        super().__init__(daemon=True)
        self.infra = infra
        self.stop = threading.Event()
        self.answered = set()
        self.bytes_made = {}

    def log(self, **kw):
        emit("handler", {"t": now_ms(), **kw})

    def nfsx(self, *cmd):
        return run(["docker", "exec", NFS_CTR, *cmd])

    def answer(self, row):
        rid, vid = row.request_id, row.id
        if row.state in ("creating", "attaching"):
            d = f"/export/{vid}"
            self.nfsx("mkdir", "-p", d)
            self.nfsx("chmod", "0755", d)
            self.nfsx("dd", "if=/dev/zero", f"of={d}/data.bin", "bs=1M", f"count={SHARED_MIB}", "conv=fsync")
            rc, out, err = self.nfsx("du", "-sb", d)
            self.bytes_made[vid] = int(out.split()[0]) if out.split() else None
            self.log(op=row.state, request_id=rid, volume=vid, app=row.app_id, du_sb=self.bytes_made[vid], before_done=True)
            self.infra.volumes.done(rid, external_id=f"cor321-{vid}", nfs=f"{NFS_IP}:/{vid}")
            self.log(op=row.state, request_id=rid, volume=vid, answered=True)
        elif row.state == "deleting":
            rc, out, err = self.nfsx("du", "-sb", f"/export/{vid}")
            self.log(op="delete", request_id=rid, volume=vid, du_sb=int(out.split()[0]) if out.split() else None, before_done=True)
            self.nfsx("rm", "-rf", f"/export/{vid}")
            self.infra.volumes.done(rid)
            self.log(op="delete", request_id=rid, volume=vid, answered=True)
        else:  # detach, attach, resize: nothing to prepare
            self.infra.volumes.done(rid)
            self.log(op=row.state, request_id=rid, volume=vid, answered=True)

    def run(self):
        while not self.stop.is_set():
            try:
                for row in self.infra.volumes.list():
                    if row.app_id != "shr" or row.request_id in self.answered:
                        continue
                    if row.state in ("creating", "attaching", "detaching", "deleting", "resizing"):
                        self.answered.add(row.request_id)
                        self.answer(row)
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
        emit("log", {"idx": row["idx"], "at": normal["at"], "type": cmd.get("type"), "ops": ops, "cmd": cmd if small else None})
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
            CL.deploy(app(name, 1, volumes={"/data": local("data", "512Mi")}, stop="500ms"))
            phase(f"deploy {name}")
            live.wait_until(f"{name} placed", lambda: sql_scalar("m1", "state.db", f"SELECT COUNT(*) FROM volume_home WHERE scope='{name}'") > 0, 60, every=0.05)
            phase(f"{name} placed seen")
            time.sleep((0.3 if name == "short3" else 0.0) * S / 1000.0)
            CL.apps.remove(name); phase(f"remove {name}")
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


def main():
    emit("meta", {"settle_ms": S, "hour_ms": int(HOUR * 1000), "started": now_ms(), "prefix": live.PREFIX,
                  "nca_bin": os.environ.get("NCA_BIN", ""), "loadavg_start": open("/proc/loadavg").read().strip(),
                  "shared": SHARED, "shared_mib": SHARED_MIB})
    set_settle()
    CL = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    sampler = Sampler("m1")
    sampler.start()
    handler = None
    try:
        if SHARED:
            token = CL.tokens.create(scope="infrastructure", expires_in="90m")
            infra = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=token.value)
            handler = Handler(infra)
            handler.start()
            job = Job("cor321-vh", image=FIX, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")],
                      infrastructure=True, command=["sh", "-c", "sleep 1"], reserved_cpu=0.05, reserved_memory="16Mi",
                      stop_timeout="1s", timeout="30s")
            CL.deploy(job)
            phase("handler job deployed")
        decls = [app("c321", 2, volumes={"/data": local("data", "10Gi"), "/scratch": Volume("scratch", type="ephemeral", size="1Gi")}),
                 app("eph", 1, volumes={"/scratch": Volume("scratch", type="ephemeral", size="1Gi")}),
                 app("pend", 1, volumes={"/data": local("data", "1Gi")}),
                 app("unplaced", 1, requires={"gpu": "yes"}, volumes={"/data": local("data", "1Gi")})]
        if SHARED:
            decls.append(app("shr", 1, volumes={"/data": Volume("sh", type="shared", retain=False)}))
        CL.deploy(*decls)
        phase("deploy c321 eph pend unplaced shr")
        time.sleep(10)
        pods_of(CL, ["c321", "eph", "pend", "unplaced", "shr"], "10 s after the first deploy")
        want = lambda: ready_count(CL, "c321") == 2 and ready_count(CL, "pend") == 1 and ready_count(CL, "eph") == 1 \
            and (not SHARED or ready_count(CL, "shr") == 1)  # noqa: E731
        live.wait_until("c321 2 ready, pend, eph, shr", want, 240, every=1)
        t0 = time.monotonic()
        phase("T0")
        pods_of(CL, ["c321", "eph", "pend", "unplaced", "shr"], "T0")
        # directory birth time of the slots of c321 (the moment the directory was made), for the other reading
        for m in ("m1", "m2", "m3", "m4"):
            rc, out, err = run(["docker", "exec", live.container(m), "sh", "-c",
                                "find /var/lib/nca/volumes/c321 -mindepth 3 -maxdepth 3 -exec stat -c '%n %W %w' {} + 2>/dev/null"])
            if out.strip():
                emit("dirs", {"machine": m, "t": now_ms(), "stat": out.strip().splitlines()})

        sleep_until(t0 + HOUR)
        CL.apps.stop("pend"); phase("stop pend")
        CL.deploy(app("pend", 1, requires={"gpu": "yes"}, volumes={"/data": local("data", "1Gi")})); phase("redeploy pend requires gpu")
        CL.apps.start("pend"); phase("start pend")
        time.sleep(3)
        pods_of(CL, ["pend"], "pend pending")

        sleep_until(t0 + 2 * HOUR)
        CL.apps.stop("c321"); phase("stop c321")
        if SHARED:
            CL.apps.stop("shr"); phase("stop shr")
        time.sleep(3)
        pods_of(CL, ["c321", "shr"], "c321 stopped")

        sleep_until(t0 + 3 * HOUR)
        CL.deploy(app("c321", 1, volumes={"/data": local("data", "10Gi"), "/scratch": Volume("scratch", type="ephemeral", size="1Gi")}))
        phase("redeploy c321 scale 1")
        CL.apps.start("c321"); phase("start c321")
        if SHARED:
            CL.apps.start("shr"); phase("start shr")
        CL.apps.remove("pend"); phase("remove pend")
        time.sleep(3)
        pods_of(CL, ["c321", "shr"], "c321 scale 1")

        sleep_until(t0 + 5 * HOUR)
        CL.deploy(app("c321", 1, volumes={"/scratch": Volume("scratch", type="ephemeral", size="1Gi")}))
        phase("redeploy c321 without data")
        if SHARED:
            CL.deploy(app("shr", 1))
            phase("redeploy shr without its volume")
        live.wait_until("c321 volumes cleaned", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM local_disk WHERE app='c321'") == 0
                        and sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='c321'") == 0, 180, every=0.5)
        phase("c321 cleaned seen")
        if SHARED:
            live.wait_until("shr volume gone", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_v2 WHERE app='shr'") == 0, 180, every=0.5)
            phase("shr volume gone seen")

        # `short`: created right after a RecordUsage entry, removed as soon as it is placed
        last = sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days")
        live.wait_until("a usage entry", lambda: sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days") > last, 60, every=0.05)
        phase("tick seen before short")
        CL.deploy(app("short", 1, volumes={"/data": local("data", "512Mi")}))
        phase("deploy short")
        live.wait_until("short placed", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='short'") > 0, 60, every=0.05)
        phase("short placed seen")
        CL.apps.remove("short"); phase("remove short")
        live.wait_until("short cleaned", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM local_disk WHERE app='short'") == 0
                        and sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='short'") == 0, 120, every=0.2)
        phase("short cleaned seen")

        # `short2`: as `short`, but removed 0.6 settle periods after it is placed (it lives longer than the cleanup takes)
        last = sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days")
        live.wait_until("a usage entry", lambda: sql_scalar("m1", "state.db", "SELECT MAX(updated_at_ms) FROM usage_days") > last, 60, every=0.05)
        phase("tick seen before short2")
        CL.deploy(app("short2", 1, volumes={"/data": local("data", "512Mi")}))
        phase("deploy short2")
        live.wait_until("short2 placed", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='short2'") > 0, 60, every=0.05)
        phase("short2 placed seen")
        time.sleep(0.6 * S / 1000.0)
        CL.apps.remove("short2"); phase("remove short2")
        live.wait_until("short2 cleaned", lambda: sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM local_disk WHERE app='short2'") == 0
                        and sql_scalar("m1", "state.db", "SELECT COUNT(*) FROM volume_home WHERE scope='short2'") == 0, 120, every=0.2)
        phase("short2 cleaned seen")

        sleep_until(max(t0 + 6 * HOUR, time.monotonic() + 4 * S / 1000.0))
        phase("end of watch")
        pods_of(CL, ["c321", "eph", "unplaced", "shr"], "end")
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
    else:
        main()
