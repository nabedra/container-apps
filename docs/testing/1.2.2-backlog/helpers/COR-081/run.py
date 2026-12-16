#!/usr/bin/env python3
"""COR-081 on a live cluster: the ingress forwards only to ready pods.

Runs on the WSL host against the cluster of ``helpers/COR-079/enroll.sh`` (m1 init and ingress, m2 joined with
--ingress, m3 joined as a worker without ingress). One app, ``web`` (scale 3, Route("shop.test", https=False)),
backend.py: a request is answered with a JSON line naming its pod, and ``/__nca_health?probe=ready`` answers 503
while the file /tmp/not_ready exists (the toggle). Sequence, with 20 requests per second through each of m1 and m2
(load.py, a new connection each) from before the first toggle to after the last step:

  1. precondition, read from the API just before the first toggle: 3 pods listed ready
  2. cycle 1: the pod on m1 (an ingress machine) toggled not ready, then back
  3. cycle 2, reported apart: the pod on m3 (the machine without ingress) toggled not ready, then back
  4. scale 3 to 5; 5. scale 5 to 2 (a redeploy with scale=2)

Each step holds until the change has been committed (read from the leader's API) and 5 s + HOLD s have passed.
After the load has stopped it copies, from the leader's databases, the raft log rows and events that name a ``web``
pod: the time of each committed change is the ``at`` of its log entry (the leader's clock, stamped when it proposes
the entry, which one voter commits at once), and the events table gives the same moment for pod.ready and
pod.draining. analyze.py judges. Writes raw.json, req_m1.jsonl, req_m2.jsonl, truth.json, podlogs/ in OUT.

Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; COR081_HOLD, COR081_PRE
seconds, default 20 and 15). The admin key is read by live.py and never printed.
"""
import datetime
import gzip
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(os.path.join(OUT, "podlogs"), exist_ok=True)
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
DOMAIN = "shop.test"
INGRESS = ["m1", "m2"]
MACHINES = ["m1", "m2", "m3"]
RATE = 20
HOLD = float(os.environ.get("COR081_HOLD", "20"))   # seconds judged after the 5 s of a change
PRE = float(os.environ.get("COR081_PRE", "15"))     # seconds of load before the first toggle
LOAD_LIMIT = 14.0
LOAD_WAIT = 600
RAW = {"marks": [], "uptime": {}, "toggles": [], "snapshots": {}, "notes": []}
T0 = time.time()


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def jdefault(v):
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    return str(v)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=jdefault)


def uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RAW["uptime"][tag] = {"t": time.time(), "uptime": out}
    say(f"uptime {tag}: {out}")


def mark(name, **extra):
    RAW["marks"].append({"name": name, "t": time.time(), **extra})
    say(f"mark {name} {json.dumps(extra, default=jdefault)[:240]}")
    save()


def mname(machine_id):
    return "-" if machine_id is None else "m" + str(int(machine_id))   # a pod not yet placed has no machine


def web(scale):
    src = open(os.path.join(HERE, "backend.py")).read()
    return App("web", image=IMAGE, command=["python3", "-u", "-c", src], port=8080, health="/__nca_health", scale=scale,
               env={"APP_NAME": "web"}, routes=[Route(DOMAIN, https=False)], reserved_cpu=0.2, reserved_memory="96Mi",
               stop_timeout="1s")


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


def pod_row(p):
    return {"id": p.id, "slot": p.slot, "machine": mname(p.machine_id), "state": p.state, "ready": p.ready,
            "addresses": list(p.addresses), "generation": p.generation}


