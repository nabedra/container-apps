#!/usr/bin/env python3
"""COR-208 on a live cluster: labels, handler, route and connection changes leave pods running.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live prepare && live enroll`` (see run.sh).
The expectations are in expectations.md (written before the first run). Steps, in order, every one a single
``cluster.deploy`` of the 3-pod app ``web`` (and the job ``h208`` in steps 2 and 3):

  1 labels  2 handler added  3 handler changed  4 route added (/c)  5 route path changed (/b -> /d)
  6 route removed (/c)  7 connection deployed (connects_to peer)  8 connection removed  9 image change (positive control)

Before each step and after it: the app's container IDs (the 4 machines' own Docker), ``AppStatus``, the pods, the
cluster revision, the history. Docker ``start`` events of every machine are kept from before the first deploy (the
runtime start counter). ``apps.status`` is read every 100 ms for the whole run (ready pods). 20 requests per second go to
``web208.test/stay`` through both ingress machines from before step 1 to the end of step 8; 10 per second to each other
route while it is not the one being changed; route steps keep 20 per second per ingress machine on the changed paths.

Usage: run.py OUT_DIR      (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Environment: C208_QUICK=1 shortens the waits (shake-out only). Writes OUT_DIR/results.json, run.log and raw files. Exit
status 1 when a required check fails. The admin key is read by live.py and never printed.
"""
import collections
import concurrent.futures
import gzip
import http.client
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Job, Route  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
QUICK = os.environ.get("C208_QUICK") == "1"
MACHINES = ["m1", "m2", "m3", "m4"]
INGRESS = ["m1", "m2"]
REG = f"{live.SUBNET}.29:5000"
IMG = f"{REG}/live/py:3.11"
IMG2 = f"{REG}/live/py:3.11b"
BUSY = f"{REG}/live/busybox:stable"
HOST = "web208.test"
SETTLE = 4.0 if QUICK else 15.0        # seconds after the deploy call returns that a step is watched
PROBE_AFTER = 6.0 if QUICK else 12.0   # route probes run this long after the call returns
FLOW_LIMIT = 20.0 if QUICK else 45.0
BOUND = 10.0
RATE = 20.0
SIDE_RATE = 10.0
SRC = open(os.path.join(HERE, "backend.py")).read()
T0 = time.monotonic()
RESULTS = {"checks": [], "steps": {}, "timeline": [], "streams": {}, "quick": QUICK}
LOG = open(os.path.join(OUT, "run.log"), "w")


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def jdefault(v):
    return str(v)


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=jdefault)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    say(("PASS " if ok else "FAIL ") + ("" if required else "(not required) ") + name,
        json.dumps(data, default=jdefault, sort_keys=True)[:700] if data else "")


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": loadavg(), "event": name, **data})
    say("note", name, json.dumps(data, default=jdefault)[:500])


KEY = live.api_key()
_local = threading.local()


def api():
    """A client of this thread (the SDK client is not shared between the threads of this check)."""
    if not hasattr(_local, "c"):
        _local.c = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=KEY, timeout="8s")
    return _local.c


def parallel(fn, items):
    with concurrent.futures.ThreadPoolExecutor(len(items)) as ex:
        return dict(zip(items, ex.map(fn, items)))


# ------------------------------------------------------------------------------ the machines' own Docker

def inspect_machine(m):
    script = ("ids=$(docker ps -a -q --no-trunc); [ -z \"$ids\" ] || docker inspect --format "
              "'{{.Id}}|{{index .Config.Labels \"nca.alloc\"}}|{{.State.Status}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.Name}}' $ids")
    rows = []
    for line in live.mx(m, "sh", "-c", script).splitlines():
        cid, alloc, state, started, restarts, name = line.split("|")
        alloc = "" if alloc == "<no value>" else alloc
        rows.append({"id": cid, "app": alloc.split("/")[0] if alloc else None, "alloc": alloc, "state": state,
                     "started_at": started, "restarts": int(restarts), "name": name})
    return sorted(rows, key=lambda r: r["id"])


def web_containers():
    snap = parallel(inspect_machine, MACHINES)
    return sorted(({"id": r["id"], "machine": m, "state": r["state"], "restarts": r["restarts"], "started_at": r["started_at"],
                    "alloc": r["alloc"]} for m, rows in snap.items() for r in rows if r["app"] == "web"), key=lambda r: r["id"])


def start_event_logs():
    for m in MACHINES:
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "-c",
                        "echo $$ > /tmp/c208.pid; exec docker events --format '{{json .}}' > /tmp/c208-events.log 2>&1"], check=True)


def stop_event_logs():
    for m in MACHINES:
        live.mx(m, "sh", "-c", "kill $(cat /tmp/c208.pid)", check=False)


def fetch_events():
    logs = parallel(lambda m: live.mx(m, "cat", "/tmp/c208-events.log", timeout=60), MACHINES)
    out = []
    for m, text in logs.items():
        for line in text.splitlines():
            if not line.startswith("{"):
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("Type") != "container":
                continue
            a = e.get("Actor", {}).get("Attributes", {})
            alloc = a.get("nca.alloc", "")
            out.append({"t": e.get("timeNano", 0) / 1e9, "m": m, "action": e.get("Action", "").split(":")[0], "id": e["Actor"]["ID"],
                        "app": alloc.split("/")[0] if alloc else None, "alloc": alloc})
    return sorted(out, key=lambda x: x["t"]), logs


