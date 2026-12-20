#!/usr/bin/env python3
"""COR-319, live half: the timeline of the record on the Docker machines of `~/nca123/bin/live`, behind a slow
registry (`slowreg.py`, 20 s for a layer) and with a readiness delay of 15 s. Judges nothing: writes OUT_DIR/raw.jsonl in
the format `analyze.py` reads (meta, phase, spec, log, events, pods, runs, usage_api, proxy, end).

Usage: live_collect.py OUT_DIR
Needs: `live-up.sh` done, PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX.
Environment: COR319_SETTLE_MS (default 5000): `usage_settle` of every machine, written into /etc/nca/config.json
before the run (one machine at a time, each restarted). The admin key is read by live.py and never printed.

Timeline (T = the moment all three first apps are deployed; fixed before the first run):

  a319     3 pods of reserved_cpu 0.5 / reserved_memory 256Mi (image slowa: the pull takes 20 s; the container sleeps 15 s
           before it listens on 8080: the readiness delay). Pod 0 is placed at T, pod 1 is placed 10 s after pod 0 is
           ready, pod 2 10 s after pod 1 is ready. Stopped: 20 s after pod 2 is ready (scale 2), 12 s later (scale 1),
           12 s later (apps.stop).
  never319 one pod (image slowb), port 8080, a process that never listens: the health check never passes. The app is
           stopped 60 s after its pod is placed (the pod.scheduled event).
  pend319  one pod that requires a label no machine has: pending. Removed 60 s after its deployment commit.
  cron319  a manual Job, reserved_cpu 1 / 64Mi, `sleep 30`; one run, started when pod 1 of a319 is ready.
  lr319    after a319 is stopped: one pod (image slowc), 0.5 / 256Mi; 5 s after it is ready the nca daemon of the
           Raft leader is restarted; the cluster is whole again, 10 s later the app is stopped.
  hdl319   a Job on `app.created`, 0.25 / 64Mi, `sleep 10`; deployed after lr319 is stopped, then `trg319` (an app,
           0.1 / 16Mi) is deployed: its app.created event starts exactly one run of the handler.
  After the last stop: wait for the settle and for the rows to stop changing, then read everything.
"""
import datetime
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Job  # noqa: E402

OUT = sys.argv[1]
S = int(os.environ.get("COR319_SETTLE_MS", "5000"))
SLOW = f"{live.SUBNET}.28:5000/live"
FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
LABELS = {"team": "cor319"}
os.makedirs(OUT, exist_ok=True)
RAW = open(os.path.join(OUT, "raw.jsonl"), "w")
LOCK = threading.Lock()
T0 = time.monotonic()
POD_EVENTS = "pod.scheduled,pod.started,pod.ready,pod.failed,pod.draining,pod.stopped,run.started,run.succeeded,run.failed,run.cancelled,app.created"


def now_ms():
    return int(time.time() * 1000)


T_START = int(time.time() * 1000)


def emit(kind, data):
    with LOCK:
        RAW.write(json.dumps({"kind": kind, "data": data}, sort_keys=True, default=str) + "\n")
        RAW.flush()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def phase(name, **extra):
    emit("phase", {"name": name, "t": now_ms(), **extra})
    say(name)


def run(argv, timeout=120):
    r = subprocess.run(argv, capture_output=True, timeout=timeout)
    return r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace").strip()


def retry(fn, *args, **kw):
    """A call that changes state is repeated (idempotent calls only) when the cluster answers an error; every
    failed try is written down."""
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


# ── what is deployed ────────────────────────────────────────────────────────────────────────────
def slow_app(id, image, command, scale=1, requires=None, port=8080):
    return App(id, image=f"{SLOW}/{image}:1", port=port, command=command, scale=scale, requires=requires or {},
               labels=LABELS, reserved_cpu=0.5, reserved_memory="256Mi", stop_timeout="2s")


def a319(scale):
    return slow_app("a319", "slowa", ["sh", "-c", "sleep 15; exec httpd -f -p 8080"], scale)


def never319():
    return slow_app("never319", "slowb", ["sleep", "3600"])


def pend319():
    return slow_app("pend319", "slowb", ["sleep", "3600"], requires={"gpu": "yes"})


def lr319():
    return slow_app("lr319", "slowc", ["sh", "-c", "sleep 15; exec httpd -f -p 8080"])


