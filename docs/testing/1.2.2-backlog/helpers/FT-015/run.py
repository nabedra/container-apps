#!/usr/bin/env python3
"""FT-015 on the five-machine cluster of up.sh (m1 m2 m3 voters, m4 m5 workers), with svc and victim from setup.py.

    python3 run.py OUTDIR [--phases p1,p2] [--outage 600] [--restarts 180,330] [--baseline 90] [--probe-offsets 30,570]

p1  the daemons of the two voters that are not the leader are stopped (machines and their containers keep running);
    proofs that the quorum is lost: `nca cluster status` and a write (`nca machine label`) on the leader, quoted;
    one write that would stop pods (victim to scale 0) sent to the leader; each worker's daemon restarted once.
p2  both workers are cut off from every voter, both directions, with iptables in the worker's own network namespace
    (INPUT -s voter, OUTPUT -d voter); proofs from the worker; each worker's daemon restarted once.
Watchers (watch.py) run for the whole run. timeline.json is written as it goes; analyse.py judges it at the end.
Never prints the API key; the SDK reads it from the fixture's key file.
"""
import argparse
import gzip
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
sys.path.insert(0, HERE)
import lib  # noqa: E402
import live  # noqa: E402
import watch  # noqa: E402
import analyse  # noqa: E402
import setup as setupmod  # noqa: E402
from nabedra_container_apps import Cluster  # noqa: E402

VOTERS = ["m1", "m2", "m3"]
WORKERS = ["m4", "m5"]
ALL = VOTERS + WORKERS
OUT = None
TL = {"machines": ALL, "phases": []}
LOGF = None


def say(tag, data=None):
    line = lib.log(tag, data)
    LOGF.write(line + "\n")
    LOGF.flush()


def mid(m):
    return "%016d" % int(m[1:])


def run(machine, *cmd, timeout=90):
    t = time.time()
    try:
        r = subprocess.run(["docker", "exec", live.container(machine), *cmd], capture_output=True, text=True, timeout=timeout)
        return {"rc": r.returncode, "out": r.stdout.strip(), "err": r.stderr.strip(), "secs": round(time.time() - t, 2), "at": t}
    except subprocess.TimeoutExpired:
        return {"rc": None, "out": "", "err": f"timed out after {timeout} s", "secs": round(time.time() - t, 2), "at": t}


def jparse(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def nca(machine, *args, timeout=90):
    r = run(machine, "nca", "--json", *args, timeout=timeout)
    r["json"] = jparse(r["out"])
    return r


def save(name, obj):
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)


def save_timeline():
    save("timeline.json", TL)


def sdk(machine="m1", timeout="20s"):
    return Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout=timeout)


# ---------------------------------------------------------------------------------------- cluster state

def docker_lists():
    out = {}
    for m in ALL:
        r = run(m, "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.Names}} {{.Status}}")
        out[m] = r["out"].splitlines()
    return out


def snapshot(tag):
    c = sdk()
    snap = {"at": time.time(), "load": lib.loadavg()}
    snap["cluster"] = nca("m1", "cluster", "status")["json"]
    snap["machines"] = nca("m1", "machines")["json"]
    snap["pods"] = {a: [lib.pod_row(p) for p in c.apps.pods(a)] for a in ("svc", "victim")}
    snap["containers"] = docker_lists()
    ready = {}
    for p in snap["pods"]["svc"]:
        if p["ready"]:
            ready[p["machine_id"]] = ready.get(p["machine_id"], 0) + 1
    snap["svc_ready_per_machine"] = dict(sorted(ready.items()))
    snap["victim_ready_per_machine"] = {}
    for p in snap["pods"]["victim"]:
        if p["ready"]:
            snap["victim_ready_per_machine"][p["machine_id"]] = snap["victim_ready_per_machine"].get(p["machine_id"], 0) + 1
    save(f"snapshot-{tag}.json", snap)
    say("SNAPSHOT", {"tag": tag, "svc_ready_per_machine": snap["svc_ready_per_machine"],
                     "victim_ready_per_machine": snap["victim_ready_per_machine"], "quorum": snap["cluster"].get("quorum_available") if snap["cluster"] else None,
                     "leader": snap["cluster"].get("leader_id") if snap["cluster"] else None, "load": snap["load"]})
    return snap


def workers_have_three(snap):
    return all(snap["svc_ready_per_machine"].get(mid(w), 0) >= 3 for w in WORKERS)


