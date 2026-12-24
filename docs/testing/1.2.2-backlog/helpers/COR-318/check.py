#!/usr/bin/env python3
"""COR-318 on a live cluster (``live prepare`` + ``live enroll``): handler runs are visible and inert to the app's own pods.

    python3 check.py --runs N --out OUT [--label product|control]

The expectations are in ``expectations.md`` and were written before the first counted run; this file does not change one after seeing a
result. Runs on the host with the standard library and the SDK of this clone. The admin key is read in memory and never printed or stored.
"""
from __future__ import annotations

import argparse
import dataclasses
import gzip
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402  (shared/live.py)
import endpoint as E  # noqa: E402  (shared/endpoint.py: use_sdk)

E.use_sdk()
from nabedra_container_apps import App, Cluster, Job, MachineScale, Route  # noqa: E402

IMG1 = f"{live.SUBNET}.29:5000/live/c318:1"
IMG2 = f"{live.SUBNET}.29:5000/live/c318:2"
DOMAIN = "web318.test"
MACHINES = ("m1", "m2", "m3", "m4")
INGRESS = ("m1", "m2")
END = {"succeeded", "failed", "cancelled", "skipped"}
T0 = time.time()
RESULTS: list[dict] = []
OUT: Path


def say(*a):
    print(f"[{time.time() - T0:7.1f}s]", *a, flush=True)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def expect(kind, ident, text, ok, **detail):
    """kind R: the sentence as 1.2 specifies it (required); kind L: the sentence as the record words it (reported only)."""
    RESULTS.append({"kind": kind, "id": ident, "text": text, "ok": bool(ok), "detail": detail})
    shown = json.dumps(detail, default=str, sort_keys=True)[:900] if detail else ""
    head = ("PASS" if ok else "FAIL") if kind == "R" else ("LITERAL-TRUE" if ok else "LITERAL-FALSE")
    print(f"{head} {kind} {ident} {text} {shown}", flush=True)


def jsonable(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: jsonable(getattr(value, f.name)) for f in dataclasses.fields(value) if not f.name.startswith("_")}
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def dump(name, obj):
    with gzip.open(OUT / "raw" / (name + ".json.gz"), "wt", encoding="utf-8") as f:
        json.dump(jsonable(obj), f, default=str)


def wait_for(desc, fn, timeout, every=1.0):
    end = time.time() + timeout
    last = ""
    while True:
        try:
            value = fn()
        except Exception as error:  # noqa: BLE001  (the cluster may be busy; the deadline decides)
            value, last = None, f"{type(error).__name__}: {str(error)[:200]}"
        if value:
            return value
        if time.time() >= end:
            raise RuntimeError(f"timeout after {timeout} s: {desc} {last}")
        time.sleep(every)


def client(machine="m1"):
    return Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key())


def raw_call(method, path, machine="m1"):
    ctx = ssl.create_default_context(cadata=live.ca_pem())
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=ctx, timeout=60)
    headers = {"Authorization": "Bearer " + live.api_key(), "Accept": "application/json", "X-NCA-API-Version": "3",
               "Idempotency-Key": uuid.uuid4().hex}
    try:
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        text = resp.read()
    finally:
        conn.close()
    try:
        return resp.status, json.loads(text)
    except ValueError:
        return resp.status, text.decode(errors="replace")


def error_of(fn):
    try:
        value = fn()
    except Exception as error:  # noqa: BLE001
        return {"error": type(error).__name__, "status": getattr(error, "status", None), "code": getattr(error, "code", None),
                "message": str(error)[:200]}
    return {"value": jsonable(value)}


def fetch_events(cl, after):
    out, token = [], None
    while True:
        query = [("limit", 1000), ("page_token", token) if token else ("cursor", after)]
        page = cl._transport.request("GET", "/v3/events", query=query)
        out += page["items"]
        token = page.get("next_page_token")
        if not token:
            return sorted(out, key=lambda e: e["id"])


def web_spec():
    return App("web", image=IMG1, command=["python3", "/web.py"], scale=2, port=8080, reserved_cpu=0.1, reserved_memory="64Mi",
               routes=[Route(DOMAIN, https=False)], stop_timeout="5s")