def count(events, action, t0=None, t1=None, app="web"):
    return sum(1 for e in events if e["app"] == app and e["action"] == action and (t0 is None or e["t"] >= t0) and (t1 is None or e["t"] <= t1))


# ------------------------------------------------------------------------------ the API

def state_now():
    c = api()
    st = c.apps.status("web")
    pods = c.apps.pods("web")
    app = c.apps.get("web")
    hist = c.apps.history("web", limit=500)
    return {"t": time.time(), "generation": st.generation, "ready_pods": st.ready_pods, "desired_pods": st.desired_pods,
            "running_pods": st.running_pods, "pending_pods": st.pending_pods, "state": st.state, "app_revision": st.revision,
            "cluster_revision": c.status().revision, "history": [r.id for r in hist], "labels": dict(app.labels),
            "version": getattr(app, "version", None),
            "pods": sorted(({"id": p.id, "slot": p.slot, "generation": p.generation, "ready": p.ready, "state": p.state,
                             "machine": p.machine_id, "address": list(p.addresses)} for p in pods), key=lambda p: p["id"]),
            "containers": web_containers()}


class Sampler:
    """``apps.status("web")`` every 100 ms for the whole run, read by sampler.py in a process of its own."""

    def __init__(self):
        self.path = os.path.join(OUT, "samples.jsonl")
        self.proc = None
        self._cache = ([], 0)

    def start(self):
        self.proc = subprocess.Popen([sys.executable, os.path.join(HERE, "sampler.py"), self.path])
        end = time.time() + 30
        while time.time() < end and not self.samples:
            time.sleep(0.1)
        return self

    @property
    def samples(self):
        rows, pos = self._cache
        try:
            with open(self.path) as f:
                f.seek(pos)
                data = f.read()
        except OSError:
            return rows
        done = data.rfind("\n") + 1
        for line in data[:done].splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
        self._cache = (rows, pos + done)
        return rows

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(30)
            except subprocess.TimeoutExpired:
                self.proc.kill()


# ------------------------------------------------------------------------------ the requests

def fetch(machine, path, timeout=5.0):
    rec = {"m": machine, "path": path, "t0": time.time()}
    c = http.client.HTTPConnection(live.ip_of(machine), 80, timeout=timeout)
    try:
        c.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", HOST)
        c.putheader("Connection", "close")
        c.putheader("User-Agent", "cor208")
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        rec["status"] = r.status
        try:
            e = json.loads(body)
            rec["app"], rec["target"], rec["pod"] = e.get("app"), e.get("target"), e.get("pod")
        except ValueError:
            rec["body"] = body[:60].decode("latin-1")
    except Exception as e:  # noqa: BLE001
        rec["err"] = f"{type(e).__name__}: {str(e)[:80]}"
    finally:
        c.close()
    rec["t1"] = time.time()
    return rec


def serving(r):
    return r.get("status") == 200 and r.get("app") == "web" and r.get("target") == r["path"]


class Hammer:
    """``rate`` requests per second to ``path``, alternating over ``machines``; every request on its own connection."""

    def __init__(self, name, path, rate, machines):
        self.name, self.path, self.rate, self.machines = name, path, rate, list(machines)
        self.records, self.halt, self.lock = [], threading.Event(), threading.Lock()
        self.t_start = self.t_stop = None
        self.th = None

    def start(self):
        self.t_start = time.time()
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()
        return self

    def _one(self, m):
        r = fetch(m, self.path)
        with self.lock:
            self.records.append(r)

    def _run(self):
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=32)
        base = time.monotonic()
        i = 0
        while not self.halt.is_set():
            d = base + i / self.rate - time.monotonic()
            if d > 0 and self.halt.wait(d):
                break
            pool.submit(self._one, self.machines[i % len(self.machines)])
            i += 1
        self.sent = i
        pool.shutdown(wait=True)

    def stop(self):
        self.halt.set()
        self.t_stop = time.time()
        if self.th:
            self.th.join(60)
        self.records.sort(key=lambda r: r["t0"])
        return self

    def window(self, t0=None, t1=None, machine=None):
        return [r for r in self.records if (t0 is None or r["t0"] >= t0) and (t1 is None or r["t0"] < t1) and (machine is None or r["m"] == machine)]


def failed_of(records):
    return [r for r in records if not serving(r)]


def add_analysis(recs, t_send):
    """The route was added by the call that began at ``t_send``: when did it first answer, and did it keep answering?"""
    ok = [r for r in recs if serving(r) and r["t0"] >= t_send - 0.05]
    early = [r for r in recs if serving(r) and r["t0"] < t_send - 0.05]
    if not ok:
        return {"first_answer_s": None, "served_before_call": len(early), "later_failures": None, "requests": len(recs)}
    first = ok[0]
    later = [r for r in recs if r["t0"] > first["t0"] and not serving(r)]
    return {"first_answer_s": round(first["t1"] - t_send, 3), "first_answer_sent_s": round(first["t0"] - t_send, 3),
            "served_before_call": len(early), "later_failures": len(later), "requests": len(recs),
            "statuses_before": dict(collections.Counter(str(r.get("status") or r.get("err")) for r in recs if r["t0"] < first["t0"]))}


