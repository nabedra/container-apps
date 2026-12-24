#!/usr/bin/env python3
"""IDM-010 collection on the live cluster of 5 machines (``up.sh``). Collects raw data; ``analyse.py`` judges it.

    run.py A OUT_DIR [FIRST LAST]   part A: seeds FIRST..LAST (default 1..50), one after the other
    run.py B OUT_DIR                part B: resync_interval 5 s on all machines, one steady app for 300 s
    run.py trial OUT_DIR SEED       one seed, to try the harness (never counted)

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE, PYTHONPATH=<clone>/sdk/python/src. Needs sudo for bpftrace.

Part A. A seed N is one app ``idm10-sNN`` of one pod, on m4 for an odd N and on m5 for an even N (the two machines that
are not voters; the app asks for a label that is put on its machine first). Two seeds run at a time, one on each
machine. ``random.Random(N)`` chooses what varies: for each of the three phases (ready, failed, stopped) how many
times the machine's report is to arrive (2, 3 or 4). The answers of the voters are lost
by packet rules inside the machine's own container (lib.py): once a phase has begun, the answers that the voters give
on the connections the machine holds at that moment are dropped, so a voter has committed the report when its answer
does not arrive. The machine gives the call up after its timeout and sends the report again to the next voter, on a
connection of its pool or a new one. When the harness has seen the report arrive k-1 times it waits until the machine
has given that call up and lifts the rules, so the next arrival is answered. Nothing is built, signed or altered: the machines' own daemons send every report.

  phase ready   the app is deployed; both pods become ready.
  phase failed  the container of one pod is killed with docker kill; the daemon restarts it.
  phase stopped the app is removed.

Part B. resync_interval 5 s in /etc/nca/config.json of every machine (daemon restarted), one app of 5 pods, ready;
then 300 s in which nothing is deployed, changed or asked, and the events and the pods are read.
"""
import hashlib
import json
import os
import random
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402
from lib import live, mx, mid, wall  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

PODS = ["m4", "m5"]
LABEL = "idm10"
RESET_PULSE = 2.0      # seconds a reset is pulsed
TIMEOUT_TOTAL = 7.0    # seconds a machine waits for an answer: propose_timeout (2 s on m4 and m5) + 5 s (machine/status.rs:843)


def deadline_for(k):
    """Seconds a driver may take for one phase before it lifts the rules whatever it saw."""
    return k * (TIMEOUT_TOTAL + 1.5) + 10

SETTLE = 5             # seconds after a phase before it is read
LOCK = threading.Lock()
T_START = time.time()
OUT = None
LOGF = None
TAG = os.environ.get("IDM010_TAG", "")     # a second go at the seeds that were not finished writes its own trace files
SKIP_DONE = bool(os.environ.get("IDM010_SKIP_DONE"))


def say(*a):
    line = f"{time.time() - T_START:8.1f}s " + " ".join(str(x) for x in a)
    with LOCK:
        print(line, flush=True)
        if LOGF:
            LOGF.write(line + "\n")
            LOGF.flush()


def cluster_ok():
    items = live.cli("m1", "machines")["items"]
    st = live.cli("m1", "cluster", "status")
    return len(items) == 5 and all(i["state"] == "active" for i in items) and len(st["voter_ids"]) == 3 and st.get("quorum_available")


def pod_view(cluster, app):
    """[(pod id, machine, state, ready, generation)] of the app now; [] when the app is gone."""
    try:
        return [(p.id, (p.machine_id or "--")[-2:], p.state, p.ready, p.generation) for p in cluster.apps.pods(app)]
    except Exception as e:  # noqa: BLE001
        if "not_found" in repr(e) or "NotFound" in type(e).__name__:
            return []
        raise


class Sampler(threading.Thread):
    """`apps.pods(app)` every 0.25 s, with the time of the call."""

    def __init__(self, cluster, app):
        super().__init__(daemon=True)
        self.cluster, self.app = cluster, app
        self.samples = []
        self.stop_flag = threading.Event()
        self.errors = []

    def run(self):
        while not self.stop_flag.is_set():
            t = time.time()
            try:
                self.samples.append((round(t, 3), pod_view(self.cluster, self.app)))
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"{t:.3f} {type(e).__name__}: {str(e)[:100]}")
            self.stop_flag.wait(0.25)