def cron319():
    return Job("cron319", image=FIX, command=["sleep", "30"], reserved_cpu=1, reserved_memory="64Mi",
               stop_timeout="2s", timeout="5m", labels=LABELS)


def hdl319():
    return Job("hdl319", image=FIX, on=["app.created"], command=["sleep", "10"], reserved_cpu=0.25,
               reserved_memory="64Mi", stop_timeout="2s", timeout="5m", labels=LABELS)


def trg319():
    return App("trg319", image=FIX, port=None, command=["sleep", "3600"], scale=1, labels=LABELS,
               reserved_cpu=0.1, reserved_memory="16Mi", stop_timeout="2s")


SPECS = {  # what the analysis expects the reservations to be (cores, MiB); written into the raw file as well
    "a319": [0.5, 256], "never319": [0.5, 256], "pend319": [0.5, 256], "lr319": [0.5, 256],
    "cron319": [1.0, 64], "hdl319": [0.25, 64], "trg319": [0.1, 16],
}


# ── reading the cluster ─────────────────────────────────────────────────────────────────────────
def events(via="m2"):
    out = live.cli(via, "events", "--types", POD_EVENTS, "--cursor", "0", "--limit", "10000")
    return out["items"] if isinstance(out, dict) else []


def event_time(via, type_, app_id):
    for e in events(via):
        if e["type"] == type_ and e.get("app_id") == app_id:
            return e["timestamp"]
    return None


def pods_of(CL, app_id):
    try:
        return [[p.id, p.state, p.machine_id] for p in CL.apps.pods(app_id)]
    except Exception as exc:  # noqa: BLE001
        return repr(exc)[:100]


def ready_count(CL, app_id):
    try:
        return sum(1 for p in CL.apps.pods(app_id) if p.state == "ready")
    except Exception:  # noqa: BLE001
        return 0


def dump_log():
    """The Raft log of m1: every entry with its leader-stamped time, the commands of a batch listed with the fields
    the judgement uses."""
    rc, out, err = run(["docker", "exec", live.container("m1"), "sqlite3", "-readonly", "/var/lib/nca/raft.db",
                        "SELECT json_object('idx',idx,'entry',json(CAST(entry AS TEXT))) FROM log ORDER BY idx;"], timeout=300)
    n = 0
    keys = ("type", "instance", "machine", "generation", "confirmed", "allocated_at", "app", "job", "run", "attempt", "state")
    for line in out.splitlines():
        row = json.loads(line)
        entry = json.loads(row["entry"]) if isinstance(row["entry"], str) else row["entry"]
        payload = entry.get("payload")
        normal = payload.get("Normal") if isinstance(payload, dict) else None
        if not normal:
            continue
        cmd = normal["command"]
        holds = [cmd] + list(cmd.get("commands") or [])
        ops = [{k: c.get(k) for k in keys if k in c} for c in holds if c.get("type") != "batch"]
        emit("log", {"idx": row["idx"], "at": normal["at"], "type": cmd.get("type"), "ops": ops})
        n += 1
    emit("log_done", {"entries": n, "rc": rc, "err": err[:200]})


def docker_events(since_ms):
    """The container events of every machine's own Docker over the run (a diagnostic: where a container died and was
    removed, by the machines' clock, which is the laptop's). Not used to pass or fail anything."""
    keep = ("create", "start", "die", "stop", "kill", "destroy")
    until = int(time.time()) + 1
    for m in ("m1", "m2", "m3", "m4"):
        rc, out, err = run(["docker", "exec", live.container(m), "docker", "events", "--since", str(int(since_ms / 1000) - 5),
                            "--until", str(until), "--filter", "type=container", "--format", "{{json .}}"], timeout=300)
        items = []
        for line in out.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("Action") in keep:
                a = e.get("Actor", {}).get("Attributes", {})
                items.append({"action": e["Action"], "timeNano": e.get("timeNano"), "name": a.get("name"),
                              "alloc": a.get("nca.alloc"), "generation": a.get("nca.generation"), "exitCode": a.get("exitCode")})
        emit("docker_events", {"machine": m, "rc": rc, "err": err[:200], "items": items})


