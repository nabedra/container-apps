#!/usr/bin/env python3
"""REC-018: a stale copy is removed after a partition heals. Run on the WSL host after up.sh and setup.py.

    python3 run.py OUTDIR [--cases c1,c2,c3] [--watch 150] [--cap 360]

M is machine m3 (an ingress worker, not a voter). The workload is in apps.py. Before each case the layout is made to hold
(see ensure_layout): web, stubborn and probe have pods on m3 and elsewhere, vol and keep are on m3.

  c1  m3 is cut off from the three voters (iptables DROP in m3's own namespace, both directions) for 2 reschedule delays
      + 5 s. Its stateless pods are reallocated on other machines. The cut is lifted.
  c2  m3's machine container is stopped (docker stop) for 2 reschedule delays + 5 s, then started.
  c3  as c1, but 15 s into the cut web, stubborn and probe are scaled to 0, so that no new copy exists anywhere.

The three phases are watched after the heal until the stale containers are gone and 75 s more (at least --watch seconds and
at most --cap seconds after the heal). Everything m3 writes about itself (docker ps every second with its exit status, `nca
status` and the ingress upstream file about 6 times a second, a request to each route through its own proxy 5 times a
second, the answers its resolver gave to the pods keep and probe, docker events, the daemon's journal) is read back after
the phase and judged by analyse.py (the CHECK lines). Never prints the API key.
"""
import argparse
import gzip
import json
import os
import subprocess
import sys
import time

import common
import apps as workload
from common import live, lib, M, VOTERS, STATELESS, KEEPERS, mid, run, nca, sdk, LOGDIR

OUT = None
LOGF = None
REGISTRY = None


def say(tag, data=None):
    line = lib.log(tag, data)
    LOGF.write(line + "\n")
    LOGF.flush()
    return line


def save(path, obj):
    with open(os.path.join(OUT, path), "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)


def savegz(path, text):
    os.makedirs(os.path.dirname(os.path.join(OUT, path)), exist_ok=True)
    with gzip.open(os.path.join(OUT, path), "wt") as f:
        f.write(text)


def loadavg():
    with open("/proc/loadavg") as f:
        return f.read().strip()


def delay_s():
    return json.loads(live.mx(M, "cat", "/etc/nca/config.json"))["reschedule_delay"]["secs"]


# ------------------------------------------------------------------------------------------------ the layout

def on_m(rows, app, machine=M):
    return [r for r in rows[app] if r["machine_id"] == mid(machine)]


def layout_state(c):
    """(ok, why, snapshot): is the workload laid out as every case needs it?"""
    s = common.pods_state(c)
    p = s["pods"]
    want = {"web": 8, "stubborn": 6, "probe": 4, "vol": 1, "keep": 1}
    for a, n in want.items():
        if len(p[a]) != n or not all(r["ready"] and r["state"] == "ready" for r in p[a]):
            return False, f"{a}: {len(p[a])} pods, ready {sum(1 for r in p[a] if r['ready'])}", s
    if len(on_m(p, "web")) < 2 or len(on_m(p, "stubborn")) < 1 or len(on_m(p, "probe")) < 1:
        return False, "m3 has web %d stubborn %d probe %d" % tuple(len(on_m(p, a)) for a in ("web", "stubborn", "probe")), s
    if len(on_m(p, "vol")) != 1 or len(on_m(p, "keep")) != 1:
        return False, "vol or keep not on m3", s
    ps = common.docker_ps_m()
    if ps["rc"] != 0:
        return False, "docker ps on m3 failed", s
    running = [r for r in common.workload_rows(ps["rows"]) if r[1] == "running"]
    n_rows = len(common.workload_rows(ps["rows"]))
    if n_rows != len(running):
        return False, "m3 has a container that is not running", s
    want_m3 = sum(len(on_m(p, a)) for a in want)
    if len(running) != want_m3:
        return False, f"m3 runs {len(running)} workload containers, the API has {want_m3} pods there", s
    ms = nca("m1", "machines")["json"]
    st = nca("m1", "cluster", "status")["json"]
    if not ms or not st or len(ms["items"]) != 4 or any(m["state"] != "active" for m in ms["items"]) or not st.get("quorum_available"):
        return False, "machines not all active or no quorum", s
    loc = common.local_status()
    if loc["view_age_ms"] is None or loc["view_age_ms"] > 40000:
        return False, f"m3's view is {loc['view_age_ms']} ms old", s
    return True, "", s


def scale_to(c, web, stub, probe):
    c.deploy(*workload.apps(REGISTRY, scale_web=web, scale_stub=stub, scale_probe=probe))


def ensure_layout(timeout=600):
    """Make the workload hold the layout; a scale to 0 and back re-places web, stubborn and probe over the machines."""
    c = sdk()
    for attempt in range(4):
        ok, why, s = layout_state(c)
        say("LAYOUT", {"attempt": attempt, "ok": ok, "why": why})
        if ok:
            return s
        scale_to(c, 0, 0, 0)
        t0 = time.time()
        while time.time() - t0 < 150:
            snap = common.pods_state(c)
            ps = common.docker_ps_m()
            left = [r for r in common.workload_rows(ps["rows"]) if common.app_of(r) in STATELESS]
            if not any(snap["pods"][a] for a in STATELESS) and not left:
                break
            time.sleep(2)
        scale_to(c, 8, 6, 4)
        t0 = time.time()
        while time.time() - t0 < 200:
            ok, why, s = layout_state(c)
            if ok:
                time.sleep(3)
                break
            time.sleep(3)
    ok, why, s = layout_state(c)
    return s if ok else None


# ------------------------------------------------------------------------------------------------ one case

def clear_logs():
    run(M, "sh", "-c", f": > {LOGDIR}/ps.txt; : > {LOGDIR}/view.txt; : > {LOGDIR}/route.txt; : > {LOGDIR}/events.jsonl; : > {LOGDIR}/nca.log")
    return time.time()


def pull_logs(case, since_epoch):
    d = f"{case}/m3"
    for name in common.LOGFILES:
        savegz(f"{d}/{name}.gz", common.pull(M, f"{LOGDIR}/{name}"))
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since_epoch))
    files = live.mx(M, "sh", "-c", f"ls {LOGDIR}/dns/*.log 2>/dev/null", check=False).split()
    for f in files:
        # the follower's files hold every line since the container started; keep the lines of this case
        text = live.mx(M, "awk", f'$1 >= "{since}"', f, check=False, timeout=300)
        savegz(f"{d}/dns/{os.path.basename(f)}.gz", text)


