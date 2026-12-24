#!/usr/bin/env python3
"""RES-303 on a live cluster of five machines (``run.sh`` makes it): handler room is reserved on every controller.

    python3 check.py --out OUT [--label product|control|shake] [--through fire1|kill|rounds|long] [--no-quiet]
                     [--rounds N] [--send-after SECONDS]

``--through rounds`` repeats the kill step N times on one cluster, the killed controller returning between the rounds; ``--through long``
kills the controller while it runs a long run of the job (for the note).

The expectations are in ``expectations.md`` and were written before the first run. The admin key is read in memory and never printed or
stored; join tokens are passed on standard input and never printed or stored. Writes only below OUT and the fixture's work folder.
"""
from __future__ import annotations

import argparse
import dataclasses
import gzip
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402  (shared/live.py)
import endpoint as E  # noqa: E402  (shared/endpoint.py: use_sdk)

nca = E.use_sdk()
from nabedra_container_apps import App, Cluster, Job, MachineScale  # noqa: E402

REGISTRY = f"{live.SUBNET}.29:5000"
BUSY = f"{REGISTRY}/live/busybox:stable"
FLEET = HERE.parent / "shared" / "fleet.sh"
MACHINES = [f"m{i}" for i in range(1, int(os.environ.get("FLEET_SIZE", "5")) + 1)]
FIRST = ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m4"]
MIB = 1024 * 1024
END = {"succeeded", "failed", "cancelled", "skipped"}
RUN_CMD = ["sh", "-c", "echo res303-run; echo \"$NCA_EVENT\"; exit 0"]
STAY = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]
POOL = (500, 256 * MIB)
LONG_SLEEP = 150
LONG_CMD = ["sh", "-c", f"echo res303-long; sleep {LONG_SLEEP}; exit 0"]
T0 = time.time()
RESULTS: list[dict] = []
RETRIES: list[dict] = []
NOTES: dict = {"uptime": [], "resources": {}, "timings": {}}
CTX = None
OUT: Path
QUIET = True


def say(*a):
    print(f"[{time.time() - T0:7.1f}s]", *a, flush=True)


def uptime(where=""):
    line = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    NOTES["uptime"].append([where, line])
    say("uptime", where, line)
    return line


def expect(kind, ident, text, ok, **detail):
    RESULTS.append({"kind": kind, "id": ident, "text": text, "ok": bool(ok), "detail": detail})
    head = ("PASS" if ok else "FAIL") if kind == "R" else ("LITERAL-TRUE" if ok else "LITERAL-FALSE")
    print(f"[{time.time() - T0:7.1f}s] {head} {kind} {ident} {text} {json.dumps(detail, default=str, sort_keys=True)[:1500] if detail else ''}", flush=True)


def sh(*cmd, timeout=600, **kw):
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, **kw)


def wait_quiet(where):
    """A timed step waits for a 1-minute load below 8, up to 30 minutes."""
    start = time.time()
    while QUIET and os.getloadavg()[0] >= 8 and time.time() - start < 1800:
        time.sleep(30)
    waited = round(time.time() - start, 1)
    say(f"quiet wait before {where}: {waited} s, load {os.getloadavg()[0]:.2f}" + ("" if QUIET else " (no wait asked)"))
    NOTES["timings"].setdefault("quiet_wait_s", {})[where] = waited
    uptime(where + " start")


def unavailable(error):
    return getattr(error, "status", None) == 503 or type(error).__name__ == "UnavailableError"


def retry(what, fn, budget=30.0):
    """An answer 503 that names no leader means the cluster is electing: send again for up to 30 s, counted."""
    end = time.time() + budget
    while True:
        try:
            return fn()
        except Exception as error:  # noqa: BLE001
            if not unavailable(error) or time.time() >= end:
                raise
            RETRIES.append({"what": what, "t": round(time.time() - T0, 1), "error": str(error)[:160]})
            time.sleep(0.5)


def wait_for(desc, fn, timeout, every=0.5):
    end = time.time() + timeout
    last = ""
    while True:
        try:
            value = fn()
        except Exception as error:  # noqa: BLE001  (the deadline decides)
            value, last = None, f"{type(error).__name__}: {str(error)[:160]}"
        if value:
            return value
        if time.time() >= end:
            say(f"timeout after {timeout} s: {desc} {last}")
            return None
        time.sleep(every)


def client(machine="m1"):
    return Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key())


def raw_call(method, path, body=None, machine="m1"):
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=30)
    headers = {"Authorization": "Bearer " + live.api_key(), "Accept": "application/json", "X-NCA-API-Version": "3"}
    data = None
    if method != "GET":
        headers["Idempotency-Key"] = uuid.uuid4().hex
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        text = resp.read()
    finally:
        conn.close()
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = text.decode(errors="replace")
    return resp.status, parsed


def fetch_events(cl, after=0):
    out, token = [], None
    while True:
        query = [("limit", 1000), ("page_token", token) if token else ("cursor", after)]
        page = retry("events", lambda q=query: cl._transport.request("GET", "/v3/events", query=q))
        out += page["items"]
        token = page.get("next_page_token")
        if not token:
            return sorted(out, key=lambda e: e["id"])


# ---------------------------------------------------------------------------------------------------------------- the cluster
def nca_json(machine, *args, stdin=None, timeout=300):
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", "--json", *args], input=stdin, capture_output=True,
                       text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def join(machine, peer, role, *extra):
    code, out, err = nca_json(peer, "machine", "invite", "--role", role)
    if code:
        raise RuntimeError(f"invite on {peer} exited {code}: {err.strip()[-300:]}")
    token = json.loads(out)["value"]
    code, _, err = nca_json(machine, "join", "--peer", f"{live.ip_of(peer)}:{live.ADMIN_PORT}", "--token-stdin",
                            "--advertise", f"{live.ip_of(machine)}:{live.ADMIN_PORT}", *extra, stdin=token + "\n")
    del token
    return code, err.strip()[-300:]


def enroll():
    code, out, err = nca_json("m1", "init", "--name", live.PREFIX, "--advertise", f"{live.ip_of('m1')}:{live.ADMIN_PORT}")
    if code:
        raise RuntimeError(f"init exited {code}: {err.strip()[-300:]}")
    keyfile = Path(live.WORK) / "api_key"
    fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.loads(out)["api_key"])
    del out
    for machine, peer, role, extra in (("m2", "m1", "controller", ["--ingress"]), ("m3", "m2", "worker", []), ("m4", "m2", "controller", [])):
        code, err = join(machine, peer, role, *extra)
        if code:
            raise RuntimeError(f"join of {machine} exited {code}: {err}")


def names_by_id(machines):
    ips = {live.ip_of(m): m for m in MACHINES}
    return {m.id: ips.get(m.address.rsplit(":", 1)[0], m.address) for m in machines}


def quantity(q):
    return {"cpu": round(q.cpu * 1000), "memory": q.memory, "disk": q.disk}


def snapshot(cl, label):
    """The resources of every machine, in millicores and bytes, keyed by machine name."""
    machines = retry("machines", cl.machines.list)
    ids = names_by_id(machines)
    out = {}
    for m in machines:
        r = m.resources
        row = {k: quantity(getattr(r, k)) for k in ("capacity", "allocatable", "allocated", "available")}
        for k in ("responder_reserved", "responder_allocated"):
            row[k] = None if getattr(r, k) is None else quantity(getattr(r, k))
        row.update(id=m.id, role=m.role, raft_role=m.raft_role, state=m.state, idle_since=str(m.idle_since) if m.idle_since else None)
        out[ids[m.id]] = row
    NOTES["resources"][label] = out
    say("resources", label, " ".join(
        f"{n}: alloc {r['allocatable']['cpu']}m/{r['allocatable']['memory']} held {r['allocated']['cpu']}m/{r['allocated']['memory']} "
        f"avail {r['available']['cpu']}m/{r['available']['memory']} pool {(r['responder_reserved'] or {}).get('cpu')}m;" for n, r in sorted(out.items())))
    return out