def all_ready():
    try:
        st = nca("m1", "cluster", "status")["json"]
        if not st or not st.get("quorum_available") or len(st.get("voter_ids", [])) != 3 or not st.get("leader_id"):
            return False
        ms = nca("m1", "machines")["json"]["items"]
        if len(ms) != 5 or any(m["state"] != "active" for m in ms):
            return False
        pods = sdk().apps.pods("svc")
        return len(pods) == 25 and all(p.ready for p in pods)
    except Exception:
        return False


def wait_ready(timeout=600, stable=6, every=5):
    t0 = time.time()
    first = None
    good = 0
    while time.time() - t0 < timeout:
        if all_ready():
            good += 1
            first = first or time.time()
            if good >= stable:
                return {"ready": True, "first_ready_after_s": round(first - t0, 1), "waited_s": round(time.time() - t0, 1)}
        else:
            good = 0
            first = None
        time.sleep(every)
    return {"ready": False, "waited_s": round(time.time() - t0, 1)}


def pod_ips(snap):
    ips = {m: [] for m in ALL}
    for app in ("svc", "victim"):
        for p in snap["pods"][app]:
            if p["ready"] and p["machine_id"]:
                m = "m%d" % int(p["machine_id"])
                ips[m].extend(a.split("/")[0] for a in p["addresses"])
    return ips


# ---------------------------------------------------------------------------------------- proofs

def worker_status(w):
    r = nca(w, "status")
    j = r["json"] or {}
    loc = j.get("local", {})
    return {"at": r["at"], "rc": r["rc"], "daemon": j.get("daemon"), "unit": j.get("unit"), "local": loc, "err": r["err"][:300]}


def quorum_proof(leader, label):
    """On the leader: cluster status, then a write that has no side effect beyond a machine label."""
    res = {"label": label, "at": time.time()}
    st = nca(leader, "cluster", "status", timeout=60)
    res["cluster_status"] = {"rc": st["rc"], "secs": st["secs"], "json": st["json"], "err": st["err"][:400], "out": st["out"][:600] if st["json"] is None else None}
    w = nca(leader, "machine", "label", mid("m4"), f"ft015={label}", timeout=90)
    res["write_label"] = {"rc": w["rc"], "secs": w["secs"], "stdout": w["out"][:600], "stderr": w["err"][:600]}
    say("QUORUM_PROOF", {"label": label, "quorum_available": (st["json"] or {}).get("quorum_available"), "leader_id": (st["json"] or {}).get("leader_id"),
                         "status_rc": st["rc"], "write_rc": w["rc"], "write_secs": w["secs"], "write_stderr": w["err"][:300], "write_stdout": w["out"][:300]})
    return res


def scale_victim_zero(leader):
    cc = sdk(leader, timeout="40s")
    t = time.time()
    res = {"at": t, "endpoint_machine": leader}
    try:
        d = cc.deploy(setupmod.app("victim", 0))
        res["returned"] = repr(d)
    except Exception as e:  # noqa: BLE001  the type and text are the evidence
        res["exception"] = type(e).__name__
        res["message"] = str(e)[:600]
        res["code"] = getattr(e, "code", None)
    res["secs"] = round(time.time() - t, 2)
    say("SCALE_VICTIM_ZERO", res)
    return res


def cut_proof(label, voters_ips):
    res = {"label": label, "at": time.time(), "workers": {}}
    for w in WORKERS:
        r = {"tcp_7400": {}, "status": worker_status(w)}
        for v, ip in voters_ips.items():
            c = run(w, "curl", "-sk", "-m", "4", "-o", "/dev/null", "-w", "%{http_code}", f"https://{ip}:7400/", timeout=30)
            r["tcp_7400"][v] = {"rc": c["rc"], "out": c["out"], "err": c["err"][:200], "secs": c["secs"]}
        r["iptables"] = run(w, "iptables", "-L", "INPUT", "-n", "-v")["out"] + "\n" + run(w, "iptables", "-L", "OUTPUT", "-n", "-v")["out"]
        res["workers"][w] = r
        say("CUT_PROOF", {"label": label, "worker": w, "curl_rc_per_voter": {v: x["rc"] for v, x in r["tcp_7400"].items()},
                          "view_age_ms": r["status"]["local"].get("view_age_ms"), "view_cursor": r["status"]["local"].get("view_cursor")})
    res["voters_see"] = nca("m1", "machines")["json"]
    ms = (res["voters_see"] or {}).get("items", [])
    say("VOTERS_VIEW", {"label": label, "machines": {m["id"][-1]: [m["state"], m["raft_role"]] for m in ms}})
    return res