def usage_queries(via):
    today = datetime.datetime.now(datetime.timezone.utc).date()
    a, b = (today - datetime.timedelta(days=1)).isoformat(), (today + datetime.timedelta(days=1)).isoformat()
    for group in ("app_id", "job_id", "kind,app_id,job_id", "kind,app_id,job_id,machine_id",
                  "kind,app_id,job_id,machine_id,label:team", "kind,app_id,job_id,machine_id,machine_label:nca.cell"):
        try:
            emit("usage_api", {"group_by": group, "t": now_ms(),
                               "response": live.cli(via, "usage", "--start", a, "--end", b, "--group-by", group)})
        except Exception as exc:  # noqa: BLE001
            emit("usage_api", {"group_by": group, "t": now_ms(), "error": repr(exc)[:300]})
    try:
        emit("usage_api", {"group_by": "daily:app_id,job_id", "t": now_ms(),
                           "response": live.cli(via, "usage", "--start", a, "--end", b, "--group-by", "app_id,job_id", "--daily")})
    except Exception as exc:  # noqa: BLE001
        emit("usage_api", {"group_by": "daily:app_id,job_id", "t": now_ms(), "error": repr(exc)[:300]})


def usage_sig(via):
    today = datetime.datetime.now(datetime.timezone.utc).date()
    a, b = (today - datetime.timedelta(days=1)).isoformat(), (today + datetime.timedelta(days=1)).isoformat()
    out = live.cli(via, "usage", "--start", a, "--end", b, "--group-by", "kind,app_id,job_id,machine_id")
    return json.dumps(sorted(json.dumps(i, sort_keys=True) for i in out["items"] if i["group"].get("kind") != "machine"))


class PodSampler(threading.Thread):
    def __init__(self, CL, apps, every=5):
        super().__init__(daemon=True)
        self.CL, self.apps, self.every, self.stop_flag = CL, apps, every, False

    def run(self):
        while not self.stop_flag:
            emit("pods", {"t": now_ms(), "apps": {a: pods_of(self.CL, a) for a in self.apps}})
            time.sleep(self.every)