def proofs(tag):
    loc = common.local_status()
    return {"tag": tag, "at": time.time(), "curl_rc": common.curl_voters(), "drop_counters": common.drop_counters(),
            "view_cursor": loc["view_cursor"], "view_age_ms": loc["view_age_ms"], "load": loadavg()}


def committed_since(c, cursor):
    try:
        return [{"id": e["id"], "type": e.get("type"), "at": e.get("at", e.get("time")), "subject": e.get("subject", e.get("instance")), "data": e.get("data")}
                for e in lib.events_after(c, cursor)]
    except Exception as e:  # noqa: BLE001
        return [{"error": str(e)}]


def last_event(c):
    ev = lib.events_after(c, 0)
    return ev[-1]["id"] if ev else 0


def api_poll(c, t0):
    """One look at the API from m1: m3's machine state and where the pods of the stateless apps are."""
    out = {"at": time.time(), "t": round(time.time() - t0, 1)}
    try:
        ms = nca("m1", "machines")["json"]
        out["machines"] = {m["id"][-2:]: m["state"] for m in ms["items"]}
    except Exception as e:  # noqa: BLE001
        out["machines_error"] = str(e)[:120]
    try:
        s = common.pods_state(c)
        out["pods"] = {a: [(r["id"], r["machine_id"][-2:], r["state"], r["ready"], r["addresses"]) for r in s["pods"][a]] for a in workload.NAMES}
    except Exception as e:  # noqa: BLE001
        out["pods_error"] = str(e)[:120]
    return out


def elsewhere_docker(case_tag):
    """Containers of the stateless apps on the other machines (case 3: there must be none)."""
    res = {}
    for m in ("m1", "m2", "m4"):
        ps = common.docker_ps_m(m)
        res[m] = {"rc": ps["rc"], "containers": [r[2] for r in common.workload_rows(ps["rows"]) if common.app_of(r) in STATELESS]}
    return res


def hold_loop(c, t_begin, t_end, t0, polls, probes, extra=None):
    """Sleep until t_end polling the API every 5 s, running each probe (offset seconds from t0, name) once."""
    pending = sorted(probes)
    results = {}
    nxt = time.time()
    while time.time() < t_end:
        now = time.time()
        while pending and now >= t0 + pending[0][0]:
            off, name = pending.pop(0)
            if extra and name in extra:
                results[name] = extra[name]()
            else:
                results[name] = proofs(name)
            now = time.time()
        if now >= nxt:
            polls.append(api_poll(c, t0))
            nxt = time.time() + 5
        time.sleep(0.5)
    return results