def remove_analysis(recs, t_send):
    """The route was removed by the call that began at ``t_send``: when did the last answer of ``web`` end and what follows."""
    served = [r for r in recs if serving(r)]
    if not recs:
        return {"stop_s": None, "requests": 0}
    last = served[-1] if served else None
    after = [r for r in recs if last is None or r["t0"] > last["t0"]]
    if not after:
        return {"stop_s": None, "requests": len(recs), "note": "still answering at the end"}
    first_non = after[0]
    return {"stop_s": round(max(0.0, first_non["t0"] - t_send), 3), "last_answer_sent_s": None if last is None else round(last["t0"] - t_send, 3),
            "requests": len(recs), "answered_before": len(served), "requests_after_stop": len(after),
            "statuses_after": dict(collections.Counter(str(r.get("status") or r.get("err")) for r in after))}


# ------------------------------------------------------------------------------ flows (steps 7 and 8)

FLOW_CODE = ("import socket,sys\n"
             "try:\n s=socket.create_connection((sys.argv[1],8080),timeout=3); s.close(); print('open')\n"
             "except Exception as e: print('closed', type(e).__name__)\n"
             "try: print(socket.gethostbyname('peer.internal'))\n"
             "except Exception as e: print('noname')\n")


def flow_probe(containers, peer_ip):
    """From each running ``web`` container: can it connect to the peer pod, does ``peer.internal`` resolve."""
    def one(c):
        r = subprocess.run(["docker", "exec", live.container(c["machine"]), "docker", "exec", c["id"], "python3", "-c", FLOW_CODE, peer_ip],
                           capture_output=True, text=True, timeout=30)
        lines = r.stdout.split("\n")
        return {"id": c["id"][:12], "machine": c["machine"], "connect": (lines[0] if lines else "") or f"error rc={r.returncode} {r.stderr[:80]}",
                "name": (lines[1] if len(lines) > 1 else "")}
    rows = list(concurrent.futures.ThreadPoolExecutor(len(containers)).map(one, containers))
    return {"t": time.time(), "rows": rows, "open": sum(1 for x in rows if x["connect"] == "open"),
            "named": sum(1 for x in rows if x["name"] not in ("noname", ""))}


# ------------------------------------------------------------------------------ the sequence