def handler_spec(timeout="3m", image=IMG1):
    return Job("h318", image=image, command=["python3", "/handler.py"], on=["capacity.needed"], infrastructure=True, timeout=timeout,
               reserved_cpu=0.05, reserved_memory="64Mi", stop_timeout="5s")


def second_spec():
    return Job("h318b", image=IMG1, command=["python3", "/handler.py"], on=["machine.joined"], reserved_cpu=0.05, reserved_memory="32Mi",
               stop_timeout="5s")


def web_containers():
    """``docker ps -a`` of every machine's own Docker, the containers of the app ``web``."""
    rows = []
    for m in MACHINES:
        out = live.mx(m, "docker", "ps", "-a", "--no-trunc", "--format", '{{.ID}} {{.Label "nca.alloc"}} {{.State}}')
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[1].startswith("web/"):
                rows.append([m, parts[0][:12], parts[1], parts[2]])
    return sorted(rows)


class Taps:
    """``docker events`` of every machine's own Docker, one reader thread each."""

    def __init__(self):
        self.rows = {m: [] for m in MACHINES}
        self.procs, self.threads = [], []
        since = int(time.time())
        for m in MACHINES:
            p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "events", "--since", str(since), "--format", "{{json .}}"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            t = threading.Thread(target=self._read, args=(m, p), daemon=True)
            t.start()
            self.procs.append(p)
            self.threads.append(t)

    def _read(self, m, p):
        for line in p.stdout:
            try:
                self.rows[m].append(json.loads(line))
            except ValueError:
                pass

    def stop(self):
        for p in self.procs:
            p.terminate()
        for t in self.threads:
            t.join(5)


class Poller(threading.Thread):
    """Every 0.25 s: apps.status and apps.pods of web, and machines.pods of every machine; each row keeps its start and end time."""

    def __init__(self, machine_ids):
        super().__init__(daemon=True)
        self.machine_ids = machine_ids
        self.rows, self.errors = [], []
        self.done = threading.Event()

    def run(self):
        cl = client()
        while not self.done.is_set():
            t0 = time.time()
            try:
                status = cl.apps.status("web")
                pods = cl.apps.pods("web")
                on_machines = [p for m in self.machine_ids for p in cl.machines.pods(m)]
                self.rows.append({"t0": t0, "t1": time.time(), "desired": status.desired_pods, "ready": status.ready_pods,
                                  "generation": status.generation, "state": status.state,
                                  "app_pods": [[p.id, p.app_id, p.job_id, p.state, p.addresses] for p in pods],
                                  "job_pods": [[p.id, p.app_id, p.job_id, p.run_id, p.state, p.addresses, p.machine_id]
                                               for p in on_machines if p.job_id is not None]})
            except Exception as error:  # noqa: BLE001
                self.errors.append([t0, f"{type(error).__name__}: {str(error)[:200]}"])
            self.done.wait(max(0.0, 0.25 - (time.time() - t0)))


def request(machine):
    t0 = time.time()
    conn = http.client.HTTPConnection(live.ip_of(machine), 80, timeout=10)
    try:
        conn.request("GET", "/", headers={"Host": DOMAIN})
        resp = conn.getresponse()
        status, body = resp.status, resp.read().decode("latin-1")
    except OSError as error:
        status, body = None, f"{type(error).__name__}: {error}"
    finally:
        conn.close()
    return {"t0": t0, "t1": time.time(), "via": machine, "status": status, "body": body.strip()[:80]}


def run_logs(cl, run_id):
    with cl.jobs.runs.logs(run_id) as stream:
        return [jsonable(line) for line in stream]


def marked(logs, mark):
    return [json.loads(row["message"].split(" ", 1)[1]) for row in logs if row["message"].startswith(mark + " ")]