def watch_after(t_heal, stale_keys, minimum, cap, tail, log):
    """Poll m3's `docker ps -a` every 2 s until none of the stale allocations' containers is left, and `tail` s more, but for
    at least `minimum` and at most `cap` seconds after the heal. Returns the list of polls (time, rc, remaining names)."""
    polls = []
    cleared = None
    while True:
        now = time.time()
        ps = common.docker_ps_m()
        rem = [r[2] for r in common.workload_rows(ps["rows"]) if (r[3], r[4], r[5]) in stale_keys]
        polls.append({"t": ps["at"], "rc": ps["rc"], "remaining": rem})
        if ps["rc"] == 0 and not rem and cleared is None:
            cleared = ps["at"]
        log(polls[-1])
        done = (cleared is not None and now >= cleared + tail and now >= t_heal + minimum) or now >= t_heal + cap
        if done:
            return polls, cleared
        time.sleep(2)


def precheck(c, case):
    """Everything known about m3 and the workload right before the fault."""
    s = common.pods_state(c)
    ps = common.docker_ps_m()
    rows = common.workload_rows(ps["rows"])
    inspect = run(M, "sh", "-c", "docker inspect --format '{{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.Name}}' $(docker ps -aq --no-trunc)")
    started = {}
    for line in inspect["out"].splitlines():
        f = line.split()
        if len(f) == 4:
            started[f[0]] = {"state": f[1], "started_at": f[2], "name": f[3].lstrip("/")}
    stale = [{"id": r[0], "state": r[1], "name": r[2], "alloc": r[3], "gen": r[4], "allocated_at": r[5]} for r in rows if common.app_of(r) in STATELESS]
    keepers = [{"id": r[0], "state": r[1], "name": r[2], "alloc": r[3], "gen": r[4], "allocated_at": r[5], "started_at": started.get(r[0], {}).get("started_at")}
               for r in rows if common.app_of(r) in KEEPERS]
    infra = [{"id": r[0], "name": r[2]} for r in ps["rows"] if r[2] in ("nca-caddy", "nca-caddy-dns")]
    stale_ips = {a: sorted(ip for p in on_m(s["pods"], a) for ip in p["addresses"]) for a in STATELESS}
    loc = common.local_status()
    return {"case": case, "at": time.time(), "docker_ps_rc": ps["rc"], "stale": stale, "keepers": keepers, "infra": infra, "stale_ips": stale_ips,
            "pods": {a: [(p["id"], p["machine_id"][-2:], p["ready"], p["addresses"]) for p in rows_] for a, rows_ in s["pods"].items()},
            "view": loc, "load": loadavg()}