class Poller(threading.Thread):
    """Reads apps.pods('web') from the leader in a loop (50 ms pause) and logs each read: (start, end, signature)."""

    def __init__(self, m):
        super().__init__(daemon=True)
        self.cluster = cluster_at(m)
        self.polls, self.sigs, self.index, self.errors = [], [], {}, []
        self.latest = []
        self.listed = None
        self.listed_change_hi = time.time()
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            t0 = time.time()
            try:
                pods = self.cluster.apps.pods("web")
            except Exception as e:
                self.errors.append((t0, time.time(), type(e).__name__ + ": " + str(e)[:200]))
                time.sleep(0.2)
                continue
            t1 = time.time()
            sig = tuple(sorted((p.id, p.slot, mname(p.machine_id), p.state, bool(p.ready), tuple(p.addresses)) for p in pods))
            i = self.index.get(sig)
            if i is None:
                i = self.index[sig] = len(self.sigs)
                self.sigs.append(sig)
            self.polls.append((t0, t1, i))
            self.latest = pods
            listed = frozenset(p.slot for p in pods if p.ready and p.state == "ready")
            if listed != self.listed:
                self.listed = listed
                self.listed_change_hi = t1
            time.sleep(max(0.0, 0.05 - (t1 - t0)))

    def dump(self):
        return {"polls": [list(p) for p in self.polls], "sigs": [[list(r) for r in s] for s in self.sigs],
                "sig_fields": ["id", "slot", "machine", "state", "ready", "addresses"], "errors": self.errors}


def listed(poller):
    return sorted(p.slot for p in poller.latest if p.ready and p.state == "ready")


def wait_for(description, predicate, timeout):
    live.wait_until(description, predicate, timeout, every=0.5)


def hold_until_settled(poller, label):
    """Wait until the last change of the listed set was read, 5 s ago, plus HOLD s."""
    hi = poller.listed_change_hi
    end = hi + 5.0 + HOLD
    say(f"{label}: listed {listed(poller)}, last change read at {hi:.3f}; holding until +{end - time.time():.1f} s")
    while time.time() < end:
        if poller.listed_change_hi != hi:  # another change arrived: settle again from it
            hi = poller.listed_change_hi
            end = hi + 5.0 + HOLD
        time.sleep(0.25)


def container_of(slot, machine):
    out = live.mx(machine, "docker", "ps", "-q", "--filter", f"label=nca.alloc=web/main/{slot}").split()
    if len(out) != 1:
        raise RuntimeError(f"slot {slot} on {machine}: {len(out)} containers")
    return out[0]


def toggle(pod_slot, machine, off):
    cid = container_of(pod_slot, machine)
    t0 = time.time()
    if off:
        live.mx(machine, "docker", "exec", cid, "touch", "/tmp/not_ready")
    else:
        live.mx(machine, "docker", "exec", cid, "rm", "-f", "/tmp/not_ready")
    t1 = time.time()
    RAW["toggles"].append({"slot": pod_slot, "machine": machine, "container": cid, "off": off, "t_before": t0, "t_after": t1})
    say(f"toggle slot {pod_slot} on {machine}: {'not ready' if off else 'ready'} (file set at {t1:.3f})")


def snapshot(tag):
    rows = []
    for m in MACHINES:
        ids = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc").split()
        if not ids:
            continue
        for c in json.loads(live.mx(m, "docker", "inspect", *ids)):
            lab = c["Config"].get("Labels", {})
            if lab.get("nca.alloc", "").startswith("web/"):
                rows.append({"machine": m, "id": c["Id"][:12], "alloc": lab.get("nca.alloc"), "allocated_at": lab.get("nca.allocated_at"),
                             "started_at": c["State"]["StartedAt"], "restart_count": c["RestartCount"], "pid": c["State"]["Pid"],
                             "status": c["State"]["Status"]})
    RAW["snapshots"][tag] = {"t": time.time(), "containers": rows}


def pod_logs(tag):
    for m in MACHINES:
        for cid in live.mx(m, "docker", "ps", "-q", "--filter", "label=nca.alloc").split():
            alloc = live.mx(m, "docker", "inspect", "-f", '{{index .Config.Labels "nca.alloc"}}@{{index .Config.Labels "nca.allocated_at"}}', cid).strip()
            if not alloc.startswith("web/"):
                continue
            txt = live.mx(m, "docker", "logs", cid, check=False, timeout=120)
            name = f"{tag}_{m}_{alloc.replace('/', '-')}.log.gz"
            with gzip.open(os.path.join(OUT, "podlogs", name), "wt") as f:
                f.write(txt)


def sqlite(machine, db, sql):
    return live.mx(machine, "sqlite3", "-readonly", f"/var/lib/nca/{db}", sql, timeout=300)


def leader_machine():
    return "m" + str(int(live.cli("m1", "cluster", "status")["leader_id"]))


