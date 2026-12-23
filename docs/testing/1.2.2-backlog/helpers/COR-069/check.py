#!/usr/bin/env python3
"""COR-069 on a live cluster: a container the machine's view does not list is removed.

Run on the WSL host by run.sh (LIVE_PREFIX, LIVE_SUBNET_PREFIX and OUT set; COR069_MODE=product|mutant;
COR069_CASES=abc, or a subset; COR069_REPS=1,2,3,4,5 by default, a subset only to try the harness). It needs ../COR-068/lib.py (reconcile interval, dockerd call log, event reads).

  1. m2's daemon configuration gets machine_reconcile_interval = 1 s (default 5 s); the daemon restarts.
     The container-list requests the daemon sends to Docker are counted before and after.
  2. Apps: ``svc`` (8 pods, busybox httpd, route cor069.test, default 30 s stop timeout), ``cl`` (calls svc, used to
     ask the cluster DNS from inside a pod) and ``gone`` (24 pods, removed after the labels of 5 of its containers on
     m2 were read). m2 must host at least 1 ready pod of ``svc``.
  3. Fifteen strays, case a, b, c five times each, started by hand on m2 with ``docker run -d``:
       a  every label of the listed container of svc slot S, only nca.allocated_at lowered by 1
       b  the labels a ``gone`` container had on m2 before its app was removed
       c  the labels of the listed container, nca.alloc naming an app (ghostN) that never existed
     The process handles SIGTERM (reps 1, 2, 4) or ignores it (reps 3, 5). In case a the stray's container id sorts
     before the listed one's (a hand-started container that a pod-and-generation rule would meet first).
     The daemon also lists a container in state "created": a stray it meets between docker's create and start is removed
     with SIGKILL before it ran. Such an attempt (first signal after start is not SIGTERM) is discarded and the rep tried again.
     Time from the stray's State.StartedAt to the moment ``docker ps -a`` on m2 no longer lists it (a 0.1 s poll
     inside m2). Bound: 2 reconcile intervals + 30 s.
  4. Before and after each rep: every container of all 4 machines (id, StartedAt, restart count, state) and the pod
     rows of svc and cl. After each rep, outside the timed window: dockerd's journal lines that name the stray, from which
     the daemon's stop request, dockerd's SIGKILL, the end of the process and the daemon's removal request are timed.
     During each rep: pod rows, the cluster DNS answer for svc.internal from inside ``cl``, the
     status the ingress machines answer for svc's route, the stray's own state. HTTP probes into the listed pod and
     through the ingress of m2 run the whole time (every 0.1 s, in m2).
"""

import collections
import concurrent.futures
import json
import os
import re
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
import lib  # noqa: E402
from lib import live, log  # noqa: E402

MODE = os.environ.get("COR069_MODE", "product")
CASES = os.environ.get("COR069_CASES", "abc")
OUT = os.environ["OUT"]
M = "m2"
MID = "0000000000000002"
MACHINES = ["m1", "m2", "m3", "m4"]
INGRESS = ["m1", "m2"]
INTERVAL = 1.0
BOUND = 2 * INTERVAL + 30
REP_LIST = [int(x) for x in os.environ.get("COR069_REPS", "1,2,3,4,5").split(",")]
REPS = len(REP_LIST)           # 5 in a counted run
IGNORE_REPS = (3, 5)           # repetitions whose process ignores SIGTERM
PAUSE = 8.0
CAP = BOUND + 8 if MODE == "mutant" else 100.0   # a stray still listed after this long is removed by hand
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
DOMAIN = "cor069.test"
SCRIPTS = {"handle": 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done',
           "ignore": 'trap "" TERM; while :; do sleep 1 & wait $!; done'}
fails = []
RAW = {"mode": MODE, "bound_s": BOUND, "interval_s": INTERVAL, "reps": []}


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    log("CHECK", {"check": name, "ok": bool(ok), **data})


def inner(m, *cmd, timeout=90, check=True):
    return live.mx(m, "docker", *cmd, timeout=timeout, check=check)


# ---- snapshots ----------------------------------------------------------------------------------

