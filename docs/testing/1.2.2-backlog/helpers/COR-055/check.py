#!/usr/bin/env python3
"""COR-055 on a live cluster (run by run.sh on the WSL host): python3 check.py IMAGE OUTDIR LABEL

Apps (test image helpers/COR-055/image):
  hlive  2 pods, health /health; the live answer is 500 while a flag is set through /ctl
  hstub  1 pod, same, IGNORE_TERM=1 (the process ignores SIGTERM), for the SIGTERM -> SIGKILL part and the 2 s timeout
Sequence: both apps ready for at least 3 minutes; (1) flag for 15 s on hlive pod 0, count the failed probes from the
app's own log, expect no restart; (2) flag for good on hlive pod 0, expect a restart of the process within 60 s on
the same machine, address, generation, slot and nca.allocated_at, pod 1 untouched, no new allocation; (3) on hstub
a 1.5 s answer delay (inside the 2 s timeout) causes no failure, then a 3 s delay times out three times and the
process, which ignores SIGTERM, is killed 30 s after its SIGTERM.
Prints CHECK lines; writes the raw logs, the pod timeline and a summary under OUTDIR.
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import lib  # noqa: E402
import live  # noqa: E402

IMAGE, OUT, LABEL = sys.argv[1:4]
PREFIX = live.PREFIX
CLIENT = os.path.expanduser("~/nca123/bin/live")
RAW = os.path.join(OUT, "raw")
os.makedirs(RAW, exist_ok=True)
FAILS, PRE_FAILS, RESULTS = [], [], {}
T0 = time.time()


def log(msg):
    print("%7.1f %s" % (time.time() - T0, msg), flush=True)


def check(name, ok, pre=False, **data):
    if not ok:
        (PRE_FAILS if pre else FAILS).append(name)
    RESULTS[name] = {"ok": bool(ok), **data}
    print("CHECK " + json.dumps({"check": name, "ok": bool(ok), **data}, sort_keys=True, default=str), flush=True)


def load():
    return open("/proc/loadavg").read().split()[:3]


def machine_of(mid):
    return "m%d" % int(mid)


def inspect(machine, cid):
    d = json.loads(live.mx(machine, "docker", "inspect", cid))[0]
    return {"id": d["Id"][:12], "started": d["State"]["StartedAt"], "status": d["State"]["Status"],
            "restarts": d["RestartCount"], "name": d["Name"].lstrip("/"),
            "alloc": d["Config"]["Labels"].get("nca.alloc"), "allocated_at": d["Config"]["Labels"].get("nca.allocated_at"),
            "generation": d["Config"]["Labels"].get("nca.generation")}


def cids(machine, alloc):
    return live.mx(machine, "docker", "ps", "-aq", "--filter", "label=nca.alloc=" + alloc).split()


def ctl(machine, cid, query):
    t0 = time.time()
    code = live.mx(machine, "docker", "exec", cid, "python3", "-c",
                   "import sys,urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/ctl?'+sys.argv[1],timeout=5).status)", query).strip()
    return t0, time.time(), code


def info(machine, cid):
    return json.loads(live.mx(machine, "docker", "exec", cid, "python3", "-c",
                              "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/info',timeout=5).read().decode())"))


def snap():
    for m in ("m1", "m2"):
        lib.fetch_collected(PREFIX, m, os.path.join(RAW, m))


def pod_lines(podkey):
    m = "m2" if podkey.endswith("_1") and podkey.startswith("hlive") else "m1"
    return lib.read_logs(os.path.join(RAW, m), podkey)


def until(pred, timeout, every=1.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            r = pred()
            if r:
                return r
        except Exception:
            pass
        time.sleep(every)
    return None


def n_starts(machine, podkey):
    out = live.mx(machine, "sh", "-c", "cat /root/cor055/%s.*.log 2>/dev/null | grep -c ' START ' || true" % podkey, check=False)
    return int(out.strip() or 0)


def back_ready(pod_id, n_rows):
    """The pod's last timeline row since ``n_rows`` is ready, and an earlier row since then was ``starting``."""
    rows = [r for r in poller.rows[n_rows:] if r[1] == pod_id and len(r) > 3]
    return bool(rows) and rows[-1][2] == "ready" and rows[-1][3] is True and any(r[2] == "starting" for r in rows)


def pod_row(api, app, slot):
    return next(p for p in api.pods(app) if p["slot"] == slot)


