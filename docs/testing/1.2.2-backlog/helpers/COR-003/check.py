#!/usr/bin/env python3
"""COR-003 on a live cluster: the daemon control commands spare the workloads.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). Expectations are fixed here before the
run; nothing is loosened afterwards.

Apps (busybox ``httpd`` on 8080, ``health="/"``, 0.1 CPU, 32 Mi): ``web`` scale 6 (the record's app) and ``wk`` scale 2 pinned
to the worker m3 by the machine label ``pin=cor003`` (so that the worker also holds at least 2 ready pods).

Three sequences, each on a fresh baseline and reported apart:
  A  machine m2, a controller that is not the leader (and an ingress machine, so it also runs the proxy containers)
  B  machine m3, the worker
  C  the machine that is the leader when C starts (m1)
Each sequence runs, inside the machine, the real commands: ``nca stop``; 20 s later ``nca start``; then ``nca restart``.

Observers started before the first command: ``docker events`` of the machine's own Docker; a poller (every 1 s) that reads the
pods of both apps and the machines through the other controllers; a request stream (10 per second, 1 s timeout) from m4 to the
address of a pod on the machine; cluster events after a cursor taken before the first command.

Usage: check.py OUT_DIR      (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
"""
import gzip
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m4"]
REG = f"{live.SUBNET}.29:5000"
IMG = f"{REG}/live/busybox:stable"
HTTPD = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"
APPS = {"web": 6, "wk": 2}
STOP_HOLD = 20.0       # seconds between the return of `nca stop` and the call of `nca start`
RUNNING_LIMIT = 30.0   # `nca status --json` reports the daemon running with the cluster id within this many seconds
SETTLE = 10.0          # seconds watched after each command has taken effect
STREAM_SRC = "m4"
FORBIDDEN = ("create", "start", "kill", "stop", "die", "restart")   # the record's list
ALSO_WATCHED = ("destroy", "oom", "pause", "unpause")               # reported, not in the record's list
RESULTS = {"checks": [], "timeline": [], "cases": {}}
T0 = time.monotonic()
KEY = None
CLIENTS = {}


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=str)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str), flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": loadavg(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:500]}")


def dx(m, *cmd, timeout=120, input=None):
    r = subprocess.run(["docker", "exec", "-i", live.container(m), *cmd], capture_output=True, text=True, timeout=timeout, input=input)
    return r.returncode, r.stdout, r.stderr


def sh(*cmd, timeout=120):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


# ------------------------------------------------------------------------------ API

def client(m):
    k = (threading.get_ident(), m)
    if k not in CLIENTS:
        CLIENTS[k] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="8s")
    return CLIENTS[k]


def api(fn, order):
    err = None
    for m in order:
        try:
            return fn(client(m))
        except Exception as e:  # noqa: BLE001
            err = e
    raise err


def read_world(order):
    """Pods of every app and the machines, through the first controller of ``order`` that answers."""
    def read(c):
        pods = []
        for a in APPS:
            pods += [{"id": p.id, "app": a, "machine": p.machine_id, "state": p.state, "ready": p.ready, "gen": p.generation,
                      "addr": (p.addresses or [None])[0]} for p in c.apps.pods(a)]
        ms = [{"id": m.id, "state": m.state, "raft_role": m.raft_role} for m in c.machines.list()]
        st = c.status()
        return {"pods": sorted(pods, key=lambda p: p["id"]), "machines": ms, "leader": st.leader_id, "quorum": st.quorum_available}
    return api(read, order)


def events_after(cursor, order):
    out = []
    while True:
        for m in order:
            rc, so, se = dx(m, "nca", "--json", "events", "--cursor", str(cursor), "--limit", "500")
            if rc == 0:
                break
        else:
            raise RuntimeError(f"nca events: {se}")
        items = json.loads(so)["items"]
        out += items
        if len(items) < 500:
            return out
        cursor = items[-1]["id"]


def event_head(order):
    ev = events_after(0, order)
    return ev[-1]["id"] if ev else 0


