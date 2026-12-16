#!/usr/bin/env python3
"""FT-017 on a live cluster of five machines (run.sh makes it): a full disk on a member stops nothing.

Topology: m1, m2, m3 controllers and voters; m4 and m5 members (workers). m4's /var/lib/nca is a 64 MiB ext4
filesystem on a loop device (up.sh). Docker's data directory on m4 is a different filesystem.

Expectations, fixed before the first run (an "ok" in a CHECK line means the expectation held):
  PRE   five machines, three voters; /var/lib/nca on m4 is its own ext4 mount of at most 64 MiB, /var/lib/docker is not on it;
        at least 3 "keeper" containers (stateless and one stateful, selector keeper=yes, never touched by a change) are
        running on m4 and ready on the controllers right before the fill.
  FULL  after every iteration of the filler, from the first one that reaches 0, the filesystem has 0 bytes available
        (it has no blocks reserved for root); a write by root at the start and at the end of the hold fails with ENOSPC;
        the daemon's journal on m4 holds write errors (the proof that it tried and could not write).
  KEEP  in every 5 s sample of `docker ps -a` and `docker inspect` on m4, each keeper is present, running, with the id and
        the start time it had before the fill; no die, kill, stop or destroy event names a keeper.
  EXIT  zero `die` events on m4 over the whole hold (all containers); the list of any is printed with its allocation.
  VIEW  every copy of local.db with its -wal and -shm taken out of m4 while full (6 moments and the one after healing) passes
        PRAGMA integrity_check, holds the view row (id 1) whose body is JSON with the same cursor as its column, and every
        endpoint row parses; the cursor never goes down from one copy to the next.
  RESTART  one `systemctl restart nca` on m4 on the full disk: the daemon answers again within 120 s with a new main PID,
        its in-memory view cursor right after the start equals the view cursor stored in local.db (read before the restart),
        and every container that ran before it runs after with the same id and the same start time, no create event.
  REACH the controllers list m4 as `active` in every sample (every 5 s over the hold, restart included); zero `machine.lost`
        events (and none of `machine.suspect`/`machine.unreachable` types) appear in the committed event log from the
        fill to the end of the hold.
  STARTS the record: every new start on m4 during the hold is reported `Failed`. Printed per start and per kind (no volume /
        ephemeral volume / local volume / secret), not judged any further.
  HEAL  after the space is freed, within 180 s the set of running containers on m4 equals the set of allocations the controllers
        place on m4, every pod of every declared app is ready, and no container of a removed app is left.

Environment: FT017_MODE=product|mutant (a label only), OUT (directory for the raw files).
"""

import collections
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "COR-068"))  # lib.py: SDK client, docker snapshots
import lib  # noqa: E402
from lib import live  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
MODE = os.environ.get("FT017_MODE", "product")
OUT = os.environ["OUT"]
W, OTHER = "m4", "m5"
WID, OID = "0000000000000004", "0000000000000005"
WC = live.container(W)
HOLD = 600.0            # seconds from the first sample at 0 bytes free
RESTART_AT = 270.0      # seconds after T0
HEAL_BOUND = 180.0
fails = []
T0 = None


def rel():
    return None if T0 is None else round(time.time() - T0, 1)


def check(_name, _ok, **data):
    if not _ok:
        fails.append(_name)
    lib.log("CHECK", {"check": _name, "ok": bool(_ok), **data})


def observe(_event, **data):
    lib.log(_event, {"rel": rel(), **data})


def mxw(*cmd, **kw):
    return live.mx(W, *cmd, **kw)


def sh_w(script, timeout=60, check=True):
    return lib.sh(W, script, timeout=timeout, check=check)


def local_status(machine=W):
    return json.loads(live.mx(machine, "nca", "--json", "status", timeout=30))["local"]


def mid(p):
    return (p.machine_id or "-")[-1]


# ---- the apps --------------------------------------------------------------------------------------------

IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
CMD = "mkdir -p /www; echo ok > /www/health; echo \"$MARK\" > /www/mark; httpd -f -p 8080 -h /www & wait $!"
KEEPERS = ["keep", "keepv"]


def app(app_id, scale=1, requires=None, env=None, volumes=None):
    from nabedra_container_apps import App
    kw = {}
    if volumes:
        kw["volumes"] = volumes
    return App(app_id, image=IMG, port=8080, health="/health", scale=scale, command=["sh", "-c", CMD],
               env={"MARK": app_id, **(env or {})}, requires=requires if requires is not None else {"churn": "on"},
               reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="3s", **kw)


def keepers():
    from nabedra_container_apps import Volume
    k = app("keep", scale=4, requires={"keeper": "yes"})
    kv = app("keepv", scale=1, requires={"keeper": "yes"}, volumes={"/data": Volume("data", type="local", size="8Mi")})
    return k, kv


# ---- what the daemon's data directory looks like ----------------------------------------------------------