def web_app(labels, routes, connects_to=None, image=IMG):
    return App("web", image=image, command=["python3", "-u", "-c", SRC], port=8080, health="/__nca_health", scale=3,
               env={"APP_NAME": "web"}, labels=labels, routes=routes, connects_to=connects_to,
               reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s")


def route(path):
    return Route(HOST, path=path, https=False)


JOBS = {
    "h1": Job("h208", image=BUSY, command=["true"], on=["machine.left"], reserved_cpu=0.1, reserved_memory="32Mi"),
    "h2": Job("h208", image=BUSY, command=["sh", "-c", "echo changed"], env={"STEP": "3"}, on=["machine.left"],
              reserved_cpu=0.1, reserved_memory="32Mi"),
}
LABELS0 = {"tier": "a"}
LABELS1 = {"tier": "b", "team": "x"}

SAMPLER = None
STEPS = {}
BASE = {}
HAMMERS = {}


def sample_window(t0, t1):
    s = [x for x in SAMPLER.samples if x["t"] >= t0 and x["t"] <= t1]
    ok = [x for x in s if "error" not in x]
    gaps = [b["t"] - a["t"] for a, b in zip(s, s[1:])]
    return {"n": len(s), "errors": len(s) - len(ok), "ready_values": dict(collections.Counter(x["ready"] for x in ok)),
            "gen_values": dict(collections.Counter(x["gen"] for x in ok)), "max_gap_s": round(max(gaps), 3) if gaps else None,
            "min_ready": min((x["ready"] for x in ok), default=None)}


def judge_unchanged(tag, before, after, ev, t_a, t_b, required=True):
    """The record's four sentences after a step, against ``before`` (the state before step 1). Returns a dict of booleans."""
    ids0 = {c["id"] for c in before["containers"]}
    ids1 = {c["id"] for c in after["containers"]}
    running = all(c["state"] == "running" for c in after["containers"])
    restarts = {c["id"]: c["restarts"] for c in before["containers"]} == {c["id"]: c["restarts"] for c in after["containers"] if c["id"] in ids0}
    starts_window = count(ev, "start", t_a, t_b)
    starts_total = count(ev, "start")
    win = sample_window(t_a - 0.5, t_b)
    res = {
        "ids_unchanged": ids0 == ids1 and len(ids1) == 3 and running and restarts,
        "generation_unchanged": after["generation"] == before["generation"] and {p["generation"] for p in after["pods"]} == {before["generation"]} and len(after["pods"]) == 3,
        "starts_unchanged": starts_window == 0 and starts_total == BASE["starts_total"],
        "ready_3_all_samples": win["n"] > 0 and win["errors"] == 0 and set(win["ready_values"]) == {3} and set(win["gen_values"]) == {before["generation"]},
    }
    data = {"container_ids_before": sorted(i[:12] for i in ids0), "container_ids_after": sorted(i[:12] for i in ids1),
            "generation_before": before["generation"], "generation_after": after["generation"],
            "pod_generations_after": sorted({p["generation"] for p in after["pods"]}),
            "starts_in_window": starts_window, "starts_total": starts_total, "stops_in_window": count(ev, "die", t_a, t_b),
            "containers_of_web_incl_stopped": len(ids1), "samples": win, "ready_pods_after": after["ready_pods"]}
    return res, data


def pre_step(name):
    ev, _ = fetch_events()
    return {"before": state_now(), "ev0": len(ev), "name": name}


def run_step(name, resources, *, add=(), remove=(), flow_expect=None, peer_ip=None, at_send=None):
    """One deploy call; routes in ``add`` must start answering and routes in ``remove`` stop, probed on both ingress machines.
    ``at_send`` is called right before the call (it stops a stream of a route this step changes)."""
    say(f"--- step {name}")
    before = state_now()
    probes = {}
    for kind, paths in (("add", add), ("remove", remove)):
        for p in paths:
            for m in INGRESS:
                probes[(kind, p, m)] = Hammer(f"probe-{kind}-{p}-{m}", p, RATE, [m]).start()
    flows = []
    stop_flow = threading.Event()
    flow_th = None
    if flow_expect is not None:
        def watch():
            conts = [c for c in before["containers"] if c["state"] == "running"]
            while not stop_flow.is_set():
                try:
                    flows.append(flow_probe(conts, peer_ip))
                except Exception as e:  # noqa: BLE001
                    flows.append({"t": time.time(), "error": f"{type(e).__name__}: {str(e)[:100]}"})
                stop_flow.wait(0.3)
        flow_th = threading.Thread(target=watch, daemon=True)
        flow_th.start()
        time.sleep(1.5)  # a few probes before the call
    if at_send:
        at_send()
    t_send = time.time()
    dep = api().deploy(*resources)
    t_ret = time.time()
    note(f"{name}: deploy returned", took_s=round(t_ret - t_send, 3), action=dep.action, revision=dep.revision, id=dep.id)
    deadline = t_ret + max(SETTLE, PROBE_AFTER if (add or remove) else 0)
    while time.time() < deadline:
        time.sleep(0.25)
    if flow_expect is not None:
        want = flow_expect  # "open" or "closed": wait until all 3 pods have it, at most FLOW_LIMIT after the call
        end = t_ret + FLOW_LIMIT
        while time.time() < end:
            last = [f for f in flows if "rows" in f]
            if last and ((want == "open" and last[-1]["open"] == 3) or (want == "closed" and last[-1]["open"] == 0)) and time.time() >= deadline:
                break
            time.sleep(0.5)
        stop_flow.set()
        flow_th.join(60)
    for h in probes.values():
        h.stop()
    t_end = time.time()
    after = state_now()
    ev, _ = fetch_events()
    res, data = judge_unchanged(name, BASE["state"], after, ev, t_send - 0.0, t_end)
    changes = [{"action": c.action, "kind": c.kind, "id": c.resource_id, "requires_rollout": c.requires_rollout, "diff_keys": sorted(c.diff)}
               for c in dep.changes]
    rec = {"name": name, "t_send": t_send, "t_return": t_ret, "t_end": t_end, "load_start": None, "deploy_action": dep.action,
           "deploy_revision": dep.revision, "changes": changes, "cluster_revision_before": before["cluster_revision"],
           "cluster_revision_after": after["cluster_revision"], "history_before": len(before["history"]), "history_after": len(after["history"]),
           "web_version_before": before["version"], "web_version_after": after["version"], "judged": res, **data}
    rec["probes"] = {}
    for (kind, p, m), h in probes.items():
        recs = h.records
        rec["probes"][f"{kind} {p} {m}"] = (add_analysis if kind == "add" else remove_analysis)(recs, t_send)
    if flow_expect is not None:
        rec["flows"] = [{"t": round(f["t"] - t_send, 2), **({k: f[k] for k in ("open", "named")} if "rows" in f else {"error": f["error"]})} for f in flows]
        rec["flow_rows_last"] = flows[-1].get("rows") if flows and "rows" in flows[-1] else None
        before_flows = [f for f in flows if "rows" in f and f["t"] < t_send]
        after_flows = [f for f in flows if "rows" in f and f["t"] >= t_send]
        rec["flow_before_open"] = [f["open"] for f in before_flows]
        rec["flow_before_named"] = [f["named"] for f in before_flows]
        reach = next((round(f["t"] - t_send, 2) for f in after_flows if (f["open"] == 3 if flow_expect == "open" else f["open"] == 0)), None)
        rec["flow_all_changed_after_s"] = reach
        rec["flow_name_changed_after_s"] = next((round(f["t"] - t_send, 2) for f in after_flows if (f["named"] == 3 if flow_expect == "open" else f["named"] == 0)), None)
        rec["flow_after_open_final"] = after_flows[-1]["open"] if after_flows else None
    RESULTS["steps"][name] = rec
    STEPS[name] = rec
    save()
    return rec, dep, probes


def judge_steady(name, rec):
    j = rec["judged"]
    for k, v in j.items():
        check(f"{name}: {k}", v, **{kk: rec[kk] for kk in (("container_ids_before", "container_ids_after") if k == "ids_unchanged" else
                                    ("generation_before", "generation_after", "pod_generations_after") if k == "generation_unchanged" else
                                    ("starts_in_window", "starts_total", "stops_in_window") if k == "starts_unchanged" else ("samples",))})
    bad = [c for c in rec["changes"] if c["requires_rollout"]]
    check(f"{name}: no Change of the receipt has requires_rollout true", not bad, changes=rec["changes"])
    inc = rec["cluster_revision_after"] - rec["cluster_revision_before"]
    check(f"{name}: the cluster revision rose by exactly 1", inc == 1, revision_before=rec["cluster_revision_before"], revision_after=rec["cluster_revision_after"],
          deploy_revision=rec["deploy_revision"])
    check(f"{name}: no sample gap of a second or more (harness)", (rec["samples"]["max_gap_s"] or 0) < 1.0, samples=rec["samples"])


def retry(fn, tries=6, pause=2.0):
    """``fn()``; a transient failure of a helper under load (a docker exec or an API call) is tried again, up to ``tries`` times."""
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            say(f"retry {i + 1}/{tries}: {type(e).__name__}: {str(e)[:100]}")
            if i == tries - 1:
                raise
            time.sleep(pause)


def positive_control(image):
    """Step 9: an image change of ``web``. Waits until the rollout is over (new generation on all 3 pods, all ready, no
    container of the old generation left), then the same checks as for steps 1 to 8 are evaluated and must come out false."""
    say("--- step 9 positive control")
    before = retry(state_now)
    old_ids = {c["id"] for c in before["containers"]}
    tb = time.time()
    s9 = Hammer("stay-during-image-change", "/stay", RATE, INGRESS).start()
    dep = api().deploy(web_app(LABELS1, [route("/stay"), route("/d")], image=image))
    surge = {"max_web_containers": 0, "polls": 0, "poll_errors": 0}
    end = time.time() + 400
    done_at = None
    while time.time() < end:
        try:
            run_now = [c for c in web_containers() if c["state"] == "running"]
            surge["max_web_containers"] = max(surge["max_web_containers"], len(run_now))
            st = api().apps.status("web")
            pods = api().apps.pods("web")
            surge["polls"] += 1
            if (st.generation > before["generation"] and st.ready_pods == 3 and st.state == "ready" and len(pods) == 3
                    and all(p.generation == st.generation and p.ready for p in pods) and not ({c["id"] for c in run_now} & old_ids)):
                done_at = time.time()
                break
        except Exception as e:  # noqa: BLE001
            surge["poll_errors"] += 1
            say("positive control poll:", type(e).__name__, str(e)[:100])
        time.sleep(0.5)
    note("positive control: rollout over", seconds_after_call=None if done_at is None else round(done_at - tb, 1), surge=surge)
    time.sleep(SETTLE if not QUICK else 2)
    s9.stop()
    t_end = time.time()
    after = retry(state_now)
    ev, _ = retry(fetch_events)
    res, data = judge_unchanged("9", BASE["state"], after, ev, tb, t_end)
    new_running = [c for c in after["containers"] if c["state"] == "running"]
    changes9 = [{"action": c.action, "kind": c.kind, "id": c.resource_id, "requires_rollout": c.requires_rollout, "diff_keys": sorted(c.diff)} for c in dep.changes]
    RESULTS["steps"]["9 image change"] = {"judged": res, **data, "changes": changes9, "surge": surge, "t_start": tb, "t_end": t_end,
                                         "rollout_over_after_s": None if done_at is None else round(done_at - tb, 1),
                                         "new_running_ids": sorted(c["id"][:12] for c in new_running), "old_ids": sorted(i[:12] for i in old_ids),
                                         "stay_during": {"sent": len(s9.records), "failed": len(failed_of(s9.records))},
                                         "starts_in_window": count(ev, "start", tb, t_end),
                                         "old_still_running": sorted(c["id"][:12] for c in after["containers"] if c["id"] in old_ids and c["state"] == "running")}
    d9 = RESULTS["steps"]["9 image change"]
    check("9 positive control: the 3 old container IDs are gone and 3 new ones run", len(new_running) == 3 and not ({c["id"] for c in new_running} & old_ids),
          old_ids=d9["old_ids"], new_ids=d9["new_running_ids"], old_still_running=d9["old_still_running"], rollout_over_after_s=d9["rollout_over_after_s"])
    check("9 positive control: the generation is above the earlier one on the app and on the 3 pods", after["generation"] > before["generation"]
          and {p["generation"] for p in after["pods"]} == {after["generation"]}, before=before["generation"], after=after["generation"])
    check("9 positive control: at least 3 start events of web in the step", d9["starts_in_window"] >= 3, starts=d9["starts_in_window"], surge=surge)
    check("9 positive control: ready pods are 3 at its end", after["ready_pods"] == 3, ready=after["ready_pods"])
    check("9 positive control: the Change of the image has requires_rollout True", any(c["kind"] == "app" and c["requires_rollout"] for c in changes9), changes=changes9)
    check("9 positive control: the checks of steps 1 to 8 come out false on it (ids, generation, start counter)",
          not res["ids_unchanged"] and not res["generation_unchanged"] and not res["starts_unchanged"], judged=res)
    check("9 positive control: requests to /stay during the image change (reported)", True, required=False, sent=len(s9.records), failed=len(failed_of(s9.records)))
    return s9


def main():
    global SAMPLER
    uptime0 = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    note("start", uptime=uptime0)
    cluster = api()
    machines = cluster.machines.list()
    RESULTS["machines"] = [{"id": m.id, "address": m.address, "role": getattr(m, "role", None), "ingress": getattr(m, "ingress", None)} for m in machines]
    st0 = cluster.status()
    RESULTS["leader_id"] = st0.leader_id
    note("cluster", leader=st0.leader_id, voters=st0.voter_ids, revision=st0.revision)

    if os.environ.get("C208_ONLY") == "9":
        # Rerun of step 9 alone on the cluster of a run whose steps 1 to 8 are done: web is ready with 3 pods.
        start_event_logs()
        time.sleep(1.0)
        SAMPLER = Sampler().start()
        BASE["state"] = retry(state_now)
        BASE["starts_total"] = 0
        note("step 9 alone: state before", generation=BASE["state"]["generation"], containers=[c["id"][:12] for c in BASE["state"]["containers"]],
             ready=BASE["state"]["ready_pods"], image=cluster.apps.get("web").image)
        positive_control(os.environ.get("C208_IMAGE", IMG))
        SAMPLER.stop()
        stop_event_logs()
        RESULTS["uptime_end"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
        save()
        bad = [c for c in RESULTS["checks"] if c["required"] and not c["ok"]]
        say(f"checks: {len([c for c in RESULTS['checks'] if c['required']]) - len(bad)} of {len([c for c in RESULTS['checks'] if c['required']])} required hold")
        RESULTS["failed_required"] = [c["check"] for c in bad]
        save()
        return 1 if bad else 0

    start_event_logs()
    time.sleep(1.0)

    # ------------------------------------------------------------ setup
    peer = App("peer", image=IMG, command=["python3", "-u", "-c", SRC], port=8080, health="/__nca_health", scale=1,
               env={"APP_NAME": "peer"}, reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s")
    web = web_app(LABELS0, [route("/stay"), route("/b")])
    t = time.monotonic()
    cluster.deploy(peer, web).wait_ready(timeout="300s")
    live.wait_until("web and peer ready", lambda: cluster.apps.status("web").ready_pods == 3 and cluster.apps.status("peer").ready_pods == 1, 240, every=1)
    note("deployed and ready", seconds=round(time.monotonic() - t, 1))
    # routes loaded on both ingress machines (not part of the record)
    end = time.time() + 150
    while time.time() < end:
        if all(serving(fetch(m, p, 5)) for m in INGRESS for p in ("/stay", "/b")):
            break
        time.sleep(1)
    else:
        check("setup: /stay and /b serve on both ingress machines", False)
        save()
        return 1
    # the route that is not there yet answers 404 (so that "serves" can be told from "does not")
    pre = [fetch(m, p) for m in INGRESS for p in ("/c", "/d")]
    check("setup: /c and /d are not served before their steps (not the app's answer)", all(not serving(r) for r in pre),
          statuses=[(r["m"], r["path"], r.get("status"), r.get("app")) for r in pre])

    SAMPLER = Sampler().start()
    time.sleep(2)
    s0 = Hammer("stay", "/stay", RATE, INGRESS).start()
    sb = Hammer("b", "/b", SIDE_RATE, INGRESS).start()
    HAMMERS.update(stay=s0, b=sb)
    time.sleep(10 if not QUICK else 4)
    ev, _ = fetch_events()
    base = state_now()
    BASE["state"] = base
    BASE["starts_total"] = count(ev, "start")
    note("baseline", generation=base["generation"], ready=base["ready_pods"], containers=[c["id"][:12] for c in base["containers"]],
         starts_total=BASE["starts_total"], pods=[(p["id"], p["machine"]) for p in base["pods"]], revision=base["cluster_revision"])
    check("setup: the app has 3 pods ready, 3 containers, 3 start events", base["ready_pods"] == 3 and len(base["containers"]) == 3 and BASE["starts_total"] == 3,
          required=True, ready=base["ready_pods"], containers=len(base["containers"]), starts=BASE["starts_total"])
    check("setup: 2 routes on the app", len(cluster.apps.get("web").routes) == 2)
    base_fail = failed_of(s0.window()) + failed_of(sb.window())
    check("baseline: 10 s of traffic on /stay and /b without a failed request", not base_fail, failed=len(base_fail), sent=len(s0.records) + len(sb.records))
    peer_ip = cluster.apps.pods("peer")[0].addresses[0]

    # ------------------------------------------------------------ step 1: labels
    rec, dep, _ = run_step("1 labels", [web_app(LABELS1, [route("/stay"), route("/b")])])
    judge_steady("1 labels", rec)
    a = api().apps.get("web")
    lst = [x.id for x in api().apps.list(labels={"team": "x"})]
    hist = api().apps.history("web", limit=500)
    appchg = [c for c in rec["changes"] if c["kind"] == "app" and c["id"] == "web"]
    check("1 labels: a Change of the app `web` names labels and has requires_rollout False",
          len(appchg) == 1 and appchg[0]["requires_rollout"] is False and any(k.startswith("labels") for k in appchg[0]["diff_keys"]), changes=rec["changes"])
    check("1 labels: apps.get shows the new labels", dict(a.labels) == LABELS1, labels=dict(a.labels))
    check("1 labels: apps.list(labels={'team': 'x'}) has web", "web" in lst, listed=lst)
    check("1 labels: committed as a revision (history one longer, newest entry carries the new labels)",
          rec["history_after"] == rec["history_before"] + 1 and any(r.id == rec["deploy_revision"] and r.spec.get("labels") == LABELS1 for r in hist),
          history_before=rec["history_before"], history_after=rec["history_after"], newest_id=hist[0].id if hist else None,
          newest_labels=hist[0].spec.get("labels") if hist else None, deploy_revision=rec["deploy_revision"])

    # ------------------------------------------------------------ steps 2 and 3: handler
    rec, dep, _ = run_step("2 handler added", [web_app(LABELS1, [route("/stay"), route("/b")]), JOBS["h1"]])
    judge_steady("2 handler added", rec)
    j = api().jobs.get("h208")
    check("2 handler added: the job h208 exists with its event and command; no Change of kind app", j.on == ("machine.left",) and list(j.command or []) == ["true"]
          and not any(c["kind"] == "app" for c in rec["changes"]), on=list(j.on), command=list(j.command or []), changes=rec["changes"])
    rec, dep, _ = run_step("3 handler changed", [web_app(LABELS1, [route("/stay"), route("/b")]), JOBS["h2"]])
    judge_steady("3 handler changed", rec)
    j = api().jobs.get("h208")
    check("3 handler changed: the job shows the new command and env; no Change of kind app", list(j.command or []) == ["sh", "-c", "echo changed"] and dict(j.env).get("STEP") == "3"
          and not any(c["kind"] == "app" for c in rec["changes"]), command=list(j.command or []), changes=rec["changes"])

    # ------------------------------------------------------------ step 4: route added
    rec, dep, probes = run_step("4 route added", [web_app(LABELS1, [route("/stay"), route("/b"), route("/c")])], add=["/c"])
    judge_steady("4 route added", rec)
    for m in INGRESS:
        p = rec["probes"][f"add /c {m}"]
        check(f"4 route added: /c answers on {m} within {BOUND:.0f} s of the deploy call and keeps answering",
              p["first_answer_s"] is not None and p["first_answer_s"] <= BOUND and p["later_failures"] == 0 and p["served_before_call"] == 0, **p)
    sc = Hammer("c", "/c", SIDE_RATE, INGRESS).start()
    HAMMERS["c"] = sc

    # ------------------------------------------------------------ step 5: route path changed
    rec, dep, probes = run_step("5 route path changed", [web_app(LABELS1, [route("/stay"), route("/d"), route("/c")])], add=["/d"], remove=["/b"],
                                at_send=lambda: sb.stop())
    sb_end = rec["t_send"]
    judge_steady("5 route path changed", rec)
    for m in INGRESS:
        p = rec["probes"][f"add /d {m}"]
        check(f"5 route path changed: /d answers on {m} within {BOUND:.0f} s and keeps answering", p["first_answer_s"] is not None and p["first_answer_s"] <= BOUND
              and p["later_failures"] == 0 and p["served_before_call"] == 0, **p)
        p = rec["probes"][f"remove /b {m}"]
        check(f"5 route path changed: /b stops answering on {m} within {BOUND:.0f} s", p.get("stop_s") is not None and p["stop_s"] <= BOUND and p.get("requests_after_stop", 0) > 0, **p)
    sd = Hammer("d", "/d", SIDE_RATE, INGRESS).start()
    HAMMERS["d"] = sd

    # ------------------------------------------------------------ step 6: route removed
    rec, dep, probes = run_step("6 route removed", [web_app(LABELS1, [route("/stay"), route("/d")])], remove=["/c"], at_send=lambda: sc.stop())
    sc_end = rec["t_send"]
    judge_steady("6 route removed", rec)
    for m in INGRESS:
        p = rec["probes"][f"remove /c {m}"]
        check(f"6 route removed: /c stops answering on {m} within {BOUND:.0f} s", p.get("stop_s") is not None and p["stop_s"] <= BOUND and p.get("requests_after_stop", 0) > 0, **p)

    # ------------------------------------------------------------ steps 7 and 8: connection
    pre_flow = flow_probe([c for c in BASE["state"]["containers"] if c["state"] == "running"], peer_ip)
    check("7 connection: before it, none of the 3 pods connects to peer and the name does not resolve", pre_flow["open"] == 0 and pre_flow["named"] == 0,
          required=True, rows=pre_flow["rows"])
    rec, dep, probes = run_step("7 connection deployed", [web_app(LABELS1, [route("/stay"), route("/d")], connects_to=["peer"])], flow_expect="open", peer_ip=peer_ip)
    judge_steady("7 connection deployed", rec)
    chg = [c for c in rec["changes"] if c["kind"] == "app" and c["id"] == "web"]
    check("7 connection deployed: the app's Change names connects_to and has requires_rollout False", len(chg) == 1 and any(k.startswith("connects_to") for k in chg[0]["diff_keys"])
          and chg[0]["requires_rollout"] is False, changes=rec["changes"])
    check("7 connection deployed: all 3 pods connect to peer and resolve peer.internal", rec["flow_after_open_final"] == 3 and rec["flow_all_changed_after_s"] is not None,
          required=False, all_open_after_s=rec["flow_all_changed_after_s"], name_after_s=rec["flow_name_changed_after_s"], before_open=rec["flow_before_open"])
    rec, dep, probes = run_step("8 connection removed", [web_app(LABELS1, [route("/stay"), route("/d")])], flow_expect="closed", peer_ip=peer_ip)
    judge_steady("8 connection removed", rec)
    check("8 connection removed: all 3 pods are refused again", rec["flow_after_open_final"] == 0 and rec["flow_all_changed_after_s"] is not None, required=False,
          all_closed_after_s=rec["flow_all_changed_after_s"], name_after_s=rec["flow_name_changed_after_s"])
    t_steps_end = time.time()
    s0.stop()
    sd.stop()

    # ------------------------------------------------------------ live traffic over the steps
    first = STEPS["1 labels"]["t_send"]
    window_s0 = s0.window()
    dur = (s0.t_stop - s0.t_start)
    failed = failed_of(window_s0)
    RESULTS["streams"]["stay"] = {"sent": len(window_s0), "failed": len(failed), "duration_s": round(dur, 1), "rate": round(len(window_s0) / dur, 2),
                                  "per_machine": {m: len(s0.window(machine=m)) for m in INGRESS},
                                  "failed_detail": [{k: r.get(k) for k in ("m", "t0", "status", "err", "app", "target")} for r in failed[:30]]}
    check("live: 20 requests per second to /stay from before step 1 to the end of step 8, 0 failed requests", len(failed) == 0, **{k: v for k, v in RESULTS["streams"]["stay"].items() if k != "failed_detail"},
          failed_detail=RESULTS["streams"]["stay"]["failed_detail"][:5])
    check("live: the /stay stream sent at least 19 requests per second (harness)", len(window_s0) >= 19 * dur, sent=len(window_s0), duration_s=round(dur, 1))
    per_step = {}
    for name, r in STEPS.items():
        w = s0.window(r["t_send"] - 0.5, r["t_end"])
        per_step[name] = {"sent": len(w), "failed": len(failed_of(w))}
    RESULTS["streams"]["stay_per_step"] = per_step
    note("stay per step", **per_step)
    for nm, h, lo, hi in (("b", sb, sb.t_start, sb_end), ("c", sc, sc.t_start, sc_end), ("d", sd, sd.t_start, t_steps_end)):
        w = h.window(lo, hi)
        f = failed_of(w)
        RESULTS["streams"][nm] = {"sent": len(w), "failed": len(f), "from": round(lo, 3), "until": round(hi, 3),
                                  "failed_detail": [{k: r.get(k) for k in ("m", "t0", "status", "err", "app", "target")} for r in f[:10]]}
        check(f"live: the other route /{nm} answers every request while it is not the one being changed (10 per second)", len(f) == 0 and len(w) > 0,
              sent=len(w), failed=len(f), duration_s=round(hi - lo, 1))
    # the wide record of how the streams ended is kept in raw

    # ------------------------------------------------------------ step 9: positive control
    s9 = positive_control(IMG2)

    SAMPLER.stop()
    stop_event_logs()
    ev, logs = fetch_events()
    RESULTS["sampler"] = {"samples": len(SAMPLER.samples), "errors": sum(1 for s in SAMPLER.samples if "error" in s)}
    RESULTS["starts_total_final"] = count(ev, "start")
    RESULTS["uptime_end"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    note("end", uptime=RESULTS["uptime_end"], sampler=RESULTS["sampler"])

    # raw data, compact
    def compact(h):
        return [[round(r["t0"], 3), round(r["t1"] - r["t0"], 3), r["m"], r.get("status"), r.get("app"), r.get("target") == r["path"], r.get("err")] for r in h.records]
    raw = {"streams": {k: {"path": h.path, "rate": h.rate, "t_start": h.t_start, "t_stop": h.t_stop, "cols": ["t0", "dt", "machine", "status", "app", "target_ok", "err"], "rows": compact(h)}
                       for k, h in HAMMERS.items()},
           "image_stream": {"cols": ["t0", "dt", "machine", "status", "app", "target_ok", "err"], "rows": compact(s9)},
           "samples": [[round(s["t"], 3), s.get("ready"), s.get("gen"), s.get("state"), s.get("error")] for s in SAMPLER.samples],
           "sample_cols": ["t", "ready_pods", "generation", "state", "error"],
           "web_events": [e for e in ev if e["app"] == "web"],
           "baseline": BASE["state"]}
    with gzip.open(os.path.join(OUT, "raw.json.gz"), "wt") as f:
        json.dump(raw, f, default=jdefault)
    save()
    required = [c for c in RESULTS["checks"] if c["required"]]
    bad = [c for c in required if not c["ok"]]
    say(f"checks: {len(required) - len(bad)} of {len(required)} required hold")
    for c in bad:
        say("FAILED:", c["check"])
    RESULTS["failed_required"] = [c["check"] for c in bad]
    save()
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR", type(e).__name__, str(e)[:300])
        traceback.print_exc(file=LOG)
        RESULTS["harness_error"] = f"{type(e).__name__}: {e}"[:300]
        save()
        rc = 2
    for h in list(HAMMERS.values()):
        h.halt.set()
    if SAMPLER is not None:
        SAMPLER.stop()
    try:
        stop_event_logs()
    except Exception:  # noqa: BLE001
        pass
    sys.exit(rc)