# ------------------------------------------------------------------------------ the machine

def snapshot(m):
    """Every container of the machine's own Docker: id, StartedAt, Pid, RestartCount, restart policy, state."""
    t = time.time()
    rc, so, se = dx(m, "sh", "-c", 'ids=$(docker ps -a -q --no-trunc); [ -z "$ids" ] || docker inspect $ids')
    if rc:
        raise RuntimeError(f"snapshot {m}: {se}")
    rows = []
    for c in json.loads(so or "[]"):
        labels = c["Config"].get("Labels") or {}
        kind = "workload" if "nca.alloc" in labels else ("proxy" if labels.get("nca.op", "").startswith("proxy") else "other")
        rows.append({"id": c["Id"], "name": c["Name"].lstrip("/"), "kind": kind, "alloc": labels.get("nca.alloc"),
                     "status": c["State"]["Status"], "started_at": c["State"]["StartedAt"], "pid": c["State"]["Pid"],
                     "restarts": c["RestartCount"], "policy": c["HostConfig"]["RestartPolicy"]["Name"], "image": c["Image"]})
    return {"t": t, "rows": sorted(rows, key=lambda r: r["id"])}


def keyset(snap, kind):
    return sorted((r["id"], r["started_at"], r["pid"], r["restarts"], r["status"]) for r in snap["rows"] if r["kind"] == kind)


def compare(base, snap):
    """Per kind: is every (id, StartedAt, pid, restart count, status) of the baseline present and nothing else?"""
    return {k: keyset(base, k) == keyset(snap, k) for k in ("workload", "proxy", "other")}


def unit_show(m, unit):
    rc, so, se = dx(m, "systemctl", "show", unit, "-p", "MainPID", "-p", "ActiveState", "-p", "SubState", "-p", "NRestarts",
                    "-p", "ActiveEnterTimestampMonotonic")
    return dict(line.split("=", 1) for line in so.splitlines() if "=" in line)


def running_units(m):
    rc, so, se = dx(m, "sh", "-c", "systemctl list-units --type=service --state=running --no-legend --plain | awk '{print $1}' | sort")
    return so.split()


def is_active(m):
    rc, so, se = dx(m, "systemctl", "is-active", "nca")
    return {"rc": rc, "out": so.strip()}


def nca_status_json(m):
    t0 = time.time()
    rc, so, se = dx(m, "nca", "status", "--json")
    r = {"t0": t0, "t1": time.time(), "rc": rc, "stdout": so, "stderr": se.strip()}
    try:
        r["stdout_json"] = json.loads(so) if so.strip() else None
    except ValueError:
        r["stdout_json"] = "not json"
    try:
        r["stderr_json"] = json.loads(se) if se.strip() else None
    except ValueError:
        r["stderr_json"] = "not json"
    return r


def is_running(st, cluster_id):
    j = st.get("stdout_json")
    return (st["rc"] == 0 and isinstance(j, dict) and j.get("daemon") == "running"
            and (j.get("local") or {}).get("cluster_id") == cluster_id and bool(cluster_id))


def start_events(m):
    dx(m, "sh", "-c", "rm -f /tmp/c003-events.log")
    subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "-c",
                    "echo $$ > /tmp/c003-ev.pid; exec docker events --format '{{json .}}' > /tmp/c003-events.log 2>&1"], check=True)


def stop_events(m):
    dx(m, "sh", "-c", "kill $(cat /tmp/c003-ev.pid)")
    rc, so, se = dx(m, "cat", "/tmp/c003-events.log")
    return so


def start_stream(src, url):
    dx(src, "sh", "-c", "rm -f /tmp/c003-stream.log")
    subprocess.run(["docker", "exec", "-d", live.container(src), "sh", "-c",
                    'echo $$ > /tmp/c003-stream.pid; while :; do t=$(date +%s.%N); c=$(curl -s -m 1 -o /dev/null -w "%{http_code}" ' + url
                    + '); echo "$t $c"; sleep 0.1; done > /tmp/c003-stream.log 2>&1'], check=True)


