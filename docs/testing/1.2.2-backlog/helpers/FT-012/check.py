#!/usr/bin/env python3
"""FT-012 on a live cluster of three machines (run.sh makes it): a registry outage spares images already present.

Setup. Two apps, ``ft012a`` and ``ft012b``, are deployed by tag from the registry host name
``ft012.registry.test:5000`` (the logging proxy, ``proxy.py``, in front of the real fixture registry), first with
``scale=3`` (a pod, and so the pulled image, on every machine), then with ``scale=2``: four ready pods, and both
pinned images present on all three machines, reached only through deploys a user could make.

Outage. The proxy is switched to answer 503 to everything and logs every request. For 10 minutes (the phase is held
until at least 600 s after the switch) the run does, one at a time and each after the previous one has settled:
``apps.restart`` of each app, ``docker kill`` of one container of each app inside its machine, and a liveness
failure of one pod of each app (``rm /tmp/ok`` inside its container: the health path answers 500 until the start
command, run again by the restart, creates the file). Then, in the same outage, three short phases of
SHORT_PHASE_S seconds with one ``apps.restart`` each: connections refused (the proxy closes its listening socket),
a timeout (it accepts and never answers), name resolution failure (the host name is removed from every machine's
/etc/hosts). The outage ends by restoring the name and the proxy.

Measured per action: time until the four pods are ready again (the restarted app's pods of the new generation ready
and the other app's pods ready: PRIMARY, bound 60 s; also the time the listing shows exactly four ready pods),
where the replacement pods were placed, which containers changed (docker events and snapshots of every machine),
registry requests (proxy log), engine calls (dockerd debug journal), ``pod.failed`` events (cursor of the events
API). Over the outage: the registry requests for the two digests, every ``pod.failed`` event, pod and container
transitions outside the action windows.

Control (after the outage, a second 503 window). The pod of ``ft012a`` on a non-leader machine: on that machine the
daemon is stopped for a moment, the pod's container and the image are removed, the daemon is started. The same
criteria function then has to fail: requests for that digest, ``failed`` for that pod only; when the proxy passes
again the pod becomes ready.

The numbers that decide a check are fixed here, before any run. Environment: OUT (directory for raw files).
"""

import dataclasses
import gzip
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))  # lib.py of COR-068: SDK client, docker journal
import lib  # noqa: E402
from lib import live, log  # noqa: E402

OUT = os.environ["OUT"]
MACHINES = ["m1", "m2", "m3"]
APPS = ("ft012a", "ft012b")
REG_HOST = "ft012.registry.test"
REG_REF = f"{REG_HOST}:5000"
PROXY_IP = f"{live.SUBNET}.27"
PROXY_DIR = os.path.join(live.WORK, "proxy")
REG_CTR = live.container("registry")

# ---- numbers fixed before the run -------------------------------------------------------------------------
OUTAGE_S = float(os.environ.get("FT012_OUTAGE_S", "600"))  # the 503 phase lasts at least this long (600 in the recorded run)
SHORT_PHASE_S = float(os.environ.get("FT012_SHORT_S", "120"))  # each of the refused, timeout and name-resolution phases (120 in the recorded run)
READY_BOUND_S = 60.0   # all four pods ready again after an action
SETTLE_S = 8.0         # quiet time after an action before the next one
KILL_ATTRIBUTION_S = 10.0  # a pod.failed within this long after my docker kill, on that pod, is "the killed container's exit"
CONTROL_HOLD_S = float(os.environ.get("FT012_CONTROL_S", "100"))  # the control keeps the proxy at 503 this long before it passes again (100 in the recorded run)
CONTROL_READY_S = 240.0    # and waits this long for the pod to become ready
SCALE_UP, SCALE_FINAL = 3, 2

fails = []
RESULTS = {"checks": {}, "actions": [], "phases": {}}
WINDOWS = []  # (name, t_start, t_end): action windows, for the stray-transition count


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    RESULTS["checks"][name] = {"ok": bool(ok), **data}
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def observe(tag, **data):
    lib.log(tag, data)


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def save(name, text, gz=False):
    path = os.path.join(OUT, name)
    if gz or len(text) > 150_000:
        with gzip.open(path + ".gz", "wt") as f:
            f.write(text)
    else:
        with open(path, "w") as f:
            f.write(text)


def mach(machine_id):
    return None if not machine_id else "m" + str(int(machine_id, 16))


# ---- the proxy ----------------------------------------------------------------------------------------------

def proxy_rows():
    rows = []
    with open(os.path.join(PROXY_DIR, "requests.jsonl")) as f:
        for line in f:
            line = line.strip()
            if line.startswith("{"):
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows


def set_mode(mode):
    """Write the mode file; return the proxy's own time of the change (its ``mode`` line)."""
    t0 = time.time()
    modes = [r for r in proxy_rows() if r["kind"] == "mode"]
    if modes and modes[-1]["to"] == mode:
        return t0  # already in that mode (the cleanup at the end)
    tmp = os.path.join(PROXY_DIR, "mode.tmp")
    with open(tmp, "w") as f:
        f.write(mode + "\n")
    os.replace(tmp, os.path.join(PROXY_DIR, "mode"))
    deadline = time.time() + 15
    while time.time() < deadline:
        for r in reversed(proxy_rows()):
            if r["kind"] == "mode" and r["to"] == mode and r["t"] >= t0 - 0.2:
                return r["t"]
        time.sleep(0.1)
    raise RuntimeError(f"proxy did not switch to {mode}")


PROBE = ('getent hosts {h} || echo "resolve=failed"; timeout 6 bash -c \'exec 3<>/dev/tcp/{h}/5000 && '
         'printf "GET /v2/ HTTP/1.0\\r\\nUser-Agent: ft012-probe\\r\\n\\r\\n" >&3 && head -n1 <&3\' 2>&1; echo "rc=$?"')


def probe(machine):
    """One request from the machine's own network namespace to the registry name, to see the failure as it sees it."""
    t = time.time()
    out = live.mx(machine, "bash", "-c", PROBE.format(h=REG_HOST), check=False, timeout=30)
    return {"machine": machine, "t": round(t, 3), "output": " | ".join(x.strip() for x in out.splitlines() if x.strip())[:300]}


def hosts_remove(machine):
    lib.sh(machine, f"grep -v ' {REG_HOST}$' /etc/hosts > /tmp/h.new; cat /tmp/h.new > /etc/hosts")


def hosts_add(machine):
    lib.sh(machine, f"grep -q ' {REG_HOST}$' /etc/hosts || echo '{PROXY_IP} {REG_HOST}' >> /etc/hosts")


# ---- observers ----------------------------------------------------------------------------------------------

EV_FMT = ('{{.TimeNano}}\t{{.Action}}\t{{.ID}}\t{{index .Actor.Attributes "nca.alloc"}}\t{{index .Actor.Attributes "exitCode"}}'
          '\t{{index .Actor.Attributes "signal"}}\t{{index .Actor.Attributes "image"}}')


def start_docker_events():
    handles = []
    for m in MACHINES:
        f = open(os.path.join(OUT, f"docker-events-{m}.tsv"), "w")
        p = subprocess.Popen(["docker", "exec", live.container(m), "docker", "events", "--filter", "type=container"] +
                             [x for a in ("create", "start", "die", "kill", "stop", "restart", "destroy", "oom") for x in ("--filter", f"event={a}")] +
                             ["--format", EV_FMT], stdout=f, stderr=subprocess.STDOUT)
        handles.append((m, p, f))
    return handles


def stop_docker_events(handles):
    for m, p, f in handles:
        p.terminate()
        live.mx(m, "sh", "-c", "pkill -f 'docker events'; true", check=False)
    for m, p, f in handles:
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
        f.close()


def read_docker_events():
    rows = []
    for m in MACHINES:
        with open(os.path.join(OUT, f"docker-events-{m}.tsv")) as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) == 7 and p[0].isdigit() and p[3]:
                    rows.append({"t": int(p[0]) / 1e9, "machine": m, "action": p[1], "id": p[2], "alloc": p[3], "exit": p[4],
                                 "signal": p[5], "image": p[6]})
    rows.sort(key=lambda r: r["t"])
    return rows


class Sampler(threading.Thread):
    """One tick per second: the pods of both apps as the controllers list them."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path, self.stop_flag = path, threading.Event()
        self.ticks = []
        self.c = lib.cluster("m1")

    def run(self):
        with open(self.path, "w") as f:
            while not self.stop_flag.is_set():
                t0 = time.time()
                tick = {"t": round(t0, 3), "apps": {}}
                for app in APPS:
                    try:
                        tick["apps"][app] = [{"id": p.id, "slot": p.slot, "machine": mach(p.machine_id), "generation": p.generation,
                                              "state": str(p.state), "ready": p.ready, "message": p.message, "image": p.image}
                                             for p in self.c.apps.pods(app)]
                    except Exception as e:
                        tick.setdefault("errors", {})[app] = str(e)[:120]
                tick["t_end"] = round(time.time(), 3)
                self.ticks.append(tick)
                f.write(json.dumps(tick) + "\n")
                f.flush()
                self.stop_flag.wait(max(0.0, 1.0 - (time.time() - t0)))

    def stop(self):
        self.stop_flag.set()
        self.join(10)


def ready4(tick):
    """Exactly two pods per app are listed and all four are ready."""
    a = tick["apps"]
    return len(a) == 2 and all(len(a[x]) == SCALE_FINAL and all(p["ready"] for p in a[x]) for x in APPS) and "errors" not in tick


def new_ready(tick, app, old_ids):
    """The restarted app: two pods that are not in old_ids, both ready; the other app's two pods ready."""
    a = tick["apps"]
    if len(a) != 2 or "errors" in tick:
        return False
    new = [p for p in a[app] if p["id"] not in old_ids]
    other = [x for x in APPS if x != app][0]
    return len(new) == SCALE_FINAL and all(p["ready"] for p in new) and len(a[other]) == SCALE_FINAL and all(p["ready"] for p in a[other])