def instance_of(pod_id):
    app, slot, _alloc = pod_id.split(":")
    return f"{app}/main/{slot}"


def arrivals_of(poller, m, app, instances, kind, t0):
    rows = []
    for e in poller.snapshot():
        if e["seen"] < t0 or not (e["instance"] or "").startswith(app + "/"):
            continue
        if kind == "status" and e["type"] in ("record_status", "record_pod_start") and e["machine"] == mid(m):
            rows.append(e)
        if kind == "release" and e["type"] == "release" and e["confirmed"] and e["instance"] in instances:
            rows.append(e)
    return rows


def drive(poller, m, app, instances, kind, targets, k, t0, deadline_s, delay, log, trigger):
    """Lose the answers for the reports of machine ``m`` until the target report has arrived k-1 times, then let the
    next arrival be answered. ``kind`` 'status': record_status and record_pod_start commands of the machine; 'release':
    confirmed releases of ``instances``. ``targets``: statuses that count as the target (None: every status counts).
    ``trigger``: a function that returns true when the answers are to be lost from now on (None: they are already).
    The answers on the connections the machine holds are lost (re-armed every 0.15 s, so a connection it opened
    since is lost too once it exists). The machine gives a call up after TIMEOUT_TOTAL seconds and sends it again to
    the next voter; the rules are lifted TIMEOUT_TOTAL + 0.4 s after the k-1th arrival was seen, which is after the
    machine gave that call up and before it sends the next."""
    lossy = lib.lossy_set(m)
    t_end = time.time() + deadline_s
    armed = trigger is None
    t_from = t0
    lift_at = None
    seen_target = []
    while time.time() < t_end:
        if not armed:
            if trigger():
                rows = lib.nft_arm(m, lossy)
                armed = True
                t_from = time.time()
                log.append({"t": round(time.time(), 3), "machine": m, "event": "answers lost on the connections held now", "connections": rows})
            else:
                time.sleep(0.05)
                continue
        if lift_at is None:
            lib.nft_arm(m, lossy)
            rows = arrivals_of(poller, m, app, instances, kind, t_from)
            tgt = sorted({e["idx"] for e in rows if kind == "release" or (e["type"] == "record_status" and (targets is None or e["status"] in targets))})
            if len(tgt) != len(seen_target):
                seen_target = tgt
                log.append({"t": round(time.time(), 3), "machine": m, "event": "arrival seen", "target_arrivals": len(tgt), "any_arrivals": len({e["idx"] for e in rows})})
                if len(tgt) >= k - 1:
                    lift_at = time.time() + TIMEOUT_TOTAL + 0.4
        elif time.time() >= lift_at:
            counters = lib.nft_lift(m)
            log.append({"t": round(time.time(), 3), "machine": m, "event": "answers no longer lost", "dropped_packets": counters})
            return True
        time.sleep(0.15)
    counters = lib.nft_lift(m)
    log.append({"t": round(time.time(), 3), "machine": m, "event": "answers no longer lost (deadline)", "dropped_packets": counters})
    return False


def ready_trigger(poller, m, app, t0):
    """True 0.3 s after the machine's pod start has been committed: its answer has come, the ready report is next."""
    starts = [e for e in arrivals_of(poller, m, app, None, "status", t0) if e["type"] == "record_pod_start"]
    return bool(starts) and time.time() - min(e["seen"] for e in starts) >= 0.3


def alloc_rows(app):
    """The allocation rows of the app on each voter (status and the index of its last change)."""
    out = {}
    for m in lib.VOTERS:
        out[m] = lib.sql_rows(m, "state.db", f"select instance, machine, generation, allocated_at, state, status, changed_at from allocation where instance like '{app}/%' order by instance, generation, allocated_at;")
    return out


def event_rows(app, c0):
    out = {}
    for m in lib.VOTERS:
        out[m] = lib.sql_rows(m, "state.db", f"select seq, type, data from event where seq > {c0} and data like '%\"app_id\":\"{app}\"%' order by seq;")
    return out