# ---------------------------------------------------------------- 0. cluster, apps, followers
uptime0 = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
log("start; " + uptime0)
p = subprocess.run([CLIENT, "client", "m2", "python3", "-", IMAGE, "hlive:2", "hstub:1:IGNORE_TERM=1"],
                   stdin=open(os.path.join(HERE, "deploy.py"), "rb"), capture_output=True, text=True)
if p.returncode:
    print(p.stdout, p.stderr)
    sys.exit("deploy failed")
api = lib.Api("m1")
poller = lib.PodPoller(["hlive", "hstub"])
poller.start()
lib.stop_collectors(PREFIX, ["m1", "m2"])
lib.start_collectors(PREFIX, {"m1": ["hlive/main/0", "hstub/main/0"], "m2": ["hlive/main/1"]})
time.sleep(3)

pods = {(a, p["slot"]): p for a in ("hlive", "hstub") for p in api.pods(a)}
loc = {"hlive0": ("hlive", 0), "hlive1": ("hlive", 1), "hstub0": ("hstub", 0)}
M = {k: machine_of(pods[v]["machine_id"]) for k, v in loc.items()}
ALLOC = {"hlive0": "hlive/main/0", "hlive1": "hlive/main/1", "hstub0": "hstub/main/0"}
CID = {k: cids(M[k], ALLOC[k])[0] for k in loc}
KEY = {k: ALLOC[k].replace("/", "_") for k in loc}
log("pods: " + json.dumps({k: [pods[v]["id"], M[k], CID[k]] for k, v in loc.items()}))

# the app's own start time of each process, and 3 minutes of readiness
snap()
starts = {k: pod_lines(KEY[k])[0]["t"] for k in loc}
need = max(starts.values()) + 185
log("waiting until %.0f s after the newest process start (3 min of readiness)" % (need - time.time()))
while time.time() < need:
    time.sleep(2)
before = {k: {**inspect(M[k], CID[k]), "info": info(M[k], CID[k]), "pod": pods[loc[k]]} for k in loc}
pods_now = {(a, p["slot"]): p for a in ("hlive", "hstub") for p in api.pods(a)}
ready_since = {k: [r for r in poller.rows if r[1] == pods[loc[k]]["id"] and r[3] is True] for k in loc}
all_ready = all(pods_now[v]["ready"] and pods_now[v]["state"] == "ready" for v in loc.values())
age = {k: round(time.time() - before[k]["info"]["start"], 1) for k in loc}
check("precondition: both hlive pods and hstub ready for at least 3 minutes", all_ready and min(age.values()) >= 180,
      pre=True, process_age_s=age, load=load(), pods={k: pods_now[v]["id"] for k, v in loc.items()})
EV0 = api.last_event()
REV0 = api.revision()
# the cadence of the live probes in the app's own log before any flag
snap()
live_t = [d["t"] for d in pod_lines(KEY["hlive0"]) if d["kind"] == "PROBE" and d.get("q") == "probe=live"]
ready_t = [d["t"] for d in pod_lines(KEY["hlive0"]) if d["kind"] == "PROBE" and d.get("q") == "probe=ready"]
iv = lib.intervals(live_t)
check("live probe every 10 s (hlive pod 0, app log, before any flag)", len(iv) >= 12 and 9.5 <= lib.stats(iv)["median"] <= 10.5,
      live_intervals=lib.stats(iv), late_over_11s=[round(x, 2) for x in iv if x > 11], ready_intervals=lib.stats(lib.intervals(ready_t)),
      load=load())
check("hlive pod 1 gets live probes too", any(d.get("q") == "probe=live" for d in pod_lines(KEY["hlive1"])))

# ---------------------------------------------------------------- 1. a flag held for 15 s
log("test 1: flag 15 s on hlive pod 0; " + " ".join(load()))
c0 = n_starts(M["hlive0"], KEY["hlive0"])
t_a, t_b, code = ctl(M["hlive0"], CID["hlive0"], "live=500&for=15")
log("flag set (exec took %.2f s, code %s)" % (t_b - t_a, code))
time.sleep(75)
snap()
L = pod_lines(KEY["hlive0"])
ctl_line = [d for d in L if d["kind"] == "CTL" and d.get("live") == "500"][-1]
w0, w1 = ctl_line["t"], ctl_line["t"] + 15
live_probes = [d for d in L if d["kind"] == "PROBE" and d.get("q") == "probe=live" and w0 - 12 <= d["t"] <= w1 + 25]
failed = [d for d in live_probes if d["status"] == "500"]
check("precondition: the 15 s flag caused at most 2 failed live probes", len(failed) <= 2, pre=True,
      failed_probes=len(failed), probe_arrivals_rel_to_flag=[(round(d["t"] - w0, 2), d["status"]) for d in live_probes],
      load=load())