def containers_snapshot():
    """Every container with an nca.alloc label on every machine (any state)."""
    rows = []
    for m in MACHINES:
        out = lib.sh(m, "docker ps -a --no-trunc --filter label=nca.alloc --format '{{.ID}}|{{.Label \"nca.alloc\"}}|{{.State}}|{{.Image}}|{{.CreatedAt}}'")
        for line in out.splitlines():
            p = line.split("|", 4)
            if len(p) == 5:
                rows.append({"machine": m, "id": p[0], "alloc": p[1], "state": p[2], "image": p[3], "created": p[4]})
    return sorted(rows, key=lambda r: (r["alloc"], r["machine"], r["id"]))


def short(snap):
    return [(r["machine"], r["alloc"], r["id"][:12], r["state"]) for r in snap]


def ids(snap, pred=lambda r: True):
    return sorted((r["machine"], r["alloc"], r["id"]) for r in snap if pred(r))


def events_after(c, cursor):
    return lib.events_after(c, cursor)


def wait_until(desc, fn, timeout, every=1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return None


def latest_ticks(sampler, since):
    return [t for t in list(sampler.ticks) if t["t_end"] > since]


def wait_stable(sampler, timeout=150, quiet_ticks=4):
    """Four ready pods, two per app, none else listed, for quiet_ticks ticks in a row."""
    def fn():
        ts = list(sampler.ticks)[-quiet_ticks:]
        return len(ts) == quiet_ticks and all(ready4(t) for t in ts) and ts[0]["t"] > time.time() - 3 * quiet_ticks
    return wait_until("four ready pods", fn, timeout, every=1.0)


# ---- the actions ----------------------------------------------------------------------------------------------

def pods_now(sampler):
    return list(sampler.ticks)[-1]["apps"]


def action_restart(c, sampler, app, label):
    before_snap = containers_snapshot()
    old = pods_now(sampler)
    old_ids = {p["id"] for p in old[app]}
    old_where = {p["id"]: p["machine"] for p in old[app]}
    t_act = time.time()
    dep = c.apps.restart(app)
    t_ret = time.time()
    t_new = wait_until("new pods ready", lambda: next((t["t_end"] for t in latest_ticks(sampler, t_ret - 0.0) if new_ready(t, app, old_ids)), None), 150)
    t_clean = wait_until("listing clean", lambda: next((t["t_end"] for t in latest_ticks(sampler, t_ret) if ready4(t) and not ({p["id"] for p in t["apps"][app]} & old_ids)), None), 150)
    stable = wait_stable(sampler)
    time.sleep(SETTLE_S)
    t_end = time.time()
    after_snap = containers_snapshot()
    new_pods = [p for p in pods_now(sampler)[app]]
    other = [x for x in APPS if x != app][0]
    unaffected_before = ids(before_snap, lambda r: r["alloc"].startswith(other + "/"))
    unaffected_after = ids(after_snap, lambda r: r["alloc"].startswith(other + "/"))
    res = {"label": label, "kind": "restart", "app": app, "deployment": dep.id, "t_call": round(t_act, 3), "call_s": round(t_ret - t_act, 3),
           "ready_new_s": None if t_new is None else round(t_new - t_act, 2), "listing_clean_s": None if t_clean is None else round(t_clean - t_act, 2),
           "stable": bool(stable), "old_pods": old_where, "new_pods": {p["id"]: p["machine"] for p in new_pods},
           "unaffected_app": other, "unaffected_ids_equal": unaffected_before == unaffected_after,
           "containers_before": short(before_snap), "containers_after": short(after_snap), "load": lib.loadavg()}
    WINDOWS.append((label, t_act, t_end))
    RESULTS["actions"].append(res)
    check(f"{label}: all four pods ready within {READY_BOUND_S:.0f} s of apps.restart({app})", t_new is not None and t_new - t_act <= READY_BOUND_S,
          listing_stable=bool(stable), ready_new_s=res["ready_new_s"], listing_clean_s=res["listing_clean_s"], old_pods=old_where, new_pods=res["new_pods"], load=res["load"])
    check(f"{label}: the pods of {other} kept their container ids", res["unaffected_ids_equal"], ids=unaffected_after)
    return res


def pick_pod(sampler, app):
    pods = [p for p in pods_now(sampler)[app] if p["ready"]]
    return sorted(pods, key=lambda p: p["slot"])[0]


def container_of(snap, machine, app, slot):
    return [r for r in snap if r["machine"] == machine and r["alloc"] == f"{app}/main/{slot}" and r["state"] == "running"]


def action_container(c, sampler, app, label, kind):
    """kind: kill (docker kill) or liveness (rm /tmp/ok in the container; the daemon's health check restarts it)."""
    before_snap = containers_snapshot()
    pod = pick_pod(sampler, app)
    machine = pod["machine"]
    cont = container_of(before_snap, machine, app, pod["slot"])
    assert len(cont) == 1, (pod, cont)
    cid = cont[0]["id"]
    alloc = cont[0]["alloc"]
    t_act = time.time()
    if kind == "kill":
        live.mx(machine, "docker", "kill", cid)
    else:
        live.mx(machine, "docker", "exec", cid, "rm", "/tmp/ok")
    t_ret = time.time()

    def started():
        for e in read_docker_events():
            if e["machine"] == machine and e["alloc"] == alloc and e["action"] == "start" and e["t"] > t_act:
                return e
        return None

    ev = wait_until("container started again", started, 150, every=1.0)
    t_ready = None
    saw_not_ready = None
    if ev:
        t_ready = wait_until("ready", lambda: next((t["t_end"] for t in latest_ticks(sampler, ev["t"]) if ready4(t)), None), 150)
        mine = [p for t in latest_ticks(sampler, t_act) for p in t["apps"].get(app, []) if p["id"] == pod["id"]]
        saw_not_ready = any(not p["ready"] for p in mine)
    stable = wait_stable(sampler)
    time.sleep(SETTLE_S)
    t_end = time.time()
    after_snap = containers_snapshot()
    unaffected_before = ids(before_snap, lambda r: not (r["machine"] == machine and r["alloc"] == alloc))
    unaffected_after = ids(after_snap, lambda r: not (r["machine"] == machine and r["alloc"] == alloc))
    mine_after = container_of(after_snap, machine, app, pod["slot"])
    evs = [e for e in read_docker_events() if e["machine"] == machine and e["alloc"] == alloc and e["t"] >= t_act - 0.5 and e["t"] <= t_end]
    res = {"label": label, "kind": kind, "app": app, "pod": pod["id"], "machine": machine, "container_before": cid, "t_call": round(t_act, 3),
           "ready_s": None if t_ready is None else round(t_ready - t_act, 2), "started_again_s": None if ev is None else round(ev["t"] - t_act, 2),
           "saw_not_ready": saw_not_ready, "stable": bool(stable),
           "container_after": [r["id"] for r in mine_after], "same_container_id": [r["id"] for r in mine_after] == [cid],
           "docker_events": [(round(e["t"] - t_act, 2), e["action"], e["id"][:12], e["exit"], e["signal"]) for e in evs],
           "unaffected_ids_equal": unaffected_before == unaffected_after, "containers_after": short(after_snap), "load": lib.loadavg()}
    WINDOWS.append((label, t_act, t_end))
    RESULTS["actions"].append(res)
    what = "docker kill of one container" if kind == "kill" else "a liveness failure of one pod"
    check(f"{label}: all four pods ready within {READY_BOUND_S:.0f} s of {what} of {app}", t_ready is not None and t_ready - t_act <= READY_BOUND_S,
          listing_stable=bool(stable), ready_s=res["ready_s"], started_again_s=res["started_again_s"], pod=pod["id"], machine=machine, saw_not_ready=saw_not_ready,
          same_container_id=res["same_container_id"], load=res["load"])
    check(f"{label}: the other containers kept their ids", res["unaffected_ids_equal"], ids=unaffected_after)
    return res


# ---- criteria applied to a window -----------------------------------------------------------------------------

def digest_hexes(sampler):
    out = {}
    for t in sampler.ticks:
        for app, ps in t["apps"].items():
            for p in ps:
                m = re.search(r"@sha256:([0-9a-f]{64})", p["image"] or "")
                if m:
                    out[app] = m.group(1)
    return out


def machine_ips():
    return {live.ip_of(m): m for m in MACHINES}


def window_report(name, t0, t1, hexes, events, probes_at=()):
    """Everything the criteria count over [t0, t1]: requests (probes of mine excluded and listed), engine calls, events."""
    rows = [r for r in proxy_rows() if t0 <= r["t"] <= t1]
    probe_reqs = [r for r in rows if r["kind"] == "req" and r.get("ua") == "ft012-probe"]
    reqs = [r for r in rows if r["kind"] == "req" and r.get("ua") != "ft012-probe"]
    dig = [r for r in reqs if any(h in r["path"] for h in hexes.values())]
    repo = [r for r in reqs if any(f"/live/{a}/" in r["path"] for a in APPS)]
    tls = [r for r in rows if r["kind"] == "tls_probe"]
    syn = [r for r in rows if r["kind"] == "syn"]
    for pm, pt in probes_at:  # my own probe connects once: take at most one SYN of that machine off the count
        mine = next((r for r in syn if r["src"] == live.ip_of(pm) and pt - 0.5 <= r["t"] <= pt + 8), None)
        if mine is not None:
            syn.remove(mine)
    syn_by = {}
    for r in syn:
        syn_by[r["src"]] = syn_by.get(r["src"], 0) + 1
    errors = [r for r in rows if r["kind"] == "error"]
    calls = {}
    for m in MACHINES:
        for t, method, path in lib.docker_calls(m, t0, t1):
            if "/images/create" in path or "/distribution/" in path or ("/auth" in path):
                calls.setdefault(m, []).append((round(t - t0, 2), method, path[:120]))
    failed = [e for e in events if e["type"] == "pod.failed" and t0 <= e["timestamp"] / 1000 <= t1]
    return {"name": name, "t0": round(t0, 3), "t1": round(t1, 3), "seconds": round(t1 - t0, 1),
            "requests_total": len(reqs), "requests_for_digests": len(dig), "requests_for_repositories": len(repo),
            "request_paths": sorted({f'{r["method"]} {r["path"][:70]} {r["status"]}' for r in reqs})[:20],
            "tls_probes": len(tls), "syn_by_source_not_mine": syn_by, "proxy_errors": len(errors), "my_probe_requests": len(probe_reqs),
            "engine_pull_calls": calls, "pod_failed": [{"id": e["id"], "t_s": round(e["timestamp"] / 1000 - t0, 2), "pod": e["data"].get("pod_id"),
                                                      "exit_code": e["data"].get("exit_code"), "message": e["data"].get("message")} for e in failed]}


def criteria(rep):
    """The two zero-criteria of the record, as one function used for the outage and for the control."""
    return {"zero_requests_for_digests": rep["requests_for_digests"] == 0, "zero_pod_failed": len(rep["pod_failed"]) == 0}


# ---- the run ----------------------------------------------------------------------------------------------------

def real_registry_digest(app):
    port = subprocess.run(["docker", "port", REG_CTR, "5000/tcp"], capture_output=True, text=True, check=True).stdout.split()[0]
    req = urllib.request.Request(f"http://{port}/v2/live/{app}/manifests/1", method="HEAD", headers={"Accept": ", ".join([
        "application/vnd.docker.distribution.manifest.v2+json", "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"])})
    return urllib.request.urlopen(req, timeout=20).headers.get("Docker-Content-Digest")


def declare(scale):
    from nabedra_container_apps import App
    return [App(x, image=f"{REG_REF}/live/{x}:1", port=8080, health="/cgi-bin/health", scale=scale, reserved_cpu=0.1,
                reserved_memory="32Mi", stop_timeout="3s") for x in APPS]


def main():
    c = lib.cluster("m1")
    observe("START", uptime=lib.loadavg(), apps=list(APPS), registry_ref=REG_REF, proxy_ip=PROXY_IP)
    sampler = Sampler(os.path.join(OUT, "pods-1s.jsonl"))
    sampler.start()
    dev = start_docker_events()
    try:
        run(c, sampler)
    finally:
        sampler.stop()
        stop_docker_events(dev)
        try:
            set_mode("pass")
            for m in MACHINES:
                hosts_add(m)
        except Exception as e:
            observe("RESTORE_FAILED", error=str(e))
        gz = "\n".join(json.dumps(t) for t in sampler.ticks)
        save("pods-1s.jsonl", gz + "\n", gz=True)
        os.remove(os.path.join(OUT, "pods-1s.jsonl"))
        shutil_copy(os.path.join(PROXY_DIR, "requests.jsonl"), os.path.join(OUT, "proxy-requests.jsonl"))
        r = subprocess.run(["docker", "logs", "--timestamps", REG_CTR], capture_output=True, timeout=60)
        save("registry.log", (r.stdout + r.stderr).decode("utf-8", "replace"))
        save("results.json", json.dumps(RESULTS, indent=1, default=str))
    observe("END", failed_checks=fails)
    return 1 if fails else 0


def shutil_copy(a, b):
    with open(a, "rb") as f, open(b, "wb") as g:
        g.write(f.read())


def run(c, sampler):
    # ---- setup -----------------------------------------------------------------------------------------
    t_dep = time.time()
    d3 = c.deploy(*declare(SCALE_UP))
    observe("DEPLOY_SCALE3", id=d3.id, action=d3.action, seconds=round(time.time() - t_dep, 2))
    up3 = wait_until("six ready pods", lambda: next((t for t in latest_ticks(sampler, t_dep) if len(t["apps"]) == 2 and all(
        len(t["apps"][x]) == SCALE_UP and all(p["ready"] for p in t["apps"][x]) for x in APPS) and "errors" not in t), None), 240)
    check("S1: scale 3 of both apps: six ready pods, pulled from the registry through the proxy", up3 is not None,
          pods={a: [(p["id"], p["machine"]) for p in up3["apps"][a]] if up3 else None for a in APPS})
    d2 = c.deploy(*declare(SCALE_FINAL))
    observe("DEPLOY_SCALE2", id=d2.id, action=d2.action)
    stable = wait_stable(sampler, 150, 6)
    hexes = digest_hexes(sampler)
    registry_digests = {a: real_registry_digest(a) for a in APPS}
    check("S2: four ready pods, two per app, and the pinned digests are the digests the registry holds for the tags",
          bool(stable) and all(registry_digests[a] == f"sha256:{hexes.get(a)}" for a in APPS), pinned=hexes, registry=registry_digests)
    pods0 = pods_now(sampler)
    images0 = {m: lib.sh(m, "docker images --digests --format '{{.Repository}} {{.Digest}} {{.ID}}' | grep ft012 | sort") for m in MACHINES}
    present = {}
    for m in MACHINES:
        present[m] = {a: subprocess.run(["docker", "exec", live.container(m), "docker", "image", "inspect", f"{REG_REF}/live/{a}@sha256:{hexes[a]}", "--format", "{{.Id}}"],
                                        capture_output=True, text=True).returncode == 0 for a in APPS}
    holds = {}
    for a in APPS:
        for p in pods0[a]:
            holds[p["id"]] = {"machine": p["machine"], "image_present": present[p["machine"]][a], "image": p["image"]}
    check("S3: every pod's machine holds the pinned image of its pod, and all three machines hold both images",
          all(h["image_present"] for h in holds.values()) and all(all(v.values()) for v in present.values()), pods=holds, present=present)
    snap0 = containers_snapshot()
    observe("BASELINE", pods={a: [(p["id"], p["machine"], p["state"], p["ready"]) for p in pods0[a]] for a in APPS}, containers=short(snap0),
            images_per_machine=images0, load=lib.loadavg())
    save("images-per-machine.txt", "\n".join(f"{m}:\n{images0[m]}" for m in MACHINES))
    if not (up3 and stable):
        raise RuntimeError("setup failed")
    time.sleep(10)
    events0 = events_after(c, 0)
    cursor0 = events0[-1]["id"] if events0 else 0

    # ---- the 503 phase ----------------------------------------------------------------------------------
    print("ANNOUNCE: 503 phase, at least 600 s, with 2 restarts, 2 kills, 2 liveness failures", flush=True)
    t0 = set_mode("503")
    RESULTS["phases"]["503"] = {"t0": t0}
    pr503 = probe("m1")
    RESULTS["phases"]["503"]["probe"] = pr503
    observe("PHASE_503_START", t=iso(t0), cursor0=cursor0, probe=pr503, load=lib.loadavg())
    time.sleep(20)
    action_restart(c, sampler, "ft012a", "R1")
    action_restart(c, sampler, "ft012b", "R2")
    action_container(c, sampler, "ft012a", "K1", "kill")
    action_container(c, sampler, "ft012b", "K2", "kill")
    action_container(c, sampler, "ft012a", "L1", "liveness")
    action_container(c, sampler, "ft012b", "L2", "liveness")
    remaining = t0 + OUTAGE_S - time.time()
    observe("PHASE_503_ACTIONS_DONE", elapsed_s=round(time.time() - t0, 1), hold_s=round(max(0, remaining), 1))
    if remaining > 0:
        time.sleep(remaining)
    t_503_end = time.time()
    RESULTS["phases"]["503"].update({"t1": t_503_end, "seconds": round(t_503_end - t0, 1)})

    # ---- the short phases ---------------------------------------------------------------------------------
    short_phases = [("refused", "refuse", "ft012a", "R3"), ("timeout", "hang", "ft012b", "R4"), ("name", "503", "ft012a", "R5")]
    probes = {}
    for name, mode, app, label in short_phases:
        print(f"ANNOUNCE: phase '{name}', {SHORT_PHASE_S:.0f} s, one apps.restart({app}) in it", flush=True)
        tp = set_mode(mode)
        if name == "name":
            for m in MACHINES:
                hosts_remove(m)
        pr = probe("m1")
        probes[name] = pr
        observe("PHASE_START", phase=name, mode=mode, t=iso(tp), probe=pr, load=lib.loadavg())
        RESULTS["phases"][name] = {"t0": tp, "mode": mode, "probe": pr}
        time.sleep(5)
        action_restart(c, sampler, app, label)
        rest = tp + SHORT_PHASE_S - time.time()
        if rest > 0:
            time.sleep(rest)
        RESULTS["phases"][name].update({"t1": time.time(), "seconds": round(time.time() - tp, 1)})
    t_out_end = time.time()
    for m in MACHINES:
        hosts_add(m)
    t_back = set_mode("pass")
    observe("OUTAGE_END", t=iso(t_back), seconds=round(t_back - t0, 1))
    time.sleep(15)
    events_main = events_after(c, cursor0)
    save("events.json", json.dumps(events_main, indent=1))

    # ---- evaluation of the outage ---------------------------------------------------------------------
    rep503 = window_report("503 phase", t0, t_503_end, hexes, events_main, [("m1", pr503["t"])])
    reps = {"503": rep503}
    for name, mode, app, label in short_phases:
        ph = RESULTS["phases"][name]
        reps[name] = window_report(f"{name} phase", ph["t0"], ph["t1"], hexes, events_main, [("m1", ph["probe"]["t"])])
    whole = window_report("whole outage", t0, t_back, hexes, events_main, [("m1", pr503["t"])] + [("m1", RESULTS["phases"][n]["probe"]["t"]) for n in ("refused", "timeout", "name")])
    RESULTS["reports"] = {**reps, "whole": whole}
    crit = criteria(whole)
    killed = [a for a in RESULTS["actions"] if a["kind"] == "kill"]
    explained = []
    other_failed = []
    for ev in whole["pod_failed"]:
        hit = next((a for a in killed if ev["pod"] == a["pod"] and 0 <= (t0 + ev["t_s"]) - a["t_call"] <= KILL_ATTRIBUTION_S), None)
        (explained if hit else other_failed).append({**ev, "kill": hit["label"] if hit else None})
    check("O1: zero registry requests for the two digests during the whole outage (all four failure modes)", crit["zero_requests_for_digests"],
          for_digests=whole["requests_for_digests"], for_repositories=whole["requests_for_repositories"], requests_total=whole["requests_total"],
          tls_probes=whole["tls_probes"], syn_by_source_not_mine=whole["syn_by_source_not_mine"], engine_pull_calls=whole["engine_pull_calls"], seconds=whole["seconds"])
    check("O1a: the 503 phase alone lasted 600 s and logged zero requests for the digests", rep503["seconds"] >= OUTAGE_S and rep503["requests_for_digests"] == 0,
          seconds=rep503["seconds"], requests_total=rep503["requests_total"], engine_pull_calls=rep503["engine_pull_calls"], paths=rep503["request_paths"])
    check("O2: zero pod.failed events during the whole outage (literal)", crit["zero_pod_failed"], count=len(whole["pod_failed"]), events=whole["pod_failed"])
    check("O2a: no pod.failed event other than a killed container's own exit (on that pod, within 10 s of my kill)", not other_failed,
          killed_exit_events=explained, other=other_failed)
    # stray transitions: pod state changes and container events outside the action windows
    stray = stray_transitions(sampler, t0 + 3, t_back)
    check("O3: no pod changed state, machine or readiness outside an action window; no container died, was killed or removed outside one",
          not stray["pod"] and not stray["container"], pod_transitions=stray["pod"][:20], container_events=stray["container"][:20], windows=[(w[0], round(w[1] - t0, 1), round(w[2] - t0, 1)) for w in WINDOWS])
    final = pods_now(sampler)
    check("O4: after the outage four pods are ready", ready4(list(sampler.ticks)[-1]), pods={a: [(p["id"], p["machine"]) for p in final[a]] for a in APPS})

    # ---- the control ------------------------------------------------------------------------------------
    control(c, sampler, hexes)


def stray_transitions(sampler, t_from, t_to):
    """Pod transitions (state/ready/machine per pod id between two consecutive ticks) and container die/kill/stop/destroy
    events that fall outside every action window (a second of slack at both ends)."""
    def inside(t):
        return any(w[1] - 1.0 <= t <= w[2] + 1.0 for w in WINDOWS)
    pod_tr = []
    last = {}
    for tick in sampler.ticks:
        if tick["t"] < t_from or tick["t"] > t_to or "errors" in tick:
            continue
        cur = {p["id"]: (p["state"], p["ready"], p["machine"]) for a in tick["apps"].values() for p in a}
        if last and cur != last and not inside(tick["t"]):
            pod_tr.append({"t": round(tick["t"], 1), "from": {k: v for k, v in last.items() if cur.get(k) != v}, "to": {k: v for k, v in cur.items() if last.get(k) != v}})
        last = cur
    cont = [{"t": round(e["t"], 1), "machine": e["machine"], "action": e["action"], "alloc": e["alloc"]} for e in read_docker_events()
            if t_from <= e["t"] <= t_to and e["action"] in ("die", "kill", "stop", "destroy", "create", "start", "restart", "oom") and not inside(e["t"])]
    return {"pod": pod_tr, "container": cont}


def control(c, sampler, hexes):
    print("ANNOUNCE: control: the image of one pod deleted from its machine during a second 503 window", flush=True)
    wait_stable(sampler, 120, 6)
    leader = live.cli("m1", "cluster", "status").get("leader_id")
    leader_m = "m" + str(int(leader, 16))
    events0 = events_after(c, 0)
    cursor_c = events0[-1]["id"] if events0 else 0
    pods = pods_now(sampler)
    snap_now = containers_snapshot()
    target = next(p for p in sorted(pods["ft012a"], key=lambda p: p["slot"]) if p["machine"] != leader_m and
                  len([r for r in snap_now if r["machine"] == p["machine"] and r["alloc"].startswith("ft012a/")]) == 1)
    machine = target["machine"]
    app = "ft012a"
    image = target["image"]
    before = containers_snapshot()
    others_before = ids(before, lambda r: not (r["machine"] == machine and r["alloc"] == f"{app}/main/{target['slot']}"))
    same_image_here = [r for r in before if r["machine"] == machine and r["image"].split("@")[0] == image.split("@")[0] and r["state"] == "running"]
    observe("CONTROL_TARGET", leader=leader_m, pod=target["id"], machine=machine, image=image, containers_with_this_image_on_machine=len(same_image_here))
    t0 = set_mode("503")
    time.sleep(3)
    t_act = time.time()
    lib.sh(machine, "systemctl stop nca")
    cids = lib.sh(machine, f"docker ps -aq --no-trunc --filter label=nca.alloc={app}/main/{target['slot']}").split()
    removed = lib.sh(machine, f"docker rm -f {' '.join(cids)}", check=False).strip() if cids else ""
    rmi = lib.sh(machine, f"docker image rm -f {image} 2>&1; docker image inspect {image} >/dev/null 2>&1; echo inspect_rc=$?", check=False).strip()
    lib.sh(machine, "systemctl start nca")
    t_started = time.time()
    observe("CONTROL_ACTION", daemon_stopped_s=round(t_started - t_act, 1), removed_containers=removed, image_removal=rmi.splitlines()[-3:])
    hold_end = t0 + CONTROL_HOLD_S
    t_failed = wait_until("pod failed", lambda: next((t["t_end"] for t in latest_ticks(sampler, t_act) if any(p["id"] == target["id"] and p["state"] == "failed" for p in t["apps"]["ft012a"])), None), 60)
    time.sleep(max(0, hold_end - time.time()))
    # reads while the registry is still down: the pod, the others
    mid = pods_now(sampler)
    t_back = set_mode("pass")
    t_ready = wait_until("target ready again", lambda: next((t["t_end"] for t in latest_ticks(sampler, t_back) if ready4(t)), None), CONTROL_READY_S, every=1.0)
    time.sleep(10)
    events_c = events_after(c, cursor_c)
    save("events-control.json", json.dumps(events_c, indent=1))
    rep = window_report("control", t0, t_back, hexes, events_c, [])
    crit = criteria(rep)
    RESULTS["reports"]["control"] = rep
    RESULTS["control"] = {"target": target["id"], "machine": machine, "failed_at_s": None if t_failed is None else round(t_failed - t_act, 1),
                          "ready_after_back_s": None if t_ready is None else round(t_ready - t_back, 1), "mid_pods": mid}
    reqs = [r for r in proxy_rows() if t0 <= r["t"] <= t_back and r["kind"] == "req" and any(h in r["path"] for h in hexes.values())]
    srcs = sorted({r["src"] for r in reqs})
    digs = sorted({h for h in hexes.values() if any(h in r["path"] for r in reqs)})
    check("C1: the control fails the zero-requests criterion: logged requests for the deleted image's digest, from its machine only",
          not crit["zero_requests_for_digests"] and srcs == [live.ip_of(machine)] and digs == [hexes[app]],
          requests_for_digests=rep["requests_for_digests"], sources=srcs, digests=[d[:12] for d in digs],
          attempt_times_s=[round(r["t"] - t_act, 1) for r in reqs if r["path"].startswith("/v2/live/") and "/manifests/" in r["path"]])
    failed_pods = sorted({e["pod"] for e in rep["pod_failed"]})
    check("C2: the control fails the zero-pod.failed criterion: pod.failed for that pod only", not crit["zero_pod_failed"] and failed_pods == [target["id"]],
          events=rep["pod_failed"])
    mid_ok = all(p["ready"] for a in mid.values() for p in a if p["id"] != target["id"]) and any(p["id"] == target["id"] and p["state"] == "failed" for p in mid[app])
    check("C3: while the registry is down the pod is failed, the other three pods are ready", mid_ok,
          pods={a: [(p["id"], p["machine"], p["state"], p["ready"], (p["message"] or "")[:80]) for p in mid[a]] for a in APPS}, failed_at_s=RESULTS["control"]["failed_at_s"])
    after = containers_snapshot()
    others_after = ids(after, lambda r: not (r["machine"] == machine and r["alloc"] == f"{app}/main/{target['slot']}"))
    check("C4: the three other pods kept their container ids", others_before == others_after, ids=others_after)
    check("C5: when the proxy passes again the pod becomes ready", t_ready is not None, ready_after_back_s=RESULTS["control"]["ready_after_back_s"])


if __name__ == "__main__":
    sys.exit(main())
