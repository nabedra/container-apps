#!/usr/bin/env python3
"""FT-010 on a live cluster of three machines (run.sh makes it): a failed start is retried in place with
backoff, one ``pod.failed`` per transition, and the pod is Ready within the cap plus 30 s of the cause going.

Part 1 (the criteria). Every machine's ``start_backoff_max`` is set to 20 s in /etc/nca/config.json and its
daemon restarted (``lib.set_machine_interval``), before anything is deployed. App ``ft010`` (scale 1) is deployed
with ``<registry>/live/ft010@sha256:<D>``; ``D`` is the digest of an image that exists only on this host. The
registry holds no manifest for that repository for 300 s after the deploy was accepted; then the image is pushed
and the digest of the push must equal ``D``. Attempt times come from the registry's own request log (manifest
requests of the pod's machine, requests closer than GROUP_S apart are one attempt) and from the docker daemon's
debug journal on that machine (the daemon's ``POST /images/create``); the committed side comes from the
events and from a pod sample every second.

Part 2 (beside the criteria; skipped for the control). App ``ft010x`` runs a command that exits 1 until a
small HTTP server serves a file ``go``: restarts, exits, ``pod.failed`` events, the deployment's state; then the
file is created and the time to Ready is taken.

The numbers that decide a check are fixed here, before any run (GROUP_S, the bounds in ``check_attempts``).
Environment: FT010_MODE=product|mutant (a label), FT010_PART2=0 to skip part 2, OUT (directory for raw files).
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
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))  # lib.py of COR-068: SDK client, config edit, docker journal
import lib  # noqa: E402
from lib import live, log  # noqa: E402

MODE = os.environ.get("FT010_MODE", "product")
PART2 = os.environ.get("FT010_PART2", "1") != "0"
OUT = os.environ["OUT"]
MACHINES = ["m1", "m2", "m3"]
REG = f"{live.SUBNET}.29:5000"
REG_CTR = live.container("registry")
FLAG_CTR = live.container("flag")
FLAG_URL = f"http://{live.SUBNET}.28/go"
LOCAL_IMAGE = f"{live.PREFIX}-app:1"
APP, APPX = "ft010", "ft010x"

# ---- numbers fixed before the run ----------------------------------------------------------------------
CAP_S = 20.0               # start_backoff_max set on every machine
ABSENT_S = float(os.environ.get("FT010_ABSENT_S", "300"))  # the manifest is absent this long after the deploy was accepted (300 in every recorded run)
GROUP_S = 0.5              # registry requests of one machine closer than this are one attempt
FIRST_RETRY = (0.9, 2.0)   # first gap: 1 s backoff, 0.9 for timer slop, +1 s of pass and pull time
SLACK_S = 2.0              # a gap may exceed its backoff by this much (the record's own 22 = 20 + 2)
MAX_GAP_S = 22.0
MIN_ATTEMPTS = 15          # 1+2+4+8+16 = 31 s, then 20 s steps: about 19 attempts in 300 s
READY_BOUND_S = 50.0       # cap + 30 s after the push
SHRINK_PLATEAU_S = 2.0     # between two capped gaps the second may be this much shorter
CRASH_S = float(os.environ.get("FT010_CRASH_S", "150"))  # part 2: how long the process exits at start (150 in every recorded run)
fails = []


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def observe(tag, **data):
    lib.log(tag, data)


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def parse_time(stamp):
    """Epoch of a Go RFC3339Nano stamp such as 2026-12-15T20:01:02.123456789Z."""
    main, _, frac = stamp.rstrip("Z").partition(".")
    return datetime.strptime(main, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + float("0." + (frac or "0")[:9])


def save(name, text):
    path = os.path.join(OUT, name)
    if len(text) > 150_000:
        with gzip.open(path + ".gz", "wt") as f:
            f.write(text)
    else:
        with open(path, "w") as f:
            f.write(text)


def machine_of(pod):
    return None if not pod.machine_id else "m" + str(int(pod.machine_id, 16))


# ---- the registry's request log -------------------------------------------------------------------------

_UNITS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1.0}


def registry_requests():
    """Every request line of the fixture registry: dicts with start (completion minus duration), ip, method, uri, status."""
    # The registry writes one access line per request (client address, request, status), without sub-second time;
    # `docker logs --timestamps` adds the time Docker received the line, a few ms after the response.
    r = subprocess.run(["docker", "logs", "--timestamps", REG_CTR], capture_output=True, timeout=60)
    text = (r.stdout + r.stderr).decode("utf-8", "replace")
    rows = []
    access = re.compile(r'^(\S+Z) (\d+\.\d+\.\d+\.\d+) - - \[[^\]]+\] "(\w+) (\S+) HTTP/[\d.]+" (\d+) ')
    for line in text.splitlines():
        m = access.match(line)
        if not m:
            continue
        done = parse_time(m.group(1))
        rows.append({"start": done, "done": done, "ip": m.group(2), "method": m.group(3), "uri": m.group(4), "status": int(m.group(5))})
    rows.sort(key=lambda r: r["start"])
    return rows, text


def group(rows):
    """Attempts: consecutive requests (of one source) less than GROUP_S apart are one."""
    out = []
    for r in rows:
        if out and r["start"] - out[-1]["last"] < GROUP_S:
            out[-1]["requests"].append(r)
            out[-1]["last"] = r["start"]
        else:
            out.append({"start": r["start"], "last": r["start"], "requests": [r]})
    return out


# ---- observers ------------------------------------------------------------------------------------------

EV_FMT = ('{{.TimeNano}}\t{{.Action}}\t{{.ID}}\t{{index .Actor.Attributes "nca.alloc"}}\t{{index .Actor.Attributes "exitCode"}}'
          '\t{{index .Actor.Attributes "image"}}')


def start_docker_events():
    handles = []
    for m in MACHINES:
        f = open(os.path.join(OUT, f"docker-events-{m}.tsv"), "w")
        p = subprocess.Popen(["docker", "exec", live.container(m), "docker", "events", "--filter", "type=container"] +
                             [x for a in ("create", "start", "die", "destroy") for x in ("--filter", f"event={a}")] +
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


def read_docker_events(prefix):
    rows = []
    for m in MACHINES:
        with open(os.path.join(OUT, f"docker-events-{m}.tsv")) as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) == 6 and p[0].isdigit() and p[3].startswith(prefix):
                    rows.append({"t": int(p[0]) / 1e9, "machine": m, "action": p[1], "id": p[2], "alloc": p[3], "exit": p[4], "image": p[5]})
    rows.sort(key=lambda r: r["t"])
    return rows


class Sampler(threading.Thread):
    """One row per second per app: the pods as the controllers list them; every 5 s the deployment's status."""

    def __init__(self, apps, path):
        super().__init__(daemon=True)
        self.apps, self.path, self.stop_flag = apps, path, threading.Event()
        self.rows = []
        self.deployments = {}  # app -> Deployment receipt, set by the main thread
        self.c = lib.cluster("m1")

    def run(self):
        n = 0
        with open(self.path, "w") as f:
            while not self.stop_flag.is_set():
                t0 = time.time()
                for app in self.apps:
                    row = {"t": round(t0, 3), "app": app}
                    try:
                        pods = list(self.c.apps.pods(app))
                        row["pods"] = [{"id": p.id, "machine": machine_of(p), "generation": p.generation, "state": str(p.state),
                                        "ready": p.ready, "message": p.message, "addresses": list(p.addresses)} for p in pods]
                    except Exception as e:  # the app does not exist yet, or the cluster answered slowly
                        row["error"] = str(e)[:120]
                    dep = self.deployments.get(app)
                    if dep is not None and n % 5 == 0:
                        try:
                            st = dep.status()
                            row["deployment"] = dataclasses.asdict(st) if dataclasses.is_dataclass(st) else repr(st)
                        except Exception as e:
                            row["deployment_error"] = str(e)[:120]
                    row["t_end"] = round(time.time(), 3)
                    self.rows.append(row)
                    f.write(json.dumps(row, default=str) + "\n")
                    f.flush()
                n += 1
                self.stop_flag.wait(max(0.0, 1.0 - (time.time() - t0)))

    def stop(self):
        self.stop_flag.set()
        self.join(10)