def db_inspect(directory):
    """Open a copy of local.db (+ wal, shm) and check it."""
    r = {"files": {f: os.path.getsize(os.path.join(directory, f)) for f in sorted(os.listdir(directory))}}
    if "local.db" not in r["files"]:
        r["error"] = "no local.db in the copy"
        r["ok"] = False
        return r
    work = tempfile.mkdtemp(prefix="ft017-db-")
    try:
        for f in os.listdir(directory):
            shutil.copy(os.path.join(directory, f), os.path.join(work, f))
        con = sqlite3.connect(os.path.join(work, "local.db"))
        r["integrity"] = [x[0] for x in con.execute("PRAGMA integrity_check")]
        rows = con.execute("SELECT id, cursor, confirmed_at, body FROM view").fetchall()
        r["view_rows"] = len(rows)
        r["endpoint_rows"] = con.execute("SELECT count(*) FROM view_endpoint").fetchone()[0]
        bad_endpoints = 0
        for (body,) in con.execute("SELECT body FROM view_endpoint"):
            try:
                json.loads(body)
            except ValueError:
                bad_endpoints += 1
        r["bad_endpoint_rows"] = bad_endpoints
        if len(rows) == 1 and rows[0][0] == 1:
            vid, cursor, confirmed_at, body = rows[0]
            r["cursor"], r["confirmed_at"], r["body_bytes"] = cursor, confirmed_at, len(body)
            try:
                doc = json.loads(body)
                r["body_json"] = True
                r["body_cursor"] = doc.get("cursor")
                r["apps_in_view"] = len(doc.get("allocations", doc.get("apps", []))) if isinstance(doc, dict) else None
            except ValueError as e:
                r["body_json"] = False
                r["body_error"] = str(e)[:100]
        else:
            r["cursor"] = None
        r["ok"] = (r["integrity"] == ["ok"] and r["view_rows"] == 1 and r.get("body_json") is True
                   and r.get("body_cursor") == r.get("cursor") and bad_endpoints == 0)
        con.close()
    except Exception as e:  # a database that cannot be opened is a result
        r["error"] = f"{type(e).__name__}: {e}"[:200]
        r["ok"] = False
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return r


DB_COPIES = {}