def run_case(case, minimum, cap, tail=75):
    d = os.path.join(OUT, case)
    os.makedirs(d, exist_ok=True)
    say("CASE_BEGIN", {"case": case, "load": loadavg()})
    s = ensure_layout()
    if not s:
        say("CASE_ABORT", {"case": case, "why": "layout"})
        return None
    c = sdk()
    delay = delay_s()
    hold = 2 * delay + 5
    tl = {"case": case, "delay_s": delay, "hold_s": hold, "load_start": loadavg()}
    pre = precheck(c, case)
    save(f"{case}/pre.json", pre)
    say("PRE", {"web_on_m3": len(on_m(s["pods"], "web")), "stubborn_on_m3": len(on_m(s["pods"], "stubborn")), "probe_on_m3": len(on_m(s["pods"], "probe")),
                "stale_containers": [x["name"] for x in pre["stale"]], "keepers": [(x["name"], x["id"][:12], x["started_at"]) for x in pre["keepers"]]})
    cursor0 = last_event(c)
    t_clear = clear_logs()
    tl["t_clear"] = t_clear
    time.sleep(15)  # baseline: a quarter of a minute of samples before the fault
    pre2 = common.docker_ps_m()
    tl["docker_ps_immediately_before"] = {"rc": pre2["rc"], "at": pre2["at"], "names": [r[2] for r in common.workload_rows(pre2["rows"])]}
    stale_keys = {(x["alloc"], x["gen"], x["allocated_at"]) for x in pre["stale"]}
    polls = []
    probes_res = {}
    t0 = time.time()
    tl["t_fault_begin"] = t0
    stop_info = None
    if case == "c0":
        # no fault: a smoke run of the harness (layout, samplers, pulling and parsing), not one of the cases
        time.sleep(20)
        tl["t_heal"] = time.time()
        t_heal = tl["t_heal"]
    elif case in ("c1", "c3"):
        r = run(M, "/usr/local/bin/rec018-cut.sh", "apply")
        marks = dict(line.split() for line in r["out"].splitlines() if line.startswith("APPLY"))
        t_cut_end = float(marks["APPLY_END"])
        tl.update({"cut_rc": r["rc"], "t_cut_begin": float(marks["APPLY_BEGIN"]), "t_cut_end": t_cut_end})
        say("CUT", tl)
        extra = {}
        if case == "c3":
            def release():
                scale_to(c, 0, 0, 0)
                tl["t_released"] = time.time()
                return {"at": tl["t_released"], "what": "web, stubborn and probe scaled to 0"}
            extra["release"] = release
        probes = [(20, "proof_20s"), (hold - 12, "proof_end")] + ([(15, "release")] if case == "c3" else [])
        probes_res = hold_loop(c, t_cut_end, t_cut_end + hold, t_cut_end, polls, probes, extra)
        tl["hold_end_api"] = api_poll(c, t_cut_end)
        if case == "c3":
            tl["elsewhere_docker_at_hold_end"] = elsewhere_docker(case)
        r = run(M, "/usr/local/bin/rec018-cut.sh", "lift")
        marks = dict(line.split() for line in r["out"].splitlines() if line.startswith("LIFT"))
        tl.update({"lift_rc": r["rc"], "t_lift_begin": float(marks["LIFT_BEGIN"]), "t_heal": float(marks["LIFT_END"]),
                   "iptables_after_lift": run(M, "iptables", "-S")["out"]})
        t_heal = tl["t_heal"]
    else:
        tl["t_stop_cmd"] = time.time()
        r = subprocess.run(["docker", "stop", "-t", "120", live.container(M)], capture_output=True, text=True)
        t_stopped = time.time()
        tl.update({"stop_rc": r.returncode, "t_stopped": t_stopped, "stop_seconds": round(t_stopped - tl["t_stop_cmd"], 1)})
        say("STOPPED", tl)

        def down_proof():
            st = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", live.container(M)], capture_output=True, text=True).stdout.strip()
            return {"at": time.time(), "machine_container": st}
        probes_res = hold_loop(c, t_stopped, t_stopped + hold, t_stopped, polls, [(20, "down_20s"), (hold - 12, "down_end")],
                               {"down_20s": down_proof, "down_end": down_proof})
        tl["hold_end_api"] = api_poll(c, t_stopped)
        tl["t_start_cmd"] = time.time()
        r = subprocess.run(["docker", "start", live.container(M)], capture_output=True, text=True)
        tl["t_heal"] = time.time()
        tl["start_rc"] = r.returncode
        t_heal = tl["t_heal"]
        t1 = time.time()
        while time.time() - t1 < 180 and not common.mach_up():
            time.sleep(0.5)
        tl["t_docker_active"] = time.time() if common.mach_up() else None
        while time.time() - t1 < 180 and not common.nca_active():
            time.sleep(0.5)
        tl["t_nca_active"] = time.time() if common.nca_active() else None
    say("HEALED", {k: tl.get(k) for k in ("t_heal", "t_docker_active", "t_nca_active")})
    wlog = open(os.path.join(d, "watch.jsonl"), "w")
    wp, cleared = watch_after(t_heal, stale_keys, minimum, cap, tail, lambda p: wlog.write(json.dumps(p) + "\n"))
    wlog.close()
    tl["watch_cleared_at"] = cleared
    tl["t_watch_end"] = time.time()
    tl["load_end"] = loadavg()
    tl["probes"] = probes_res
    tl["api_polls_during_hold"] = polls
    tl["stale_keys"] = sorted(stale_keys)
    say("WATCH_END", {"cleared_at": cleared, "seconds_after_heal": None if cleared is None else round(cleared - t_heal, 1)})
    post = common.pods_state(c)
    save(f"{case}/post-pods.json", {a: [(p["id"], p["machine_id"][-2:], p["ready"], p["addresses"]) for p in rows_] for a, rows_ in post["pods"].items()})
    save(f"{case}/committed-events.json", committed_since(c, cursor0))
    pull_logs(case, t_clear - 5)
    save(f"{case}/timeline.json", tl)
    return tl


def main():
    global OUT, LOGF, REGISTRY
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--cases", default="c1,c2,c3")
    ap.add_argument("--watch", type=int, default=150)
    ap.add_argument("--cap", type=int, default=360)
    a = ap.parse_args()
    OUT = os.path.abspath(a.out)
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, "run.log"), "a")
    REGISTRY = f"{live.SUBNET}.29:5000"
    say("START", {"cases": a.cases, "load": loadavg(), "watch": a.watch, "cap": a.cap})
    import analyse
    rc = 0
    for case in a.cases.split(","):
        tl = run_case(case, a.watch, a.cap)
        if tl is None:
            rc = 2
            continue
        for line in analyse.analyse(os.path.join(OUT, case)):
            say("CHECK", line)
    say("END", {"load": loadavg()})
    return rc


if __name__ == "__main__":
    sys.exit(main())