def stop_stream(src):
    dx(src, "sh", "-c", "kill $(cat /tmp/c003-stream.pid)")
    rc, so, se = dx(src, "cat", "/tmp/c003-stream.log")
    out = []
    for line in so.splitlines():
        p = line.split()
        if len(p) == 2:
            try:
                out.append((float(p[0]), p[1]))
            except ValueError:
                pass
    return out


def parse_docker_events(text):
    out = []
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
        alloc = a.get("nca.alloc")
        kind = "workload" if alloc else ("proxy" if str(a.get("nca.op", "")).startswith("proxy") else "other")
        out.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "raw_action": e.get("Action"),
                    "id": e["Actor"]["ID"], "name": a.get("name"), "kind": kind, "signal": a.get("signal"), "exit": a.get("exitCode")})
    return sorted(out, key=lambda x: x["t"])


class Poller(threading.Thread):
    def __init__(self, order, every=1.0):
        super().__init__(daemon=True)
        self.order, self.every, self.samples, self.halt = order, every, [], threading.Event()

    def run(self):
        while not self.halt.is_set():
            t = time.time()
            rec = {"t0": t}
            try:
                rec["world"] = read_world(self.order)
            except Exception as e:  # noqa: BLE001
                rec["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            rec["t1"] = time.time()
            self.samples.append(rec)
            self.halt.wait(max(0.05, self.every - (time.time() - t)))

    def done(self):
        self.halt.set()
        self.join(30)
        return self.samples


def alloc_map(world):
    return {p["id"]: p["machine"] for p in world["pods"]}


def wait_healthy(limit=240):
    def ok():
        w = read_world(CONTROLLERS)
        return (len(w["pods"]) == sum(APPS.values()) and all(p["ready"] and p["state"] == "ready" for p in w["pods"])
                and len(w["machines"]) == 4 and all(m["state"] == "active" for m in w["machines"]) and w["leader"] and w["quorum"])
    try:
        live.wait_until("cluster healthy", ok, limit, every=2)
        return True
    except TimeoutError:
        return False


# ------------------------------------------------------------------------------ one sequence

def command(m, verb):
    """Run ``nca <verb>`` inside machine m; poll ``nca status --json`` until it reports the daemon running with the cluster id."""
    t_call = time.time()
    rc, so, se = dx(m, "nca", verb)
    t_ret = time.time()
    return {"verb": verb, "t_call": t_call, "t_ret": t_ret, "rc": rc, "stdout": so.strip(), "stderr": se.strip()}


def wait_running(m, cluster_id, t_call, limit=90):
    attempts, found = [], None
    while time.time() - t_call < limit:
        st = nca_status_json(m)
        attempts.append({"after_call": round(st["t1"] - t_call, 2), "rc": st["rc"],
                         "daemon": (st["stdout_json"] or {}).get("daemon") if isinstance(st["stdout_json"], dict) else None,
                         "stderr": st["stderr"][:120]})
        if is_running(st, cluster_id):
            found = st
            break
        time.sleep(0.1)
    return found, attempts


def sequence(tag, target, order_hint=None):
    P = f"{tag} ({target})"
    others = [m for m in CONTROLLERS if m != target]
    case = RESULTS["cases"].setdefault(tag, {"machine": target, "load_start": loadavg()})
    note(f"sequence {tag} begins", machine=target, load=loadavg())
    healthy = wait_healthy()
    check(f"{P}: the cluster is healthy before the first command (4 machines active, all pods ready, a leader)", healthy)
    time.sleep(5)
    # ---- baseline
    mid = {m: json.loads(dx(m, "nca", "status", "--json")[1])["local"]["machine"] for m in MACHINES}
    mach_of = {v: k for k, v in mid.items()}
    world0 = read_world(others)
    leader0 = mach_of.get(world0["leader"])
    case["leader_before"] = leader0
    st0 = nca_status_json(target)
    cluster_id = (st0["stdout_json"] or {}).get("local", {}).get("cluster_id") if isinstance(st0["stdout_json"], dict) else None
    snap0 = snapshot(target)
    sd0, dk0 = unit_show(target, "nca"), unit_show(target, "docker")
    units0 = running_units(target)
    ready_here = [p for p in world0["pods"] if p["machine"] == mid[target] and p["ready"] and p["state"] == "ready"]
    case["baseline"] = {"leader": leader0, "cluster_id": cluster_id, "pods": {p["id"]: p["machine"] for p in world0["pods"]},
                        "pods_on_machine": [p["id"] for p in ready_here], "containers": snap0["rows"], "nca_unit": sd0, "docker_unit": dk0,
                        "status_running": {"rc": st0["rc"], "daemon": (st0["stdout_json"] or {}).get("daemon") if isinstance(st0["stdout_json"], dict) else None}}
    check(f"{P}: {target} hosts at least 2 ready pods immediately before the first command", len(ready_here) >= 2, ready_pods=[p["id"] for p in ready_here])
    if tag == "A":
        check(f"{P}: {target} is a controller and is not the leader", leader0 != target and mid[target] in {m["id"] for m in world0["machines"] if m["raft_role"] in ("follower", "leader")}, leader=leader0)
    if tag == "C":
        check(f"{P}: {target} is the leader", leader0 == target, leader=leader0)
    workload0 = [r for r in snap0["rows"] if r["kind"] == "workload"]
    proxy0 = [r for r in snap0["rows"] if r["kind"] == "proxy"]
    check(f"{P}: every workload container of {target} runs and carries restart policy no ({len(workload0)} containers)",
          bool(workload0) and all(r["policy"] == "no" and r["status"] == "running" for r in workload0), policies=sorted({r["policy"] for r in workload0}))
    check(f"{P}: every proxy container of {target} carries restart policy no ({len(proxy0)} containers)" if proxy0 else f"{P}: {target} runs no proxy container (not an ingress machine)",
          all(r["policy"] == "no" for r in proxy0) and (bool(proxy0) == (target in ("m1", "m2"))), policies=sorted({r["policy"] for r in proxy0}), names=[r["name"] for r in proxy0])
    check(f"{P}: before the first command the unit is active and `nca status --json` reports the daemon running with the cluster id", is_active(target)["out"] == "active" and is_running(st0, cluster_id))

    # ---- observers
    pod_target = ready_here[0]
    url = f"http://{pod_target['addr']}:8080/"
    cursor = event_head(others)
    start_events(target)
    start_stream(STREAM_SRC, url)
    poller = Poller(others)
    poller.start()
    time.sleep(3)
    snaps = {}
    note("observers running", stream_url=url, cursor=cursor, pod=pod_target["id"], stream_from=STREAM_SRC, load=loadavg())

    # ---- nca stop
    stop = command(target, "stop")
    t_stop_call = stop["t_call"]
    note("nca stop", rc=stop["rc"], took=round(stop["t_ret"] - stop["t_call"], 2), stdout=stop["stdout"], stderr=stop["stderr"])
    ia1 = is_active(target)
    stat_json = nca_status_json(target)
    rc_t, so_t, se_t = dx(target, "nca", "status")
    snaps["after_stop"] = snapshot(target)
    sd_stopped = unit_show(target, "nca")
    time.sleep(max(0, stop["t_ret"] + STOP_HOLD / 2 - time.time()))
    snaps["stop_10s"] = snapshot(target)
    ia2 = is_active(target)
    time.sleep(max(0, stop["t_ret"] + STOP_HOLD - 1.0 - time.time()))
    snaps["stop_19s"] = snapshot(target)
    world_during = None
    try:
        world_during = read_world(others)
    except Exception as e:  # noqa: BLE001
        world_during = {"error": str(e)}
    ia3 = is_active(target)
    note("stop held", load=loadavg(), is_active=[ia1["out"], ia2["out"], ia3["out"]])
    wait = stop["t_ret"] + STOP_HOLD - time.time()
    time.sleep(max(0, wait))

    # ---- nca start
    start = command(target, "start")
    note("nca start", rc=start["rc"], took=round(start["t_ret"] - start["t_call"], 2), stdout=start["stdout"], stderr=start["stderr"], hold=round(start["t_call"] - stop["t_ret"], 2))
    found_s, attempts_s = wait_running(target, cluster_id, start["t_call"])
    t_running_s = found_s["t1"] if found_s else None
    ia_s = is_active(target)
    snaps["after_start"] = snapshot(target)
    sd_started = unit_show(target, "nca")
    time.sleep(SETTLE)
    snaps["start_10s"] = snapshot(target)
    note("start settled", running_after=round(t_running_s - start["t_call"], 2) if t_running_s else None, load=loadavg())

    # ---- nca restart
    restart = command(target, "restart")
    note("nca restart", rc=restart["rc"], took=round(restart["t_ret"] - restart["t_call"], 2), stdout=restart["stdout"], stderr=restart["stderr"])
    found_r, attempts_r = wait_running(target, cluster_id, restart["t_call"])
    t_running_r = found_r["t1"] if found_r else None
    ia_r = is_active(target)
    snaps["after_restart"] = snapshot(target)
    sd_restarted = unit_show(target, "nca")
    time.sleep(SETTLE)
    snaps["restart_10s"] = snapshot(target)
    t_end = time.time()
    note("restart settled", running_after=round(t_running_r - restart["t_call"], 2) if t_running_r else None, load=loadavg())

    # ---- collect
    stream = stop_stream(STREAM_SRC)
    ev_text = stop_events(target)
    samples = poller.done()
    world_end = read_world(others)
    dk_end, units_end = unit_show(target, "docker"), running_units(target)
    try:
        cluster_events = events_after(cursor, others)
    except Exception as e:  # noqa: BLE001
        cluster_events = [{"id": -1, "type": f"error {e}"}]
    rc_j, journal, _ = dx(target, "sh", "-c", f'journalctl -u nca --no-pager -o short-precise --since "@{int(t_stop_call) - 1}" | grep -E "systemd|nca\\.service" | head -40')
    rc_rj, restart_journal, _ = dx(target, "sh", "-c", f'journalctl -u nca --no-pager -o short-precise --since "@{int(restart["t_call"])}" | grep -E "systemd" | head -40')
    rc_d, dev, _ = dx(target, "nca", "--json", "events", "--daemon", "--limit", "500")
    try:
        daemon_events = [(e["id"], e["type"], e.get("timestamp")) for e in json.loads(dev)["items"]]
    except Exception:  # noqa: BLE001
        daemon_events = [dev[:200]]

    # ---- judge: stop
    check(f"{P}: `nca stop` exits 0", stop["rc"] == 0, **{k: stop[k] for k in ("rc", "stdout", "stderr")})
    check(f"{P}: after `nca stop` `systemctl is-active nca` prints inactive (at once, 10 s and 19 s later)", [ia1["out"], ia2["out"], ia3["out"]] == ["inactive"] * 3,
          is_active=[ia1, ia2, ia3], unit_after_stop=sd_stopped)
    sj = stat_json
    err = sj["stderr_json"] if isinstance(sj["stderr_json"], dict) else {}
    msg = json.dumps(err)
    check(f"{P}: after `nca stop`, `nca status --json` exits 1 with an empty stdout and the error body on stderr that says the daemon is not running and names the unit state inactive",
          sj["rc"] == 1 and not sj["stdout"].strip() and "the daemon is not running (unit: inactive)" in msg,
          rc=sj["rc"], stdout=sj["stdout"], stderr=sj["stderr"], plain_status={"rc": rc_t, "stdout": so_t, "stderr": se_t.strip()})
    # ---- judge: start / restart
    check(f"{P}: `nca start` exits 0 and the unit is active afterwards", start["rc"] == 0 and ia_s["out"] == "active" and sd_started.get("ActiveState") == "active",
          rc=start["rc"], stdout=start["stdout"], stderr=start["stderr"], unit=sd_started)
    check(f"{P}: after `nca start`, `nca status --json` reports the daemon running with the cluster id within {RUNNING_LIMIT:.0f} s of the call ({round(t_running_s - start['t_call'], 2) if t_running_s else None} s)",
          bool(found_s) and t_running_s - start["t_call"] <= RUNNING_LIMIT, after_call_s=round(t_running_s - start["t_call"], 2) if t_running_s else None,
          after_return_s=round(t_running_s - start["t_ret"], 2) if t_running_s else None, first_attempts=attempts_s[:6], attempts=len(attempts_s),
          load=loadavg())
    check(f"{P}: `nca restart` exits 0 and the unit is active afterwards", restart["rc"] == 0 and ia_r["out"] == "active" and sd_restarted.get("ActiveState") == "active",
          rc=restart["rc"], stdout=restart["stdout"], stderr=restart["stderr"], unit=sd_restarted)
    check(f"{P}: after `nca restart`, `nca status --json` reports the daemon running with the cluster id within {RUNNING_LIMIT:.0f} s of the call ({round(t_running_r - restart['t_call'], 2) if t_running_r else None} s)",
          bool(found_r) and t_running_r - restart["t_call"] <= RUNNING_LIMIT, after_call_s=round(t_running_r - restart["t_call"], 2) if t_running_r else None,
          after_return_s=round(t_running_r - restart["t_ret"], 2) if t_running_r else None, first_attempts=attempts_r[:6], attempts=len(attempts_r), load=loadavg())
    pids = [sd0.get("MainPID"), sd_started.get("MainPID"), sd_restarted.get("MainPID")]
    jl = journal.splitlines()
    rj = restart_journal.splitlines()
    stopped_at = next((i for i, l in enumerate(rj) if re.search(r"Stopped ", l)), None)
    started_at = next((i for i, l in enumerate(rj) if re.search(r"Started ", l)), None)
    check(f"{P}: `nca restart` is a stop followed by a start: the daemon's process is replaced (main pid {pids[1]} -> {pids[2]}) and the journal of the restart shows Stopped before Started",
          pids[1] != pids[2] and pids[1] not in ("0", None) and pids[2] not in ("0", None) and stopped_at is not None and started_at is not None and stopped_at < started_at,
          main_pids=pids, restart_journal=rj)
    # ---- judge: containers
    comp = {name: compare(snap0, s) for name, s in snaps.items()}
    for name in snaps:
        check(f"{P}: containers of {target} at '{name}': workload containers equal in id, StartedAt, pid, restart count and state",
              comp[name]["workload"] and len(keyset(snaps[name], "workload")) == len(workload0), n=len(keyset(snaps[name], "workload")),
              before=len(workload0), same=comp[name])
        check(f"{P}: containers of {target} at '{name}': proxy containers equal in id, StartedAt, pid, restart count and state",
              comp[name]["proxy"], n=len(keyset(snaps[name], "proxy")), before=len(proxy0))
    check(f"{P}: the set of containers of {target} (any kind) is equal at every observation", all(all(c.values()) for c in comp.values()), compare=comp)
    # ---- judge: docker events
    evs = [e for e in parse_docker_events(ev_text) if e["t"] >= t_stop_call - 0.5]
    forb = [e for e in evs if e["action"] in FORBIDDEN]
    more = [e for e in evs if e["action"] in ALSO_WATCHED]
    by_action = {}
    for e in evs:
        by_action[e["action"]] = by_action.get(e["action"], 0) + 1
    check(f"{P}: no docker event {'/'.join(FORBIDDEN)} for a workload container of {target} from the stop call to the end", not [e for e in forb if e["kind"] == "workload"],
          events=[(round(e["t"] - t_stop_call, 2), e["action"], e["name"]) for e in forb if e["kind"] == "workload"][:30], all_actions_seen=by_action)
    check(f"{P}: no docker event {'/'.join(FORBIDDEN)} for a proxy or other container of {target} from the stop call to the end", not [e for e in forb if e["kind"] != "workload"],
          events=[(round(e["t"] - t_stop_call, 2), e["action"], e["name"], e["kind"]) for e in forb if e["kind"] != "workload"][:30])
    check(f"{P}: no docker destroy, oom, pause or unpause event for any container of {target} (not in the record's list)", not more,
          events=[(round(e["t"] - t_stop_call, 2), e["action"], e["name"]) for e in more][:30], required=True)
    # ---- judge: allocation
    base = alloc_map(world0)
    ok_samples = [s for s in samples if "world" in s]
    bad_alloc = [(round(s["t0"] - t_stop_call, 1), alloc_map(s["world"])) for s in ok_samples if alloc_map(s["world"]) != base]
    errs = [(round(s["t0"] - t_stop_call, 1), s["error"]) for s in samples if "error" in s]
    check(f"{P}: every pod stays on the machine it was on, at every poll ({len(ok_samples)} reads, {len(base)} pods)", not bad_alloc and alloc_map(world_end) == base and bool(ok_samples),
          reads=len(ok_samples), failed_reads=len(errs), failed_read_times=errs[:10], different=bad_alloc[:3])
    check(f"{P}: pods by id and machine are equal before, at 19 s of the stop and after the last command", isinstance(world_during, dict) and "error" not in world_during
          and alloc_map(world_during) == base == alloc_map(world_end), during=alloc_map(world_during) if "pods" in world_during else world_during, after=alloc_map(world_end), before=base)
    types = {}
    for e in cluster_events:
        types[e["type"]] = types.get(e["type"], 0) + 1
    bad_ev = [(e["id"], e["type"]) for e in cluster_events if e["type"].startswith("pod.") or e["type"] == "machine.lost"]
    check(f"{P}: no pod.* event and no machine.lost event from before the stop to the end", not bad_ev, events=bad_ev[:20], all_event_types=types)
    check(f"{P}: machine.suspected events in the window (information: {types.get('machine.suspected', 0)})", True, required=False, count=types.get("machine.suspected", 0),
          events=[(e["id"], e["type"], e.get("machine_id") or e.get("machine")) for e in cluster_events if e["type"].startswith("machine.")][:20])
    not_ready = [(round(s["t0"] - t_stop_call, 1), [p["id"] for p in s["world"]["pods"] if not p["ready"] or p["state"] != "ready"]) for s in ok_samples
                 if any(not p["ready"] or p["state"] != "ready" for p in s["world"]["pods"])]
    check(f"{P}: pods reported not ready during the window (information: {len(not_ready)} of {len(ok_samples)} reads)", True, required=False, reads=not_ready[:10])
    # ---- judge: serving
    inwin = [(t, c) for t, c in stream if t_stop_call - 0.5 <= t <= t_end]
    fail = [(round(t - t_stop_call, 2), c) for t, c in inwin if c != "200"]
    gaps = [b[0] - a[0] for a, b in zip(inwin, inwin[1:])]
    during_stop = [(t, c) for t, c in inwin if stop["t_ret"] <= t <= start["t_call"]]
    check(f"{P}: the pod {pod_target['id']} on {target} answers a request stream from {STREAM_SRC} through the whole window: {len(fail)} failures in {len(inwin)} requests ({len([1 for t, c in during_stop if c != '200'])} in {len(during_stop)} while stopped)",
          not fail and len(inwin) > 100, requests=len(inwin), failures=fail[:20], max_gap_s=round(max(gaps), 2) if gaps else None, url=url)
    # ---- judge: nothing but the unit
    check(f"{P}: the machine's Docker daemon is untouched (same main pid {dk0.get('MainPID')} and restart count at the end) and no other service started or stopped",
          dk0.get("MainPID") == dk_end.get("MainPID") and dk0.get("NRestarts") == dk_end.get("NRestarts") and sorted(set(units0) - {"nca.service"}) == sorted(set(units_end) - {"nca.service"}),
          docker_before=dk0, docker_after=dk_end, services_before=units0, services_after=units_end)
    check(f"{P}: the cluster is healthy at the end", wait_healthy(120))
    case.update({"commands": {"stop": stop, "start": start, "restart": restart}, "status_after_stop": sj, "is_active": {"stop": [ia1, ia2, ia3], "start": ia_s, "restart": ia_r},
                 "nca_unit": {"before": sd0, "stopped": sd_stopped, "started": sd_started, "restarted": sd_restarted}, "status_attempts": {"start": attempts_s, "restart": attempts_r},
                 "t_running_after_call": {"start": round(t_running_s - start["t_call"], 2) if t_running_s else None, "restart": round(t_running_r - restart["t_call"], 2) if t_running_r else None},
                 "snapshots": {k: v["rows"] for k, v in snaps.items()}, "poller_reads": len(ok_samples), "poller_errors": errs, "poll_during": world_during,
                 "cluster_event_types": types, "cluster_events": [(e["id"], e["type"]) for e in cluster_events][:200], "daemon_events": daemon_events, "journal": jl,
                 "docker_event_counts": by_action, "stream_requests": len(inwin), "stream_failures": fail, "load_end": loadavg(), "leader_after": mach_of.get(world_end["leader"])})
    os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
    with gzip.open(os.path.join(OUT, "raw", f"{tag}-{target}-docker-events.log.gz"), "wt") as f:
        f.write(ev_text)
    with gzip.open(os.path.join(OUT, "raw", f"{tag}-{target}-stream.log.gz"), "wt") as f:
        f.write("\n".join(f"{t:.3f} {c}" for t, c in stream))
    with gzip.open(os.path.join(OUT, "raw", f"{tag}-{target}-polls.json.gz"), "wt") as f:
        json.dump(samples, f, default=str)
    save()


def main():
    global KEY
    os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
    KEY = live.api_key()
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "load_start": open("/proc/loadavg").read().strip(), "start_wall": time.time()}
    c = client("m1")
    mid3 = json.loads(dx("m3", "nca", "status", "--json")[1])["local"]["machine"]
    rc, so, se = dx("m1", "nca", "machine", "label", mid3, "pin=cor003")
    check("setup: the worker m3 carries the label pin=cor003", rc == 0, out=so.strip(), err=se.strip())
    d = c.deploy(App("web", image=IMG, command=["sh", "-c", HTTPD], port=8080, health="/", reserved_cpu=0.1, reserved_memory="32Mi", scale=6),
                 App("wk", image=IMG, command=["sh", "-c", HTTPD], port=8080, health="/", reserved_cpu=0.1, reserved_memory="32Mi", scale=2, requires={"pin": "cor003"}))
    note("deployed", deployment=d.id)
    live.wait_until("8 pods ready", lambda: all(len(ps := c.apps.pods(a)) == n and all(p.ready and p.state == "ready" for p in ps) for a, n in APPS.items()), 300, every=2)
    time.sleep(5)
    for tag, target in (("A", "m2"), ("B", "m3")):
        try:
            sequence(tag, target)
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check(f"{tag}: the sequence ran to its end", False, error=f"{type(e).__name__}: {e}")
    # C: the machine that is the leader now
    try:
        w = read_world(CONTROLLERS)
        mids = {m: json.loads(dx(m, "nca", "status", "--json")[1])["local"]["machine"] for m in MACHINES}
        leader = {v: k for k, v in mids.items()}.get(w["leader"])
        sequence("C", leader)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("C: the sequence ran to its end", False, error=f"{type(e).__name__}: {e}")
    RESULTS["meta"]["load_end"] = open("/proc/loadavg").read().strip()
    bad = [x for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    n = sum(1 for x in RESULTS["checks"] if x["required"])
    print(f"SUMMARY required checks failing {len(bad)} of {n}")
    for x in bad:
        print("FAILED " + x["check"])
    RESULTS["summary"] = {"failing_required": len(bad), "required": n}
    save()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
