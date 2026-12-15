#!/usr/bin/env python3
"""COR-056 on a live cluster (run by run.sh on the WSL host): python3 check.py IMAGE OUTDIR LABEL

Uses the test image of COR-055 (helpers/COR-055/image) and its scripts (deploy.py, lib.py). 1-pod apps, health "/health":
  hdelay  HEALTH_DELAY=40: every health request fails (503) until 40 s after the process started   (case 1)
  hnever  NEVER_PASS=1: every health request fails, for good                                          (case 2)
  hearly  ready at once; from 10 s after the container started `?probe=live` answers 500 (set through /ctl),
          `?probe=ready` stays 200                                                                   (case 3)
CASES (environment, default "1,2,3") selects the cases; the negative control runs CASES=1 on the mutant daemon.
All times are counted from the container's own start time (docker State.StartedAt, cross-checked with the `start`
event docker recorded inside the machine). Probes are taken from the app's own log. Prints CHECK lines and a RESULT line;
writes raw logs, the pod timeline, the container samples and summary.json under OUTDIR.
"""
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-055"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import lib  # noqa: E402
import live  # noqa: E402

IMAGE, OUT, LABEL = sys.argv[1:4]
CASES = os.environ.get("CASES", "1,2,3").split(",")
PREFIX = live.PREFIX
CLIENT = os.path.expanduser("~/nca123/bin/live")
DEPLOY = os.path.join(HERE, "..", "COR-055", "deploy.py")
RAW = os.path.join(OUT, "raw")
os.makedirs(RAW, exist_ok=True)
MACHINES = ["m1", "m2", "m3", "m4"]
T0 = time.time()
FAILS, RESULTS, SUMMARY = [], {}, {}

APPS = {}  # app id -> deploy spec
if "1" in CASES:
    APPS["hdelay"] = "hdelay:1:HEALTH_DELAY=40"
if "2" in CASES:
    APPS["hnever"] = "hnever:1:NEVER_PASS=1"
if "3" in CASES:
    APPS["hearly"] = "hearly:1"


def log(msg):
    print("%7.1f %s" % (time.time() - T0, msg), flush=True)


def check(name, ok, **data):
    if not ok:
        FAILS.append(name)
    RESULTS[name] = {"ok": bool(ok), **data}
    print("CHECK " + json.dumps({"check": name, "ok": bool(ok), **data}, sort_keys=True, default=str), flush=True)


def host_load():
    return open("/proc/loadavg").read().split()[:3]


def find_container(app):
    alloc = "%s/main/0" % app
    for m in MACHINES:
        out = live.mx(m, "docker", "ps", "-aq", "--filter", "label=nca.alloc=" + alloc, check=False).split()
        if out:
            return m, out[0]
    return None


def inspect(machine, cid):
    d = json.loads(live.mx(machine, "docker", "inspect", cid))[0]
    return {"id": d["Id"][:12], "name": d["Name"].lstrip("/"), "started": d["State"]["StartedAt"],
            "status": d["State"]["Status"], "restarts": d["RestartCount"]}


def ctl(machine, cid, query):
    t0 = time.time()
    code = live.mx(machine, "docker", "exec", cid, "python3", "-c",
                   "import sys,urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/ctl?'+sys.argv[1],timeout=5).status)",
                   query).strip()
    return t0, time.time(), code


# ------------------------------------------------------------------------------------------ 0. start
uptime0 = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
log("start " + LABEL + " cases=" + ",".join(CASES) + "; " + uptime0)
SUMMARY["uptime_start"] = uptime0
lib.stop_collectors(PREFIX, MACHINES)
lib.start_collectors(PREFIX, {m: ["%s/main/0" % a for a in APPS] for m in MACHINES})
poller = lib.PodPoller(list(APPS))
poller.start()
loadlog = open(os.path.join(OUT, "hostload.log"), "w")
stop_load = threading.Event()


def sample_load():
    while not stop_load.wait(15):
        loadlog.write("%.1f %s\n" % (time.time(), " ".join(host_load())))
        loadlog.flush()