procs = lib.processes(L)
after1 = info(M["hlive0"], CID["hlive0"])
check("15 s flag: no restart (process start time unchanged, no SIGTERM, no new START)",
      after1["start"] == before["hlive0"]["info"]["start"] and after1["pid"] == before["hlive0"]["info"]["pid"]
      and not [d for d in L if d["kind"] == "SIGTERM"] and n_starts(M["hlive0"], KEY["hlive0"]) == c0 == 1
      and inspect(M["hlive0"], CID["hlive0"])["started"] == before["hlive0"]["started"],
      start_before=before["hlive0"]["info"]["start"], start_after=after1["start"], pid=after1["pid"],
      container_started_at=before["hlive0"]["started"])
rows1 = [r for r in poller.rows if r[1] == pods[loc["hlive0"]]["id"] and r[0] > t_a]
check("15 s flag: the pod stayed ready (no state change in the pod timeline)", not rows1, rows=rows1)
del ctl_line

# ---------------------------------------------------------------- 2. a flag held for good
log("test 2: flag for good on hlive pod 0; " + " ".join(load()))
uptime2 = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
n_rows = len(poller.rows)
t_a, t_b, code = ctl(M["hlive0"], CID["hlive0"], "live=500&for=forever")
log("flag set (exec took %.2f s, code %s)" % (t_b - t_a, code))
pod0_id = pods[loc["hlive0"]]["id"]
if until(lambda: n_starts(M["hlive0"], KEY["hlive0"]) >= 2, 100, 1):
    until(lambda: back_ready(pod0_id, n_rows), 90, 1)
time.sleep(25)
snap()
L = pod_lines(KEY["hlive0"])
procs = lib.processes(L)
ctl_line = [d for d in L if d["kind"] == "CTL" and d.get("live") == "500" and d.get("for") == "forever"][-1]
w = ctl_line["t"]
old = procs[0]
new = procs[1] if len(procs) > 1 else None
term = [d for d in old["lines"] if d["kind"] == "SIGTERM"]
live_after = [d for d in old["lines"] if d["kind"] == "PROBE" and d.get("q") == "probe=live" and d["t"] >= w]
fails2 = [d for d in live_after if d["status"] == "500"]
term_t = term[0]["t"] if term else None
fails_before_term = [d for d in fails2 if term_t is None or d["t"] < term_t]
consecutive = len(fails_before_term) == len([d for d in live_after if term_t is None or d["t"] < term_t])
check("flag for good: the process restarted within 60 s of the flag (new START line, new start time)",
      new is not None and new["t"] - w <= 60 and new["t"] > old["t"],
      flag_t=w, old_start=old["t"], new_start=(new or {}).get("t"), seconds_flag_to_new_start=round(new["t"] - w, 2) if new else None,
      seconds_flag_to_sigterm=round(term_t - w, 2) if term_t else None,
      seconds_sigterm_to_new_start=round(new["t"] - term_t, 2) if new and term_t else None,
      first_failed_probe_after_flag_s=round(fails2[0]["t"] - w, 2) if fails2 else None, load=load(), uptime=uptime2)
check("flag for good: at least 3 consecutive failed live probes before the SIGTERM",
      len(fails_before_term) >= 3 and consecutive,
      failed_probes_before_sigterm=len(fails_before_term), probes_before_sigterm=[(round(d["t"] - w, 2), d["status"]) for d in live_after if term_t is None or d["t"] < term_t],
      gaps=[round(b["t"] - a["t"], 2) for a, b in zip(fails_before_term, fails_before_term[1:])])
dev = lib.docker_events(os.path.join(RAW, M["hlive0"]), before["hlive0"]["name"])
check("flag for good: the container got SIGTERM (app log) and the docker kill event signal=15",
      bool(term) and any(e[1] == "kill" and e[2] == "15" for e in dev), sigterm_t=term_t,
      docker_events=[(round(e[0] - w, 2),) + e[1:] for e in dev if e[0] >= w - 1])