_FMT = ('{"id":"{{.Id}}","name":"{{.Name}}","status":"{{.State.Status}}","started_at":"{{.State.StartedAt}}",'
        '"restarts":{{.RestartCount}},"alloc":"{{index .Config.Labels "nca.alloc"}}"}')


def machine_containers(m):
    out = lib.sh(m, f"for c in $(docker ps -aq --no-trunc); do docker inspect \"$c\" --format '{_FMT}' 2>/dev/null; done", timeout=90)
    return [json.loads(l) for l in out.splitlines() if l.startswith("{")]


def all_containers():
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        res = list(ex.map(machine_containers, MACHINES))
    return {m: sorted(r, key=lambda x: x["id"]) for m, r in zip(MACHINES, res)}


def pod_rows(c):
    rows = []
    for app in ("svc", "cl"):
        rows += [lib.pod_row(p) for p in c.apps.pods(app)]
    for r in rows:
        r.pop("message", None)
    return sorted(rows, key=lambda r: r["id"])


def parse_lookup(text):
    addrs, answer = [], False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Name:"):
            answer = True
        elif answer and line.startswith("Address"):
            addrs.append(line.split(":", 1)[1].strip())
    return sorted(set(a for a in addrs if a))


def dns(ctx):
    r = subprocess.run(["docker", "exec", live.container(ctx["machine"]), "docker", "exec", ctx["cid"], "nslookup", "-type=A", "svc.internal"],
                       capture_output=True, text=True, timeout=30)
    return {"rc": r.returncode, "addresses": parse_lookup(r.stdout)}


def route(ingress):
    r = subprocess.run(["docker", "exec", live.container(ingress), "curl", "-s", "-m", "4", "-o", "/dev/null", "-w", "%{http_code}",
                        "-H", f"Host: {DOMAIN}", f"http://{live.ip_of(ingress)}/"], capture_output=True, text=True, timeout=30)
    return {"rc": r.returncode, "status": r.stdout.strip()}


def sample(c, ctx, stray, age):
    cs = machine_containers(M)
    mine = [x for x in cs if x["id"] == stray]
    return {"age_s": round(age, 2), "t": round(time.time(), 3),
            "pods": pod_rows(c), "dns_svc": dns(ctx), "route": {i: route(i) for i in INGRESS},
            "stray": mine[0] if mine else None, "m2_container_count": len(cs)}


# ---- strays -------------------------------------------------------------------------------------

def run_stray(name, labels, mode, net, sort_before=None):
    """Start the stray; with ``sort_before`` the container id must sort before that id (else removed, tried again)."""
    for attempt in range(1, 41):
        args = ["run", "-d", "--name", name]
        if net:
            args += ["--network", net]
        for k, v in sorted(labels.items()):
            args += ["--label", f"{k}={v}"]
        args += [IMG, "sh", "-c", SCRIPTS[mode]]
        cid = inner(M, *args).strip()
        if sort_before is None or cid < sort_before:
            return cid, attempt
        inner(M, "rm", "-f", cid, check=False)
        inner(M, "rm", "-f", name, check=False)
    raise RuntimeError("no container id sorted before the listed one in 40 tries")


WATCH = ('ID=$1; END=$(( $(date +%s) + $2 )); '
         'while docker ps -aq --no-trunc | grep -q "^$ID$"; do '
         '[ $(date +%s) -ge $END ] && { echo "TIMEOUT $(date +%s.%N)"; exit 3; }; sleep 0.1; done; echo "GONE $(date +%s.%N)"')