threading.Thread(target=sample_load, daemon=True).start()

p = subprocess.run([CLIENT, "client", "m2", "python3", "-", IMAGE, *APPS.values()],
                   stdin=open(DEPLOY, "rb"), capture_output=True, text=True)
T_DEPLOY = time.time()
if p.returncode:
    print(p.stdout, p.stderr)
    sys.exit("deploy failed")
log("deployed (commit returned)")

# containers, and each one's own start time
C = {}  # app -> {machine, cid, name, started(epoch)}
deadline = time.time() + 240
while time.time() < deadline and len(C) < len(APPS):
    for app in APPS:
        if app in C:
            continue
        f = find_container(app)
        if f:
            i = inspect(*f)
            if not i["started"].startswith("0001"):
                C[app] = {"machine": f[0], "cid": f[1], "name": i["name"], "started": lib.parse_ts(i["started"]),
                          "started_raw": i["started"]}
    time.sleep(0.3)
if len(C) < len(APPS):
    sys.exit("containers not started: " + ",".join(a for a in APPS if a not in C))
for app, c in C.items():
    log("%s: %s on %s, container started %s" % (app, c["name"], c["machine"], c["started_raw"]))
SUMMARY["containers"] = C

# case 3: from second 10 after the container started, `?probe=live` answers 500 for good
CTL = {}


def case3_flag():
    c = C["hearly"]
    while time.time() < c["started"] + 10:
        time.sleep(0.02)
    t0, t1, code = ctl(c["machine"], c["cid"], "live=500&for=forever")
    CTL.update(sent=t0, answered=t1, code=code)
    log("hearly: live=500 flag set, sent %.2f s, answered %.2f s after container start (HTTP %s)"
        % (t0 - c["started"], t1 - c["started"], code))


if "hearly" in C:
    threading.Thread(target=case3_flag, daemon=True).start()

# ------------------------------------------------------------------------------------------ 1. watch
samples = {a: [] for a in C}  # (time, StartedAt, status, RestartCount)
seen_start = {a: {C[a]["started_raw"]} for a in C}
restart_seen = {}  # app -> time of the first changed StartedAt
second_start = {}


def sample():
    for app, c in C.items():
        try:
            i = inspect(c["machine"], c["cid"])
        except Exception as e:  # noqa: BLE001
            samples[app].append((time.time(), "error", str(e)[:60], -1))
            continue
        samples[app].append((time.time(), i["started"], i["status"], i["restarts"]))
        if i["started"] not in seen_start[app]:
            seen_start[app].add(i["started"])
            restart_seen.setdefault(app, time.time())
            second_start.setdefault(app, lib.parse_ts(i["started"]))
            log("%s: container started again %.1f s after its first start" % (app, lib.parse_ts(i["started"]) - c["started"]))


def finished():
    now = time.time()
    if "hnever" in C:
        s = C["hnever"]["started"]
        if now < s + 510:
            return False
        if "hnever" in second_start and now < second_start["hnever"] + 105 and now < s + 900:
            return False
    if "hdelay" in C and now < C["hdelay"]["started"] + 110:
        return False
    if "hearly" in C and now < C["hearly"]["started"] + 150:
        return False
    return True


nxt = 0
while not finished():
    sample()
    if time.time() >= nxt:
        nxt = time.time() + 60
        log("load " + " ".join(host_load()) + "; " + ", ".join(
            "%s %.0f s%s" % (a, time.time() - C[a]["started"], " restarted" if a in restart_seen else "") for a in C))
    time.sleep(4)
sample()
T_END = time.time()
poller.stop_flag = True
time.sleep(0.6)
uptime1 = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
SUMMARY["uptime_end"] = uptime1
log("watch over; " + uptime1)

for m in MACHINES:
    lib.fetch_collected(PREFIX, m, os.path.join(RAW, m))