# ---------------------------------------------------------------------------------------------------------------- phases
def one_run(cl, k, seen):
    """Open a shortage (one capacity.needed event), send 40 requests while its run sleeps, close the shortage."""
    cursor = seen["cursor"]
    cl.deploy(MachineScale(min=12, max=64))
    event = wait_for("a new capacity.needed event",
                     lambda: next((e for e in fetch_events(cl, cursor) if e["type"] == "capacity.needed" and e["id"] not in seen["events"]), None), 120, 0.5)
    seen["events"].append(event["id"])
    run = wait_for(f"the run of event {event['id']}",
                   lambda: next((r for r in cl.jobs.runs.list("h318") if r.event_id == event["id"] and r.state not in ("pending",)), None), 120, 0.3)
    up = wait_for(f"run {run.id} listening", lambda: marked(run_logs(cl, run.id), "C318-UP"), 60, 0.2)[0]
    seen_at = time.time()
    requests = []
    for i in range(40):
        t = time.time()
        requests.append(request(INGRESS[i % 2]))
        time.sleep(max(0.0, 0.15 - (time.time() - t)))
    done = wait_for(f"run {run.id} ended", lambda: (r := cl.jobs.runs.get(run.id)).state in END and r, 120, 0.5)
    logs = run_logs(cl, run.id)
    count = (marked(logs, "C318-COUNT") or [None])[0]
    say(f"run {k}: event {event['id']} run {run.id} {done.state}; listening at {up['t']:.2f}, seen {seen_at - up['t']:.2f} s later; count {count}; "
        f"{sum(1 for r in requests if r['status'] == 200)}/40 answered 200")
    cl.deploy(MachineScale(min=0, max=64))
    time.sleep(8)
    return {"k": k, "event": event["id"], "run": run.id, "up": up, "count": count, "requests": requests, "logs": logs}


def settled(cl):
    status = cl.apps.status("web")
    return status.state == "ready" and status.desired_pods == 2 and status.ready_pods == 2


def snapshot(cl):
    status = cl.apps.status("web")
    pods = cl.apps.pods("web")
    return {"t": time.time(), "revision": status.revision, "generation": status.generation, "state": status.state,
            "desired": status.desired_pods, "ready": status.ready_pods,
            "pods": sorted([p.id, p.generation, p.state, p.machine_id] for p in pods), "containers": web_containers()}


def change_step(cl, ident, text, action, changed):
    """Snapshot web, apply ``action``, wait 30 s and until web is ready again (at most 180 s), snapshot, compare."""
    wait_for(f"web ready before {ident}", lambda: settled(cl), 180, 2)
    before = snapshot(cl)
    cursor = max([e["id"] for e in fetch_events(cl, 0)] or [0])
    answer = action()
    time.sleep(30)
    try:
        wait_for(f"web ready after {ident}", lambda: settled(cl), 180, 2)
    except RuntimeError as error:
        say(str(error))
    time.sleep(3)
    after = snapshot(cl)
    events = [e for e in fetch_events(cl, cursor) if e["type"].startswith(("app.", "pod.", "job."))]
    changes = answer.get("changes", [])
    same_pods = [p[:2] for p in before["pods"]] == [p[:2] for p in after["pods"]]
    same_generation = before["generation"] == after["generation"]
    same_containers = [c[:3] for c in before["containers"]] == [c[:3] for c in after["containers"]]
    no_rollout = all(c["requires_rollout"] is False for c in changes)
    did = bool(changed(answer))
    expect("R", ident, text + ": web's pod ids, generation and containers are unchanged, every Change has requires_rollout false, and the job changed",
           same_pods and same_generation and same_containers and no_rollout and did,
           same_pod_ids=same_pods, same_generation=same_generation, same_containers=same_containers, rollout_false=no_rollout, job_changed=did,
           pods_before=[p[:2] for p in before["pods"]], pods_after=[p[:2] for p in after["pods"]],
           generation=[before["generation"], after["generation"]], changes=[[c["kind"], c["resource_id"], c["action"], c["requires_rollout"]] for c in changes],
           app_events=[e["type"] for e in events])
    return {"ident": ident, "before": before, "after": after, "answer": answer, "events": events}


def deploy_answer(cl, *resources):
    dep = cl.deploy(*resources)
    return {"revision": dep.revision, "action": dep.action, "changes": [jsonable(c) for c in dep.changes]}