def main():
    emit("meta", {"settle_ms": S, "started": now_ms(), "prefix": live.PREFIX, "subnet": live.SUBNET,
                  "nca_bin": os.environ.get("NCA_BIN", ""), "loadavg_start": open("/proc/loadavg").read().strip(),
                  "mode": "live", "specs": SPECS, "pull_s": float(os.environ.get("PULL_S", "20"))})
    set_settle()
    CL = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    sampler = PodSampler(CL, ["a319", "never319", "pend319", "lr319"])
    sampler.start()
    errors = []
    try:
        retry(CL.deploy, a319(1), never319(), pend319())
        t_deploy = now_ms()
        phase("T: deploy a319 (1 pod), never319, pend319", t_deploy=t_deploy)

        def never_timer():
            try:
                live.wait_until("never319 placed", lambda: event_time("m2", "pod.scheduled", "never319") is not None, 180, every=1)
                placed = event_time("m2", "pod.scheduled", "never319")
                phase("never319 placed", placed_event_ts=placed)
                time.sleep(max(0, (placed + 60000 - now_ms()) / 1000.0))
                retry(CL.apps.stop, "never319")
                phase("stop never319 (60 s after its placement)")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"never319: {exc!r}")

        def pend_timer():
            try:
                time.sleep(max(0, (t_deploy + 60000 - now_ms()) / 1000.0))
                emit("pods", {"t": now_ms(), "tag": "pend319 before removal", "apps": {"pend319": pods_of(CL, "pend319")}})
                retry(CL.apps.remove, "pend319")
                phase("remove pend319 (60 s after its deployment)")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"pend319: {exc!r}")

        threads = [threading.Thread(target=never_timer), threading.Thread(target=pend_timer)]
        for t in threads:
            t.start()

        cron_state = {}

        def cron_thread():
            try:
                live.wait_until("a319 pod 1 ready", lambda: ready_count(CL, "a319") >= 2, 600, every=1)
                retry(CL.deploy, cron319())
                run_ = CL.jobs.run("cron319")
                cron_state["run"] = run_.id
                phase("cron319 run started", run_id=run_.id)
                done = CL.jobs.runs.wait(run_.id, timeout="5m")
                phase("cron319 run finished", state=done.state)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"cron319: {exc!r}")

        ct = threading.Thread(target=cron_thread)
        ct.start()

        live.wait_until("a319 pod 0 ready", lambda: ready_count(CL, "a319") >= 1, 300, every=1)
        phase("a319 pod 0 ready")
        time.sleep(10)
        retry(CL.deploy, a319(2)); phase("a319 scale 2")
        live.wait_until("a319 2 ready", lambda: ready_count(CL, "a319") >= 2, 300, every=1)
        phase("a319 pod 1 ready")
        time.sleep(10)
        retry(CL.deploy, a319(3)); phase("a319 scale 3")
        live.wait_until("a319 3 ready", lambda: ready_count(CL, "a319") >= 3, 300, every=1)
        phase("a319 pod 2 ready")
        time.sleep(20)
        retry(CL.deploy, a319(2)); phase("a319 scale 2 (pod 2 stops)")
        time.sleep(12)
        retry(CL.deploy, a319(1)); phase("a319 scale 1 (pod 1 stops)")
        time.sleep(12)
        retry(CL.apps.stop, "a319"); phase("a319 stopped (pod 0 stops)")
        for t in threads + [ct]:
            t.join(timeout=600)
        live.wait_until("a319 pods gone", lambda: not CL.apps.pods("a319"), 120, every=1)
        phase("a319 pods gone")

        # leader restart
        retry(CL.deploy, lr319()); phase("deploy lr319")
        live.wait_until("lr319 ready", lambda: ready_count(CL, "lr319") >= 1, 300, every=1)
        phase("lr319 ready")
        time.sleep(5)
        leader = live.cli("m2", "cluster", "status")["leader_id"]
        lm = f"m{int(leader)}"
        pod_machine = [p[2] for p in pods_of(CL, "lr319") if isinstance(p, list)]
        emit("leader", {"leader": lm, "leader_id": leader, "lr319_pod_machines": pod_machine, "t": now_ms()})
        live.mx(lm, "systemctl", "restart", "nca")
        phase(f"restart nca on the leader {lm}")
        via = "m2" if lm != "m2" else "m3"
        time.sleep(3)
        live.wait_until("cluster whole after the leader restart", lambda: machines_ok(via), 240, every=2)
        phase("cluster whole after the leader restart", new_leader=live.cli(via, "cluster", "status")["leader_id"])
        time.sleep(10)
        retry(CL.apps.stop, "lr319"); phase("lr319 stopped")
        live.wait_until("lr319 pods gone", lambda: not CL.apps.pods("lr319"), 120, every=1)
        phase("lr319 pods gone")

        # the handler
        retry(CL.deploy, hdl319()); phase("deploy hdl319 (on app.created)")
        time.sleep(3)
        retry(CL.deploy, trg319()); phase("deploy trg319 (app.created)")
        live.wait_until("handler run", lambda: len(CL.jobs.runs.list("hdl319")) >= 1, 120, every=1)
        hrun = CL.jobs.runs.list("hdl319")[0]
        cron_state["handler_run"] = hrun.id
        phase("handler run seen", run_id=hrun.id)
        CL.jobs.runs.wait(hrun.id, timeout="5m")
        phase("handler run finished")
        time.sleep(2)
        retry(CL.apps.stop, "trg319"); phase("trg319 stopped")
        live.wait_until("trg319 pods gone", lambda: not CL.apps.pods("trg319"), 120, every=1)
        phase("trg319 pods gone")
        sampler.stop_flag = True

        # settle: the rows stop changing
        time.sleep(3 * S / 1000.0)
        last = None
        for _ in range(40):
            sig = usage_sig("m2")
            if sig == last:
                break
            last = sig
            time.sleep(2 * S / 1000.0)
        phase("usage stable")
        usage_queries("m2")
        for key, rid in cron_state.items():
            if key.endswith("run"):
                emit("runs", {"name": key, "t": now_ms(), "run": live.cli("m2", "job", "run", "get", rid)})
        emit("events", {"t": now_ms(), "items": events("m2")})
        emit("pods", {"t": now_ms(), "tag": "end", "apps": {a: pods_of(CL, a) for a in ["a319", "never319", "lr319", "trg319"]}})
        phase("end of watch")
    finally:
        sampler.stop_flag = True
        dump_log()
        try:
            docker_events(T_START)
        except Exception as exc:  # noqa: BLE001
            emit("docker_events", {"error": repr(exc)[:300]})
        pl = os.path.join(live.WORK, "slowreg", "proxy.jsonl")
        if os.path.exists(pl):
            emit("proxy", {"lines": [json.loads(x) for x in open(pl) if x.strip()]})
        emit("end", {"loadavg_end": open("/proc/loadavg").read().strip(), "t": now_ms(), "errors": errors})
        RAW.close()


if __name__ == "__main__":
    main()