poller.dump(os.path.join(OUT, "pods-timeline.jsonl"))
with open(os.path.join(OUT, "container-samples.jsonl"), "w") as f:
    for a, rows in samples.items():
        for r in rows:
            f.write(json.dumps([a, *r]) + "\n")
lib.stop_collectors(PREFIX, MACHINES)
loadlog.close()


# ------------------------------------------------------------------------------------------ 2. analysis
def app_log(app):
    c = C[app]
    return lib.read_logs(os.path.join(RAW, c["machine"]), "%s_main_0" % app)


def events(app):
    c = C[app]
    return [e for e in lib.docker_events(os.path.join(RAW, c["machine"]), c["name"]) if e[1] in ("start", "kill", "die", "stop")]


def rel(app, t):
    return round(t - C[app]["started"], 2)


def event_start(app):
    """The container's own first start according to docker's event, next to State.StartedAt."""
    st = [e for e in events(app) if e[1] == "start"]
    return st[0][0] if st else None


def restarts(app):
    """Times (relative to the container's first start) of every SIGTERM line in the app's log, the daemon's `kill`
    events with signal 15, and every later `start` event."""
    lines = app_log(app)
    term = [rel(app, d["t"]) for d in lines if d["kind"] == "SIGTERM"]
    kills = [rel(app, e[0]) for e in events(app) if e[1] == "kill" and e[2] == "15"]
    starts = [rel(app, e[0]) for e in events(app) if e[1] == "start"][1:]
    procs = [rel(app, d["t"]) for d in lines if d["kind"] == "START"]
    return {"sigterm_in_app_log": term, "docker_kill15": kills, "docker_start_events_after_first": starts,
            "process_start_lines": procs}


def probes(app, kind, until=None):
    out = []
    for d in app_log(app):
        if d["kind"] == "PROBE" and d["q"] == "probe=" + kind and (until is None or rel(app, d["t"]) <= until):
            out.append((rel(app, d["t"]), int(d["status"])))
    return out


def ready_time(app):
    for r in poller.rows:
        if len(r) > 3 and r[1].startswith(app + ":") and r[3] is True:
            return rel(app, r[0])
    return None


def timeline(app):
    return [(rel(app, r[0]), r[2], r[3], r[-1]) for r in poller.rows if len(r) > 3 and r[1].startswith(app + ":")]


for app in C:
    SUMMARY[app] = {"events_vs_inspect_start_diff_s": None if event_start(app) is None else round(event_start(app) - C[app]["started"], 3),
                    "restarts": restarts(app), "timeline": timeline(app),
                    "ready_probes": probes(app, "ready"), "live_probes": probes(app, "live")}

if "hdelay" in C:
    a = "hdelay"
    R = SUMMARY[a]["restarts"]
    every = R["sigterm_in_app_log"] + R["docker_kill15"] + R["docker_start_events_after_first"] + R["process_start_lines"][1:]
    first_restart = min(every, default=None)
    early = [x for x in every if x < 100]
    insp = [s for s in samples[a] if s[0] - C[a]["started"] <= 100]
    rt = ready_time(a)
    rp, lp = SUMMARY[a]["ready_probes"], SUMMARY[a]["live_probes"]
    first_ok = next((t for t, s in rp + lp if s == 200), None)
    before = [(t, s) for t, s in rp + lp if t < 40 + 0.0 and s != 503]
    check("case1 no restart in the first 100 s", not early and len({s[1] for s in insp}) == 1,
          signals_or_starts_before_100s=early, container_samples=len(insp), distinct_StartedAt=len({s[1] for s in insp}),
          process_start_lines=R["process_start_lines"], first_restart_s=first_restart)
    check("case1 ready within 60 s", rt is not None and rt <= 60, ready_at_s=rt, first_200_probe_s=first_ok)
    check("case1 every probe before the 40 s delay failed", not before and first_ok is not None and first_ok >= 39.5,
          ready_probes_before_40s=len([1 for t, s in rp if t < 40]), live_probes_before_40s=len([1 for t, s in lp if t < 40]),
          answered_ok_before_40s=before, first_200_s=first_ok)
    SUMMARY[a]["first_restart_s"] = first_restart
    SUMMARY[a]["live_probes_in_first_100s"] = [(t, s) for t, s in lp if t <= 100]
    if LABEL == "mutant":
        check("control: restart within 45 s of container start", first_restart is not None and first_restart <= 45,
              first_restart_s=first_restart)