# ---------------------------------------------------------------------------------------------------------------- main
def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--label", default="product")
    args = ap.parse_args()
    n = args.runs
    OUT = Path(args.out)
    (OUT / "raw").mkdir(parents=True, exist_ok=True)
    say(f"COR-318 {args.label}, {n} runs; uptime: {uptime()}")
    cl = client()
    machines = cl.machines.list()
    ids = [m.id for m in machines]
    say("machines", [(m.id, m.role, m.raft_role, m.state, m.daemon_version) for m in machines])
    say("binary sha256", {m: live.mx(m, "sh", "-c", "sha256sum /usr/local/bin/nca | cut -c1-64").strip()[:16] for m in MACHINES})
    expect("R", "S0", "3 controllers and 1 worker, all active",
           sorted(m.role for m in machines) == ["controller"] * 3 + ["worker"] and all(m.state == "active" for m in machines))

    first = deploy_answer(cl, web_spec(), handler_spec(), MachineScale(min=0, max=64))
    say("deployed", first["action"], "revision", first["revision"], [[c["kind"], c["resource_id"], c["action"], c["requires_rollout"]] for c in first["changes"]])
    wait_for("web ready", lambda: settled(cl), 240, 1)
    warm = {m: wait_for(f"route through {m}", lambda m=m: (r := request(m))["status"] == 200 and r["body"].startswith("web ") and r, 120, 1) for m in INGRESS}
    pods = cl.apps.pods("web")
    addresses = sorted(a for p in pods for a in p.addresses)
    web_ids = sorted(p.id for p in pods)
    say("web pods", [(p.id, p.machine_id, p.generation, p.addresses) for p in pods])
    expect("R", "S1", "web has 2 ready pods and the route answers from a web pod through both ingress machines",
           len(pods) == 2 and len(addresses) == 2 and all(p.ready for p in pods), addresses=addresses, warm={m: r["body"] for m, r in warm.items()})
    time.sleep(3)

    taps = Taps()
    containers_start = web_containers()
    events_start = max(e["id"] for e in fetch_events(cl, 0))
    poller = Poller(ids)
    poller.start()
    time.sleep(3)
    seen = {"cursor": events_start, "events": []}
    runs = [one_run(cl, k + 1, seen) for k in range(n)]
    time.sleep(3)
    poller.done.set()
    poller.join(30)
    listed = cl.jobs.runs.list("h318", limit=100)
    listed_plain = cl.jobs.runs.list("h318")
    run_events = [e for e in fetch_events(cl, events_start) if e["type"] == "capacity.needed"]
    with cl.apps.logs("web") as stream:
        web_logs = [jsonable(line) for line in stream]
    dump("poll", {"rows": poller.rows, "errors": poller.errors})
    dump("runs-phase", runs)
    dump("runs-list", listed)
    dump("web-logs", web_logs)
    dump("events", run_events)

    judge_runs(cl, n, runs, listed, listed_plain, run_events, poller, web_logs, web_ids, addresses)

    # ---- changes of the handlers ----------------------------------------------------------------------------------------
    steps = []
    steps.append(change_step(cl, "C1", "the handler's timeout changes 3m to 4m",
                             lambda: deploy_answer(cl, web_spec(), handler_spec(timeout="4m")),
                             lambda a: any(c["kind"] == "job" and c["resource_id"] == "h318" for c in a["changes"])
                             and cl.jobs.get("h318").to_dict().get("timeout") == handler_spec(timeout="4m").to_dict().get("timeout")))
    steps.append(change_step(cl, "C2", "the handler's image changes",
                             lambda: deploy_answer(cl, web_spec(), handler_spec(timeout="4m", image=IMG2)),
                             lambda a: any(c["kind"] == "job" and c["resource_id"] == "h318" for c in a["changes"])
                             and cl.jobs.get("h318").image == IMG2))
    steps.append(change_step(cl, "C3", "a second handler is added",
                             lambda: deploy_answer(cl, web_spec(), second_spec()),
                             lambda a: any(c["kind"] == "job" and c["resource_id"] == "h318b" and c["action"] == "create" for c in a["changes"])
                             and "h318b" in [j.id for j in cl.jobs.list()]))

    def remove():
        status, body = raw_call("DELETE", "/v3/jobs/h318b")
        say("DELETE /v3/jobs/h318b", status, body)
        return {"status": status, "body": body, "changes": (body.get("changes") or []) if isinstance(body, dict) else []}
    steps.append(change_step(cl, "C4", "the second handler is removed", remove,
                             lambda a: a["status"] == 200 and "h318b" not in [j.id for j in cl.jobs.list()]))
    dump("changes", steps)
    time.sleep(3)
    taps.stop()
    web_events = []
    for m, rows in taps.rows.items():
        for row in rows:
            alloc = row.get("Actor", {}).get("Attributes", {}).get("nca.alloc", "")
            if row.get("Type") == "container" and alloc.startswith("web/") and row.get("Action") in ("create", "start", "die", "destroy"):
                web_events.append([m, row["Action"], alloc, row.get("timeNano")])
    dump("docker-events", taps.rows)
    seen_any = sum(len(rows) for rows in taps.rows.values())
    expect("R", "W1", "from the first event to the end of C4 no web container is created, started, stopped or removed",
           not web_events and seen_any > 0 and [c[:3] for c in containers_start] == [c[:3] for c in web_containers()],
           web_container_events=web_events[:8], web_container_event_count=len(web_events), all_docker_events=seen_any, containers=containers_start)

    handler_only(cl, ids)

    failed = [r["id"] for r in RESULTS if r["kind"] == "R" and not r["ok"]]
    literal = [r["id"] for r in RESULTS if r["kind"] == "L" and not r["ok"]]
    (OUT / "results.json").write_text(json.dumps(RESULTS, default=str, indent=1))
    say(f"SUMMARY {args.label}: {sum(1 for r in RESULTS if r['kind'] == 'R' and r['ok'])} required expectations true, {len(failed)} false {failed}; "
        f"literal sentences false: {literal}")
    say(f"uptime: {uptime()}")
    return 1 if failed else 0