def all_ready(cluster, app, n):
    v = pod_view(cluster, app)
    return len(v) == n and all(p[3] and p[2] == "ready" for p in v)


def running(m, app):
    r = lib.sh("docker", "exec", f"{lib.PREFIX}-{m}", "docker", "ps", "-q", "--filter", f"name=nca-{app}-main-")
    return bool(r.stdout.strip())


class StopWatch(threading.Thread):
    """True from the moment Docker on machine ``m`` reports that a container of ``app`` is being killed, stopped or has died."""

    def __init__(self, m, app):
        super().__init__(daemon=True)
        self.app, self.hit = app, threading.Event()
        self.p = lib.subprocess.Popen(["docker", "exec", f"{lib.PREFIX}-{m}", "docker", "events", "--filter", "type=container", "--format", "{{.Action}} {{.Actor.Attributes.name}}"],
                                      stdout=lib.subprocess.PIPE, stderr=lib.subprocess.DEVNULL, text=True)
        self.start()

    def run(self):
        for line in self.p.stdout:
            a = line.split()
            if len(a) == 2 and a[1].startswith(f"nca-{self.app}-main-") and a[0] in ("kill", "stop", "die"):
                self.hit.set()
                return

    def close(self):
        self.p.terminate()


def run_seed(cluster, poller, seed):
    ms = ["m4" if seed % 2 == 1 else "m5"]   # the lane: odd seeds on m4, even seeds on m5, one pod each
    rng = random.Random(seed)
    app = f"idm10-s{seed:02d}"
    plan = {"seed": seed, "machines": ms, "app": app,
            "k": {ph: {m: rng.choice([2, 3, 4]) for m in ms} for ph in ("ready", "failed", "stopped")},
            "delay": {m: round(rng.uniform(0.0, 0.2), 2) for m in ms},
            "victim": rng.choice(ms)}
    raw = {"plan": plan, "log": [], "phases": {}, "load_start": lib.loadavg(), "leader_start": lib.leader()}
    say(f"seed {seed} k={plan['k']} victim={plan['victim']} delay={plan['delay']}")
    c0 = int(lib.sql_rows("m1", "state.db", "select coalesce(max(seq),0) from event;")[0])
    raw["event_cursor_before"] = c0
    sampler = Sampler(cluster, app)
    log = raw["log"]
    for m in ms:
        lib.nft_install(m)

    # ---- phase ready: the answers are lost from the first report of the machine on
    t0 = wall()
    raw["phases"]["ready"] = {"t0": t0}
    decl = App(app, image=lib.IMAGE, command=lib.COMMAND, port=8080, health="/h", scale=1, reserved_cpu=0.1, reserved_memory="32Mi",
               stop_timeout="2s", requires={LABEL + ms[0]: "1"})
    cluster.deploy(decl)
    sampler.start()
    drivers = [threading.Thread(target=drive, args=(poller, m, app, None, "status", {"Ready"}, plan["k"]["ready"][m], t0, deadline_for(plan["k"]["ready"][m]), plan["delay"][m], log,
                                                    (lambda m=m: ready_trigger(poller, m, app, t0)))) for m in ms]
    for d in drivers:
        d.start()
    for d in drivers:
        d.join()
    live.wait_until(f"{app} pods ready", lambda: all_ready(cluster, app, 1), 60, every=0.5)
    raw["phases"]["ready"]["t_pods_ready"] = wall()
    time.sleep(SETTLE)
    raw["phases"]["ready"]["t1"] = wall()
    raw["phases"]["ready"]["alloc"] = alloc_rows(app)
    raw["phases"]["ready"]["pods"] = pod_view(cluster, app)
    raw["phases"]["ready"]["events"] = event_rows(app, c0)
    say(f"seed {seed} ready phase done {raw['phases']['ready']['pods']}")

    # ---- phase failed: the answers are lost, then the container of the victim's pod is killed
    v = plan["victim"]
    pod = next(p for p in raw["phases"]["ready"]["pods"] if p[1] == v[1:].zfill(2))
    slot = pod[0].split(":")[1]
    cname = f"nca-{app}-main-{slot}-g{pod[4]}"
    t0 = wall()
    raw["phases"]["failed"] = {"t0": t0, "victim": v, "pod": pod[0], "container": cname}
    rows = lib.nft_arm(v, lib.lossy_set(v))
    log.append({"t": round(time.time(), 3), "machine": v, "event": "answers lost on the connections held now", "connections": rows})
    th = threading.Thread(target=drive, args=(poller, v, app, None, "status", None, plan["k"]["failed"][v], t0, deadline_for(plan["k"]["failed"][v]), plan["delay"][v], log, None))
    th.start()
    r = lib.sh("docker", "exec", f"{lib.PREFIX}-{v}", "docker", "kill", cname)
    raw["phases"]["failed"]["kill"] = {"t": wall(), "rc": r.returncode}
    th.join()
    live.wait_until(f"{app} pods ready again", lambda: all_ready(cluster, app, 1), 60, every=0.5)
    raw["phases"]["failed"]["t_pods_ready"] = wall()
    time.sleep(SETTLE)
    raw["phases"]["failed"]["t1"] = wall()
    raw["phases"]["failed"]["alloc"] = alloc_rows(app)
    raw["phases"]["failed"]["pods"] = pod_view(cluster, app)
    raw["phases"]["failed"]["events"] = event_rows(app, c0)
    say(f"seed {seed} failed phase done {raw['phases']['failed']['pods']}")

    # ---- phase stopped: the app is removed; the answers are lost once a machine's container no longer runs
    pods_now = raw["phases"]["failed"]["pods"]
    instances = {m: {instance_of(p[0]) for p in pods_now if p[1] == m[1:].zfill(2)} for m in ms}
    t0 = wall()
    raw["phases"]["stopped"] = {"t0": t0}
    watches = {m: StopWatch(m, app) for m in ms}
    time.sleep(0.5)
    cluster.apps.remove(app)
    drivers = [threading.Thread(target=drive, args=(poller, m, app, instances[m], "release", None, plan["k"]["stopped"][m], t0, deadline_for(plan["k"]["stopped"][m]), plan["delay"][m], log,
                                                    (lambda m=m: watches[m].hit.is_set()))) for m in ms]
    for d in drivers:
        d.start()
    for d in drivers:
        d.join()
    for w in watches.values():
        w.close()
    try:
        live.wait_until(f"{app} pods gone", lambda: pod_view(cluster, app) == [], 60, every=0.5)
    except TimeoutError as e:
        raw["phases"]["stopped"]["gone_error"] = str(e)
    raw["phases"]["stopped"]["t_pods_gone"] = wall()
    time.sleep(SETTLE)
    raw["phases"]["stopped"]["t1"] = wall()
    raw["phases"]["stopped"]["alloc"] = alloc_rows(app)
    raw["phases"]["stopped"]["events"] = event_rows(app, c0)
    sampler.stop_flag.set()
    sampler.join(timeout=10)
    for m in ms:
        raw.setdefault("dropped_total", {})[m] = lib.nft_counters(m)
        lib.nft_remove(m)
    raw["samples"] = sampler.samples
    raw["sampler_errors"] = sampler.errors
    raw["entries"] = [e for e in poller.snapshot() if (e["instance"] or "").startswith(app + "/")]
    raw["log_entries"] = {m: lib.log_entries(m, app) for m in lib.VOTERS}
    raw["load_end"] = lib.loadavg()
    raw["leader_end"] = lib.leader()
    with open(os.path.join(OUT, f"seed-{seed:02d}.json"), "w") as f:
        json.dump(raw, f)
    say(f"seed {seed} done: load {raw['load_end']} leader {raw['leader_end']}")
    return raw