def route_ready(m):
    import http.client
    c = http.client.HTTPConnection(live.ip_of(m), 80, timeout=5)
    try:
        c.request("GET", "/?probe=1", headers={"Host": DOMAIN, "Connection": "close"})
        r = c.getresponse()
        body = json.loads(r.read())
        return r.status == 200 and body.get("app") == "web"
    except Exception:
        return False
    finally:
        c.close()


def collect_truth(leader, idx0, seq0):
    """The raft log rows and events that concern web pods (and every machine's view-loaded report) after the start."""
    rows = []
    for line in sqlite(leader, "raft.db", f"select idx||'|'||entry from log where idx > {idx0} order by idx").splitlines():
        idx, _, rest = line.partition("|")
        try:
            e = json.loads(rest)
        except ValueError:
            continue
        p = e.get("payload", {}).get("Normal")
        if not p:
            continue

        def flat(c):
            if c.get("type") == "batch":
                for x in c["commands"]:
                    yield from flat(x)
            else:
                yield c
        for c in flat(p["command"]):
            s = json.dumps(c)
            typ = c.get("type")
            if "web/main/" in s or typ in ("record_view_loaded", "deploy_resources"):
                row = {"idx": int(idx), "at": p["at"], "type": typ}
                for k in ("instance", "generation", "machine", "allocated_at", "status", "message", "confirmed", "index"):
                    if k in c:
                        row[k] = c[k]
                rows.append(row)
    events = []
    for line in sqlite(leader, "state.db", f"select seq||'|'||type||'|'||ts||'|'||data from event where seq > {seq0} order by seq").splitlines():
        seq, typ, ts, data = line.split("|", 3)
        events.append({"seq": int(seq), "type": typ, "ts": int(ts), "data": json.loads(data)})
    return {"log": rows, "events": events, "idx0": idx0, "seq0": seq0}