def delta(before, after, name, field):
    return (after[name][field]["cpu"] - before[name][field]["cpu"], after[name][field]["memory"] - before[name][field]["memory"])


def reserved_down(before, after, cpu, memory):
    """(holds, table): each controller's allocatable and available lower by exactly (cpu, memory), allocated unchanged, worker unchanged."""
    table = {n: {f: delta(before, after, n, f) for f in ("allocatable", "available", "allocated")} for n in FIRST}
    ok = all(table[n]["allocatable"] == (-cpu, -memory) and table[n]["available"] == (-cpu, -memory) and table[n]["allocated"] == (0, 0)
             for n in CONTROLLERS) and all(table["m3"][f] == (0, 0) for f in table["m3"])
    return ok, table


def same_numbers(a, b, names=FIRST, fields=("allocatable", "allocated", "available")):
    return all(a[n][f] == b[n][f] for n in names for f in fields)


# ---------------------------------------------------------------------------------------------------------------- taps, registry
class Taps:
    """``docker events`` of every machine's inner Docker, from now, one reader thread each."""

    def __init__(self, machines):
        self.rows = {m: [] for m in machines}
        self.procs = []
        since = int(time.time()) - 1
        for m in machines:
            self.tap(m, since)

    def tap(self, m, since):
        p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "events", "--since", str(since), "--format", "{{json .}}"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.procs.append(p)
        threading.Thread(target=self._read, args=(m, p), daemon=True).start()

    def _read(self, m, p):
        for line in p.stdout:
            try:
                self.rows[m].append(json.loads(line))
            except ValueError:
                pass

    def stop(self):
        for p in self.procs:
            p.terminate()

    def runs(self, job, run_id, action):
        """[(machine, unix seconds, exit code)] of the containers of one run."""
        want = f"_crons/{job}.{run_id}/"
        out = []
        for m, rows in self.rows.items():
            for x in list(rows):
                attrs = x.get("Actor", {}).get("Attributes", {})
                if x.get("Type") == "container" and x.get("Action") == action and str(attrs.get("nca.alloc", "")).startswith(want):
                    out.append((m, x["timeNano"] / 1e9, attrs.get("exitCode")))
        return sorted(out, key=lambda r: r[1])

    def pulls(self, name, since=0.0):
        return {m: sum(1 for x in list(rows) if x.get("Type") == "image" and x.get("Action") == "pull" and f"/live/{name}" in json.dumps(x.get("Actor", {}))
                       and x["timeNano"] / 1e9 >= since) for m, rows in self.rows.items()}


LOG_LINE = re.compile(r'^(\S+) (\S+) - - \[[^\]]+\] "(\S+) (\S+) [^"]*" (\d{3}) (\d+) "[^"]*" "([^"]*)"')


def unix(stamp):
    """A ``docker logs -t`` stamp (RFC 3339, UTC, nanoseconds) as unix seconds."""
    import calendar
    base, _, frac = stamp.rstrip("Z").partition(".")
    return calendar.timegm(time.strptime(base, "%Y-%m-%dT%H:%M:%S")) + float("0." + (frac or "0"))