def label_machines():
    for m in PODS:
        r = lib.sh("docker", "exec", f"{lib.PREFIX}-m1", "nca", "--json", "machine", "label", mid(m), f"{LABEL}{m}=1")
        say("label", m, LABEL + m, "rc", r.returncode)
        assert r.returncode == 0, r.stderr[:200]


def start_traces(binary):
    traces = {}
    for m in PODS:
        traces[m] = lib.StatusTrace(m, binary, OUT, TAG)
    for m, t in traces.items():
        assert t.ready.wait(60), f"bpftrace on {m} did not attach: {''.join(t.err)[-200:]}"
    return traces


def part_a(first, last):
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    say("binary", hashlib.sha256(open(os.path.join(live.WORK, "nca"), "rb").read()).hexdigest()[:16], "load", lib.loadavg())
    assert cluster_ok()
    for m in lib.ALL:
        lib.nft_remove(m)
    for a in cluster.apps.list():
        if a.id.startswith("idm10-") or a.id.startswith("probe"):
            cluster.apps.remove(a.id)
    label_machines()
    # the two machines that run the pods give up a call to a voter after 2 + 5 s instead of 10 + 5 s, and wait 20 s
    # (instead of 1 s) before they start a container again: a killed pod stays failed long enough to be reported again
    cfg = {}
    for m in PODS:
        for key, secs in (("propose_timeout", 2), ("start_backoff_min", 20)):
            cfg[m + "." + key] = set_key(m, key, secs)
            say(key, m, json.dumps(cfg[m + "." + key]))
            live.wait_until("cluster ok", cluster_ok, 180, every=3)
    json.dump(cfg, open(os.path.join(OUT, "config-part-a.json"), "w"), indent=1)
    time.sleep(10)
    poller = lib.RaftPoller("m1", "idm10-")
    poller.start()
    traces = start_traces(os.path.join(live.WORK, "nca"))
    json.dump({m: {"t_wall": t.t_wall, "t_mono": t.t_mono} for m, t in traces.items()}, open(os.path.join(OUT, f"trace-clocks{TAG}.json"), "w"))
    def lane(seeds):
        for s in seeds:
            try:
                run_seed(cluster, poller, s)
            except Exception as e:  # noqa: BLE001
                say(f"seed {s} FAILED in the harness: {type(e).__name__}: {e}")
                with open(os.path.join(OUT, f"seed-{s:02d}.error"), "w") as f:
                    f.write(f"{type(e).__name__}: {e}\n")
                lib.nft_remove("m4" if s % 2 == 1 else "m5")
                try:
                    cluster.apps.remove(f"idm10-s{s:02d}")
                except Exception:  # noqa: BLE001
                    pass

    seeds = [s for s in range(first, last + 1) if not (SKIP_DONE and os.path.exists(os.path.join(OUT, f"seed-{s:02d}.json")))]
    ths = [threading.Thread(target=lane, args=([s for s in seeds if s % 2 == 1],)), threading.Thread(target=lane, args=([s for s in seeds if s % 2 == 0],))]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    poller.stop()
    for m, t in traces.items():
        t.stop()
    json.dump({"poller_errors": poller.errors[:50]}, open(os.path.join(OUT, "poller.json"), "w"))
    say("part A done; load", lib.loadavg())