def judge_runs(cl, n, runs, listed, listed_plain, run_events, poller, web_logs, web_ids, addresses):
    event_ids = [r["event"] for r in runs]
    expect("R", "E1", f"{n} capacity.needed events and one run of h318 for each",
           len(run_events) == n and sorted(e["id"] for e in run_events) == sorted(event_ids) and len({r["run"] for r in runs}) == n,
           events=[e["id"] for e in run_events], runs=[r["run"] for r in runs])
    windows = [(r["run"], r["up"]["t"], r["count"]["t"] if r["count"] else r["up"]["t"]) for r in runs]

    # D1: listings during runs
    per_window, bad, literal_counts = [], [], set()
    for run_id, start, end in windows:
        inside = [row for row in poller.rows if row["t0"] >= start and row["t1"] <= end]
        per_window.append(len(inside))
        for row in inside:
            app_ok = sorted(p[0] for p in row["app_pods"]) == web_ids and all(p[1] == "web" and p[2] is None for p in row["app_pods"])
            job = row["job_pods"]
            job_ok = len(job) == 1 and job[0][1] is None and job[0][2] == "h318" and job[0][3] == run_id
            literal_counts.add(len(row["app_pods"]))
            if not (app_ok and job_ok):
                bad.append(row)
    expect("R", "D1", "during every run apps.pods(web) is the 2 app pods and machines.pods lists exactly 1 pod of the handler's run",
           not bad and min(per_window) >= 5, polls_per_window=per_window, bad=len(bad), first_bad=bad[:1],
           sample=next((row for row in poller.rows if row["job_pods"] and row["t0"] >= windows[0][1]), None))
    expect("L", "D1", "apps.pods(web) lists 2 pods of kind app and 1 of kind handler", literal_counts == {3},
           apps_pods_sizes=sorted(literal_counts), pod_has_kind=hasattr(cl.apps.pods("web")[0], "kind"))

    # D2: AppStatus
    wrong = [row for row in poller.rows if (row["desired"], row["ready"]) != (2, 2)]
    covered = poller.rows and poller.rows[0]["t1"] < windows[0][1] and poller.rows[-1]["t0"] > windows[-1][2]
    gaps = [b["t0"] - a["t1"] for a, b in zip(poller.rows, poller.rows[1:])]
    expect("R", "D2", "AppStatus desired_pods 2 and ready_pods 2 in every poll from before the first event to after the last run",
           not wrong and covered and not poller.errors, polls=len(poller.rows), wrong=len(wrong), first_wrong=wrong[:1], errors=poller.errors[:3],
           largest_gap_s=round(max(gaps), 3))

    # D3: DNS
    by_pod: dict[str, list] = {}
    for line in web_logs:
        if line["message"].startswith("C318-DNS "):
            by_pod.setdefault(line["pod_id"], []).append(json.loads(line["message"][len("C318-DNS "):]))
    for rows in by_pod.values():
        rows.sort(key=lambda r: r["t0"])
    instants, instant_bad, inside_total, inside_bad = [], [], 0, []
    run_addresses = sorted({r["up"]["ip"] for r in runs})
    for run_id, start, end in windows:
        for offset in (1, 3, 5, 7):
            entry = {"run": run_id, "instant": start + offset, "answers": {}}
            for pod, rows in sorted(by_pod.items()):
                row = next((r for r in rows if r["t0"] >= start + offset), None)
                entry["answers"][pod] = row
                if row is None or row["t1"] > end or row["raw"] != addresses or row["gai"] != addresses:
                    instant_bad.append([run_id, offset, pod, row])
            instants.append(entry)
        for pod, rows in by_pod.items():
            for row in rows:
                if row["t0"] >= start and row["t1"] <= end:
                    inside_total += 1
                    if row["raw"] != addresses or row["gai"] != addresses:
                        inside_bad.append([pod, row])
    listed_addresses = sorted({a for row in poller.rows for p in row["job_pods"] for a in p[5]})
    dump("dns-instants", instants)
    expect("R", "D3", f"at {4 * n} instants during runs both web pods resolve web.internal to exactly the 2 app pod addresses",
           len(instants) == 4 * n and sorted(by_pod) == web_ids and not instant_bad and not inside_bad and inside_total >= 4 * n
           and not set(run_addresses) & set(addresses),
           instants=len(instants), pods_sampling=sorted(by_pod), answers=addresses, bad=len(instant_bad), first_bad=instant_bad[:1],
           all_samples_inside_windows=inside_total, bad_inside=len(inside_bad), run_pod_addresses=run_addresses, listed_run_addresses=listed_addresses)

    # D4, D5: requests and the run's listener
    requests = [(r, q) for r in runs for q in r["requests"]]
    outside = [q for r, q in requests if not (q["t0"] >= r["up"]["t"] and r["count"] and q["t1"] <= r["count"]["t"])]
    wrong = [q for _, q in requests if q["status"] != 200 or not q["body"].startswith("web ")]
    answered = {}
    for _, q in requests:
        answered[q["body"]] = answered.get(q["body"], 0) + 1
    via = {m: sum(1 for _, q in requests if q["via"] == m) for m in INGRESS}
    expect("R", "D4", f"{40 * n} requests through the route during runs are all answered 200 by the 2 web pods",
           len(requests) == 40 * n and not outside and not wrong and len(answered) == 2,
           requests=len(requests), outside_window=len(outside), wrong=len(wrong), first_wrong=wrong[:1], answered_by=answered, via=via)
    counts = [r["count"] for r in runs]
    conns = [marked(r["logs"], "C318-CONN") for r in runs]
    expect("R", "D5", "each run's listener accepted its own self-test connection and no other",
           all(c and c["other"] == 0 and c["self"] == 1 for c in counts) and all(len(c) == 1 and c[0]["self"] for c in conns),
           counts=[c and [c["other"], c["self"]] for c in counts], connection_lines=[len(c) for c in conns],
           self_peer=sorted({c[0]["peer"] for c in conns if c}))

    # A1, A2: the runs' listing and logs
    rows = []
    for run in listed:
        attempts = list(run.attempts)
        rows.append({"id": run.id, "event_id": run.event_id, "state": run.state, "attempt": run.attempt, "attempt_entries": len(attempts),
                     "exit_code": run.exit_code, "pod_id": attempts[-1].get("pod_id") if attempts else None,
                     "last_attempt_started_at": attempts[-1].get("started_at") if attempts else None, "message": run.message})
    say("jobs.runs.list(h318):", json.dumps(rows))
    expect("R", "A1", f"jobs.runs.list lists {n} runs, one per event, each succeeded on attempt 1 with a pod_id",
           len(listed) == n and len(listed_plain) == n and sorted(r["event_id"] for r in rows) == sorted(event_ids)
           and all(r["state"] == "succeeded" and r["exit_code"] == 0 and r["attempt"] == 1 and r["attempt_entries"] == 1 and r["pod_id"]
                   and r["last_attempt_started_at"] for r in rows),
           count=len(listed), count_without_limit=len(listed_plain))
    checks = []
    for row in rows:
        logs = run_logs(cl, row["id"])
        event_lines = [line["message"] for line in logs if line["message"].startswith("C318-EVENT ")]
        checks.append({"run": row["id"], "lines": len(logs), "event_lines": event_lines, "pod_ids": sorted({line["pod_id"] for line in logs}),
                       "ok": event_lines == [f"C318-EVENT {row['event_id']} capacity.needed"] and {line["pod_id"] for line in logs} == {row["pod_id"]}})
    expect("R", "A2", "the logs of each run hold its event id, every record with the attempt's pod_id",
           len(checks) == n and all(c["ok"] for c in checks), checks=checks)
    last = rows[0]["pod_id"] if rows else "none"

    def app_logs():
        with cl.apps.logs("web", pod_id=last) as stream:
            return [line.message for line in stream]
    got = error_of(app_logs)
    expect("L", "A2", "apps.logs(web, pod_id=<the run's pod>) shows the run's output",
           any(str(m).startswith("C318-EVENT ") for m in got.get("value", [])), pod_id=last, got=got)
    say("apps.pods(h318):", error_of(lambda: cl.apps.pods("h318")))