# the same place
after = {k: inspect(M[k], CID[k]) if cids(M[k], ALLOC[k]) else None for k in ("hlive0", "hlive1")}
cid_after = cids(M["hlive0"], ALLOC["hlive0"])
a0 = inspect(M["hlive0"], cid_after[0])
p_after = pod_row(api, "hlive", 0)
p_before = before["hlive0"]["pod"]
same = {f: p_before[f] == p_after[f] for f in ("id", "slot", "machine_id", "generation", "addresses")}
check("flag for good: same machine, address, generation, slot (pod id) after the restart", all(same.values()), same=same,
      before={f: p_before[f] for f in same}, after={f: p_after[f] for f in same})
check("flag for good: same nca.allocated_at, nca.alloc and nca.generation labels on the container", len(cid_after) == 1
      and a0["allocated_at"] == before["hlive0"]["allocated_at"] and a0["alloc"] == before["hlive0"]["alloc"]
      and a0["generation"] == before["hlive0"]["generation"],
      before={k: before["hlive0"][k] for k in ("id", "allocated_at", "alloc", "generation", "started")},
      after={k: a0[k] for k in ("id", "allocated_at", "alloc", "generation", "started", "restarts")}, containers=len(cid_after))
rows2 = [r for r in poller.rows[n_rows:] if r[1] == pod0_id]
states = [(round(r[0] - w, 1), r[2], r[3], r[7]) for r in rows2]
after_term = [s for s in states if term_t is not None and s[0] >= term_t - w - 1.0]
check("flag for good: from the SIGTERM on, the pod is starting and then ready again (pod timeline rows: seconds after the flag, state, ready, message)",
      any(s[1] == "starting" for s in after_term) and bool(states) and states[-1][1] == "ready" and states[-1][2] is True,
      sigterm_rel=round(term_t - w, 2) if term_t else None, timeline=states)
# pod 1 untouched
i1 = info(M["hlive1"], CID["hlive1"])
a1 = inspect(M["hlive1"], cids(M["hlive1"], ALLOC["hlive1"])[0])
L1 = pod_lines(KEY["hlive1"])
rows_p1 = [r for r in poller.rows if r[1] == pods[loc["hlive1"]]["id"]]
check("flag for good: pod 1 untouched (start time, container start, no failed probe, no state change, no SIGTERM)",
      i1["start"] == before["hlive1"]["info"]["start"] and a1["started"] == before["hlive1"]["started"]
      and not [d for d in L1 if d["kind"] in ("SIGTERM",) or (d["kind"] == "PROBE" and d["status"] != "200")]
      and len(lib.processes(L1)) == 1 and len(rows_p1) == 1,
      start_before=before["hlive1"]["info"]["start"], start_after=i1["start"], container_started=a1["started"],
      state_rows=len(rows_p1), probes_in_log=len([d for d in L1 if d["kind"] == "PROBE"]))
# no new allocation committed
ev = lib.Api.events(EV0, 500)
ev_hl = [(e["cursor"], e["type"], e["data"].get("pod_id") or e["data"].get("app_id")) for e in ev if e.get("app_id") == "hlive"]
check("flag for good: no new allocation committed (no pod.scheduled for hlive, same cluster revision, same allocated_at in the pod id)",
      not [e for e in ev if e["type"] == "pod.scheduled"] and api.revision() == REV0 and p_after["id"] == p_before["id"],
      revision_before=REV0, revision_after=api.revision(), hlive_events_since_before_test=ev_hl,
      all_event_types=sorted({e["type"] for e in ev}))

# ---------------------------------------------------------------- 3. hstub: the 2 s timeout, SIGTERM, SIGKILL after 30 s
log("test 3: hstub; " + " ".join(load()))
c0 = n_starts(M["hstub0"], KEY["hstub0"])
t_a, t_b, code = ctl(M["hstub0"], CID["hstub0"], "live_delay=1.5&for=45")
time.sleep(58)
snap()
Ls = pod_lines(KEY["hstub0"])
w = [d for d in Ls if d["kind"] == "CTL" and d.get("live_delay") == "1.5"][-1]["t"]
d15 = [d for d in Ls if d["kind"] == "PROBE" and d.get("q") == "probe=live" and w <= d["t"] <= w + 45]
check("a live answer held 1.5 s (inside the 2 s timeout) is not a failure: no GONE line, no SIGTERM, no new START",
      len(d15) >= 3 and not [d for d in Ls if d["kind"] in ("GONE", "SIGTERM")] and n_starts(M["hstub0"], KEY["hstub0"]) == c0 == 1,
      held_probes=len(d15), arrivals_rel=[round(d["t"] - w, 2) for d in d15])