# ------------------------------------------------------------------------------------------------ part B
def set_key(m, key, seconds):
    """One duration key of /etc/nca/config.json of machine ``m`` (the daemon is restarted), read back."""
    path = "/etc/nca/config.json"
    before = json.loads(mx(m, "cat", path))
    after = dict(before)
    after[key] = {"secs": int(seconds), "nanos": 0}
    mx(m, "tee", path, input=json.dumps(after, indent=2) + "\n")
    pid_before = mx(m, "systemctl", "show", "nca", "-p", "MainPID", "--value").strip()
    mx(m, "systemctl", "restart", "nca")
    live.wait_until(f"nca answers on {m}", lambda: json.loads(live.mx(m, "nca", "--json", "status", check=False)).get("daemon") == "running", 90, every=2)
    read_back = json.loads(mx(m, "cat", path))
    return {"key": key, "before": before[key], "read_back": read_back[key],
            "other_keys_unchanged": {k: v for k, v in read_back.items() if k != key} == {k: v for k, v in before.items() if k != key},
            "resync_interval": read_back["resync_interval"], "propose_timeout": read_back["propose_timeout"],
            "status_retry": read_back["status_retry"], "main_pid_before": pid_before, "main_pid_after": mx(m, "systemctl", "show", "nca", "-p", "MainPID", "--value").strip()}