if "hnever" in C:
    a = "hnever"
    R = SUMMARY[a]["restarts"]
    term = R["sigterm_in_app_log"]
    starts2 = R["docker_start_events_after_first"]
    watched = round(T_END - C[a]["started"], 1)
    first = term[0] if term else None
    second = term[1] if len(term) > 1 else None
    new_start = starts2[0] if starts2 else None
    lp = SUMMARY[a]["live_probes"]
    rp = SUMMARY[a]["ready_probes"]
    check("case2 watched at least 8 minutes", watched >= 480, watched_s=watched, restarts_seen=len(term))
    check("case2 no restart before 120 s", first is None or first >= 120, first_sigterm_s=first)
    check("case2 one restart between 120 s and 180 s", first is not None and 120 <= first <= 180, first_sigterm_s=first,
          all_sigterm_s=term, new_container_start_s=starts2)
    if new_start is not None:
        window_end = new_start + 100
        after = [x for x in term if new_start < x <= window_end + 5]
        covered = (T_END - C[a]["started"]) >= window_end
        check("case2 no restart in the new container's first 100 s", covered and not after, new_start_s=new_start,
              second_sigterm_s=second, second_after_new_start_s=None if second is None else round(second - new_start, 2),
              watched_after_new_start_s=round(watched - new_start, 1))
    else:
        check("case2 no restart in the new container's first 100 s", False, reason="no restart happened, no new container window")
    SUMMARY[a]["first_live_probe_s"] = lp[0] if lp else None
    SUMMARY[a]["ready_probes_n"] = len(rp)
    SUMMARY[a]["live_probes_n"] = len(lp)
    SUMMARY[a]["live_probes_before_first_restart"] = [x for x in lp if first is None or x[0] < first][:20]
    SUMMARY[a]["last_ready_probe_before_first_live_s"] = max([t for t, s in rp if lp and t < lp[0][0]], default=None)

if "hearly" in C:
    a = "hearly"
    R = SUMMARY[a]["restarts"]
    term = R["sigterm_in_app_log"]
    rt = ready_time(a)
    lp = SUMMARY[a]["live_probes"]
    rp = SUMMARY[a]["ready_probes"]
    first = term[0] if term else None
    ctl_rel = rel(a, CTL["sent"]) if CTL else None
    first_fail = next((t for t, s in lp if s == 500), None)
    check("case3 ready within a few seconds", rt is not None and rt <= 10, ready_at_s=rt)
    check("case3 live answers 500 from second 10, ready stays 200",
          bool(CTL) and CTL.get("code") == "200" and first_fail is not None
          and all(s == 200 for t, s in rp if t < (first or 1e9)) and all(s == 500 for t, s in lp if ctl_rel <= t < (first or 1e9)),
          flag_sent_s=ctl_rel, first_live_500_s=first_fail,
          ready_probes_not_200_before_restart=[x for x in rp if x[1] != 200 and (first is None or x[0] < first)])
    check("case3 not restarted inside the first 2 minutes", first is None or first > 120, first_sigterm_s=first,
          all_sigterm_s=term, new_container_start_s=R["docker_start_events_after_first"])
    SUMMARY[a]["flag"] = CTL

SUMMARY["checks"] = RESULTS
SUMMARY["fails"] = FAILS
with open(os.path.join(OUT, "summary.json"), "w") as f:
    json.dump(SUMMARY, f, indent=1, default=str)
log("done")
print("RESULT %s: %s" % (LABEL, "all checks passed" if not FAILS else "failed: " + "; ".join(FAILS)), flush=True)
sys.exit(1 if FAILS else 0)