log("hstub: answer held 3 s for good; " + " ".join(load()))
n_rows = len(poller.rows)
t_a, t_b, code = ctl(M["hstub0"], CID["hstub0"], "live_delay=3&for=forever")
if until(lambda: n_starts(M["hstub0"], KEY["hstub0"]) >= 2, 120, 1):
    until(lambda: back_ready(pods[("hstub", 0)]["id"], n_rows), 60, 1)
time.sleep(15)
snap()
Ls = pod_lines(KEY["hstub0"])
procs = lib.processes(Ls)
w = [d for d in Ls if d["kind"] == "CTL" and d.get("live_delay") == "3"][-1]["t"]
old, new = procs[-2] if len(procs) > 1 else procs[-1], procs[-1] if len(procs) > 1 else None
gone = [d for d in old["lines"] if d["kind"] == "GONE" and d["t"] >= w]
term = [d for d in old["lines"] if d["kind"] == "SIGTERM"]
hold = [d for d in old["lines"] if d["kind"] == "PROBE" and d["t"] >= w and d["flag"].startswith("delay")]
check("a live answer held 3 s: the client hangs up after 2 s (timeout), once per probe, 3 times before the SIGTERM",
      len(gone) >= 3 and all(1.9 <= float(g["after"]) <= 2.3 for g in gone),
      gone_after_s=[g["after"] for g in gone], probe_arrivals_rel=[round(d["t"] - w, 2) for d in hold],
      gaps=[round(b["t"] - a["t"], 2) for a, b in zip(hold, hold[1:])])
dev = lib.docker_events(os.path.join(RAW, M["hstub0"]), before["hstub0"]["name"])
kills = [(e[0], e[2]) for e in dev if e[1] == "kill" and e[0] >= w]
k15 = [t for t, s in kills if s == "15"]
k9 = [t for t, s in kills if s == "9"]
die = [e[0] for e in dev if e[1] == "die" and e[0] >= w]
term_t = term[0]["t"] if term else None
check("hstub (ignores SIGTERM): SIGTERM at the app, then SIGKILL 30 s later (docker kill events signal=15 and signal=9)",
      bool(term) and term[0]["ignored"] == "1" and bool(k15) and bool(k9) and 29.0 <= k9[0] - k15[0] <= 33.0,
      sigterm_app_t=term_t, flag_to_sigterm_s=round(term_t - w, 2) if term_t else None,
      sigterm_to_sigkill_s=round(k9[0] - k15[0], 2) if k15 and k9 else None, sigkill_to_die_s=round(die[0] - k9[0], 3) if die and k9 else None,
      events_rel=[(round(e[0] - w, 2),) + e[1:] for e in dev if e[0] >= w - 1], stop_timeout_declared="30s (default, plans/1.2.0/cluster.md)")
check("hstub: restarted with a new start time after the SIGKILL, same container labels", new is not None and new["t"] > old["t"]
      and inspect(M["hstub0"], cids(M["hstub0"], ALLOC["hstub0"])[0])["allocated_at"] == before["hstub0"]["allocated_at"],
      old_start=old["t"], new_start=(new or {}).get("t"),
      pod_timeline=[(round(r[0] - w, 1), r[2], r[3]) for r in poller.rows[n_rows:] if r[1] == pods[("hstub", 0)]["id"]])

# ---------------------------------------------------------------- wrap up
poller.stop_flag = True
snap()
poller.dump(os.path.join(OUT, "pod-timeline.jsonl"))
for m in ("m1", "m2"):
    lib.fetch_collected(PREFIX, m, os.path.join(RAW, m))
lib.stop_collectors(PREFIX, ["m1", "m2"])
uptime1 = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
with open(os.path.join(OUT, "load.txt"), "w") as f:
    f.write("start: %s\nend:   %s\n" % (uptime0, uptime1))
with open(os.path.join(OUT, "summary.json"), "w") as f:
    json.dump({"label": LABEL, "results": RESULTS, "fails": FAILS, "precondition_fails": PRE_FAILS}, f, indent=1, default=str)
print("RESULT %s: %s" % (LABEL, "PRECONDITION FAILED, run does not count: " + ", ".join(PRE_FAILS) if PRE_FAILS else
                          ("all checks passed" if not FAILS else "failed: " + "; ".join(FAILS))))
sys.exit(1 if FAILS or PRE_FAILS else 0)