def handler_only(cl, machine_ids):
    """A job deployed with no app of its id (the 1.1 handler-only app)."""
    before_apps = [a.id for a in cl.apps.list()]
    dep = deploy_answer(cl, Job("only318", image=IMG1, command=["python3", "/handler.py"], on=["machine.joined"], reserved_cpu=0.05,
                                reserved_memory="32Mi", stop_timeout="5s"))
    time.sleep(20)
    status = error_of(lambda: cl.apps.status("only318"))
    pods = error_of(lambda: cl.apps.pods("only318"))
    apps = [a.id for a in cl.apps.list()]
    runs = cl.jobs.runs.list("only318")
    on_machines = [p.id for m in machine_ids for p in cl.machines.pods(m) if p.job_id == "only318" or p.app_id == "only318"]
    containers = []
    for m in MACHINES:
        out = live.mx(m, "docker", "ps", "-a", "--format", '{{.Label "nca.alloc"}}')
        containers += [[m, line] for line in out.splitlines() if "only318" in line]
    expect("R", "H1", "a handler deployed with no app of its id makes no app, run, pod or container",
           apps == before_apps and "only318" not in apps and status.get("status") == 404 and pods.get("status") == 404 and not runs
           and not on_machines and not containers and any(c["resource_id"] == "only318" for c in dep["changes"]),
           changes=[[c["kind"], c["resource_id"], c["action"]] for c in dep["changes"]], apps=apps, status=status, pods=pods,
           runs=len(runs), machine_pods=on_machines, containers=containers)
    expect("L", "H1", "a handler-only app reports desired_pods 0", status.get("value", {}).get("desired_pods") == 0, status=status)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        print("HARNESS-STOP", traceback.format_exc()[-2500:], flush=True)
        if RESULTS:
            (OUT / "results.json").write_text(json.dumps(RESULTS, default=str, indent=1))
        sys.exit(3)