def part_b(window=300):
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    raw = {"window_s": window, "load_start": lib.loadavg(), "binary_sha256": hashlib.sha256(open(os.path.join(live.WORK, "nca"), "rb").read()).hexdigest()}
    say("part B; load", raw["load_start"])
    assert cluster_ok()
    for a in cluster.apps.list():
        if a.id.startswith("idm10-"):
            cluster.apps.remove(a.id)
    time.sleep(10)
    raw["resync"] = {}
    for m in ("m5", "m4", "m3", "m2", "m1"):
        raw["resync"][m] = set_key(m, "resync_interval", 5)
        say("resync", m, json.dumps(raw["resync"][m]))
        live.wait_until("cluster ok", cluster_ok, 180, every=3)
    raw["leader_before"] = lib.leader()
    poller = lib.RaftPoller("m1", "idm10-")
    poller.start()
    c_pre = int(lib.sql_rows("m1", "state.db", "select coalesce(max(seq),0) from event;")[0])
    app = "idm10-steady"
    decl = App(app, image=lib.IMAGE, command=lib.COMMAND, port=8080, health="/h", scale=5, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="2s")
    cluster.deploy(decl).wait_ready(timeout="120s")
    live.wait_until("5 ready pods", lambda: all_ready(cluster, app, 5), 60, every=1)
    pods0 = pod_view(cluster, app)
    time.sleep(2)
    # the first ready transition of each pod is committed: the window starts after the newest of them
    ev0 = lib.sql_rows("m1", "state.db", f"select seq, type, data from event where seq > {c_pre} order by seq;")
    c0 = int(lib.sql_rows("m1", "state.db", "select coalesce(max(seq),0) from event;")[0])
    t0 = wall()
    raw.update({"app": app, "event_cursor_window_start": c0, "events_before_window": ev0, "pods_at_start": pods0, "t0": t0,
                "alloc_start": alloc_rows(app), "leader_at_start": lib.leader(), "uptime_start": open("/proc/loadavg").read().strip()})
    say("window starts", c0, pods0)
    samples = []
    while wall() - t0 < window:
        t = wall()
        try:
            samples.append({"t": round(t, 3), "pods": pod_view(cluster, app), "max_event": int(lib.sql_rows("m1", "state.db", "select coalesce(max(seq),0) from event;")[0])})
        except Exception as e:  # noqa: BLE001
            samples.append({"t": round(t, 3), "error": f"{type(e).__name__}: {str(e)[:100]}"})
        time.sleep(max(0.0, 5.0 - (wall() - t)))
    t1 = wall()
    raw["t1"] = t1
    raw["samples"] = samples
    raw["alloc_end"] = alloc_rows(app)
    raw["events_after"] = {m: lib.sql_rows(m, "state.db", f"select seq, type, data from event where seq > {c0} order by seq;") for m in lib.VOTERS}
    raw["pods_at_end"] = pod_view(cluster, app)
    raw["leader_at_end"] = lib.leader()
    raw["entries"] = [e for e in poller.snapshot() if (e["instance"] or "").startswith(app + "/")]
    raw["load_end"] = lib.loadavg()
    raw["poller_errors"] = poller.errors[:50]
    poller.stop()
    with open(os.path.join(OUT, "part-b.json"), "w") as f:
        json.dump(raw, f)
    cluster.apps.remove(app)
    say("part B done; events after the window start:", {m: len(v) for m, v in raw["events_after"].items()}, "load", raw["load_end"])


def main():
    global OUT, LOGF
    mode = sys.argv[1]
    OUT = os.path.abspath(sys.argv[2])
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, f"run-{mode}.log"), "a")
    if mode == "A":
        first, last = (int(sys.argv[3]), int(sys.argv[4])) if len(sys.argv) > 4 else (1, 50)
        part_a(first, last)
    elif mode == "B":
        part_b(int(os.environ.get("IDM010_WINDOW", 300)))
    elif mode == "trial":
        s = int(sys.argv[3])
        part_a(s, s)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