def pods_of(rows, app):
    return [r for r in rows if r["app"] == app and "pods" in r]


# ---- part 1 -----------------------------------------------------------------------------------------------

def configure():
    """start_backoff_max = 20 s on every machine, the documented way: the key in /etc/nca/config.json, the
    daemon restarted. Returns what each machine holds afterwards."""
    results = {}
    for m in MACHINES:
        r = lib.set_machine_interval(m, CAP_S, key="start_backoff_max")
        results[m] = r
        observe("CONFIG_SET", machine=m, key=r["key"], before=r["before"], read_back=r["read_back"],
                other_keys_unchanged=r["other_keys_unchanged"], main_pid_before=r["main_pid_before"], main_pid_after=r["main_pid_after"])
    c = lib.cluster("m1")

    def settled():
        ms = list(c.machines.list())
        return len(ms) == 3 and all(str(x.state) == "active" for x in ms)

    live.wait_until("three active machines after the restarts", settled, 180, every=3)
    installed = {}
    for m in MACHINES:
        cfg = lib.read_config(m)
        installed[m] = {k: cfg[k] for k in ("start_backoff_min", "start_backoff_max", "machine_reconcile_interval")}
        installed[m]["unit_active"] = lib.sh(m, "systemctl is-active nca").strip()
    observe("CONFIG_INSTALLED", **installed)
    ok = all(v["start_backoff_min"] == {"secs": 1, "nanos": 0} and v["start_backoff_max"] == {"secs": 20, "nanos": 0} and v["unit_active"] == "active"
             for v in installed.values())
    check("S1: start_backoff_min 1 s and start_backoff_max 20 s installed and active on all 3 machines", ok, installed=installed)
    for m in MACHINES:
        lib.docker_debug(m)
    time.sleep(3)
    return results, installed