def restart_worker(w, t_fault):
    pre = worker_status(w)
    t = time.time()
    r = run(w, "systemctl", "restart", "nca", timeout=120)
    after = []
    up_at = None
    for _ in range(60):
        s = worker_status(w)
        if s["rc"] == 0 and s["local"].get("machine"):
            up_at = up_at or s["at"]
            after.append(s)
            if len(after) >= 3:
                break
            time.sleep(4)
        else:
            time.sleep(1)
    j = run(w, "sh", "-c", f"journalctl -u nca --since @{int(t) - 1} --no-pager -o short-iso | grep -v openraft", timeout=60)
    lines = j["out"].splitlines()
    res = {"worker": w, "restart_command_rc": r["rc"], "restart_secs": r["secs"], "offset_s": round(t - t_fault, 1), "status_before": pre,
           "status_after": after, "answered_after_s": round(up_at - t, 1) if up_at else None, "journal_lines": len(lines), "journal": lines[:60]}
    say("WORKER_RESTART", {"worker": w, "offset_s": res["offset_s"], "answered_after_s": res["answered_after_s"],
                           "before": {k: pre["local"].get(k) for k in ("view_age_ms", "view_cursor", "leader", "role")},
                           "after": [{k: a["local"].get(k) for k in ("view_age_ms", "view_cursor", "leader", "role")} for a in after]})
    return res


# ---------------------------------------------------------------------------------------- phases

def start_probers(snap, tag):
    ips = pod_ips(snap)
    hs = []
    for m in ALL:
        if ips[m]:
            hs.append(watch.start_prober(m, ips[m], OUT, tag))
    return hs, {m: len(v) for m, v in ips.items()}


def stop_probers(hs):
    for h in hs:
        watch.stop(h, "ft015-prober")


def dump_journals(tag, since):
    for w in WORKERS + ["m1"]:
        j = run(w, "sh", "-c", f"journalctl -u nca --since @{int(since) - 5} --no-pager -o short-iso | grep -v openraft", timeout=120)
        with gzip.open(os.path.join(OUT, f"journal-{tag}-{w}.txt.gz"), "wt") as f:
            f.write(j["out"] + "\n")


def run_phase(name, args, snap_before):
    """name is p1 or p2. Returns the snapshot taken after the phase has healed and settled."""
    ph = {"name": name, "strict_machines": ALL if name == "p1" else WORKERS, "proofs": [], "restarts": [], "actions": {}}
    TL["phases"].append(ph)
    probers, probe_counts = start_probers(snap_before, name)
    ph["probe_pods_per_machine"] = probe_counts
    c = sdk()
    ph["event_cursor_before"] = lib.events_after(c, 0)[-1]["id"]
    say("BASELINE", {"phase": name, "seconds": args.baseline, "load": lib.loadavg(), "uptime": open("/proc/loadavg").read().strip()})
    time.sleep(args.baseline)
    voters_ips = {v: live.ip_of(v) for v in VOTERS}
    st = nca("m1", "cluster", "status")["json"]
    leader = "m%d" % int(st["leader_id"])
    ph["leader"] = leader
    stopped = []
    t_fault = time.time()
    ph["t_fault"] = t_fault
    if name == "p1":
        stopped = [v for v in VOTERS if v != leader][:2]
        ph["stopped_voters"] = stopped
        for v in stopped:
            r = run(v, "systemctl", "stop", "nca", timeout=120)
            say("STOPPED_DAEMON", {"machine": v, "rc": r["rc"], "secs": r["secs"], "t_rel": round(time.time() - t_fault, 1)})
    else:
        for w in WORKERS:
            for v, ip in voters_ips.items():
                run(w, "iptables", "-I", "INPUT", "-s", ip, "-j", "DROP")
                run(w, "iptables", "-I", "OUTPUT", "-d", ip, "-j", "DROP")
            say("CUT", {"worker": w, "voters": list(voters_ips.values()), "rules": run(w, "iptables", "-S", "INPUT")["out"].splitlines()[1:] + run(w, "iptables", "-S", "OUTPUT")["out"].splitlines()[1:]})
    save_timeline()
    schedule = []
    for off in args.probe_offsets:
        schedule.append((off, "proof"))
    if name == "p1":
        schedule.append((args.scale_offset, "scale0"))
    for i, off in enumerate(args.restarts):
        schedule.append((off, f"restart:{WORKERS[i]}"))
    schedule.sort()
    for off, what in schedule:
        wait = t_fault + off - time.time()
        if wait > 0:
            time.sleep(wait)
        if what == "proof":
            label = f"{name}-t{off}"
            ph["proofs"].append(quorum_proof(leader, label) if name == "p1" else cut_proof(label, voters_ips))
        elif what == "scale0":
            ph["scale_victim_zero"] = scale_victim_zero(leader)
        else:
            ph["restarts"].append(restart_worker(what.split(":")[1], t_fault))
        save_timeline()
    wait = t_fault + args.outage - time.time()
    if wait > 0:
        time.sleep(wait)
    # heal
    t_heal = time.time()
    ph["t_heal"] = t_heal
    if name == "p1":
        for v in stopped:
            r = run(v, "systemctl", "start", "nca", timeout=120)
            say("STARTED_DAEMON", {"machine": v, "rc": r["rc"], "secs": r["secs"]})
    else:
        for w in WORKERS:
            for v, ip in voters_ips.items():
                run(w, "iptables", "-D", "INPUT", "-s", ip, "-j", "DROP")
                run(w, "iptables", "-D", "OUTPUT", "-d", ip, "-j", "DROP")
            ph["actions"][f"iptables_after_heal_{w}"] = run(w, "iptables", "-S")["out"]
        say("HEALED_CUT", {})
    save_timeline()
    ph["wait_ready"] = wait_ready(timeout=args.ready_timeout)
    say("WAIT_READY", ph["wait_ready"])
    time.sleep(args.settle)
    ph["t_observe_end"] = time.time()
    stop_probers(probers)
    # what was committed meanwhile
    try:
        evs = lib.events_after(sdk(), ph["event_cursor_before"])
        ph["committed_events"] = [{"id": e["id"], "type": e.get("type"), "subject": e.get("app_id") or e.get("machine_id"),
                                   "at": e.get("timestamp")} for e in evs]
        ph["committed_event_types"] = {}
        for e in evs:
            ph["committed_event_types"][e.get("type")] = ph["committed_event_types"].get(e.get("type"), 0) + 1
        say("COMMITTED_EVENTS", ph["committed_event_types"])
    except Exception as e:  # noqa: BLE001
        ph["committed_events_error"] = f"{type(e).__name__}: {e}"
    try:
        v = sdk().apps.get("victim")
        ph["victim_after"] = {"scale": str(v.scale)}
        ph["victim_pods_after"] = [lib.pod_row(p) for p in sdk().apps.pods("victim")]
    except Exception as e:  # noqa: BLE001
        ph["victim_error"] = f"{type(e).__name__}: {e}"
    dump_journals(name, t_fault)
    save_timeline()
    snap = snapshot(f"{name}-after")
    return snap