def registry_requests():
    r = subprocess.run(["docker", "logs", "-t", f"{live.PREFIX}-registry"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
    ips = {live.ip_of(m): m for m in MACHINES}
    out = []
    for line in r.stdout.splitlines():
        match = LOG_LINE.match(line)
        if match and match[2] in ips:
            out.append({"t": unix(match[1]), "machine": ips[match[2]], "method": match[3], "path": match[4], "status": int(match[5]), "agent": match[7][:60]})
    return out


def push_image(name):
    r = sh("bash", str(FLEET), "push-image", f"{name}:1")
    if r.returncode:
        raise RuntimeError(f"push of {name} failed: {r.stderr[-300:]}")
    return image_info(name)


def image_info(name):
    port = sh("docker", "port", f"{live.PREFIX}-registry", "5000/tcp").stdout.strip()
    accept = ("application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
              "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")

    def manifest(ref):
        with urllib.request.urlopen(urllib.request.Request(f"http://{port}/v2/live/{name}/manifests/{ref}", headers={"Accept": accept}), timeout=30) as resp:
            return json.load(resp)
    doc = manifest("1")
    if "manifests" in doc:
        doc = manifest(next(m["digest"] for m in doc["manifests"] if m.get("platform", {}).get("architecture") == "amd64"))
    return {"ref": f"{REGISTRY}/live/{name}:1", "name": name, "config": doc["config"]["digest"], "layer": doc["layers"][-1]["digest"]}


def fetches(image, since=0.0, until=None):
    """Per machine: successful GETs of the image's config blob and of its own layer, and every request for its repository."""
    out = {m: {"config": 0, "layer": 0, "requests": 0} for m in MACHINES}
    for x in registry_requests():
        if f"/v2/live/{image['name']}/" not in x["path"] or x["t"] < since or (until and x["t"] > until):
            continue
        row = out[x["machine"]]
        row["requests"] += 1
        for key in ("config", "layer"):
            if x["method"] == "GET" and x["path"].endswith("/blobs/" + image[key]) and x["status"] in (200, 307):
                row[key] += 1
    return out


def holds(machine, image):
    out = sh("docker", "exec", live.container(machine), "docker", "image", "ls", "--digests", "--format", "{{.Repository}} {{.Digest}}").stdout
    return any(line.split()[0].endswith("/live/" + image["name"]) for line in out.splitlines() if line.strip())


def pulled_once(image):
    f = fetches(image)
    return all(f[m]["config"] == 1 and f[m]["layer"] == 1 for m in CONTROLLERS) and all(holds(m, image) for m in CONTROLLERS)


# ---------------------------------------------------------------------------------------------------------------- jobs and pods
def handler(job_id, image, cpu, memory, event, infrastructure=True, command=RUN_CMD, timeout="2m"):
    return Job(job_id, image=image["ref"], command=command, on=[event], infrastructure=infrastructure, reserved_cpu=cpu, reserved_memory=memory,
               stop_timeout="2s", timeout=timeout)


def stay(app_id, cpu_milli, memory, scale=1, machine=None):
    return App(app_id, image=BUSY, command=STAY, port=None, scale=scale, reserved_cpu=cpu_milli / 1000, reserved_memory=memory, stop_timeout="2s",
               requires={"res303": machine} if machine else None)


def ready(cl, app_id, n):
    return retry("status", lambda: cl.apps.status(app_id)).ready_pods == n


def refused(cl, *resources):
    """Deploy what must be refused: (refused, what the SDK raised)."""
    try:
        cl.deploy(*resources)
    except Exception as error:  # noqa: BLE001
        return True, {"exception": type(error).__name__, "status": getattr(error, "status", None), "code": getattr(error, "code", None), "message": str(error)[:400]}
    return False, {"exception": None}


def committed_state(cl, label, skip=None):
    status, jobs = raw_call("GET", "/v3/jobs")
    status_a, apps = raw_call("GET", "/v3/apps")
    status_m, scale = raw_call("GET", "/v3/machine-scale")
    events = fetch_events(cl)
    return {"revision": cl.status().revision, "jobs": [status, jobs.get("items") if status == 200 else jobs],
            "apps": [status_a, sorted(a.get("id") for a in apps.get("items", []))],
            "machine_scale": [status_m, {k: v for k, v in scale.items() if k in ("min", "max", "version")} if status_m == 200 else None],
            "resources": {n: {k: r[k] for k in ("allocatable", "allocated", "available", "responder_reserved")} for n, r in snapshot(cl, label).items() if n != skip},
            "last_event": events[-1]["id"] if events else 0}


def unchanged(cl, before, after, job_id):
    new = [e for e in fetch_events(cl, before["last_event"])]
    naming = [e["id"] for e in new if job_id in json.dumps(e.get("data", {}))]
    same = {k: before[k] == after[k] for k in ("revision", "jobs", "apps", "machine_scale", "resources")}
    return all(same.values()) and not naming, {"same": same, "revision": after["revision"], "new_events": [(e["id"], e["type"]) for e in new], "naming_job": naming}


def runs_of(cl, job):
    return retry("runs", lambda: cl.jobs.runs.list(job))


def run_row(r, ids):
    attempts = [{"machine": ids.get(a.get("machine_id"), a.get("machine_id")), "state": a.get("state"), "created_at_ms": a.get("created_at"),
                 "finished_at_ms": a.get("finished_at"), "message": a.get("message")} for a in r.attempts]
    return {"id": r.id, "state": r.state, "exit_code": r.exit_code, "event_id": r.event_id, "attempts": attempts, "created_at": str(r.created_at),
            "started_at": str(r.started_at), "finished_at": str(r.finished_at), "message": r.message, "reason": r.reason}


def set_scale(low, high, machine, budget=30.0):
    """One raw deploy of the machine scale; a 503 is sent again for up to 30 s, counted. Returns (first send, accepted, sends)."""
    body = {"resources": [{"kind": "machine_scale", "spec": {"min": low, "max": high}}], "refresh_images": False, "dry_run": False, "adopt": []}
    first = time.time()
    sends = 0
    while True:
        sends += 1
        try:
            status, answer = raw_call("POST", "/v3/deploy", body, machine=machine)
        except (OSError, http.client.HTTPException) as error:
            status, answer = 0, str(error)[:200]
        if status == 200:
            return first, time.time(), sends
        if status not in (0, 503) or time.time() - first > budget:
            raise RuntimeError(f"machine scale {low}/{high} through {machine}: {status} {str(answer)[:300]}")
        RETRIES.append({"what": f"machine-scale {low}/{high}", "t": round(time.time() - T0, 1), "status": status, "answer": str(answer)[:160]})
        time.sleep(0.5)


def seen_so_far(cl):
    """What a fire is compared with: the handler's run ids and the last event id."""
    events = fetch_events(cl)
    return {r.id for r in runs_of(cl, "res303-a-big")}, events[-1]["id"] if events else 0


def fire(cl, taps, via, ids, observe=60.0, before=None):
    """Raise the machine floor and follow the handler's runs until one that this fire made has succeeded. ``before`` (from
    ``seen_so_far``) is given when the request must leave at once, with no read in front of it."""
    job = "res303-a-big"
    known, last = before or seen_so_far(cl)
    first, accepted, sends = set_scale(2, 2, via)
    seen: dict = {}
    done = None
    while time.time() - first < observe and done is None:
        try:
            for r in runs_of(cl, job):
                if r.id in known:
                    continue
                row = seen.setdefault(r.id, {"first_seen_s": round(time.time() - first, 3)})
                row["run"] = run_row(r, ids)
                if r.state == "succeeded":
                    row["succeeded_seen_s"] = round(time.time() - first, 3)
                    done = r.id
        except Exception as error:  # noqa: BLE001
            say("runs list:", type(error).__name__, str(error)[:160])
        time.sleep(0.2)
    time.sleep(1)
    for run_id, row in seen.items():
        row["start"] = [(m, round(t - first, 3)) for m, t, _ in taps.runs(job, run_id, "start")]
        row["die"] = [(m, round(t - first, 3), code) for m, t, code in taps.runs(job, run_id, "die")]
    events = [{"id": e["id"], "type": e["type"], "reason": e.get("data", {}).get("reason"), "after_send_s": round(e["timestamp"] / 1000 - first, 3)}
              for e in fetch_events(cl, last) if e["type"] == "capacity.needed"]
    return {"first_send": first, "accepted_s": round(accepted - first, 3), "sends": sends, "done": done, "runs": seen, "capacity_events": events}


def close_scale(cl, via, job="res303-a-big"):
    set_scale(0, 1, via)
    wait_for("every run ended", lambda: all(r.state in END for r in runs_of(cl, job)), 90, 1)


def run_logs(cl, run_id):
    with cl.jobs.runs.logs(run_id) as stream:
        return [line.message for line in stream]


# ---------------------------------------------------------------------------------------------------------------- the kill step
def leader_of(cl, ids):
    return next((ids.get(m.id) for m in retry("machines", cl.machines.list) if m.raft_role == "leader"), None)


def all_in(cl, n=4):
    machines = cl.machines.list()
    return (sum(1 for m in machines if m.state == "active") == n and sum(1 for m in machines if m.raft_role in ("leader", "follower")) == 3
            and any(m.raft_role == "leader" for m in machines))


def lead(target, ids):
    """Make ``target`` the leader: stop the daemon of whichever other controller leads until another one leads, start it again, and repeat
    until ``target`` does. (A leader whose daemon is only restarted comes back as the leader.) Returns the machines so stopped."""
    stopped = []
    cl = client(next(c for c in CONTROLLERS if c != target))
    while True:
        cur = wait_for("a leader", lambda: leader_of(cl, ids), 60, 1)
        if cur == target:
            break
        if len(stopped) >= 14:
            raise RuntimeError(f"{target} did not become leader after stopping {stopped}")
        cl = client(next(c for c in CONTROLLERS if c != cur))
        live.mx(cur, "systemctl", "stop", "nca")
        stopped.append(cur)
        new_leader = wait_for("another leader", lambda: (lambda x: x if x != cur else None)(leader_of(cl, ids)), 60, 1)
        live.mx(cur, "systemctl", "start", "nca")
        wait_for("every machine active after the start", lambda: all_in(cl), 180, 2)
        say(f"stopped the daemon of {cur}; {new_leader} led; started it again")
    if stopped:
        time.sleep(20)
    return stopped


def cluster_full(cl, label):
    full = snapshot(cl, label)
    extra = retry("pods", lambda: cl.apps.pods("res303-extra"))
    ok = (all((full[n]["available"]["cpu"], full[n]["available"]["memory"]) == (0, 0) for n in FIRST)
          and len(extra) == 4 and all(p.state == "pending" and p.machine_id is None for p in extra))
    return ok, {n: (full[n]["available"]["cpu"], full[n]["available"]["memory"]) for n in FIRST}, [p.state for p in extra]


def first_start(result, taps):
    starts = sorted(((m, t, k) for k in result["runs"] for m, t in result["runs"][k]["start"]), key=lambda s: s[1])
    return starts[0] if starts else (None, None, None)


def kill_and_fire(cl, taps, via, ids, victim, send_after, label):
    """Kill the victim (which leads and has run the first run), send the request ``send_after`` seconds later (0: at once)."""
    before_kill = seen_so_far(cl)  # read before the kill, so that the request leaves at once after it
    leader = leader_of(cl, ids)
    wait_quiet(label)
    killed = time.time()
    sh("docker", "kill", live.container(victim))
    returned = round(time.time() - killed, 3)
    if send_after:
        time.sleep(max(0.0, killed + send_after - time.time()))
    f2 = fire(cl, taps, via, ids, observe=90.0, before=before_kill)
    uptime(label + " end")
    host, after, run_id = first_start(f2, taps)
    run = f2["runs"].get(run_id) if run_id else None
    die = run["die"][0] if run and run["die"] else None
    attempts = run["run"]["attempts"] if run else []
    detail = {"victim": victim, "victim_led": victim == leader, "via": via, "leader_after": None, "docker_kill_returned_s": returned,
              "kill_to_send_s": round(f2["first_send"] - killed, 3), "accepted_s": f2["accepted_s"], "sends": f2["sends"], "start_after_send_s": after,
              "on": host, "die_after_send_s": die[1] if die else None, "exit": die[2] if die else None,
              "attempts": [(a["machine"], a["state"], round(a["created_at_ms"] / 1000 - f2["first_send"], 3) if a.get("created_at_ms") else None) for a in attempts],
              "all_starts_after_send_s": sorted(s for v in f2["runs"].values() for s in v["start"]),
              "runs": {k: v["run"]["state"] for k, v in f2["runs"].items()}}
    detail["leader_after"] = leader_of(cl, ids)
    events = fetch_events(cl)
    gone = next(i for i, n in ids.items() if n == victim)
    detail["victim_events_after_kill_s"] = [(e["type"], round(e["timestamp"] / 1000 - killed, 1)) for e in events
                                            if e.get("data", {}).get("machine_id") == gone and e["timestamp"] / 1000 >= killed]
    return killed, f2, detail


def come_back(cl, taps, victim, ids, via):
    """Start the killed machine again once the cluster has committed it unreachable, and fill the cluster again."""
    gone = next(i for i, n in ids.items() if n == victim)
    wait_for("the killed controller is committed unreachable",
             lambda: any(m.id == gone and m.state != "active" for m in retry("machines", cl.machines.list)), 150, 2)
    retry("remove extra", lambda: cl.apps.remove("res303-extra"))
    time.sleep(3)
    started = int(time.time())
    r = sh("docker", "start", live.container(victim))
    if r.returncode:
        raise RuntimeError(f"docker start of {victim}: {r.stderr[-300:]}")
    wait_for("inner docker on the returned machine", lambda: sh("docker", "exec", live.container(victim), "docker", "version").returncode == 0, 120, 1)
    taps.tap(victim, started)
    wait_for("every machine active again", lambda: all_in(cl), 240, 2)
    wait_for("fillers ready again", lambda: all(ready(cl, f"res303-fill-{n}", 1) for n in FIRST), 240, 3)
    cl.deploy(stay("res303-extra", 1, "6Mi", scale=4))
    time.sleep(40)
    return started


def rounds(cl, taps, ids, st, count, send_after):
    victim = "m1"
    st["rounds"] = []
    for n in range(1, count + 1):
        say(f"---- round {n} of {count}, request {send_after} s after the kill")
        restarts = lead(victim, ids)
        others = [c for c in CONTROLLERS if c != victim]
        via = others[(n - 1) % len(others)]
        cl = client(via)
        full, available, extra = cluster_full(cl, f"round {n} full")
        wait_quiet(f"round{n} first run")
        f1 = fire(cl, taps, via, ids)
        host1, after1, run1 = first_start(f1, taps)
        row1 = f1["runs"].get(run1) if run1 else None
        die1 = row1["die"][0] if row1 and row1["die"] else None
        close_scale(cl, via)
        time.sleep(12)
        restarts += lead(victim, ids)
        cl = client(via)
        killed, f2, d = kill_and_fire(cl, taps, via, ids, victim, send_after, f"round{n} kill")
        d.update(round=n, leader_restarts=restarts, full_before=full, available_before=available, extra_before=extra,
                 first_run={"on": host1, "start_after_send_s": after1, "exit": die1[2] if die1 else None})
        st["killed_at"], st["victim"] = killed, victim
        st["rounds"].append(d)
        say("round", json.dumps(d, default=str))
        expect("R", f"K{n}", f"round {n}: full cluster, the killed controller leads and ran the first run; a run of the request sent "
               f"{send_after} s after the kill starts on another controller within 10 s of the request and exits 0",
               full and d["victim_led"] and host1 == victim and d["first_run"]["exit"] == "0" and d["on"] in CONTROLLERS and d["on"] != victim
               and d["start_after_send_s"] is not None and d["start_after_send_s"] <= 10 and d["exit"] == "0", **d)
        low, high = (0.0, 0.5) if not send_after else (send_after - 0.5, send_after + 1.0)
        expect("L", f"K{n}", f"round {n}: the request left {low} to {high} s after the kill command", low <= d["kill_to_send_s"] <= high, kill_to_send_s=d["kill_to_send_s"])
        close_scale(cl, via)
        if n < count:
            come_back(cl, taps, victim, ids, via)


def running_allocs(machine):
    r = sh("docker", "exec", live.container(machine), "docker", "ps", "--format", '{{.Label "nca.alloc"}}', timeout=20)
    return [a for a in r.stdout.split() if a.startswith("_crons/res303-a-big.")] if r.returncode == 0 else []


def held(machine):
    r = sh("docker", "exec", live.container(machine), "docker", "ps", "-a", "--format", '{{.Label "nca.alloc"}}|{{.State}}|{{.Status}}', timeout=20)
    if r.returncode:
        return None
    return [line for line in r.stdout.splitlines() if line.startswith("_crons/res303-a-big.")]


def long_round(cl, taps, ids, st):
    """For the note: the controller is killed while it runs a long run; the request stays open."""
    victim = "m1"
    restarts = lead(victim, ids)
    via = next(c for c in CONTROLLERS if c != victim)
    cl = client(via)
    known, _ = seen_so_far(cl)
    wait_quiet("long")
    first, _, _ = set_scale(2, 2, via)
    started = wait_for("a long run starts", lambda: sorted(((m, t, x) for x in runs_of(cl, "res303-a-big") if x.id not in known
                       for m, t, _ in taps.runs("res303-a-big", x.id, "start")), key=lambda s: s[1]), 60, 0.3)
    host, _, run = started[0]
    run_id = run.id
    old = running_allocs(host)
    say(f"long run {run_id} on {host}: {old}")
    samples = []
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            now = time.time()
            samples.append((now, [(m, a) for m in CONTROLLERS for a in running_allocs(m)]))
            stop.wait(0.5)
    thread = threading.Thread(target=sample, daemon=True)
    thread.start()
    time.sleep(10)
    leader = leader_of(cl, ids)
    victim = host
    via = next(c for c in CONTROLLERS if c != victim)
    cl = client(via)
    killed = time.time()
    sh("docker", "kill", live.container(victim))
    st["killed_at"], st["victim"] = killed, victim
    second = wait_for("the next attempt starts on another controller",
                      lambda: next(((m, t) for m, t, _ in taps.runs("res303-a-big", run_id, "start") if t > killed), None), 180, 0.5)
    say("next attempt", second and (second[0], round(second[1] - killed, 2)))
    time.sleep(10)
    gone = next(i for i, n in ids.items() if n == victim)
    state_before_return = next((m.state for m in retry("machines", cl.machines.list) if m.id == gone), None)
    back = int(time.time())
    back_t = time.time()
    sh("docker", "start", live.container(victim))
    wait_for("inner docker on the returned machine", lambda: sh("docker", "exec", live.container(victim), "docker", "version").returncode == 0, 120, 0.3)
    taps.tap(victim, back)
    seen_held = []
    deadline = time.time() + 180
    removed_after = None
    while time.time() < deadline:
        rows = held(victim)
        if rows is not None:
            if not seen_held or seen_held[-1][1] != rows:
                seen_held.append((round(time.time() - back_t, 2), rows))
                say(f"{victim} holds", rows)
            if not any(r.split("|")[0] in old for r in rows):
                removed_after = round(time.time() - back_t, 2)
                break
        time.sleep(0.5)
    ended = wait_for("the long run ends", lambda: next((r for r in runs_of(cl, "res303-a-big") if r.id == run_id and r.state in END), None),
                     LONG_SLEEP + 120, 2)
    time.sleep(3)
    stop.set()
    thread.join(30)
    # overlap: samples of running containers, and intervals from the events (the killed machine's containers end with it)
    over_samples = [(round(t - killed, 2), rows) for t, rows in samples if len([a for _, a in rows if a.split("/")[1].endswith(run_id)]) > 1]
    intervals = []
    for m, t, _ in taps.runs("res303-a-big", run_id, "start"):
        ends = [d for dm, d, _ in taps.runs("res303-a-big", run_id, "die") if dm == m and d >= t]
        end = min(ends) if ends else None
        if m == victim and t < killed and (end is None or end > killed):
            end = killed
        intervals.append((m, t, end if end is not None else time.time()))
    overlaps = [(a[0], b[0]) for i, a in enumerate(intervals) for b in intervals[i + 1:] if a[1] < b[2] and b[1] < a[2]]
    restarted_old = [(m, round(t - killed, 2)) for m, t, _ in taps.runs("res303-a-big", run_id, "start") if m == victim and t > killed]
    events = fetch_events(cl)
    d = {"run": run_id, "victim": victim, "victim_led": victim == leader, "leader_restarts": restarts, "old": old,
         "next_attempt_on": second[0] if second else None, "next_attempt_start_after_kill_s": round(second[1] - killed, 2) if second else None,
         "state_before_return": state_before_return, "returned_after_kill_s": round(back_t - killed, 2),
         "old_container_gone_s_after_return": removed_after, "held_by_returned": seen_held, "old_attempt_started_again": restarted_old,
         "samples": len(samples), "samples_with_two_running": over_samples[:5], "container_intervals_after_kill_s":
         [(m, round(a - killed, 2), round(b - killed, 2)) for m, a, b in intervals], "overlapping_intervals": overlaps,
         "run_state": ended.state if ended else None, "run_exit": ended.exit_code if ended else None,
         "attempts": run_row(ended, ids)["attempts"] if ended else None,
         "victim_events_after_kill_s": [(e["type"], round(e["timestamp"] / 1000 - killed, 1)) for e in events
                                        if e.get("data", {}).get("machine_id") == gone and e["timestamp"] / 1000 >= killed]}
    st["long"] = d
    say("long", json.dumps(d, default=str))
    expect("L", "Y1", "note: the next attempt of a long run starts on another controller after its controller is killed",
           second is not None and second[0] != victim, **{k: d[k] for k in ("next_attempt_on", "next_attempt_start_after_kill_s", "victim_led")})
    expect("L", "Y2", "note: at no moment two attempts of the run had a running container", not over_samples and not overlaps and not restarted_old,
           samples=len(samples), intervals=d["container_intervals_after_kill_s"])
    expect("L", "Y3", "note: the returned controller removes the container of the old attempt", removed_after is not None,
           after_return_s=removed_after, held=seen_held)
    close_scale(cl, via)


# ---------------------------------------------------------------------------------------------------------------- the check
def check(through, count=5, send_after=0.0):
    global CTX
    st: dict = {"through": through}
    NOTES["st"] = st
    uptime("start")
    enroll()
    if "wg could not configure" in live.mx("m1", "journalctl", "-u", "nca", "--no-pager"):
        (OUT / "wireguard.txt").write_text("runner without WireGuard\n")
        say("runner without WireGuard")
        sys.exit(97)
    CTX = ssl.create_default_context(cadata=live.ca_pem())
    cl = client()
    wait_for("four active machines and three voters", lambda: len(cl.machines.list()) == 4 and all(m.state == "active" for m in cl.machines.list())
             and sum(1 for m in cl.machines.list() if m.raft_role in ("leader", "follower")) == 3, 180, 2)
    machines = cl.machines.list()
    ids = names_by_id(machines)
    by_name = {n: i for i, n in ids.items()}
    shas = {m: live.mx(m, "sh", "-c", "sha256sum /usr/local/bin/nca | cut -c1-64").strip() for m in MACHINES}
    want = (Path(live.WORK) / "nca.sha256").read_text().strip()
    st["leader_start"] = next((ids[m.id] for m in machines if m.raft_role == "leader"), None)
    expect("R", "S0", "3 controllers and 1 worker are active with 3 voters and every machine runs the named binary",
           sorted(ids[m.id] for m in machines if m.role == "controller") == CONTROLLERS and [ids[m.id] for m in machines if m.role == "worker"] == ["m3"]
           and set(shas.values()) == {want}, leader=st["leader_start"], binary=want[:16], versions=sorted({m.daemon_version for m in machines}))
    images = {k: push_image(f"res303-{k}") for k in ("reject", "fit", "bbig", "bsmall", "abig", "asmall")}
    for name in FIRST:
        cl.machines.label(by_name[name], {"res303": name})
    taps = Taps(MACHINES)
    time.sleep(3)
    r0 = snapshot(cl, "r0 before anything")

    if through == "all":
        # ---- F1: the refusal fixture: one controller has less room than the handler asks -----------------------------------
        leave = 300
        cl.deploy(stay("res303-fill-fix", r0["m2"]["available"]["cpu"] - leave, "128Mi", machine="m2"))
        wait_for("fixture filler ready", lambda: ready(cl, "res303-fill-fix", 1), 120, 1)
        time.sleep(5)
        before = committed_state(cl, "f1 before the refused deploy")
        m2_left = before["resources"]["m2"]["available"]["cpu"]
        was_refused, raised = refused(cl, handler("res303-reject", images["reject"], (leave + 1) / 1000, "64Mi", "capacity.needed"), MachineScale(min=0, max=1))
        time.sleep(8)
        after = committed_state(cl, "f1 after the refused deploy")
        same, detail = unchanged(cl, before, after, "res303-reject")
        asked = {m: v["requests"] for m, v in fetches(images["reject"]).items()}
        pulls = taps.pulls("res303-reject")
        blobs = {m: v["config"] + v["layer"] for m, v in fetches(images["reject"]).items()}
        twin_ok, twin = True, None
        try:
            cl.deploy(handler("res303-fit", images["fit"], leave / 1000, "64Mi", "capacity.needed"), MachineScale(min=0, max=1))
        except Exception as error:  # noqa: BLE001
            twin_ok, twin = False, str(error)[:300]
        expect("R", "F1", "a handler asking 1 millicore more than a controller has left is refused at deploy with nothing committed and no pull; asking what is left is accepted",
               was_refused and same and m2_left == leave and not any(pulls.values()) and not any(blobs.values()) and twin_ok, m2_available_cpu_m=m2_left, asked_cpu_m=leave + 1,
               raised=raised, state=detail, registry_requests_from_machines=asked, blob_fetches=blobs, docker_pulls=pulls, twin_accepted=twin_ok, twin_error=twin)
        expect("L", "F1", "the refusal is a ValidationError", raised.get("exception") == "ValidationError", raised=raised)
        cl.jobs.remove("res303-fit")
        cl.apps.remove("res303-fill-fix")
        wait_for("fixture gone", lambda: same_numbers(r0, snapshot(cl, "f1 cleared")), 90, 3)

        # ---- arrangement B: both handlers of the record are infrastructure jobs ---------------------------------------------
        cl.deploy(handler("res303-b-big", images["bbig"], 0.5, "256Mi", "capacity.needed"),
                  handler("res303-b-small", images["bsmall"], 0.1, "128Mi", "machine.idle"), MachineScale(min=0, max=1))
        wait_for("B images on the controllers", lambda: pulled_once(images["bbig"]) and pulled_once(images["bsmall"]), 120, 2)
        time.sleep(3)
        rb = snapshot(cl, "b both handlers deployed")
        runs = {j: len(runs_of(cl, j)) for j in ("res303-b-big", "res303-b-small")}
        ok, table = reserved_down(r0, rb, 600, 384 * MIB)
        expect("R", "B1", "two infrastructure handlers (0.5/256Mi and 0.1/128Mi), before any event: each controller down 600m and 384Mi (the 1.2 sum), allocated and worker unchanged",
               ok and not any(runs.values()), deltas=table, runs=runs, pool={n: rb[n]["responder_reserved"] for n in FIRST})
        lit, _ = reserved_down(r0, rb, *POOL)
        expect("L", "B1", "with both handlers infrastructure, each controller is down by exactly the largest one (500m and 256Mi)", lit, deltas=table)
        fb = {k: fetches(images[k]) for k in ("bbig", "bsmall")}
        expect("R", "B2", "both infrastructure images were fetched once by each controller and never by the worker",
               all(f[m]["config"] == 1 and f[m]["layer"] == 1 for f in fb.values() for m in CONTROLLERS) and all(f["m3"]["requests"] == 0 for f in fb.values()), fetches=fb)
        wait_for("B runs ended", lambda: all(r.state in END for j in ("res303-b-big", "res303-b-small") for r in runs_of(cl, j)), 90, 1)
        cl.jobs.remove("res303-b-big")
        cl.jobs.remove("res303-b-small")
        time.sleep(3)
        rb2 = snapshot(cl, "b handlers removed")
        expect("R", "B3", "after the two handlers are removed every machine's numbers are back", same_numbers(r0, rb2),
               deltas={n: delta(r0, rb2, n, "allocatable") for n in FIRST})

    # ---- arrangement A: the deploy the rest of the record runs on ---------------------------------------------------------
    big = {"command": LONG_CMD, "timeout": "10m"} if through == "long" else {}
    cl.deploy(handler("res303-a-big", images["abig"], 0.5, "256Mi", "capacity.needed", **big),
              handler("res303-a-small", images["asmall"], 0.1, "128Mi", "volume.create", infrastructure=False), MachineScale(min=0, max=1))
    deployed = time.time()
    got = wait_for("the handler image on the three controllers", lambda: pulled_once(images["abig"]), 120, 1)
    st["prepull_s"] = round(time.time() - deployed, 1) if got else None
    time.sleep(10)
    r1 = snapshot(cl, "r1 handlers deployed, no event")
    n_runs = {j: len(runs_of(cl, j)) for j in ("res303-a-big", "res303-a-small")}
    ok, table = reserved_down(r0, r1, *POOL)
    expect("R", "A1", "before any event: each controller's allocatable and available down by exactly 500m and 256Mi, allocated unchanged, worker unchanged",
           ok and not any(n_runs.values()), deltas=table, runs=n_runs, pool={n: r1[n]["responder_reserved"] for n in FIRST}, prepull_seconds=st["prepull_s"])
    ordinary = {m: holds(m, images["asmall"]) for m in CONTROLLERS}
    expect("L", "A2", "the other (ordinary) handler's image is on every controller after the deploy", all(ordinary.values()), holds=ordinary)

    # ---- fill -------------------------------------------------------------------------------------------------------------
    cl.deploy(*[stay(f"res303-fill-{n}", r1[n]["available"]["cpu"], r1[n]["available"]["memory"], machine=n) for n in FIRST])
    wait_for("fillers ready", lambda: all(ready(cl, f"res303-fill-{n}", 1) for n in FIRST), 180, 2)
    cl.deploy(stay("res303-extra", 1, "6Mi", scale=4))
    time.sleep(40)  # longer than the 30 s shortage grace: pending is the settled answer
    full = snapshot(cl, "full")
    extra = retry("pods", lambda: cl.apps.pods("res303-extra"))
    avail = {n: (full[n]["available"]["cpu"], full[n]["available"]["memory"]) for n in FIRST}
    expect("R", "C1", "every machine has 0 CPU and 0 bytes available for ordinary pods and 4 further pods stay pending",
           all(v == (0, 0) for v in avail.values()) and all(ready(cl, f"res303-fill-{n}", 1) for n in FIRST) and len(extra) == 4
           and all(p.state == "pending" and p.machine_id is None for p in extra), available=avail,
           extra=[(p.state, p.machine_id, p.message) for p in extra][:4])
    marker = time.time()
    st["marker"] = marker

    if through == "rounds":
        rounds(cl, taps, ids, st, count, send_after)
        finish(client("m2"), taps, images, ids, st)
        return
    if through == "long":
        long_round(cl, taps, ids, st)
        finish(client("m2"), taps, images, ids, st)
        return
    if through in ("all", "kill"):
        lead("m1", ids)

    # ---- C2: the first event on the full cluster ----------------------------------------------------------------------------
    wait_quiet("fire1")
    f1 = fire(cl, taps, "m1", ids)
    st["fire1"] = f1
    uptime("fire1 end")
    say("fire1", json.dumps(f1, default=str)[:2500])
    run1 = f1["runs"].get(f1["done"]) if f1["done"] else None
    die = run1["die"][0] if run1 and run1["die"] else None
    host = die[0] if die else None
    if f1["done"]:
        st["log1"] = run_logs(cl, f1["done"])
    expect("R", "C2", "the event fired on the full cluster starts a run that exits 0 within 10 s, on a controller",
           run1 is not None and die is not None and die[2] == "0" and die[1] <= 10 and host in CONTROLLERS and run1["run"]["exit_code"] == 0,
           die_after_s=die[1] if die else None, start=run1["start"] if run1 else None, succeeded_seen_s=run1.get("succeeded_seen_s") if run1 else None,
           host=host, sends=f1["sends"], runs={k: v["run"]["state"] for k, v in f1["runs"].items()}, log=st.get("log1", [])[:1])

    if through == "fire1":
        rows = list(f1["runs"].values())
        starts = [s for k in f1["runs"] for s in taps.runs("res303-a-big", k, "start")]
        pods = [(n, full[n]["responder_allocated"]) for n in CONTROLLERS]
        expect("R", "N1", "control: the run stays pending on the full cluster for the whole observation and no container of it starts",
               bool(rows) and f1["done"] is None and not starts and all(r["run"]["state"] in ("queued", "pending") for r in rows),
               observed_s=round(time.time() - f1["first_send"], 1), runs=[r["run"] for r in rows], starts=starts, responder_allocated=pods)
        cl.apps.remove("res303-fill-m4")
        freed = time.time()
        got = wait_for("the pending run starts once a controller has ordinary room",
                       lambda: next((s for k in f1["runs"] for s in taps.runs("res303-a-big", k, "start")), None), 60, 0.2)
        expect("L", "N2", "control, informational: with one controller's filler removed the same run starts there",
               got is not None, start=(got[0], round(got[1] - freed, 1)) if got else None)
        set_scale(0, 1, "m1")
        finish(cl, taps, images, ids, st)
        return

    time.sleep(2)
    close_scale(cl, "m1")
    time.sleep(12)  # the closed floor is observed before it is opened again

    # ---- C3: kill the controller that ran it, fire at once ------------------------------------------------------------------
    victim = host or "m1"
    restarts = lead(victim, ids)
    via = next(c for c in CONTROLLERS if c != victim)
    cl = client(via)
    leader = leader_of(cl, ids)
    killed, f2, kd = kill_and_fire(cl, taps, via, ids, victim, send_after, "kill")
    st["killed_at"] = killed
    say(f"killed {victim} (leader was {leader}); fired through {via}")
    st.update(victim=victim, leader_at_kill=leader, fire2=f2, kill_to_send_s=round(f2["first_send"] - killed, 3), kill_detail=kd, restarts_before_kill=restarts)
    say("kill detail", json.dumps(kd, default=str))
    say("fire2", json.dumps(f2, default=str)[:2500])
    expect("R", "C3a", "the killed controller led the cluster and had run the first run", victim == leader and host == victim,
           victim=victim, leader=leader, first_run_on=host, leader_restarts=restarts)
    starts = sorted((s for v in f2["runs"].values() for s in v["start"]), key=lambda s: s[1])
    other = next(((m, t) for m, t in starts if m != victim), None)
    run2 = f2["runs"].get(f2["done"]) if f2["done"] else None
    die2 = run2["die"][0] if run2 and run2["die"] else None
    if f2["done"]:
        try:
            st["log2"] = run_logs(cl, f2["done"])
        except Exception as error:  # noqa: BLE001
            st["log2"] = [f"<log error {type(error).__name__}: {str(error)[:200]}>"]
    expect("R", "C3", "one controller killed and the event fired again: the run starts on another controller within 10 s and exits 0",
           other is not None and other[0] in CONTROLLERS and other[1] <= 10 and run2 is not None and die2 is not None and die2[0] != victim and die2[2] == "0",
           victim=victim, victim_led=victim == leader, start_after_s=other[1] if other else None, on=other[0] if other else None,
           die_after_s=die2[1] if die2 else None, succeeded_seen_s=run2.get("succeeded_seen_s") if run2 else None, sends=f2["sends"],
           accepted_s=f2["accepted_s"], kill_to_send_s=st["kill_to_send_s"], runs={k: [v["run"]["state"], v["run"]["attempts"]] for k, v in f2["runs"].items()})
    close_scale(cl, via)
    if through == "kill":
        st["runs_after"] = [run_row(r, ids) for r in runs_of(cl, "res303-a-big")]
        say("runs after the wait:", json.dumps(st["runs_after"], default=str))
        finish(cl, taps, images, ids, st)
        return
    wait_for("the killed controller is seen as down", lambda: any(ids[m.id] == victim and m.state != "active" for m in retry("machines", cl.machines.list)), 90, 2)

    # ---- C4: the full cluster, one millicore more -----------------------------------------------------------------------------
    time.sleep(5)
    before = committed_state_via(cl, via, "c4 before the refused update", victim)
    was_refused, raised = refused(cl, handler("res303-a-big", images["abig"], 0.501, "256Mi", "capacity.needed"))
    time.sleep(5)
    after = committed_state_via(cl, via, "c4 after the refused update", victim)
    same, detail = unchanged(cl, before, after, "res303-a-big")
    expect("R", "C4", "on the full cluster an update of the handler to 1 millicore more is refused with nothing committed", was_refused and same, raised=raised, state=detail)

    # ---- C5: a controller joins later -----------------------------------------------------------------------------------------
    wait_quiet("join")
    joining = time.time()
    code, err = join("m5", via, "controller")
    joined_s = round(time.time() - joining, 3)
    say(f"join of m5 exited {code} after {joined_s} s {err if code else ''}")
    got = wait_for("m5 holds the handler image", lambda: fetches(images["abig"])["m5"]["layer"] >= 1 and holds("m5", images["abig"]),
                   max(1.0, 120 - (time.time() - joining)), 0.5)
    held_s = round(time.time() - joining, 3) if got else None
    m5 = [x for x in registry_requests() if x["machine"] == "m5" and "/live/res303-abig/blobs/" in x["path"] and x["method"] == "GET"]
    fetched_s = round(max(x["t"] for x in m5) - joining, 3) if m5 else None
    wait_for("m5 active", lambda: any(m.address.startswith(live.ip_of("m5") + ":") and m.state == "active" for m in retry("machines", cl.machines.list)), 90, 1)
    ids = names_by_id(retry("machines", cl.machines.list))
    r5 = snapshot(cl, "m5 joined")
    uptime("join end")
    m5row = r5.get("m5")
    m5ok = bool(m5row) and m5row["role"] == "controller" and m5row["responder_reserved"] == {"cpu": 500, "memory": 256 * MIB, "disk": 0} \
        and (m5row["allocatable"]["cpu"], m5row["allocatable"]["memory"]) == (r0["m4"]["allocatable"]["cpu"] - 500, r0["m4"]["allocatable"]["memory"] - 256 * MIB)
    expect("R", "C5", "a controller joining later pulls the handler image within 60 s (counted from the start of nca join) and holds the room",
           code == 0 and got and fetched_s is not None and fetched_s <= 60 and held_s <= 60 and m5ok, join_exit=code, join_error=err if code else None,
           join_returned_s=joined_s, last_blob_fetched_s=fetched_s, held_seen_s=held_s, fetches=fetches(images["abig"])["m5"],
           m5={k: m5row[k] for k in ("role", "state", "allocatable", "responder_reserved", "allocated")} if m5row else None)

    release(cl, taps, images, ids, st, r0, victim)


def unfinished(cl, jobs):
    return [(j, r.id, r.state) for j in jobs for r in runs_of(cl, j) if r.state not in END]


def release(cl, taps, images, ids, st, r0, victim):
    """C6: remove the fillers and the handlers, the numbers come back. A job with an unfinished run cannot be removed: such a run is
    cancelled, and when it still does not end, the killed controller is removed (an operator's step), each recorded."""
    for app_id in [f"res303-fill-{n}" for n in FIRST] + ["res303-extra"]:
        retry("remove app", lambda a=app_id: cl.apps.remove(a))
    live_names = [n for n in FIRST if n != victim]
    wait_for("the pods of the live machines are gone", lambda: all(r["allocated"]["cpu"] == 0 and r["allocated"]["memory"] == 0
             for n, r in snapshot(cl, "fillers removed").items() if n != victim), 120, 3)
    jobs = ("res303-a-big", "res303-a-small")
    wait_for("every run ended", lambda: not unfinished(cl, jobs), 30, 1)
    left = unfinished(cl, jobs)
    st["unfinished_before_removal"] = left
    if st.get("killed_at"):
        st["seconds_from_kill_to_removal_step"] = round(time.time() - st["killed_at"], 1)
        say("seconds since the kill:", st["seconds_from_kill_to_removal_step"])
    if left:
        st["unfinished_runs"] = [run_row(r, ids) for j in jobs for r in runs_of(cl, j) if r.state not in END]
        say("unfinished runs before the removal:", json.dumps(st["unfinished_runs"], default=str))
        for _, run_id, _ in left:
            try:
                retry("cancel", lambda r=run_id: cl.jobs.runs.cancel(r))
            except Exception as error:  # noqa: BLE001
                say("cancel:", type(error).__name__, str(error)[:200])
        wait_for("cancelled runs ended", lambda: not unfinished(cl, jobs), 60, 2)
        st["unfinished_after_cancel"] = unfinished(cl, jobs)
        say("unfinished after cancel", st["unfinished_after_cancel"])
        if st["unfinished_after_cancel"]:
            gone = next(i for i, n in ids.items() if n == victim)
            retry("remove machine", lambda: cl.machines.remove(gone, force=True))
            st["removed_machine"] = victim
            say(f"removed the killed controller {victim} with force")
            wait_for("runs ended after the machine is removed", lambda: not unfinished(cl, jobs), 90, 2)
            st["unfinished_after_machine_removal"] = unfinished(cl, jobs)
            say("unfinished after the machine removal", st["unfinished_after_machine_removal"])
    st["runs_all"] = {j: [run_row(r, ids) for r in runs_of(cl, j)] for j in jobs}
    retry("remove job", lambda: cl.jobs.remove("res303-a-big"))
    retry("remove job", lambda: cl.jobs.remove("res303-a-small"))
    time.sleep(3)
    r6 = snapshot(cl, "r6 handlers removed")
    pool0 = {n: r["responder_reserved"] for n, r in r6.items() if r["role"] == "controller"}
    expect("R", "C6", "after the handlers are removed every live machine's allocatable, allocated and available equal the numbers before, and no controller holds room",
           same_numbers(r0, r6, live_names) and all(p is None or (p["cpu"] == 0 and p["memory"] == 0) for p in pool0.values())
           and (r6["m5"]["allocatable"]["cpu"], r6["m5"]["allocatable"]["memory"]) == (r0["m4"]["allocatable"]["cpu"], r0["m4"]["allocatable"]["memory"]),
           deltas={n: delta(r0, r6, n, "allocatable") for n in FIRST if n in r6}, m5_allocatable=r6["m5"]["allocatable"], pool=pool0, killed=victim,
           unfinished_runs_before_removal=left, machine_removed_first=st.get("removed_machine"))
    finish(cl, taps, images, ids, st)


def committed_state_via(cl, machine, label, skip):
    """``committed_state`` with the raw reads through ``machine`` (m1 may be the killed one), without the killed machine's numbers (its
    pods are released at a time of the cluster's own)."""
    global raw_call
    original = raw_call
    raw_call = lambda method, path, body=None, machine=machine: original(method, path, body, machine)  # noqa: E731
    try:
        return committed_state(cl, label, skip)
    finally:
        raw_call = original


def finish(cl, taps, images, ids, st):
    """A2 and X1 over the whole run, and the raw data."""
    time.sleep(3)
    marker = st.get("marker") or time.time()
    total = fetches(images["abig"])
    later = fetches(images["abig"], since=marker)
    pulls_later = taps.pulls("res303-abig", since=marker)
    pulls_all = taps.pulls("res303-abig")
    runs_on = sorted({m for k in ((st.get("fire1") or {}).get("runs") or {}) for m, _, _ in taps.runs("res303-a-big", k, "start")}
                     | {m for k in ((st.get("fire2") or {}).get("runs") or {}) for m, _, _ in taps.runs("res303-a-big", k, "start")})
    expect("R", "A2", "each controller fetched the handler image exactly once, the worker never, and no later run shows a request or a pull by a machine other than the joiner",
           all(total[m]["config"] == 1 and total[m]["layer"] == 1 for m in CONTROLLERS) and total["m3"]["requests"] == 0
           and all((later[m]["config"] + later[m]["layer"] if st["through"] in ("rounds", "long") else later[m]["requests"]) == 0 for m in FIRST)
           and all(pulls_later[m] == 0 for m in FIRST),
           whole_run=total, after_the_fill=later, docker_pull_events=pulls_all, docker_pull_events_after_the_fill=pulls_later, runs_started_on=runs_on)
    events = fetch_events(cl)
    if st.get("killed_at"):
        gone = [i for i, n in ids.items() if n == st.get("victim")]
        st["victim_events_after_kill_s"] = [(e["type"], round(e["timestamp"] / 1000 - st["killed_at"], 1)) for e in events
                                            if e.get("machine_id") in gone and e["type"].startswith("machine.") and e["timestamp"] / 1000 >= st["killed_at"]]
        say("events of the killed controller, seconds after the kill:", st["victim_events_after_kill_s"])
    idle = [(e["id"], ids.get(e.get("data", {}).get("machine_id"), e.get("data", {}).get("machine_id"))) for e in events if e["type"] == "machine.idle"]
    idle_controllers = [(label, n) for label, rows in NOTES["resources"].items() for n, r in rows.items() if r["role"] == "controller" and r["idle_since"]]
    expect("R", "X1", "no machine.idle event names a controller and idle_since of every controller is null at every read",
           not [i for i in idle if i[1] in CONTROLLERS + ["m5"]] and not idle_controllers, machine_idle_events=idle, controller_idle_since=idle_controllers,
           reads=len(NOTES["resources"]))
    taps.stop()
    st["images"] = images

    def dump(name, obj):
        with gzip.open(OUT / (name + ".gz"), "wt", encoding="utf-8") as f:
            json.dump(obj, f, default=str)
    dump("events.json", events)
    dump("registry-requests.json", [x for x in registry_requests() if "/live/res303-" in x["path"]])
    dump("docker-events.json", {m: [x for x in rows if (x.get("Type") == "container" and "_crons/res303-" in str(x.get("Actor", {}).get("Attributes", {}).get("nca.alloc", "")))
                                    or (x.get("Type") == "image" and x.get("Action") == "pull")] for m, rows in taps.rows.items()})


def main():
    global OUT, QUIET
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--label", default="product")
    ap.add_argument("--through", default="all", choices=["all", "fire1", "kill", "rounds", "long"])
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--send-after", type=float, default=0.0)
    ap.add_argument("--no-quiet", action="store_true")
    args = ap.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    QUIET = not args.no_quiet
    say(f"RES-303 {args.label} through {args.through}")
    code = 0
    try:
        check(args.through, args.rounds, args.send_after)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        code = 3
    uptime("end")
    (OUT / "results.json").write_text(json.dumps(RESULTS, default=str, indent=1))
    (OUT / "data.json").write_text(json.dumps({"notes": NOTES, "retries": RETRIES}, default=str, indent=1, sort_keys=True))
    failed = [r["id"] for r in RESULTS if r["kind"] == "R" and not r["ok"]]
    say(f"SUMMARY {args.label}: {sum(1 for r in RESULTS if r['kind'] == 'R' and r['ok'])} required true, {len(failed)} false {failed}; "
        f"literal true {[r['id'] for r in RESULTS if r['kind'] == 'L' and r['ok']]}, false {[r['id'] for r in RESULTS if r['kind'] == 'L' and not r['ok']]}; "
        f"503 retries {len(RETRIES)}; aborted {code == 3}")
    return code or (1 if failed else 0)


if __name__ == "__main__":
    sys.exit(main())