def local_digest():
    return subprocess.run(["docker", "image", "inspect", LOCAL_IMAGE, "--format", "{{.Id}}"],
                          capture_output=True, text=True, check=True).stdout.strip()


def part1(c, sampler, cursor0):
    from nabedra_container_apps import App
    digest = local_digest()
    ref = f"{REG}/live/ft010@{digest}"
    observe("DIGEST", local_image=LOCAL_IMAGE, digest=digest, ref=ref)
    # the registry must not know the repository yet
    pre, _ = registry_requests()
    app = App(APP, image=ref, port=8080, health="/health", scale=1, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    t_deploy0 = time.time()
    dep = c.deploy(app)
    t_deploy = time.time()
    sampler.deployments[APP] = dep
    observe("DEPLOY", id=dep.id, action=dep.action, revision=dep.revision, seconds=round(t_deploy - t_deploy0, 3), t=iso(t_deploy))
    # placed
    placed = None
    deadline = t_deploy + 20
    while time.time() < deadline and placed is None:
        for r in pods_of(sampler.rows, APP):
            if r["t"] >= t_deploy0 and r["pods"] and r["pods"][0]["machine"]:
                placed = r
                break
        time.sleep(0.5)
    check("D1: the deploy of the digest reference is accepted and the pod is placed within 20 s", placed is not None and dep.action in ("created", "updated"),
          action=dep.action, placed_at_s=None if placed is None else round(placed["t_end"] - t_deploy, 2), pod=None if placed is None else placed["pods"][0])
    if placed is None:
        return None
    pod_machine = placed["pods"][0]["machine"]
    pod_ip = live.ip_of(pod_machine)
    first_pod = placed["pods"][0]
    observe("PLACED", machine=pod_machine, ip=pod_ip, pod=first_pod["id"], generation=first_pod["generation"], state=first_pod["state"])

    # wait out the absence
    push_at = t_deploy + ABSENT_S
    while time.time() < push_at:
        time.sleep(min(10.0, max(0.1, push_at - time.time())))
    # push; the digest the registry computes must be the one the deployment names
    host_port = subprocess.run(["docker", "port", REG_CTR, "5000/tcp"], capture_output=True, text=True, check=True).stdout.split()[0]
    tag = f"{host_port}/live/ft010:late"
    subprocess.run(["docker", "tag", LOCAL_IMAGE, tag], check=True, capture_output=True)
    t_push0 = time.time()
    push = subprocess.run(["docker", "push", tag], capture_output=True, text=True, timeout=300)
    t_push1 = time.time()
    m = re.search(r"digest: (sha256:[0-9a-f]{64})", push.stdout + push.stderr)
    pushed = m.group(1) if m else None
    subprocess.run(["docker", "image", "rm", tag], capture_output=True)
    observe("PUSH", start=iso(t_push0), end=iso(t_push1), seconds=round(t_push1 - t_push0, 2), rc=push.returncode, digest=pushed,
            absent_s_since_deploy_accepted=round(t_push0 - t_deploy, 2))
    check("T1: the push of the held image happens at least 300 s after the deploy was accepted and its digest is the one deployed",
          push.returncode == 0 and pushed == digest and t_push0 - t_deploy >= ABSENT_S, pushed=pushed, digest=digest,
          absent_s=round(t_push0 - t_deploy, 2))

    # ready, without any operator action
    t_ready = None
    deadline = t_push1 + 120
    while time.time() < deadline and t_ready is None:
        for r in pods_of(sampler.rows, APP):
            if r["t_end"] > t_push1 and r["pods"] and r["pods"][0]["ready"]:
                t_ready = r["t_end"]
                break
        time.sleep(0.5)
    time.sleep(6)
    t_end = time.time()
    return {"digest": digest, "ref": ref, "t_deploy": t_deploy, "t_push0": t_push0, "t_push1": t_push1, "t_ready": t_ready, "t_end": t_end,
            "pod_machine": pod_machine, "pod_ip": pod_ip, "first_pod": first_pod, "deployment": dep, "cursor0": cursor0}


def check_attempts(r, rows):
    """Attempt times from the registry log and from dockerd's journal, the gaps, the one-source rule."""
    ip = r["pod_ip"]
    manifests = [x for x in rows if "/live/ft010/manifests/" in x["uri"] and x["ip"] != f"{live.SUBNET}.1"]
    machine_ips = {live.ip_of(m) for m in MACHINES}
    # A request made while the deploy call was being handled is not an attempt of the pod: it is reported on its own.
    at_deploy = [x for x in rows if "/live/ft010/" in x["uri"] and x["ip"] in machine_ips and x["start"] < r["t_deploy"]]
    observe("REQUESTS_DURING_DEPLOY", n=len(at_deploy), requests=[{"t": iso(x["start"]), "ip": x["ip"], "method": x["method"], "status": x["status"], "uri": x["uri"][:80]} for x in at_deploy],
            deploy_returned_at=iso(r["t_deploy"]))
    manifests = [x for x in manifests if x["start"] >= r["t_deploy"]]
    mine = [x for x in manifests if x["ip"] == ip]
    others = [x for x in rows if "/live/ft010/" in x["uri"] and x["ip"] in machine_ips and x["ip"] != ip and x["start"] >= r["t_deploy"]]
    all_groups = group(mine)
    ok_idx = next((i for i, g in enumerate(all_groups) if any(q["status"] == 200 for q in g["requests"])), None)
    attempts = all_groups if ok_idx is None else all_groups[:ok_idx]  # the attempts that failed
    after = [] if ok_idx is None else all_groups[ok_idx:]
    window_fail = [q for g in attempts for q in g["requests"]]
    starts = [a["start"] for a in attempts]
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    statuses = sorted({x["status"] for x in window_fail})
    reqs_per_attempt = [len(a["requests"]) for a in attempts]
    observe("ATTEMPTS_REGISTRY", n=len(attempts), requests_per_attempt=reqs_per_attempt, statuses=statuses,
            starts=[iso(s) for s in starts], gaps=[round(g, 3) for g in gaps],
            first_request_example={k: window_fail[0][k] for k in ("method", "uri", "status", "ip")} if window_fail else None)
    success = after[0] if after else None
    gap_to_success = None if success is None or not starts else success["start"] - starts[-1]
    observe("SUCCESS_ATTEMPT", start=None if success is None else iso(success["start"]), gap_after_last_failed_s=None if gap_to_success is None else round(gap_to_success, 3),
            statuses=None if success is None else [x["status"] for x in success["requests"]], n_requests=None if success is None else len(success["requests"]))

    check("A0: the registry answered every manifest request of the 5 minutes with 404 (the digest was absent)", statuses == [404] and len(window_fail) > 0, statuses=statuses)
    check(f"A1: at least {MIN_ATTEMPTS} attempts in 300 s", len(attempts) >= MIN_ATTEMPTS, attempts=len(attempts))
    expected = [min(1.0 * 2 ** k, CAP_S) for k in range(len(gaps))]
    first_ok = bool(gaps) and FIRST_RETRY[0] <= gaps[0] <= FIRST_RETRY[1]
    check(f"A2: the first retry follows the first attempt after {FIRST_RETRY[0]} to {FIRST_RETRY[1]} s", first_ok, first_gap=None if not gaps else round(gaps[0], 3))
    within = [(round(g, 3), e) for g, e in zip(gaps, expected) if not (e - 0.1 <= g <= e + SLACK_S)]
    check("A3: every gap is its backoff (1, 2, 4, 8, 16, then 20 s) minus 0.1 s to plus 2 s", len(gaps) > 0 and not within, expected=expected, gaps=[round(g, 3) for g in gaps], outside=within)
    shrink = [(i + 1, round(gaps[i] - gaps[i + 1], 3)) for i in range(len(gaps) - 1) if gaps[i + 1] < gaps[i]]
    bad_shrink = [(i, s) for i, s in shrink if (i <= 4 or s > SHRINK_PLATEAU_S)]
    check("A4: gaps never shrink (strictly while doubling; within 2 s between two capped gaps)", len(gaps) > 0 and not bad_shrink, shrinks=shrink, bad=bad_shrink)
    maxgap = max(gaps + ([gap_to_success] if gap_to_success else [])) if gaps else None
    check(f"A5: no gap exceeds {MAX_GAP_S} s, the gap to the attempt that succeeds included", maxgap is not None and maxgap <= MAX_GAP_S, max_gap_s=None if maxgap is None else round(maxgap, 3),
          gap_to_success=None if gap_to_success is None else round(gap_to_success, 3))
    check("A6: the cap is reached (at least 3 gaps of 18 s or more)", sum(1 for g in gaps if g >= 18.0) >= 3, gaps_at_cap=sum(1 for g in gaps if g >= 18.0))
    other_ips = sorted({x["ip"] for x in others})
    check("A7: after the deploy call returned, no other machine asks the registry for the repository (0 requests)", len(others) == 0, other_requests=len(others), other_ips=other_ips,
          all_sources=sorted({x["ip"] for x in manifests}))

    # the docker daemon's journal on the pod's machine: the daemon's own pull calls
    calls = [(t, path) for t, method, path in lib.docker_calls(r["pod_machine"], r["t_deploy"] - 5, r["t_ready"] + 5 if r["t_ready"] else r["t_end"])
             if method == "POST" and "images/create" in path and "ft010" in path]
    d_groups = group([{"start": t} for t, _ in calls])
    d_times = [g["start"] for g in d_groups]
    observe("ATTEMPTS_DOCKERD", n=len(d_times), calls_total=len(calls), starts=[iso(t) for t in d_times],
            gaps=[round(b - a, 3) for a, b in zip(d_times, d_times[1:])], example_path=calls[0][1][:160] if calls else None)
    reg_all = starts + ([success["start"]] if success else [])
    diffs = [round(rs - ds, 3) for rs, ds in zip(reg_all, d_times)]
    check("A8: the daemon's journal (dockerd, POST /images/create) shows the same attempts, the successful one included: same count, each within 1 s of the registry's",
          len(d_times) == len(reg_all) and all(abs(x) <= 1.0 for x in diffs), n_registry=len(reg_all), n_dockerd=len(d_times), registry_minus_dockerd=diffs)

    # the nca daemon's own journal: does it write one line per attempt?
    j = lib.sh(r["pod_machine"], f"journalctl -u nca --since @{int(r['t_deploy']) - 5} --until @{int(r['t_end']) + 2} --no-pager -o short-iso-precise | grep -ci 'ft010' || true", timeout=120).strip()
    jfull = lib.sh(r["pod_machine"], f"journalctl -u nca --since @{int(r['t_deploy']) - 5} --until @{int(r['t_end']) + 2} --no-pager -o short-iso-precise | grep -i 'ft010' | head -20 || true", timeout=120)
    observe("NCA_JOURNAL", lines_mentioning_ft010=j, sample=jfull[:1500])
    return {"starts": starts, "gaps": gaps, "attempts": len(attempts)}


def check_committed(r, sampler, events):
    t_deploy, t_push0, t_push1 = r["t_deploy"], r["t_push0"], r["t_push1"]
    mine = [e for e in events if e.get("app_id") == APP]
    failed = [e for e in mine if e["type"] == "pod.failed"]
    failed_window = [e for e in failed if ts(e) < t_push0]
    observe("EVENTS_APP", events=[{"id": e["id"], "type": e["type"], "t": iso(ts(e)), "message": (e.get("data") or {}).get("message") if isinstance(e.get("data"), dict) else None} for e in mine])
    check("E1: exactly one pod.failed event in the 5 minutes (and none after)", len(failed_window) == 1 and len(failed) == 1,
          in_window=len(failed_window), total=len(failed), first_failed_at_s=None if not failed else round(ts(failed[0]) - t_deploy, 2))
    rows = [x for x in pods_of(sampler.rows, APP) if x["pods"]]
    window = [x for x in rows if t_deploy <= x["t"] and x["t_end"] <= t_push0]
    first_failed = next((x for x in window if x["pods"][0]["state"] == "failed"), None)
    after_first = [x for x in window if first_failed and x["t"] >= first_failed["t"]]
    not_failed = [x for x in after_first if x["pods"][0]["state"] != "failed"]
    states = {}
    for x in window:
        states[x["pods"][0]["state"]] = states.get(x["pods"][0]["state"], 0) + 1
    messages = sorted({x["pods"][0]["message"] for x in after_first if x["pods"][0]["message"]})
    check("P1: from the first failed sample to the push every sample shows the pod failed, with a message", first_failed is not None and len(after_first) >= 250 and not not_failed and bool(messages),
          samples=len(after_first), not_failed=len(not_failed), states=states, messages=messages,
          first_failed_at_s=None if not first_failed else round(first_failed["t"] - t_deploy, 2))
    # the same machine and the same allocation (the pod id carries the allocation; generation is its generation)
    seen = sorted({(x["pods"][0]["id"], x["pods"][0]["machine"], x["pods"][0]["generation"]) for x in rows if x["t"] >= t_deploy and x["t_end"] <= (r["t_ready"] or r["t_end"])})
    npods = sorted({len(x["pods"]) for x in rows})
    check("P2: one pod, one machine, one generation in every sample from the deploy to Ready", len(seen) == 1 and npods == [1], distinct=seen, pods_per_sample=npods)
    ready_s = None if not r["t_ready"] else r["t_ready"] - t_push1
    check(f"L1: Ready within {READY_BOUND_S:.0f} s of the push, no operator action", ready_s is not None and ready_s <= READY_BOUND_S,
          ready_after_push_s=None if ready_s is None else round(ready_s, 2), ready_after_push_start_s=None if not r["t_ready"] else round(r["t_ready"] - t_push0, 2))
    last = rows[-1]["pods"][0] if rows else None
    observe("POD_AT_END", pod=last)
    after = [e for e in mine if ts(e) >= t_push0 - 1]
    observe("EVENTS_AFTER_PUSH", events=[(e["type"], round(ts(e) - t_push1, 2)) for e in after])
    return {"events": mine}


def ts(e):
    return float(e["timestamp"]) / 1000.0  # milliseconds since the epoch


# ---- part 2 -----------------------------------------------------------------------------------------------

CRASH_CMD = f"mkdir -p /www; echo ok > /www/health; wget -q -T 3 -O- {FLAG_URL} 2>/dev/null | grep -qx ok || exit 1; exec httpd -f -p 8080 -h /www"


def part2(c, sampler, cursor1):
    from nabedra_container_apps import App
    app = App(APPX, image=f"{REG}/live/busybox:stable", port=8080, health="/health", scale=1, command=["sh", "-c", CRASH_CMD],
              reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    t0 = time.time()
    dep = c.deploy(app)
    sampler.deployments[APPX] = dep
    observe("X_DEPLOY", id=dep.id, action=dep.action, t=iso(time.time()))
    while time.time() < t0 + CRASH_S:
        time.sleep(1)
    t_flag = time.time()
    subprocess.run(["docker", "exec", FLAG_CTR, "sh", "-c", "echo ok > /srv/go"], check=True, capture_output=True)
    observe("X_FLAG_CREATED", t=iso(t_flag), after_deploy_s=round(t_flag - t0, 1))
    t_ready = None
    while time.time() < t_flag + 90 and t_ready is None:
        for r in pods_of(sampler.rows, APPX):
            if r["t_end"] > t_flag and r["pods"] and r["pods"][0]["ready"]:
                t_ready = r["t_end"]
                break
        time.sleep(0.5)
    time.sleep(8)
    t_end = time.time()
    events = [e for e in lib.events_after(c, cursor1) if e.get("app_id") == APPX]
    dock = read_docker_events(f"{APPX}/")
    starts = [d for d in dock if d["action"] == "start"]
    dies = [d for d in dock if d["action"] == "die"]
    creates = [d for d in dock if d["action"] == "create"]
    gaps = [round(b["t"] - a["t"], 2) for a, b in zip(starts, starts[1:])]
    rows = [x for x in pods_of(sampler.rows, APPX) if x["pods"]]
    ids = sorted({(x["pods"][0]["id"], x["pods"][0]["machine"], x["pods"][0]["generation"]) for x in rows})
    states = {}
    for x in rows:
        states[x["pods"][0]["state"]] = states.get(x["pods"][0]["state"], 0) + 1
    deps = [x["deployment"] for x in sampler.rows if x["app"] == APPX and "deployment" in x]
    dep_states = []
    for d in deps:
        s = json.dumps(d, sort_keys=True, default=str)
        if not dep_states or dep_states[-1][1] != s:
            dep_states.append((round(0, 0), s))
    observe("X_DOCKER", creates=len(creates), starts=len(starts), dies=len(dies), exit_codes=sorted({d["exit"] for d in dies}),
            start_times=[iso(d["t"]) for d in starts], start_gaps_s=gaps, machines=sorted({d["machine"] for d in starts}), containers=len({d["id"] for d in starts}))
    observe("X_EVENTS", events=[(e["type"], round(ts(e) - t0, 1)) for e in events])
    observe("X_POD", ids=ids, states=states, ready_after_flag_s=None if not t_ready else round(t_ready - t_flag, 2))
    first_dep = next((x for x in sampler.rows if x["app"] == APPX and "deployment" in x), None)
    observe("X_DEPLOYMENT_FIRST", row=None if first_dep is None else {"t_s": round(first_dep["t"] - t0, 1), "deployment": first_dep["deployment"]})
    last_dep = next((x for x in reversed(sampler.rows) if x["app"] == APPX and "deployment" in x), None)
    observe("X_DEPLOYMENT_LAST", row=None if last_dep is None else {"t_s": round(last_dep["t"] - t0, 1), "deployment": last_dep["deployment"]})
    distinct = []
    for x in sampler.rows:
        if x["app"] == APPX and "deployment" in x:
            key = json.dumps({k: v for k, v in x["deployment"].items() if k not in ("message",)} if isinstance(x["deployment"], dict) else x["deployment"], sort_keys=True, default=str)
            if not distinct or distinct[-1][1] != key:
                distinct.append((round(x["t"] - t0, 1), key))
    observe("X_DEPLOYMENT_CHANGES", changes=[(t, k[:300]) for t, k in distinct])
    failed = [e for e in events if e["type"] == "pod.failed"]
    observe("X_SUMMARY", exits=len(dies), starts=len(starts), pod_failed_events=len(failed), pod_failed_in_crash_window=len([e for e in failed if ts(e) < t_flag]),
            ready_after_flag_s=None if not t_ready else round(t_ready - t_flag, 2), one_container_per_start=len({d["id"] for d in starts}), creates=len(creates))
    check(f"X1 (beside the criteria): the crash-looping app is Ready within {READY_BOUND_S:.0f} s of the file appearing", t_ready is not None and t_ready - t_flag <= READY_BOUND_S,
          ready_after_flag_s=None if not t_ready else round(t_ready - t_flag, 2))
    return {"events": events, "docker": dock, "t0": t0, "t_flag": t_flag, "t_ready": t_ready}


# ---- main -------------------------------------------------------------------------------------------------

def main():
    lib.log("START", {"mode": MODE, "uptime": " ".join(lib.loadavg())})
    observe("BINARY", version=live.mx("m1", "nca", "--version").strip(), sha256_on_m1=live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0],
            daemon_binary_on_host=os.environ.get("NCA_BIN_USED", ""))
    cfg_results, installed = configure()
    c = lib.cluster("m1")
    cursor0 = lib.events_after(c, 0)[-1]["id"]
    docker_handles = start_docker_events()
    sampler = Sampler([APP, APPX] if PART2 else [APP], os.path.join(OUT, "pods-1s.jsonl"))
    sampler.start()
    out = {}
    try:
        r = part1(c, sampler, cursor0)
        if r is None:
            raise SystemExit("part 1 could not start")
        reg_rows, reg_text = registry_requests()
        save("registry.log", reg_text)
        a = check_attempts(r, reg_rows)
        events = lib.events_after(c, cursor0)
        save("events.json", json.dumps(events, indent=1, default=str))
        check_committed(r, sampler, events)
        # nothing else asked the registry or created a container in part 1
        dock = read_docker_events(f"{APP}/")
        observe("DOCKER_EVENTS_APP", create=[d for d in dock if d["action"] == "create"].__len__(), start=[d for d in dock if d["action"] == "start"].__len__(),
                machines=sorted({d["machine"] for d in dock}), first=[(iso(d["t"]), d["action"], d["machine"]) for d in dock[:6]])
        load_now = lib.loadavg()
        observe("LOAD", load_after_part1=load_now)
        out["part1"] = {k: v for k, v in r.items() if k not in ("deployment",)}
        out["attempts"] = a
        if PART2:
            cursor1 = lib.events_after(c, 0)[-1]["id"]
            out["part2"] = {k: v for k, v in part2(c, sampler, cursor1).items() if k in ("t0", "t_flag", "t_ready")}
    finally:
        sampler.stop()
        stop_docker_events(docker_handles)
        save("config-results.json", json.dumps({"set": cfg_results, "installed": installed}, indent=1, default=str))
        save("run.json", json.dumps(out, indent=1, default=str))
        for name in ("pods-1s.jsonl",):
            p = os.path.join(OUT, name)
            if os.path.exists(p) and os.path.getsize(p) > 150_000:
                with open(p, "rb") as f, gzip.open(p + ".gz", "wb") as g:
                    g.write(f.read())
                os.remove(p)
    lib.log("END", {"fails": fails, "mode": MODE})
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