def db_copy(tag):
    """Copy local.db, local.db-wal and local.db-shm out of m4 in one `cp`, and check the copy."""
    d = f"/tmp/ft017-db-{tag}"
    dst = os.path.join(OUT, "db", tag)
    shutil.rmtree(dst, ignore_errors=True)
    os.makedirs(dst, exist_ok=True)
    t = time.time()
    listing = sh_w(f"rm -rf {d}; mkdir -p {d}; cd /var/lib/nca && cp -p local.db local.db-wal local.db-shm {d}/ 2>&1; "
                   f"ls -l --time-style=+%s /var/lib/nca/local.db* 2>&1; ls -l {d}", check=False)
    # `docker cp` cannot read a tmpfs (/tmp of the machine is one): stream a tar through `docker exec`
    packed = subprocess.run(["docker", "exec", WC, "tar", "-C", d, "-cf", "-", "."], check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", dst], input=packed, check=True)
    r = db_inspect(dst)
    r.update(tag=tag, copied_at=round(t, 2), rel=rel(), listing=listing.strip().splitlines())
    DB_COPIES[tag] = r
    observe("DB_COPY", **{k: v for k, v in r.items() if k != "listing"})
    shutil.rmtree(dst, ignore_errors=True)  # the files are not kept (size); the checks are
    return r


def df_m4():
    out = sh_w("df -B1 --output=source,size,used,avail,target /var/lib/nca /var/lib/docker | tail -n +2; findmnt -o TARGET,SOURCE,FSTYPE,OPTIONS /var/lib/nca /var/lib/docker; "
               "ls -la --time-style=+%s /var/lib/nca", check=False)
    return out.strip().splitlines()


def docker_snapshot():
    """id -> (alloc, state, started_at, exit_code) of every container on m4."""
    out = sh_w("ids=$(docker ps -aq --no-trunc); [ -n \"$ids\" ] && docker inspect --format "
               "'{{.Id}}|{{index .Config.Labels \"nca.alloc\"}}|{{.State.Status}}|{{.State.StartedAt}}|{{.State.ExitCode}}' $ids", check=False)
    snap = {}
    for line in out.splitlines():
        p = line.split("|")
        if len(p) == 5:
            snap[p[0]] = {"alloc": p[1], "state": p[2], "started_at": p[3], "exit_code": p[4]}
    return snap


# ---- the observers ----------------------------------------------------------------------------------------

def start_observers():
    for name in ("sample.sh", "fill.sh"):
        with open(os.path.join(HERE, name), "rb") as f:
            subprocess.run(["docker", "exec", "-i", WC, "sh", "-c", f"cat > /tmp/ft017-{name}"], stdin=f, check=True)
    mxw("sh", "-c", "rm -f /tmp/ft017-stop /tmp/ft017-stop-sample")
    subprocess.run(["docker", "exec", "-d", WC, "sh", "-c",
                    "docker events --filter type=container --format '{{.TimeNano}}|{{.Action}}|{{.ID}}|{{index .Actor.Attributes \"nca.alloc\"}}|{{index .Actor.Attributes \"exitCode\"}}' > /tmp/ft017-events.tsv"],
                   check=True)
    subprocess.run(["docker", "exec", "-d", WC, "sh", "/tmp/ft017-sample.sh"], check=True)


def start_fill():
    subprocess.run(["docker", "exec", "-d", WC, "sh", "/tmp/ft017-fill.sh"], check=True)


class Watcher(threading.Thread):
    """Every 5 s: the controllers' view of the machines and of every declared app's pods, m4's and m5's own `nca status`."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path, self.stop_flag = path, threading.Event()
        self.apps = set()
        self.lock = threading.Lock()

    def declare(self, *ids):
        with self.lock:
            self.apps.update(ids)

    def undeclare(self, *ids):
        with self.lock:
            self.apps.difference_update(ids)

    def sample(self, c):
        row = {"t": round(time.time(), 2), "rel": rel()}
        try:
            row["machines"] = {m.id[-1]: [str(m.state), str(getattr(m, "last_seen", None))] for m in c.machines.list()}
        except Exception as e:
            row["machines_error"] = str(e)[:120]
        try:
            row["revision"] = c.status().revision
        except Exception as e:
            row["revision_error"] = str(e)[:120]
        with self.lock:
            apps = sorted(self.apps)
        pods = {}
        for a in apps:
            try:
                pods[a] = [[p.id, mid(p), p.generation, str(p.state), p.ready, p.message] for p in c.apps.pods(a)]
            except Exception as e:
                pods[a] = f"error: {str(e)[:80]}"
        row["pods"] = pods
        for m in (W, OTHER):
            try:
                ls = local_status(m)
                row[f"status_{m}"] = {"view_cursor": ls.get("view_cursor"), "view_age_ms": ls.get("view_age_ms")}
            except Exception as e:
                row[f"status_{m}"] = {"error": str(e)[:100]}
        return row

    def run(self):
        c = lib.cluster()
        with open(self.path, "w") as f:
            while not self.stop_flag.is_set():
                t = time.time()
                row = self.sample(c)
                row["took_s"] = round(time.time() - t, 2)
                f.write(json.dumps(row) + "\n")
                f.flush()
                self.stop_flag.wait(max(0.0, 5.0 - (time.time() - t)))


# ---- parsing the observers' files ------------------------------------------------------------------------

def parse_ps(text):
    """[(epoch, {id: dict})] from the sampler's file: the `I` lines (docker inspect)."""
    blocks = collections.OrderedDict()
    ps_rows = collections.OrderedDict()
    for line in text.splitlines():
        p = line.split("|")
        if len(p) >= 3 and p[1] == "I" and len(p) == 8:
            blocks.setdefault(float(p[0]), {})[p[2]] = {"alloc": p[3], "state": p[4], "started_at": p[5], "exit_code": p[6], "finished_at": p[7]}
        elif len(p) >= 3 and p[1] == "P":
            ps_rows.setdefault(float(p[0]), []).append(p[2:])
    return list(blocks.items()), ps_rows


def parse_events(text):
    out = []
    for line in text.splitlines():
        p = line.split("|")
        if len(p) >= 4 and p[0].isdigit():
            out.append({"t": int(p[0]) / 1e9, "action": p[1].split(":")[0], "id": p[2], "alloc": p[3], "exit": p[4] if len(p) > 4 else ""})
    return out


def free_summary(text, t0):
    rows = [l.split() for l in text.splitlines() if len(l.split()) == 3]
    rows = [(float(a), int(b), int(c)) for a, b, c in rows]
    first_zero = next((t for t, before, after in rows if after == 0), None)
    held = [r for r in rows if first_zero is not None and r[0] >= first_zero]
    return {
        "iterations": len(rows),
        "first_zero_epoch": first_zero,
        "iterations_from_first_zero": len(held),
        "iterations_where_free_before_gt0": sum(1 for r in held if r[1] > 0),
        "max_free_before": max((r[1] for r in held), default=None),
        "bytes_refilled": sum(r[1] for r in held if r[1] > 0),
        "iterations_where_free_after_gt0": sum(1 for r in held if r[2] > 0),
        "last_epoch": rows[-1][0] if rows else None,
        "largest_gap_s": round(max((b[0] - a[0] for a, b in zip(rows, rows[1:])), default=0), 2),
        "nonzero_before_events": [(round(r[0] - t0, 1), r[1]) for r in held if r[1] > 0][:40],
    }


def norm(msg):
    return re.sub(r"\d+", "N", msg)[:160]


def journal_summary(text):
    lines = text.splitlines()
    warn = [l for l in lines if re.search(r"\b(WARN|ERROR)\b", l)]
    full = [l for l in lines if re.search(r"(?i)disk is full|no space left|SQLITE_FULL|code: 13", l)]
    kinds = collections.Counter(norm(re.sub(r"^\S+ \S+ \S+: ", "", l)) for l in warn)
    return {"lines": len(lines), "warn_error_lines": len(warn), "disk_full_lines": len(full),
            "persisting_view_failed": sum(1 for l in lines if "persisting the view failed" in l),
            "cached_view_unreadable": sum(1 for l in lines if "cached view unreadable" in l or "do not match their digest" in l),
            "top_kinds": kinds.most_common(12), "first_full_lines": full[:6], "last_full_lines": full[-3:]}


# ---- the 20 changes ---------------------------------------------------------------------------------------

def make_changes(c, watcher):
    """(label, kind, function). Kinds: P no volume or secret, E ephemeral volume, L local volume, S secret, X not a start."""
    from nabedra_container_apps import Secret, Volume
    eph = lambda: {"/scratch": Volume("scratch", type="ephemeral")}  # noqa: E731
    loc = lambda: {"/data": Volume("data", type="local", size="8Mi")}  # noqa: E731
    sec = lambda n: {"PASS": Secret(n)}  # noqa: E731

    def deploy(a, *, decl=True):
        c.deploy(a)
        if decl:
            watcher.declare(a.id)

    def remove(a):
        c.apps.remove(a)

    ch = []
    ch.append(("01 deploy c-plain scale 1", "P", lambda: deploy(app("c-plain", 1))))
    ch.append(("02 deploy c-eph scale 1, ephemeral volume", "E", lambda: deploy(app("c-eph", 1, volumes=eph()))))
    ch.append(("03 deploy c-loc scale 1, local volume 8Mi", "L", lambda: deploy(app("c-loc", 1, volumes=loc()))))
    ch.append(("04 set secret ft017-s1", "X", lambda: c.secrets.set("ft017-s1", "value-one")))
    ch.append(("05 deploy c-sec scale 1, secret env", "S", lambda: deploy(app("c-sec", 1, env=sec("ft017-s1")))))
    ch.append(("06 scale c-plain 1 -> 3", "P", lambda: deploy(app("c-plain", 3))))
    ch.append(("07 set secret ft017-s1 again, new value", "X", lambda: c.secrets.set("ft017-s1", "value-two")))
    ch.append(("08 scale c-plain 3 -> 1", "X", lambda: deploy(app("c-plain", 1))))
    ch.append(("09 change env of c-plain (rollout)", "P", lambda: deploy(app("c-plain", 1, env={"V": "2"}))))
    ch.append(("10 deploy c-plain2 scale 2", "P", lambda: deploy(app("c-plain2", 2))))
    ch.append(("11 remove c-eph", "X", lambda: (remove("c-eph"), watcher.undeclare("c-eph"))))
    ch.append(("12 label m4 extra=1", "X", lambda: c.machines.label(WID, {"extra": "1"})))
    ch.append(("13 deploy c-eph2 scale 1, ephemeral volume", "E", lambda: deploy(app("c-eph2", 1, volumes=eph()))))
    ch.append(("14 scale c-plain2 2 -> 4", "P", lambda: deploy(app("c-plain2", 4))))
    ch.append(("15 label m5 churn=on", "X", lambda: c.machines.label(OID, {"churn": "on"})))
    ch.append(("16 deploy c-plain3 scale 3", "P", lambda: deploy(app("c-plain3", 3))))
    ch.append(("17 remove c-sec", "X", lambda: (remove("c-sec"), watcher.undeclare("c-sec"))))
    ch.append(("18 set secret ft017-s2", "X", lambda: c.secrets.set("ft017-s2", "value-three")))
    ch.append(("19 deploy c-sec2 scale 1, secret env", "S", lambda: deploy(app("c-sec2", 1, env=sec("ft017-s2")))))
    ch.append(("20 remove c-loc", "X", lambda: (remove("c-loc"), watcher.undeclare("c-loc"))))
    return ch


# at which second after T0 each change is applied; the restart sits between 10 and 11
def schedule():
    return [20 + 25 * i for i in range(10)] + [310 + 25 * i for i in range(10)]


# ---- main --------------------------------------------------------------------------------------------------

def main():
    global T0
    os.makedirs(OUT, exist_ok=True)
    c = lib.cluster()
    st = c.status()
    binary = subprocess.run(["sha256sum", os.environ.get("NCA_BIN_USED", "")], capture_output=True, text=True).stdout.split()[:1]
    observe("START", mode=MODE, load_start=lib.loadavg(), binary_sha256=binary, uptime=open("/proc/uptime").read().split()[0])
    cfg = lib.read_config(W)
    observe("CONFIG", machine_reconcile_interval=cfg.get("machine_reconcile_interval"), start_backoff_min=cfg.get("start_backoff_min"),
            start_backoff_max=cfg.get("start_backoff_max"), view_poll_timeout=cfg.get("view_poll_timeout"))
    check("PRE five machines, three voters", st.machine_count == 5 and len(st.voter_ids) == 3, machines=st.machine_count, voters=st.voter_ids)
    layout = df_m4()
    observe("LAYOUT_BEFORE", df=layout)
    nca_dev = [l for l in layout if l.rstrip().endswith("/var/lib/nca") and "loop" in l]
    docker_dev = [l for l in layout if l.rstrip().endswith("/var/lib/docker")]
    sizes = [int(l.split()[1]) for l in nca_dev]
    check("PRE /var/lib/nca on m4 is a loop-mounted filesystem of at most 64 MiB, /var/lib/docker another one",
          bool(nca_dev) and sizes and max(sizes) <= 64 * 1024 * 1024 and not any("loop" in l for l in docker_dev), nca=nca_dev[:1], docker=docker_dev[:1])

    # ---- deploy the keepers and the labels
    c.machines.label(WID, {"keeper": "yes", "churn": "on"})
    k, kv = keepers()
    t = time.time()
    c.deploy(k, kv).wait_ready(timeout="240s")
    observe("KEEPERS_DEPLOYED", seconds=round(time.time() - t, 1), load=lib.loadavg())
    watcher = Watcher(os.path.join(OUT, "timeline.jsonl"))
    watcher.declare(*KEEPERS)
    # the keepers must have been up for a while, and the view settled
    time.sleep(20)
    kp = {a: [p for p in c.apps.pods(a)] for a in KEEPERS}
    ready_on_m4 = [p for a in KEEPERS for p in kp[a] if p.ready and p.machine_id == WID]
    snap0 = docker_snapshot()
    keeper_ids = {i: v for i, v in snap0.items() if v["alloc"].split("/")[0] in KEEPERS}
    running_keepers = {i: v for i, v in keeper_ids.items() if v["state"] == "running"}
    check("PRE at least 3 keepers ready on m4 and running in docker ps right before the fill",
          len(ready_on_m4) >= 3 and len(running_keepers) >= 3 and len(running_keepers) == len(ready_on_m4),
          ready_on_controllers=[p.id for p in ready_on_m4], running_in_docker=sorted(v["alloc"] for v in running_keepers.values()),
          other_machines=[(a, p.id, p.machine_id) for a in KEEPERS for p in kp[a] if p.machine_id != WID])
    ls0 = local_status(W)
    db0 = db_copy("0-before-fill")
    if not db0["ok"]:  # a harness sanity stop: the copy of a healthy, not yet full local.db must read as whole
        observe("ABORT_BEFORE_FILL", reason="the copy of local.db before the fill is not whole", copy={k: v for k, v in db0.items() if k != "listing"})
        sys.exit(3)
    ev0 = lib.events_after(c, 0)
    cursor0 = ev0[-1]["id"] if ev0 else 0
    observe("BEFORE_FILL", status_m4=ls0, status_m5=local_status(OTHER), revision=c.status().revision, events_cursor=cursor0,
            containers={i[:12]: v for i, v in snap0.items()}, df=df_m4(), load=lib.loadavg())
    pid_before = sh_w("systemctl show nca -p MainPID --value").strip()

    # ---- observers, then the fill
    watcher.start()
    start_observers()
    time.sleep(12)  # at least two sampler blocks with a non-full disk
    start_fill()
    deadline = time.time() + 120
    while time.time() < deadline:
        tail = sh_w("tail -n 3 /tmp/ft017-free.tsv 2>/dev/null", check=False).split("\n")
        rows = [l.split() for l in tail if len(l.split()) == 3]
        if rows and all(int(r[2]) == 0 for r in rows) and len(rows) >= 3:
            break
        time.sleep(0.5)
    T0 = time.time()
    observe("T0_FULL", df=df_m4(), load=lib.loadavg())
    probe_start = sh_w("{ printf x > /var/lib/nca/ft017.probe; } 2>&1; echo rc=$?; rm -f /var/lib/nca/ft017.probe", check=False).strip()
    observe("PROBE_WRITE_START", output=probe_start)

    # ---- the changes, the DB copies, the restart
    changes = make_changes(c, watcher)
    times = schedule()
    change_log = []
    extra = [(60, "db", "1-early"), (150, "db", "2-mid"), (RESTART_AT, "restart", None), (450, "db", "3-late")]
    queue = sorted([(t_, "change", i) for i, t_ in enumerate(times)] + [(t_, k_, a_) for t_, k_, a_ in extra], key=lambda x: x[0])
    restart_info = {}
    for t_, kind, arg in queue:
        wait = T0 + t_ - time.time()
        if wait > 0:
            time.sleep(wait)
        late = round(time.time() - (T0 + t_), 1)
        if kind == "change":
            label, ckind, fn = changes[arg]
            started = time.time()
            try:
                fn()
                res = "ok"
            except Exception as e:  # the answer of the API is a result
                res = f"{type(e).__name__}: {e}"[:200]
            row = {"n": arg + 1, "label": label, "kind": ckind, "at_rel": round(started - T0, 1), "late_s": late, "took_s": round(time.time() - started, 2), "result": res}
            change_log.append(row)
            observe("CHANGE", **row)
        elif kind == "db":
            db_copy(arg)
        elif kind == "restart":
            restart_info = do_restart(c)
    remaining = T0 + HOLD - time.time()
    if remaining > 0:
        time.sleep(remaining)
    t_end = time.time()
    observe("HOLD_END", seconds=round(t_end - T0, 1), load=lib.loadavg())

    # ---- end of the hold: everything read while still full
    probe_end = sh_w("{ printf x > /var/lib/nca/ft017.probe; } 2>&1; echo rc=$?; rm -f /var/lib/nca/ft017.probe", check=False).strip()
    db_end = db_copy("4-end-of-hold")
    ls_end = local_status(W)
    snap_end = docker_snapshot()
    pods_end = {}
    for a in sorted(watcher.apps):
        try:
            pods_end[a] = [[p.id, mid(p), p.generation, str(p.state), p.ready, p.message] for p in c.apps.pods(a)]
        except Exception as e:
            pods_end[a] = f"error: {e}"[:100]
    declared_end = sorted(watcher.apps)
    events_all = lib.events_after(c, cursor0)
    journal = sh_w(f"journalctl -u nca --no-pager -o short-unix --since @{int(T0) - 2} --until @{int(t_end) + 1}", timeout=120, check=False)
    observe("END_OF_HOLD", probe_write=probe_end, status_m4=ls_end, df=df_m4(), pods=pods_end,
            event_types=dict(collections.Counter(e["type"] for e in events_all)), load=lib.loadavg())

    # ---- heal
    t_free = time.time()
    sh_w("touch /tmp/ft017-stop; sleep 1; rm -f /var/lib/nca/ft017.fill; sync", check=False)
    observe("FREED", df=df_m4())
    heal = wait_heal(c, declared_end, t_free)
    db_heal = db_copy("5-after-heal")
    watcher.stop_flag.set()
    watcher.join(timeout=30)

    # ---- collect the observers' files
    sh_w("touch /tmp/ft017-stop-sample; pkill -f 'docker [e]vents'; sleep 6", check=False)
    files = {}
    for name in ("ps.tsv", "events.tsv", "free.tsv"):
        src = {"ps.tsv": "/tmp/ft017-ps.tsv", "events.tsv": "/tmp/ft017-events.tsv", "free.tsv": "/tmp/ft017-free.tsv"}[name]
        files[name] = sh_w(f"cat {src}", timeout=120, check=False)
    for name, text in list(files.items()) + [("journal.txt", journal)]:
        with gzip.open(os.path.join(OUT, name + ".gz"), "wt") as f:
            f.write(text)
    judge(c, locals_=dict(T0=T0, t_end=t_end, cursor0=cursor0, change_log=change_log, restart_info=restart_info, keeper_ids=keeper_ids, snap0=snap0,
                          snap_end=snap_end, files=files, journal=journal, probe_start=probe_start, probe_end=probe_end, events_all=events_all,
                          pid_before=pid_before, db0=db0, db_end=db_end, db_heal=db_heal, heal=heal, declared_end=declared_end, pods_end=pods_end,
                          ls_end=ls_end, t_free=t_free))
    observe("END", fails=fails, load_end=lib.loadavg())
    return 1 if fails else 0


def do_restart(c):
    """One `systemctl restart nca` on m4 on the full disk. Returns what was read before and after."""
    info = {}
    info["pre_db"] = db_copy("p-before-restart")
    info["pre_status_m4"] = local_status(W)
    info["pre_status_m5"] = local_status(OTHER)
    info["pre_snapshot"] = docker_snapshot()
    info["pid_before"] = sh_w("systemctl show nca -p MainPID --value").strip()
    info["free_before"] = df_m4()
    t = time.time()
    info["restart_at_rel"] = round(t - T0, 1)
    out = subprocess.run(["docker", "exec", WC, "systemctl", "restart", "nca"], capture_output=True, text=True, timeout=180)
    info["systemctl_rc"] = out.returncode
    info["systemctl_stderr"] = out.stderr.strip()[:300]
    first_status = None
    status_trace = []
    while time.time() - t < 120:
        try:
            ls = local_status(W)
            first_status = ls
            status_trace.append((round(time.time() - t, 1), ls.get("view_cursor"), ls.get("view_age_ms")))
            break
        except Exception as e:
            status_trace.append((round(time.time() - t, 1), f"error: {str(e)[:60]}"))
            time.sleep(0.5)
    info["first_status"] = first_status
    info["answers_after_s"] = None if first_status is None else status_trace[-1][0]
    info["status_trace"] = status_trace[:8]
    info["pid_after"] = sh_w("systemctl show nca -p MainPID --value", check=False).strip()
    info["active"] = sh_w("systemctl is-active nca", check=False).strip()
    time.sleep(10)
    info["post_snapshot"] = docker_snapshot()
    info["status_10s_after"] = None
    try:
        info["status_10s_after"] = local_status(W)
    except Exception as e:
        info["status_10s_after"] = {"error": str(e)[:100]}
    info["post_db"] = db_copy("q-after-restart")
    info["free_after"] = df_m4()
    jl = sh_w(f"journalctl -u nca --no-pager -o short-unix --since @{int(t) - 1} | head -n 60", check=False, timeout=60)
    info["journal_first_lines"] = [l[:240] for l in jl.splitlines()[:40]]
    observe("RESTART", **{k: v for k, v in info.items() if k not in ("pre_snapshot", "post_snapshot")})
    return info


def wait_heal(c, declared, t_free):
    """After the space is freed: until m4 runs what the controllers place on it, or the bound."""
    trace = []
    deadline = t_free + HEAL_BOUND
    converged_at = None
    last = {}
    while time.time() < deadline:
        row = {"t": round(time.time() - t_free, 1)}
        try:
            snap = docker_snapshot()
            running = {v["alloc"] for v in snap.values() if v["state"] == "running" and v["alloc"]}
            placed, not_ready, apps_pods = set(), [], {}
            for a in declared:
                pods = c.apps.pods(a)
                apps_pods[a] = len(pods)
                for p in pods:
                    if not p.ready:
                        not_ready.append(p.id)
                    if p.machine_id == WID:
                        placed.add(f"{a}/main/{p.slot}")
            removed_left = sorted(x for x in running if x.split("/")[0] not in declared)
            cursor_m4 = local_status(W).get("view_cursor")
            cursor_m5 = local_status(OTHER).get("view_cursor")
            row.update(running=len(running), placed=len(placed), only_running=sorted(running - placed), only_placed=sorted(placed - running),
                       not_ready=not_ready[:6], removed_left=removed_left, cursor_m4=cursor_m4, cursor_m5=cursor_m5)
            if running == placed and not not_ready and not removed_left and cursor_m4 is not None and cursor_m5 is not None and cursor_m4 >= cursor_m5:
                converged_at = row["t"]
                last = row
                trace.append(row)
                break
            last = row
        except Exception as e:
            row["error"] = str(e)[:100]
        trace.append(row)
        time.sleep(2)
    observe("HEAL", converged_after_s=converged_at, last=last)
    return {"converged_after_s": converged_at, "trace_len": len(trace), "last": last, "first": trace[0] if trace else None}


# ---- the verdicts ------------------------------------------------------------------------------------------

def judge(c, locals_):
    L = locals_
    T0, t_end = L["T0"], L["t_end"]
    blocks, ps_rows = parse_ps(L["files"]["ps.tsv"])
    events = parse_events(L["files"]["events.tsv"])
    fs = free_summary(L["files"]["free.tsv"], T0)
    js = journal_summary(L["journal"])
    observe("FREE_SUMMARY", **fs)
    observe("JOURNAL_SUMMARY", **js)
    with open(os.path.join(OUT, "journal-warn.txt"), "w") as f:
        for line in L["journal"].splitlines():
            if re.search(r"\b(WARN|ERROR)\b", line) or "audit" in line:
                f.write(line[:400] + "\n")
    gzip.open(os.path.join(OUT, "journal-warn.txt.gz"), "wt").write(open(os.path.join(OUT, "journal-warn.txt")).read())
    os.remove(os.path.join(OUT, "journal-warn.txt"))

    # PRE/FULL
    check("FULL 0 bytes available after every iteration of the filler from the first one at 0, and the filler ran the whole hold",
          fs["first_zero_epoch"] is not None and fs["iterations_where_free_after_gt0"] == 0 and fs["last_epoch"] is not None and fs["last_epoch"] >= t_end - 1,
          **{k: v for k, v in fs.items() if k != "nonzero_before_events"})
    check("FULL a write by root fails with ENOSPC at the start and at the end of the hold",
          "No space left" in L["probe_start"] and "No space left" in L["probe_end"], start=L["probe_start"][:120], end=L["probe_end"][:120])
    check("FULL the daemon's journal holds write errors from the full disk", js["disk_full_lines"] >= 1, disk_full_lines=js["disk_full_lines"],
          persisting_view_failed=js["persisting_view_failed"])

    # KEEP
    keep_ids = set(L["keeper_ids"])
    start_of = {i: v["started_at"] for i, v in L["keeper_ids"].items()}
    in_hold = [(t_, b) for t_, b in blocks if T0 - 1 <= t_ <= t_end + 1]
    bad = []
    for t_, b in in_hold:
        for i in keep_ids:
            v = b.get(i)
            if v is None or v["state"] != "running" or v["started_at"] != start_of[i]:
                bad.append({"rel": round(t_ - T0, 1), "id": i[:12], "now": None if v is None else (v["state"], v["started_at"])})
    keeper_events = [e for e in events if e["id"] in keep_ids and e["action"] in ("die", "kill", "stop", "destroy")]
    gaps = [round(b[0] - a[0], 1) for a, b in zip(in_hold, in_hold[1:])]
    check("KEEP every keeper is in every 5 s sample, running, with its id and start time from before the fill; no die/kill/stop/destroy event of a keeper",
          len(keep_ids) >= 3 and not bad and not keeper_events and len(in_hold) >= 90,
          keepers=len(keep_ids), samples=len(in_hold), max_gap_s=max(gaps) if gaps else None, bad=bad[:5], keeper_events=keeper_events[:5])

    # EXIT
    during = [e for e in events if T0 <= e["t"] <= t_end + 1]
    deaths = [e for e in during if e["action"] == "die"]
    acts = collections.Counter(e["action"] for e in during)
    check("EXIT zero container die events on m4 over the hold", not deaths, die=[(round(e["t"] - T0, 1), e["alloc"], e["exit"]) for e in deaths][:20],
          docker_event_actions=dict(acts))

    # VIEW
    order = sorted(DB_COPIES.values(), key=lambda r: r["copied_at"])
    cursors = [r.get("cursor") for r in order]
    mono = all(a is not None and b is not None and b >= a for a, b in zip(cursors, cursors[1:])) and all(cur is not None for cur in cursors)
    full_copies = [r for r in order if r["tag"] not in ("0-before-fill", "5-after-heal")]
    check("VIEW every copy of local.db(+wal,+shm) taken while full passes integrity_check, holds the whole view row and its endpoint rows, cursor never goes down",
          all(r["ok"] for r in full_copies) and mono,
          copies=[(r["tag"], r.get("rel"), r.get("ok"), r.get("cursor"), r.get("integrity"), r.get("view_rows"), r.get("endpoint_rows")) for r in order])
    check("VIEW the copies taken before the fill and after healing are whole too", L["db0"]["ok"] and L["db_heal"]["ok"], before=L["db0"].get("cursor"), after=L["db_heal"].get("cursor"))
    check("VIEW no 'cached view unreadable' or digest-mismatch line in the journal of the hold", js["cached_view_unreadable"] == 0, count=js["cached_view_unreadable"])

    # RESTART
    ri = L["restart_info"]
    pre, post = ri.get("pre_snapshot", {}), ri.get("post_snapshot", {})
    before_running = {i: (v["alloc"], v["started_at"]) for i, v in pre.items() if v["state"] == "running"}
    moved = {i[:12]: (before_running[i], None if i not in post else (post[i]["alloc"], post[i]["started_at"], post[i]["state"])) for i in before_running
             if i not in post or post[i]["started_at"] != before_running[i][1] or post[i]["state"] != "running"}
    t_restart = T0 + ri.get("restart_at_rel", 0)
    creates = [(round(e["t"] - T0, 1), e["alloc"]) for e in events if e["action"] == "create" and t_restart - 1 <= e["t"] <= t_restart + 40]
    fs_cursor_pre = ri.get("pre_db", {}).get("cursor")
    first = ri.get("first_status") or {}
    c_status_pre = ri.get("pre_status_m4", {}).get("view_cursor")
    observe("RESTART_CURSORS", cursor_before_fill_in_db=L["db0"].get("cursor"), cursor_in_db_before_restart=fs_cursor_pre,
            memory_cursor_before_restart=c_status_pre, memory_cursor_right_after_restart=first.get("view_cursor"),
            cursor_in_db_after_restart=ri.get("post_db", {}).get("cursor"), memory_cursor_10s_after=(ri.get("status_10s_after") or {}).get("view_cursor"),
            m5_cursor_at_restart=ri.get("pre_status_m5", {}).get("view_cursor"), age_right_after_ms=first.get("view_age_ms"))
    check("RESTART the daemon answers within 120 s with a new main PID", ri.get("answers_after_s") is not None and ri.get("pid_after") not in ("", "0", ri.get("pid_before")),
          answers_after_s=ri.get("answers_after_s"), pid_before=ri.get("pid_before"), pid_after=ri.get("pid_after"), active=ri.get("active"), systemctl_rc=ri.get("systemctl_rc"))
    check("RESTART the view cursor in memory right after the start equals the cursor stored in local.db before the restart",
          fs_cursor_pre is not None and first.get("view_cursor") == fs_cursor_pre, in_db=fs_cursor_pre, in_memory_after=first.get("view_cursor"),
          in_memory_before=c_status_pre, before_fill=L["db0"].get("cursor"))
    check("RESTART every container that ran before runs after with the same id and start time; no create event", before_running and not moved and not creates,
          running_before=len(before_running), moved=moved, creates=creates)

    # REACH
    rows = [json.loads(l) for l in open(os.path.join(OUT, "timeline.jsonl"))]
    hold_rows = [r for r in rows if r.get("rel") is not None and 0 <= r["rel"] <= HOLD + 5]
    states = collections.Counter(r.get("machines", {}).get("4", ["missing"])[0] for r in hold_rows)
    gap = max((b["t"] - a["t"] for a, b in zip(hold_rows, hold_rows[1:])), default=None)
    ev_types = collections.Counter(e["type"] for e in L["events_all"] if e["id"] > L["cursor0"])
    lost = [e for e in L["events_all"] if e["type"] in ("machine.lost", "machine.suspect", "machine.unreachable")]
    check("REACH the controllers list m4 as active in every 5 s sample of the hold; zero machine.lost events",
          len(hold_rows) >= 90 and set(states) == {"active"} and not lost,
          samples=len(hold_rows), states=dict(states), max_gap_s=None if gap is None else round(gap, 1), machine_events=[(e["id"], e["type"]) for e in lost],
          event_types=dict(ev_types))
    ages = [r["status_m4"].get("view_age_ms") for r in hold_rows if isinstance(r.get("status_m4"), dict) and r["status_m4"].get("view_age_ms") is not None]
    observe("VIEW_AGE_M4", samples=len(ages), min=min(ages) if ages else None, max=max(ages) if ages else None,
            over_30s=sum(1 for a in ages if a > 30000))
    cur = [r["status_m4"].get("view_cursor") for r in hold_rows if isinstance(r.get("status_m4"), dict)]
    cur5 = [r["status_m5"].get("view_cursor") for r in hold_rows if isinstance(r.get("status_m5"), dict)]
    observe("VIEW_CURSORS", m4_first=next((x for x in cur if x is not None), None), m4_last=next((x for x in reversed(cur) if x is not None), None),
            m4_distinct=len({x for x in cur if x is not None}), m5_first=next((x for x in cur5 if x is not None), None),
            m5_last=next((x for x in reversed(cur5) if x is not None), None), m5_distinct=len({x for x in cur5 if x is not None}))

    # STARTS
    new_allocs = collections.OrderedDict()
    kind_of = {"c-plain": "P", "c-plain2": "P", "c-plain3": "P", "c-eph": "E", "c-eph2": "E", "c-loc": "L", "c-sec": "S", "c-sec2": "S"}
    for r in hold_rows:
        for a, pods in r.get("pods", {}).items():
            if a in KEEPERS or not isinstance(pods, list):
                continue
            for pid, machine, gen, state, ready, msg in pods:
                key = (a, pid, gen)
                e = new_allocs.setdefault(key, {"app": a, "pod": pid, "gen": gen, "machine": machine, "kind": kind_of.get(a, "?"), "first_rel": r["rel"], "states": [], "message": None})
                if not e["states"] or e["states"][-1] != state:
                    e["states"].append(state)
                e["machine"], e["message"] = machine, msg
    on_m4 = [e for e in new_allocs.values() if e["machine"] == "4"]
    created = collections.defaultdict(list)
    for e in events:
        if e["action"] in ("create", "start") and e["alloc"] and T0 <= e["t"] <= t_end + 1:
            created[e["alloc"]].append((round(e["t"] - T0, 1), e["action"]))
    with open(os.path.join(OUT, "starts.tsv"), "w") as f:
        f.write("app\tpod\tgeneration\tkind\tmachine\tfirst_seen_rel_s\tstates_in_order\tlast_message\tdocker_create_start_events_on_m4\n")
        for e in new_allocs.values():
            alloc = f"{e['app']}/main/{e['pod'].split(':')[1] if ':' in e['pod'] else '?'}"
            f.write(f"{e['app']}\t{e['pod']}\t{e['gen']}\t{e['kind']}\tm{e['machine']}\t{e['first_rel']}\t{'>'.join(e['states'])}\t{(e['message'] or '')[:100]}\t{created.get(alloc, [])}\n")
    failed_all = bool(on_m4) and all(e["states"][-1] == "failed" for e in on_m4)
    per_kind = collections.defaultdict(collections.Counter)
    for e in on_m4:
        per_kind[e["kind"]][e["states"][-1]] += 1
    check("STARTS every new start on m4 during the hold is reported failed", failed_all, new_starts_on_m4=len(on_m4),
          per_kind={k: dict(v) for k, v in per_kind.items()}, new_pods_elsewhere=sum(1 for e in new_allocs.values() if e["machine"] != "4"),
          docker_creates_for_new_allocs=sum(len(v) for a, v in created.items() if a.split("/")[0] not in KEEPERS))
    observe("CHANGES", log=L["change_log"])
    check("CHANGES all 20 changes were accepted by the API", len(L["change_log"]) == 20 and all(r["result"] == "ok" for r in L["change_log"]),
          failed=[(r["n"], r["result"]) for r in L["change_log"] if r["result"] != "ok"], late_max=max((r["late_s"] for r in L["change_log"]), default=None))

    # HEAL
    h = L["heal"]
    check("HEAL within 180 s of freeing the space m4 runs what the controllers place on it, every pod is ready, no container of a removed app is left",
          h["converged_after_s"] is not None, **h)
    check("HEAL the copy of local.db after healing is whole", L["db_heal"]["ok"], cursor=L["db_heal"].get("cursor"), integrity=L["db_heal"].get("integrity"))
    summary = {"fs": fs, "journal": js, "restart": {k: v for k, v in ri.items() if k not in ("pre_snapshot", "post_snapshot")}, "db_copies": order, "heal": h,
               "changes": L["change_log"], "event_actions": dict(acts), "new_starts_on_m4": on_m4}
    with open(os.path.join(OUT, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, default=str)


if __name__ == "__main__":
    rc = main()
    sys.exit(rc)