def main():
    global OUT, LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--phases", default="p1,p2")
    ap.add_argument("--outage", type=int, default=600)
    ap.add_argument("--restarts", default="180,330")
    ap.add_argument("--probe-offsets", default="30,570")
    ap.add_argument("--scale-offset", type=int, default=60)
    ap.add_argument("--baseline", type=int, default=90)
    ap.add_argument("--settle", type=int, default=90)
    ap.add_argument("--ready-timeout", type=int, default=600)
    args = ap.parse_args()
    args.restarts = [int(x) for x in args.restarts.split(",")]
    args.probe_offsets = [int(x) for x in args.probe_offsets.split(",")]
    OUT = os.path.abspath(args.out)
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, "run.log"), "a")
    TL["started"] = time.time()
    TL["args"] = vars(args)
    say("START", {"load": lib.loadavg(), "phases": args.phases, "outage_s": args.outage, "restarts": args.restarts})
    watch.install_scripts(ALL)
    handles = []
    for m in ALL:
        handles.append(("ft015-sampler", watch.start_sampler(m, OUT)))
        handles.append(("docker events", watch.start_events(m, OUT)))
    time.sleep(5)
    say("WATCHERS_STARTED", {"machines": ALL})
    snap = snapshot("start")
    if not workers_have_three(snap):
        say("PRECONDITION_FAILED", snap["svc_ready_per_machine"])
        return 3
    try:
        for name in args.phases.split(","):
            if not workers_have_three(snap):
                say("PRECONDITION_FAILED", {"phase": name, "svc_ready_per_machine": snap["svc_ready_per_machine"]})
                TL["precondition_failed_before"] = name
                break
            snap = run_phase(name, args, snap)
            if name != args.phases.split(",")[-1]:
                say("BETWEEN_PHASES", {"svc_ready_per_machine": snap["svc_ready_per_machine"]})
    finally:
        TL["ended"] = time.time()
        for pat, h in handles:
            try:
                watch.stop(h, pat)
            except Exception as e:  # noqa: BLE001
                say("WATCH_STOP_ERROR", {"machine": h["machine"], "error": str(e)})
        save_timeline()
    say("ANALYSE", {})
    return analyse.main(OUT)


if __name__ == "__main__":
    sys.exit(main())