def start_watch(cid):
    return subprocess.Popen(["docker", "exec", live.container(M), "sh", "-c", WATCH, "_", cid, str(int(CAP))],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def read_events(path):
    rows = []
    with open(path) as f:
        for line in f:
            p = [x.replace("<no value>", "") for x in line.rstrip("\n").split("|")]
            if len(p) >= 5 and p[0].isdigit():
                rows.append({"epoch": int(p[0]) / 1e9, "action": p[1], "id": p[2], "signal": p[3], "exit_code": p[4]})
    return rows


# ---- where the time of a stray went ---------------------------------------------------------------

_STAMP = re.compile(r'time="([0-9T:.\-]+)Z"')


def dockerd_lines(cid, since, until):
    """dockerd's and containerd's journal lines on m2 that name the container."""
    return lib.sh(M, f"journalctl -u docker -u containerd --since @{int(since) - 1} --until @{int(until) + 2} --no-pager -o cat "
                     f"| grep -F {cid} || true", timeout=120).splitlines()


def times(row, lines):
    """Seconds from the stray's State.StartedAt to each step of its removal (None: not seen)."""
    t0 = row["started_epoch"]

    def first(*needles):
        for line in lines:
            m = _STAMP.search(line)
            if m and all(n in line for n in needles):
                return round(lib.epoch_of(m.group(1) + "Z") - t0, 3)
        return None

    def event(action, signal=""):
        return next((round(e["epoch"] - t0, 3) for e in row["events"] if e["action"] == action and (not signal or e["signal"] == signal)), None)

    return {"daemon_stop_request_s": first("Calling POST", "/stop"), "sigterm_event_s": event("kill", "15"),
            "dockerd_using_the_force_s": first("using the force"), "sigkill_event_s": event("kill", "9"),
            "task_exit_s": first("/tasks/exit"), "die_event_s": event("die"),
            "daemon_remove_request_s": first("Calling DELETE"), "destroy_event_s": event("destroy"),
            "gone_from_docker_ps_s": row["elapsed_s"]}


# ---- one repetition -----------------------------------------------------------------------------

def try_rep(c, ctx, case, rep, S, listed_alloc, b_sets, net, events_path):
    mode = "ignore" if rep in IGNORE_REPS else "handle"
    pre_c, pre_p = all_containers(), pod_rows(c)
    listed = [x for x in lib.containers(M, listed_alloc) if x["running"]]
    if len(listed) != 1:
        raise RuntimeError(f"{listed_alloc}: {len(listed)} running containers before {case}{rep}")
    listed = listed[0]
    if case == "a":
        labels = dict(listed["labels"])
        labels["nca.allocated_at"] = str(int(labels["nca.allocated_at"]) - 1)
    elif case == "b":
        labels = dict(b_sets[rep - 1])
    else:
        labels = dict(listed["labels"])
        labels["nca.alloc"] = f"ghost{rep}/main/0"
    name = f"stray-{case}{rep}"
    load0 = lib.loadavg()
    cid, tries = run_stray(name, labels, mode, net, sort_before=listed["id"] if case == "a" else None)
    t_run_return = time.time()
    watch = start_watch(cid)
    ins = json.loads(inner(M, "inspect", cid))[0]
    started = lib.epoch_of(ins["State"]["StartedAt"])
    stray_labels = {k: v for k, v in (ins["Config"].get("Labels") or {}).items()}
    running_at_start = bool(ins["State"]["Running"]) and int(ins["State"]["Pid"]) > 0
    samples = []
    targets = [1.5] + ([15.0] if mode == "ignore" else [])
    for tgt in targets:
        while time.time() - started < tgt and watch.poll() is None:
            time.sleep(0.05)
        if watch.poll() is not None:
            break
        samples.append(sample(c, ctx, cid, time.time() - started))
    out, err = watch.communicate(timeout=CAP + 30)
    t_watch_done = time.time()
    word, _, stamp = out.strip().partition(" ")
    gone_epoch = float(stamp) if stamp else None
    gone = word == "GONE"
    elapsed = (gone_epoch - started) if gone else None
    forced = None
    if not gone:
        inner(M, "rm", "-f", cid, check=False)
        forced = "removed by hand after the cap"
    # does it come back, is it still listed by name or id
    time.sleep(4.0)
    still = [x for x in machine_containers(M) if x["id"] == cid]
    ps_ids = inner(M, "ps", "-aq", "--no-trunc").split()
    if not gone:
        live.wait_until(f"listed pod {listed_alloc} running again, one container", lambda: [x["running"] for x in lib.containers(M, listed_alloc)] == [True]
                        and next(p for p in c.apps.pods("svc") if p.slot == S).ready, 150, every=1)
        time.sleep(2.0)
    post_c, post_p = all_containers(), pod_rows(c)
    ev = [e for e in read_events(events_path) if e["id"] == cid]
    # --- what changed besides the stray
    def keyed(d):
        return {x["id"]: (x["status"], x["started_at"], x["restarts"], m) for m, xs in d.items() for x in xs}
    kb, ka = keyed(pre_c), keyed(post_c)
    changed = [{"id": i[:12], "before": kb[i], "after": ka.get(i)} for i in kb if ka.get(i) != kb[i]]
    added = [i[:12] for i in ka if i not in kb and i != cid]
    listed_after = [x for x in lib.containers(M, listed_alloc) if x["running"]]
    la = listed_after[0] if listed_after else None
    row = {
        "case": case, "rep": rep, "mode": mode, "name": name, "stray": cid[:12], "stray_id": cid, "tries": tries,
        "elapsed_s": None if elapsed is None else round(elapsed, 3), "within_bound": bool(gone and elapsed <= BOUND),
        "gone_from_docker_ps": gone and cid not in ps_ids and not still, "forced": forced,
        "started_epoch": started, "run_return_after_start_s": round(t_run_return - started, 3),
        "watch_done_after_gone_s": None if gone_epoch is None else round(t_watch_done - gone_epoch, 3),
        "running_at_start": running_at_start, "stray_labels": stray_labels, "labels_exact": stray_labels == labels,
        "listed_container_before": {"id": listed["id"][:12], "started_at": listed["started_at"], "restarts": listed["restart_count"],
                                    "allocated_at": listed["labels"].get("nca.allocated_at")},
        "listed_container_after": None if la is None else {"id": la["id"][:12], "started_at": la["started_at"], "restarts": la["restart_count"]},
        "listed_same_container": bool(la and la["id"] == listed["id"] and la["started_at"] == listed["started_at"]),
        "stray_sorts_before_listed": cid < listed["id"],
        "pods_before_equal_after": pre_p == post_p,
        "pod_diff": [(a, b) for a, b in zip(pre_p, post_p) if a != b][:3],
        "containers_changed": changed, "containers_added": added,
        "events": ev, "samples": samples, "load_before": load0, "load_after": lib.loadavg(),
    }
    # The daemon lists a container in state "created" too: a stray it meets between docker's create and start
    # is removed with SIGKILL before it ever ran. Such an attempt is not a measurement of a running stray.
    first_kill = next((e for e in ev if e["action"] == "kill" and e["epoch"] >= started - 0.001), None)
    row["first_signal_after_start"] = None if first_kill is None else first_kill["signal"]
    row["clean"] = (not gone) or (first_kill is not None and first_kill["signal"] == "15")
    lines = dockerd_lines(cid, started, time.time())
    row["times"] = times(row, lines)
    with open(os.path.join(OUT, "dockerd-strays.log"), "a") as f:
        f.write(f"## {case}{rep} {cid} started_epoch={started:.6f} clean={row['clean']}\n" + "".join(x + "\n" for x in lines))
    return row


def one_rep(*args):
    discarded = []
    for n in range(1, 9):
        row = try_rep(*args)
        if row["clean"]:
            row["discarded_attempts"] = discarded
            return row
        discarded.append({k: row[k] for k in ("stray", "tries", "elapsed_s", "started_epoch", "events", "first_signal_after_start")})
        log("DISCARD", {"case": row["case"], "rep": row["rep"], "attempt": n, "stray": row["stray"], "elapsed_s": row["elapsed_s"],
                        "events": [(e["action"], e["signal"], round(e["epoch"] - row["started_epoch"], 2)) for e in row["events"]]})
        time.sleep(4)
    raise RuntimeError(f"{args[2]}{args[3]}: 8 attempts removed before the stray ran")


def main():
    log("START", {"mode": MODE, "cases": CASES, "bound_s": BOUND, "cap_s": CAP, "load": " ".join(lib.loadavg())})
    ver = live.mx(M, "nca", "--version").strip()
    sha = live.mx(M, "sha256sum", "/usr/local/bin/nca").split()[0]
    RAW["host"] = {"kernel": os.uname().release, "cpus": os.cpu_count(), "inner_docker": inner(M, "version", "--format", "{{.Server.Version}}").strip()}
    log("HOST", RAW["host"])
    log("BINARY", {"version": ver, "sha256_on_m2": sha, "daemon_binary_on_host": os.environ.get("NCA_BIN_USED", "")})
    RAW["binary"] = {"version": ver, "sha256_on_m2": sha}
    c = lib.cluster()
    log("CLUSTER", {"revision": c.status().revision, "machines": [(m.id, str(m.state)) for m in c.machines.list()]})

    # ---- 1. interval
    lib.docker_debug(M)
    time.sleep(2)

    def cadence(window=20.0):
        s = time.time()
        time.sleep(window)
        e = time.time()
        calls = lib.list_calls(M, s, e)
        return {"window_s": round(e - s, 1), "list_calls": len(calls), "per_s": round(len(calls) / (e - s), 2)}

    base = cadence()
    cfg = lib.set_machine_interval(M, INTERVAL)
    log("CONFIG", cfg)
    check("config key set and read back", cfg["read_back"] == {"secs": 1, "nanos": 0} and cfg["before"] == {"secs": 5, "nanos": 0}
          and cfg["other_keys_unchanged"], key=cfg["key"], before=cfg["before"], read_back=cfg["read_back"])
    check("daemon restarted after the edit", cfg["main_pid_before"] != cfg["main_pid_after"], pid_before=cfg["main_pid_before"], pid_after=cfg["main_pid_after"])
    time.sleep(6)
    after = cadence()
    log("CADENCE", {"before": base, "after": after})
    RAW["cadence"] = {"before": base, "after": after, "config": cfg}
    check("container list requests per second rose with the shorter interval", after["per_s"] >= base["per_s"] + 0.3,
          before_per_s=base["per_s"], after_per_s=after["per_s"])

    # ---- 2. apps
    from nabedra_container_apps import App, Route
    svc = App("svc", image=IMG, port=8080, health="/", scale=8, reserved_cpu=0.05, reserved_memory="32Mi",
              command=["sh", "-c", "echo up > /tmp/index.html; exec httpd -f -p 8080 -h /tmp"], routes=[Route(DOMAIN, https=False)])
    cl = App("cl", image=IMG, port=None, command=["sleep", "3600"], connects_to=("svc",), reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s")
    gone = App("gone", image=IMG, port=None, scale=24, reserved_cpu=0.05, reserved_memory="32Mi",
               command=["sh", "-c", SCRIPTS["handle"]])
    t = time.time()
    for a in (svc, cl, gone):
        c.deploy(a).wait_ready(timeout="300s")
    log("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": lib.loadavg()})
    pods = c.apps.pods("svc")
    per_machine = collections.Counter(p.machine_id for p in pods if p.ready)
    check("m2 hosts at least 1 ready pod of svc", per_machine[MID] >= 1, ready_on_m2=per_machine[MID], per_machine=dict(per_machine))
    S = min(p.slot for p in pods if p.machine_id == MID and p.ready)
    listed_alloc = f"svc/main/{S}"
    listed_pod = next(p for p in pods if p.slot == S)
    # labels of 5 gone containers on m2, before the app is removed
    gone_alloc_ids = [r.strip() for r in inner(M, "ps", "-aq", "--no-trunc", "--filter", "label=nca.alloc").split()]
    b_sets, b_src = [], []
    allm = []
    for cid_ in gone_alloc_ids:
        j = json.loads(inner(M, "inspect", cid_))[0]
        lab = j["Config"].get("Labels") or {}
        if lab.get("nca.alloc", "").startswith("gone/"):
            allm.append((lab["nca.alloc"], cid_, lab, j["State"]["StartedAt"]))
    allm.sort()
    check("m2 hosts at least 5 containers of the app that is removed later", len(allm) >= 5, found=len(allm))
    for alloc, cid_, lab, st in allm[:5]:
        b_sets.append(lab)
        b_src.append({"alloc": alloc, "container": cid_[:12], "started_at": st, "labels": lab, "captured": time.strftime("%H:%M:%S")})
    RAW["b_labels_before_deletion"] = b_src
    t_rm = time.time()
    c.apps.remove("gone")
    live.wait_until("gone app and its containers removed", lambda: "gone" not in [a.id for a in c.apps.list()]
                    and not any(x["alloc"].startswith("gone/") for xs in all_containers().values() for x in xs), 240, every=2)
    log("GONE_REMOVED", {"seconds": round(time.time() - t_rm, 1), "apps": [a.id for a in c.apps.list()]})
    RAW["gone_removed_s"] = round(time.time() - t_rm, 1)

    # listed container, network, caller pod
    lc = [x for x in lib.containers(M, listed_alloc) if x["running"]][0]
    ji = json.loads(inner(M, "inspect", lc["id"]))[0]
    net = ji["HostConfig"].get("NetworkMode")
    RAW["listed"] = {"alloc": listed_alloc, "container": lc["id"][:12], "labels": lc["labels"], "network_mode": net,
                     "networks": {k: {"ip": v.get("IPAddress")} for k, v in ji["NetworkSettings"]["Networks"].items()},
                     "pod": lib.pod_row(listed_pod), "image": ji["Config"]["Image"]}
    log("LISTED", {k: v for k, v in RAW["listed"].items() if k != "labels"})
    log("LISTED_LABELS", lc["labels"])
    clpod = c.apps.pods("cl")[0]
    clm = f"m{int(clpod.machine_id)}"
    ccid = inner(clm, "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc=cl/main/0").split()[0]
    ctx = {"machine": clm, "cid": ccid}
    d0 = dns(ctx)
    log("DNS_BASE", {"caller_machine": clm, "svc.internal": d0, "pod_addresses": sorted(a for p in c.apps.pods("svc") for a in p.addresses)})
    RAW["dns_base"] = d0
    check("svc.internal answers with the 8 pod addresses", len(d0["addresses"]) == 8, addresses=d0["addresses"])

    # ---- probes and event stream, in m2
    addr = listed_pod.addresses[0]
    lib.sh(M, "rm -f /tmp/probe-pod.log /tmp/probe-ing.log")
    for fname, url, extra in (("probe-pod.log", f"http://{addr}:8080/", ""), ("probe-ing.log", f"http://{live.ip_of(M)}/", f"-H 'Host: {DOMAIN}'")):
        subprocess.run(["docker", "exec", "-d", live.container(M), "sh", "-c",
                        f"while :; do t=$(date +%s.%N); c=$(curl -s -o /dev/null -m 1 {extra} -w '%{{http_code}}' {url}); echo \"$t $c\" >> /tmp/{fname}; sleep 0.1; done"], check=True)
    events_path = os.path.join(OUT, "docker-events-m2.txt")
    f = open(events_path, "w")
    fmt = "{{.TimeNano}}|{{.Action}}|{{.ID}}|{{.Actor.Attributes.signal}}|{{.Actor.Attributes.exitCode}}"
    ev = subprocess.Popen(["docker", "exec", live.container(M), "docker", "events", "--filter", "type=container", "--format", fmt], stdout=f, stderr=subprocess.STDOUT)
    time.sleep(2)

    # ---- 3. the fifteen strays
    t_series = time.time()
    starts = {}
    for case in CASES:
        starts[case] = time.time()
        for rep in REP_LIST:
            row = one_rep(c, ctx, case, rep, S, listed_alloc, b_sets, net, events_path)
            RAW["reps"].append(row)
            log("REP", {k: row[k] for k in ("case", "rep", "mode", "stray", "tries", "elapsed_s", "within_bound", "gone_from_docker_ps", "listed_same_container",
                                             "pods_before_equal_after", "labels_exact", "stray_sorts_before_listed", "load_before")}
                | {"containers_changed": len(row["containers_changed"]), "containers_added": len(row["containers_added"]),
                   "events": [(e["action"], e["signal"], e["exit_code"], round(e["epoch"] - row["started_epoch"], 2)) for e in row["events"]],
                   "discarded": len(row["discarded_attempts"])})
            log("TIMES", {"case": case, "rep": rep, "mode": row["mode"], **row["times"]})
            time.sleep(PAUSE)
        RAW.setdefault("case_windows", {})[case] = [starts[case], time.time()]
    t_end = time.time()
    ev.terminate()
    live.mx(M, "pkill", "-f", "docker events", check=False)
    f.close()
    probes = {}
    for fname in ("probe-pod.log", "probe-ing.log"):
        txt = live.mx(M, "cat", f"/tmp/{fname}")
        open(os.path.join(OUT, fname), "w").write(txt)
        probes[fname] = [(float(a), b) for a, b in (l.split() for l in txt.splitlines() if len(l.split()) == 2)]
    live.mx(M, "pkill", "-f", "probe-", check=False)
    lib.sh(M, "pkill -f 'while :; do t=' || true", check=False)

    # ---- 4. verdicts
    summary = {}
    for case in CASES:
        rs = [r for r in RAW["reps"] if r["case"] == case]
        times = [r["elapsed_s"] for r in rs if r["elapsed_s"] is not None]
        summary[case] = {"n": len(rs), "gone": sum(1 for r in rs if r["gone_from_docker_ps"]), "within_bound": sum(1 for r in rs if r["within_bound"]),
                         "min_s": min(times) if times else None, "median_s": round(statistics.median(times), 3) if times else None,
                         "max_s": max(times) if times else None,
                         "handle_s": [r["elapsed_s"] for r in rs if r["mode"] == "handle"], "ignore_s": [r["elapsed_s"] for r in rs if r["mode"] == "ignore"]}
        check(f"case {case}: {REPS} of {REPS} strays gone from docker ps -a within {BOUND:g} s", summary[case]["within_bound"] == REPS and summary[case]["gone"] == REPS, **summary[case])
        check(f"case {case}: the listed pod's container id and start time unchanged", all(r["listed_same_container"] for r in rs),
              before=[r["listed_container_before"]["id"] for r in rs], after=[(r["listed_container_after"] or {}).get("id") for r in rs])
        check(f"case {case}: no other container or pod changed", all(r["pods_before_equal_after"] and not r["containers_changed"] and not r["containers_added"] for r in rs),
              changed=sum(len(r["containers_changed"]) for r in rs), added=sum(len(r["containers_added"]) for r in rs))
        def sig(r):
            return [e["signal"] for e in r["events"] if e["action"] == "kill"]

        def code(r):
            return [e["exit_code"] for e in r["events"] if e["action"] == "die"]
        check(f"case {case}: SIGTERM handled in the handle reps (SIGTERM only, exit 0), ignored in the others (SIGTERM then SIGKILL, exit 137)",
              all((sig(r) == ["15"] and code(r) == ["0"]) if r["mode"] == "handle" else (sig(r) == ["15", "9"] and code(r) == ["137"]) for r in rs),
              signals=[sig(r) for r in rs], exit_codes=[code(r) for r in rs], modes=[r["mode"] for r in rs])
        check(f"case {case}: stray carried exactly the labels of the case", all(r["labels_exact"] for r in rs))
        check(f"case {case}: stray was running when started, was still running at every sample, and its first signal came from the daemon (SIGTERM)",
              all(r.get("running_at_start") and r["first_signal_after_start"] == "15"
                  and all(x["stray"] and x["stray"]["status"] == "running" for x in r["samples"]) for r in rs),
              running_at_start=[r.get("running_at_start") for r in rs], first_signal=[r["first_signal_after_start"] for r in rs],
              sample_ages=[[x["age_s"] for x in r["samples"]] for r in rs])
    RAW["summary"] = summary
    # probes per case window
    pw = {}
    for case, (w0, w1) in RAW.get("case_windows", {}).items():
        for fname, rows in probes.items():
            sel = [(t_, s) for t_, s in rows if w0 <= t_ <= w1]
            gaps = [b[0] - a[0] for a, b in zip(sel, sel[1:])]
            pw[f"{case}:{fname}"] = {"n": len(sel), "ok_200": sum(1 for _, s in sel if s == "200"), "not_200": [(round(t_ - w0, 1), s) for t_, s in sel if s != "200"][:10],
                                    "max_gap_s": round(max(gaps), 2) if gaps else None}
    RAW["probes"] = pw
    log("PROBES", pw)
    check("HTTP probe into the listed pod answers 200 throughout case a", "a" not in CASES or (pw["a:probe-pod.log"]["n"] > 0 and pw["a:probe-pod.log"]["n"] == pw["a:probe-pod.log"]["ok_200"]), **(pw.get("a:probe-pod.log", {})))
    json.dump(RAW, open(os.path.join(OUT, "raw.json"), "w"), indent=1, default=str)
    log("SUMMARY", summary)
    log("END", {"seconds": round(t_end - t_series, 1), "fails": fails, "load_end": lib.loadavg()})
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