def main():
    cluster = cluster_at("m2")
    RAW["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "hold_s": HOLD, "pre_s": PRE, "rate": RATE}
    uptime("start")
    machines = [{"id": m.id, "address": m.address, "ingress": m.ingress, "role": m.role, "state": m.state} for m in cluster.machines.list()]
    RAW["machines"] = machines
    say("machines: " + json.dumps([(m["id"][-2:], m["address"], m["ingress"], m["state"]) for m in machines]))
    leader = leader_machine()
    RAW["leader"] = leader
    idx0 = int(sqlite(leader, "raft.db", "select max(idx) from log").strip())
    seq0 = int(sqlite(leader, "state.db", "select coalesce(max(seq),0) from event").strip() or 0)
    say(f"leader {leader}, log index {idx0}, event seq {seq0} before the deploy")

    poller = Poller(leader)
    poller.start()
    mark("deploy3")
    cluster.deploy(web(3)).wait_ready(timeout="300s")
    wait_for("3 listed", lambda: listed(poller) == [0, 1, 2], 120)
    RAW["pods_deployed"] = [pod_row(p) for p in poller.latest]
    say("pods: " + json.dumps(RAW["pods_deployed"]))
    by_slot = {p["slot"]: p for p in RAW["pods_deployed"]}
    ing_machine = by_slot[0]["machine"]
    m3_pods = [p for p in RAW["pods_deployed"] if p["machine"] == "m3"]
    if ing_machine not in INGRESS or len(m3_pods) != 1:
        raise RuntimeError(f"placement: slot 0 on {ing_machine}, pods on m3: {len(m3_pods)}")
    slot_a, slot_b = 0, m3_pods[0]["slot"]
    snapshot("ready3")

    # both ingress machines serve the route (not part of the 4,000)
    wait_for("both ingress machines serve /", lambda: all(route_ready(m) for m in INGRESS), 180)
    mark("route_ready")

    # the timed part: wait for a load average below LOAD_LIMIT, up to LOAD_WAIT s
    waited0 = time.time()
    while True:
        l1 = float(open("/proc/loadavg").read().split()[0])
        if l1 < LOAD_LIMIT or time.time() - waited0 > LOAD_WAIT:
            break
        time.sleep(5)
    RAW["load_gate"] = {"loadavg1": l1, "waited_s": round(time.time() - waited0, 1), "limit": LOAD_LIMIT, "below": l1 < LOAD_LIMIT}
    say(f"load gate: 1-minute load average {l1} after waiting {time.time() - waited0:.0f} s (limit {LOAD_LIMIT})")

    start = time.time() + 3
    stop_file = os.path.join(OUT, "stop")
    if os.path.exists(stop_file):
        os.remove(stop_file)
    loaders = []
    for m in INGRESS:
        loaders.append(subprocess.Popen([sys.executable, os.path.join(HERE, "load.py"), m, live.ip_of(m), str(RATE), DOMAIN,
                                         repr(start), stop_file, os.path.join(OUT, f"req_{m}.jsonl")]))
    mark("load_start", planned_start=start)
    time.sleep(max(0, start - time.time()) + PRE)
    uptime("timed_start")

    # cycle 1: a pod on an ingress machine
    pre = {"t_before": time.time()}
    now_pods = cluster.apps.pods("web")
    pre["t_after"] = time.time()
    pre["pods"] = [pod_row(p) for p in now_pods]
    RAW["precondition"] = pre
    ok = sorted(p.slot for p in now_pods if p.ready and p.state == "ready") == [0, 1, 2]
    say(f"precondition read from the API at {pre['t_after']:.3f}: ready slots {[p['slot'] for p in pre['pods'] if p['ready']]} -> {'ok' if ok else 'NOT 3 READY'}")
    if not ok:
        raise RuntimeError("precondition: 3 pods ready before the first toggle")
    mark("c1_off_asked", slot=slot_a, machine=by_slot[slot_a]["machine"])
    toggle(slot_a, by_slot[slot_a]["machine"], True)
    wait_for("c1 pod not listed", lambda: slot_a not in listed(poller), 120)
    hold_until_settled(poller, "cycle 1, not ready")
    mark("c1_on_asked", slot=slot_a)
    toggle(slot_a, by_slot[slot_a]["machine"], False)
    wait_for("c1 pod listed", lambda: listed(poller) == [0, 1, 2], 120)
    hold_until_settled(poller, "cycle 1, ready again")

    # cycle 2: the pod on the machine without ingress
    pre2 = [pod_row(p) for p in cluster.apps.pods("web")]
    RAW["precondition_c2"] = {"t": time.time(), "pods": pre2}
    mark("c2_off_asked", slot=slot_b, machine="m3")
    toggle(slot_b, "m3", True)
    wait_for("c2 pod not listed", lambda: slot_b not in listed(poller), 120)
    hold_until_settled(poller, "cycle 2, not ready")
    mark("c2_on_asked", slot=slot_b)
    toggle(slot_b, "m3", False)
    wait_for("c2 pod listed", lambda: listed(poller) == [0, 1, 2], 120)
    hold_until_settled(poller, "cycle 2, ready again")

    # scale 3 to 5
    snapshot("before_scale_up")
    mark("scale5_asked")
    cluster.deploy(web(5))
    wait_for("5 listed", lambda: listed(poller) == [0, 1, 2, 3, 4], 300)
    RAW["pods_scale5"] = [pod_row(p) for p in poller.latest]
    hold_until_settled(poller, "scale 5")

    # scale 5 to 2, by redeploy
    snapshot("before_scale_down")
    pod_logs("before_scale_down")
    mark("scale2_asked")
    cluster.deploy(web(2))
    wait_for("2 pods, listed [0, 1]", lambda: listed(poller) == [0, 1] and len(poller.latest) == 2, 300)
    hold_until_settled(poller, "scale 2")
    snapshot("end")
    mark("end_of_steps")

    # stop
    time.sleep(1)
    open(stop_file, "w").close()
    for p in loaders:
        p.wait(timeout=120)
    mark("load_stopped")
    pod_logs("end")
    poller.stop.set()
    time.sleep(0.3)
    RAW["poll"] = poller.dump()
    uptime("end")
    RAW["leader_end"] = leader_machine()
    truth = collect_truth(leader, idx0, seq0)
    with open(os.path.join(OUT, "truth.json"), "w") as f:
        json.dump(truth, f, indent=0)
    say(f"truth: {len(truth['log'])} log rows, {len(truth['events'])} events")
    save()


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:
        RAW["notes"].append(f"FAILED {type(e).__name__}: {e}")
        open(os.path.join(OUT, "stop"), "w").close()   # the load generators end too
        save()
        raise
