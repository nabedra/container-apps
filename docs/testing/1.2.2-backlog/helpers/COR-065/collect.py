#!/usr/bin/env python3
"""COR-065 on a live cluster, collection step: containers carry labels naming their allocation.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). It deploys two apps
of 3 pods (``ca``, ``cb``) and one job (``cj``), then takes a dump of every machine's container labels
and of the control plane's pods after each step (deploy, scale, roll, liveness restart), each time at a
moment when nothing is rolling. It writes ``$OUT/raw.json``; ``analyze.py`` turns that into verdicts.

Usage: collect.py OUT_DIR      (needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
The admin key is read by live.py and never printed.
"""
import dataclasses
import datetime
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Job  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4"]
REGISTRY = f"{live.SUBNET}.29:5000"
IMG1 = f"{REGISTRY}/live/busybox:stable"
IMG2 = f"{REGISTRY}/live/busybox:v2"  # the same busybox under another tag: a new image for the roll
APPS = ("ca", "cb")
JOB = "cj"
RAW = {"events": [], "dumps": [], "liveness": None}
T0 = time.monotonic()


def machine_id(m):
    return f"{int(m[1:]):016d}"


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def jdefault(value):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    return str(value)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=jdefault)


def event(name, **data):
    RAW["events"].append({"t": round(time.monotonic() - T0, 1), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:300]}")


# The test image: busybox httpd with one CGI script. The `live` and `ready` answers come from the
# files /tmp/live and /tmp/ready (default 200); every probe is appended to /tmp/probe.log.
SCRIPT = r'''#!/bin/sh
q="$QUERY_STRING"
case "$q" in *probe=live*) f=/tmp/live;; *) f=/tmp/ready;; esac
c=$(cat $f 2>/dev/null); [ -n "$c" ] || c=200
echo "$(date +%s) $q $c" >> /tmp/probe.log
printf "Status: %s X\r\n" "$c"
printf "Content-Type: text/plain\r\n\r\nok\r\n"'''


def web_command():
    import base64
    b64 = base64.b64encode((SCRIPT + "\n").encode()).decode()
    return ["sh", "-c", f"mkdir -p /www/cgi-bin; echo {b64} | base64 -d > /www/cgi-bin/h; chmod +x /www/cgi-bin/h; "
                        f"echo up > /www/index.html; exec httpd -f -p 8080 -h /www"]


def app(name, image, scale):
    return App(name, image=image, port=8080, health="/cgi-bin/h", scale=scale, command=web_command(),
               reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def job():
    return Job(JOB, image=IMG1, command=["sleep", "3600"], reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def asd(obj):
    return dataclasses.asdict(obj)


def containers():
    """Every container of every machine's inner Docker, with its labels."""
    out = {}
    for m in MACHINES:
        ids = live.mx(m, "docker", "ps", "-a", "-q", "--no-trunc").split()
        rows = []
        if ids:
            for c in json.loads(live.mx(m, "docker", "inspect", *ids)):
                rows.append({"id": c["Id"], "name": c["Name"].lstrip("/"), "state": c["State"]["Status"],
                             "started_at": c["State"]["StartedAt"], "restart_count": c["RestartCount"],
                             "image": c["Config"]["Image"], "labels": c["Config"].get("Labels") or {}})
        out[m] = sorted(rows, key=lambda r: r["id"])
    return out


def control(cluster):
    """The control plane's view: app status, app pods, and every machine's pods (job attempts too)."""
    view = {"apps": {}, "machine_pods": {}, "job_runs": []}
    for a in APPS:
        view["apps"][a] = {"status": asd(cluster.apps.status(a)), "pods": [asd(p) for p in cluster.apps.pods(a)]}
    for m in MACHINES:
        view["machine_pods"][m] = [asd(p) for p in cluster.machines.pods(machine_id(m))]
    view["job_runs"] = [asd(r) for r in cluster.jobs.runs.list(job_id=JOB)]
    return view


def fingerprint(view):
    """What must not move for a dump to count as taken while nothing rolls."""
    fp = {}
    for a, v in view["apps"].items():
        s = v["status"]
        fp[a] = {"state": s["state"], "generation": s["generation"], "desired": s["desired_pods"],
                 "ready": s["ready_pods"], "running": s["running_pods"], "pending": s["pending_pods"],
                 "pods": sorted((p["id"], p["slot"], p["machine_id"], p["generation"], p["state"], p["ready"])
                                for p in v["pods"])}
    fp["job"] = sorted((r["id"], r["state"]) for r in view["job_runs"])
    fp["job_pods"] = sorted((m, p["id"], p["state"]) for m, ps in view["machine_pods"].items() for p in ps
                            if p["job_id"])
    return fp


def settled(view, expect):
    """Every app ready with all pods ready, nothing pending; the job run running with its pod running."""
    for a, v in view["apps"].items():
        s = v["status"]
        if s["state"] != "ready" or s["pending_pods"] or not (s["desired_pods"] == s["ready_pods"] == s["running_pods"]
                                                                  == len(v["pods"]) == expect[a]):
            return False
        if any(p["state"] != "ready" or not p["ready"] for p in v["pods"]):
            return False
    if expect.get(JOB):
        runs = [r for r in view["job_runs"] if r["state"] == "running"]
        pods = [p for ps in view["machine_pods"].values() for p in ps if p["job_id"] == JOB]
        if len(runs) != 1 or len(pods) != 1 or pods[0]["state"] not in ("running", "ready"):
            return False
    return True


def stable_containers(c1, c2):
    key = lambda c: {m: [(r["id"], r["state"], json.dumps(r["labels"], sort_keys=True)) for r in rows] for m, rows in c.items()}
    return key(c1) == key(c2)


def take_dump(cluster, step, expect, settle=15):
    """Take the dump only when the control plane reads settled, unchanged before and after, and the
    two container listings (taken around the second control-plane read) are identical."""
    time.sleep(settle)
    last = None
    for attempt in range(1, 25):
        v1 = control(cluster)
        if not settled(v1, expect):
            event("not settled yet", step=step, attempt=attempt)
            time.sleep(5)
            continue
        d1 = containers()
        v2 = control(cluster)
        d2 = containers()
        ok = settled(v2, expect) and fingerprint(v1) == fingerprint(v2) and stable_containers(d1, d2)
        last = {"step": step, "attempt": attempt, "control_before": v1, "docker": d1, "control_after": v2,
                "docker_again": d2, "quiet": ok}
        if ok:
            break
        event("moved during dump", step=step, attempt=attempt)
        time.sleep(5)
    if last is None:
        last = {"step": step, "attempt": 0, "quiet": False, "control_before": control(cluster), "docker": containers()}
    last["t"] = round(time.monotonic() - T0, 1)
    last["uptime"] = open("/proc/loadavg").read().strip()
    RAW["dumps"].append(last)
    save()
    labelled = sum(1 for rows in last["docker"].values() for r in rows if "nca.alloc" in r["labels"])
    event("dump", step=step, quiet=last["quiet"], attempt=last["attempt"], containers_with_nca_alloc=labelled)
    return last


def wait_job_running(cluster, run_id):
    live.wait_until("job pod running", lambda: cluster.jobs.runs.get(run_id).state == "running" and any(
        p.job_id == JOB and p.state in ("running", "ready") for m in MACHINES
        for p in cluster.machines.pods(machine_id(m))), 120, every=2)


def container_of(m, app_id, slot):
    for r in containers_on(m):
        parts = r["labels"].get("nca.alloc", "").split("/")
        if parts and parts[0] == app_id and parts[-1] == str(slot):
            return r
    return None


def containers_on(m):
    ids = live.mx(m, "docker", "ps", "-a", "-q", "--no-trunc").split()
    rows = []
    for c in (json.loads(live.mx(m, "docker", "inspect", *ids)) if ids else []):
        rows.append({"id": c["Id"], "state": c["State"]["Status"], "started_at": c["State"]["StartedAt"],
                     "restart_count": c["RestartCount"], "labels": c["Config"].get("Labels") or {}})
    return rows


def liveness_restart(cluster):
    """Fail the live probe of pod 0 of `ca` for good (after its first 2 minutes) and watch it restart."""
    pod = next(p for p in cluster.apps.pods("ca") if p.slot == 0)
    m = "m" + str(int(pod.machine_id))
    age = (datetime.datetime.now(datetime.timezone.utc) - pod.created_at).total_seconds()
    if age < 130:
        event("waiting for the pod to be older than 2 minutes", age=round(age, 1))
        time.sleep(130 - age)
        age = 130
    before = container_of(m, "ca", 0)
    ticks = lambda cid: live.mx(m, "docker", "exec", cid, "sh", "-c", "cut -d' ' -f22 /proc/1/stat").strip()
    rec = {"pod": asd(pod), "machine": m, "age_s": round(age, 1), "before": before, "pid1_start_ticks_before": ticks(before["id"])}
    live.mx(m, "docker", "exec", before["id"], "sh", "-c", "echo 500 > /tmp/live")
    t_set = time.monotonic()
    rec["flag_set_at"] = round(t_set - T0, 1)
    event("live flag set to 500", pod=pod.id, machine=m, container=before["id"][:12], age=round(age, 1))
    probe_log = ""
    after = None
    while time.monotonic() - t_set < 240:
        cur = container_of(m, "ca", 0)
        if cur and (cur["id"] != before["id"] or cur["started_at"] != before["started_at"]):
            after = cur
            break
        try:
            probe_log = live.mx(m, "docker", "exec", before["id"], "cat", "/tmp/probe.log", check=False) or probe_log
        except Exception:
            pass
        time.sleep(1)
    rec["restart_seen_after_s"] = round(time.monotonic() - t_set, 1)
    # clear the failure at once, wherever the process now lives
    for cid in {x["id"] for x in (before, after) if x}:
        live.mx(m, "docker", "exec", cid, "sh", "-c", "rm -f /tmp/live", check=False)
    rec["after"] = after
    rec["probe_log_before_restart"] = probe_log.strip().splitlines()[-40:]
    if after:
        rec["pid1_start_ticks_after"] = ticks(after["id"])
    event("restart", seen=bool(after), after_s=rec["restart_seen_after_s"], same_container=bool(after and after["id"] == before["id"]))
    RAW["liveness"] = rec
    save()
    return pod, m


def main():
    os.makedirs(OUT, exist_ok=True)
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    RAW["meta"] = {"prefix": live.PREFIX, "machines": MACHINES, "images": [IMG1, IMG2],
                   "nca_bin": os.environ.get("NCA_BIN", ""), "load": open("/proc/loadavg").read().strip()}

    d = cluster.deploy(app("ca", IMG1, 3), app("cb", IMG1, 3), job())
    d.wait_ready(timeout="180s")
    event("deployed ca x3, cb x3, job cj declared")
    run = cluster.jobs.run(JOB)
    wait_job_running(cluster, run.id)
    event("job running", run=run.id)
    take_dump(cluster, "deploy", {"ca": 3, "cb": 3, JOB: 1})

    cluster.deploy(app("ca", IMG1, 5), app("cb", IMG1, 3), job()).wait_ready(timeout="180s")
    event("scaled ca to 5")
    take_dump(cluster, "scale", {"ca": 5, "cb": 3, JOB: 1})

    cluster.deploy(app("ca", IMG1, 5), app("cb", IMG2, 3), job()).wait_ready(timeout="300s")
    event("rolled cb to the v2 image")
    take_dump(cluster, "roll", {"ca": 5, "cb": 3, JOB: 1})

    pod, m = liveness_restart(cluster)
    live.wait_until("pod 0 of ca ready again", lambda: any(
        p.slot == 0 and p.state == "ready" for p in cluster.apps.pods("ca")), 180, every=2)
    take_dump(cluster, "liveness", {"ca": 5, "cb": 3, JOB: 1})

    cluster.jobs.runs.cancel(run.id)
    event("job cancelled")
    save()


if __name__ == "__main__":
    main()
