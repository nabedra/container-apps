#!/usr/bin/env python3
"""FT-022 on the three-machine cluster of up.sh (m1 m2 m3, all voters) with ``svc`` from setup.py.

    python3 run.py OUTDIR [--baseline 12] [--first-change 100] [--gap 10] [--post-hold 20] [--heal-delays 3]

  1. Reads the installed reschedule delay from /etc/nca/config.json of every machine (D).
  2. Starts the poller (poll.py, a sample every 2 s) and a ``docker events`` stream in each machine.
  3. Cuts m3 off from the other two voters: in m3's own network namespace ``iptables -I INPUT -s <voter> -j DROP`` and
     ``-I OUTPUT -d <voter> -j DROP`` for m1 and m2 (both directions, so SWIM, raft, WireGuard and the admin API are
     all dropped). Nothing outside the container of m3 is touched.
  4. Waits until the new copies of the instances of m3 are ready on m1 and m2, then changes the leader twice (restart of
     the leader's daemon; wait for a new leader and for both remaining voters to answer; repeat), and holds the cut for
     max(3 D, until the second change has settled + post-hold).
  5. Lifts the cut and watches for ``heal-delays`` * D more (reported apart).
  6. Judges everything with analyse.py. The API key is read from the fixture's key file and never printed.
"""
import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
sys.path.insert(0, os.path.join(HERE, "..", "FT-015"))
sys.path.insert(0, HERE)
import lib  # noqa: E402
import live  # noqa: E402
import watch  # noqa: E402
import analyse  # noqa: E402
import poll  # noqa: E402

VOTERS = ["m1", "m2"]
ALL = ["m1", "m2", "m3"]
CUT = "m3"
OUT = None
TL = {"machines": ALL, "cut": CUT, "leader_changes": []}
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


def nca(machine, *args, timeout=30):
    r = run(machine, "nca", "--json", *args, timeout=timeout)
    r["json"] = jparse(r["out"])
    return r


def save_timeline():
    with open(os.path.join(OUT, "timeline.json"), "w") as f:
        json.dump(TL, f, indent=1, sort_keys=True, default=str)


def duration_s(d):
    return d["secs"] + d["nanos"] / 1e9


# ------------------------------------------------------------------------------------------------- cluster state

def leaders():
    """{machine: (leader machine or None, quorum_available)} as the daemons of m1 and m2 report it."""
    out = {}
    for m in VOTERS:
        r = nca(m, "cluster", "status", timeout=12)
        j = r["json"] if r["rc"] == 0 else None
        lid = j.get("leader_id") if j else None
        out[m] = ("m%d" % int(lid) if lid else None, bool(j and j.get("quorum_available")))
    return out


def stable_leader():
    """The leader's machine when both voters answer, say the same leader and a quorum; else None."""
    ls = leaders()
    ids = {v[0] for v in ls.values()}
    if len(ids) == 1 and None not in ids and all(v[1] for v in ls.values()):
        return ids.pop()
    return None


def wait_stable(timeout, hold=3):
    """Wait until stable_leader() has answered the same ``hold`` times in a row 1 s apart."""
    t0 = time.time()
    seen = []
    while time.time() - t0 < timeout:
        s = stable_leader()
        seen = (seen + [s])[-hold:] if s else []
        if len(seen) == hold and len(set(seen)) == 1:
            return seen[0], round(time.time() - t0, 1)
        time.sleep(1)
    return None, round(time.time() - t0, 1)


def moved_ready(old_slots):
    """True when the latest sample of m1 or m2 lists every old slot ready on a machine other than the cut one."""
    s = TL_POLL.latest
    if not s:
        return False
    for m in VOTERS:
        p = (s["m"].get(m) or {}).get("pods") or {}
        if p.get("rc") == 0 and p.get("items"):
            by = {x["slot"]: x for x in p["items"]}
            if all(by.get(sl) and by[sl]["ready"] and by[sl]["machine_id"] != mid(CUT) for sl in old_slots):
                return True
    return False


def leader_change(n, wait=120):
    """Restart the daemon of the leader until another machine leads and both voters are back. Returns the record."""
    rec = {"n": n, "attempts": []}
    old = stable_leader() or leaders()[VOTERS[0]][0]
    rec["leader_before"] = old
    for attempt in range(1, 4 if METHOD == "restart-leader" else 5):
        t = time.time()
        if METHOD == "restart-leader":
            # the daemon of the leader only: on start it campaigns at once and the other voter grants, so the same
            # machine leads again in a new term
            r = run(old, "systemctl", "restart", "nca", timeout=120)
            a = {"attempt": attempt, "restarted": old, "restart_rc": r["rc"], "restart_secs": r["secs"], "at": t}
        else:
            # follower-first: both voter daemons are stopped, the follower's is started, and the old leader's
            # 1.5 s later, so the follower is the candidate that is already waiting when the old leader returns
            other = VOTERS[1] if old == VOTERS[0] else VOTERS[0]
            r1, r2 = run(old, "systemctl", "stop", "nca", timeout=120), run(other, "systemctl", "stop", "nca", timeout=120)
            r3 = run(other, "systemctl", "start", "nca", timeout=120)
            time.sleep(1.5)
            r4 = run(old, "systemctl", "start", "nca", timeout=120)
            a = {"attempt": attempt, "stopped": [old, other], "started_first": other, "started_second": old,
                 "rcs": [r1["rc"], r2["rc"], r3["rc"], r4["rc"]], "at": t}
        new, secs = wait_stable(wait)
        a["leader_after"], a["stable_after_s"] = new, round(time.time() - t, 1)
        rec["attempts"].append(a)
        say("LEADER_CHANGE_ATTEMPT", {"n": n, **{k: v for k, v in a.items() if k != "at"}})
        if new and new != old:
            rec["leader_after"], rec["changed"] = new, True
            break
        old = new or old
    else:
        rec["changed"] = False
        rec["leader_after"] = old
    rec["settled_at"] = time.time()
    return rec


def cut_proof(label, voters_ips):
    res = {"label": label, "at": time.time(), "tcp_7400": {}}
    for v, ip in voters_ips.items():
        c = run(CUT, "curl", "-sk", "-m", "4", "-o", "/dev/null", "-w", "%{http_code}", f"https://{ip}:7400/", timeout=30)
        res["tcp_7400"][v] = {"rc": c["rc"], "out": c["out"], "secs": c["secs"]}
    res["iptables"] = run(CUT, "iptables", "-L", "INPUT", "-n", "-v")["out"] + "\n" + run(CUT, "iptables", "-L", "OUTPUT", "-n", "-v")["out"]
    ms = nca(VOTERS[0], "machines", timeout=20)["json"] or nca(VOTERS[1], "machines", timeout=20)["json"] or {}
    res["voters_see_m3"] = {m["id"][-1]: [m["state"], m.get("reachable")] for m in ms.get("items", [])}
    say("CUT_PROOF", {"label": label, "curl_rc_per_voter": {v: x["rc"] for v, x in res["tcp_7400"].items()}, "voters_see": res["voters_see_m3"]})
    return res


def pre_cut_snapshot():
    r = run(CUT, "docker", "ps", "--no-trunc", "--format", '{{.ID}}|{{.Names}}|{{.Status}}|{{.Label "nca.op"}}|{{.Label "nca.alloc"}}')
    rows = [l.split("|") for l in r["out"].splitlines() if l.strip()]
    inst = [x for x in rows if x[3] == "instance"]
    return {"at": r["at"], "rc": r["rc"], "rows": rows,
            "old_copies": {x[1]: x[0] for x in inst}, "old_instances": {x[4]: x[1] for x in inst},
            "old_slots": sorted(int(x[4].rsplit("/", 1)[1]) for x in inst)}


TL_POLL = None
METHOD = "restart-leader"


def main():
    global OUT, LOGF, TL_POLL, METHOD
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--baseline", type=int, default=12)
    ap.add_argument("--first-change", type=int, default=100, help="earliest start of the first leader change, seconds after the cut")
    ap.add_argument("--gap", type=int, default=10, help="seconds between a settled leader change and the next one")
    ap.add_argument("--post-hold", type=int, default=20, help="seconds the cut is held after the second change has settled")
    ap.add_argument("--heal-delays", type=int, default=3)
    ap.add_argument("--realloc-timeout", type=int, default=300)
    ap.add_argument("--leader-method", choices=["restart-leader", "follower-first"], default="restart-leader",
                    help="how a leader change is made (run 1 used restart-leader, run 2 follower-first)")
    args = ap.parse_args()
    METHOD = args.leader_method
    OUT = os.path.abspath(args.out)
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, "run.log"), "a")
    TL["started"] = time.time()
    TL["args"] = vars(args)
    say("START", {"load": lib.loadavg()})

    delays = {}
    for m in ALL:
        cfg = jparse(live.mx(m, "cat", "/etc/nca/config.json"))
        delays[m] = duration_s(cfg["reschedule_delay"])
    TL["reschedule_delay_s_per_machine"] = delays
    D = max(delays.values())
    assert len(set(delays.values())) == 1, delays
    TL["delay_s"] = D
    say("INSTALLED_RESCHEDULE_DELAY", {"seconds": delays, "hold_s_required": 3 * D})

    st = stable_leader()
    TL["leader_at_start"] = st
    if st == CUT:
        say("LEADER_IS_CUT_MACHINE_RESTARTING_IT", {})
        run(CUT, "systemctl", "restart", "nca", timeout=120)
        st, _ = wait_stable(120)
        TL["leader_after_prep"] = st
    if st in (None, CUT):
        say("PRECONDITION_FAILED", {"leader": st})
        return 3

    poll.install(ALL)
    TL_POLL = poll.Poller(os.path.join(OUT, "samples.jsonl.gz"))
    ev = [watch.start_events(m, OUT) for m in ALL]
    c = lib.cluster("m1")
    TL["event_cursor_before"] = lib.events_after(c, 0)[-1]["id"]
    TL_POLL.start()
    say("WATCHERS_STARTED", {"machines": ALL, "baseline_s": args.baseline})
    time.sleep(args.baseline)

    voters_ips = {v: live.ip_of(v) for v in VOTERS}
    snap = pre_cut_snapshot()
    TL["pre_cut"] = snap
    ready_m3 = len(snap["old_copies"])
    say("PRE_CUT", {"docker_ps_rc": snap["rc"], "instances_on_m3": ready_m3, "names": sorted(snap["old_copies"]), "leader": stable_leader()})
    if snap["rc"] != 0 or ready_m3 < 2:
        say("PRECONDITION_FAILED", {"instances_on_m3": ready_m3})
        return 3
    t_cut = time.time()
    TL["t_cut"] = t_cut
    for v, ip in voters_ips.items():
        run(CUT, "iptables", "-I", "INPUT", "-s", ip, "-j", "DROP")
        run(CUT, "iptables", "-I", "OUTPUT", "-d", ip, "-j", "DROP")
    TL["t_cut_done"] = time.time()
    TL["rules_after_cut"] = run(CUT, "iptables", "-S")["out"].splitlines()
    say("CUT", {"rules": TL["rules_after_cut"], "cut_applied_s": round(TL["t_cut_done"] - t_cut, 2)})
    save_timeline()

    time.sleep(max(0, t_cut + 20 - time.time()))
    TL["proof_start"] = cut_proof("t+20", voters_ips)
    save_timeline()

    # the new copies
    t0 = time.time()
    while time.time() - t0 < args.realloc_timeout and not moved_ready(snap["old_slots"]):
        time.sleep(1)
    TL["t_new_copies_ready"] = time.time() if moved_ready(snap["old_slots"]) else None
    say("NEW_COPIES_READY", {"after_cut_s": round(TL["t_new_copies_ready"] - t_cut, 1) if TL["t_new_copies_ready"] else None})
    if not TL["t_new_copies_ready"]:
        say("PRECONDITION_FAILED", {"new copies not ready within s": args.realloc_timeout})
        TL["precondition_failed"] = "new copies"
    else:
        time.sleep(max(0, t_cut + args.first_change - time.time()))
        rec1 = leader_change(1)
        TL["leader_changes"].append(rec1)
        save_timeline()
        time.sleep(args.gap)
        rec2 = leader_change(2)
        TL["leader_changes"].append(rec2)
        save_timeline()
        TL["t_second_change_settled"] = rec2["settled_at"]
        hold_until = max(t_cut + 3 * D, rec2["settled_at"] + args.post_hold)
        time.sleep(max(0, hold_until - time.time()))
    TL["proof_end"] = cut_proof("end", voters_ips)
    t_lift = time.time()
    TL["t_lift"] = t_lift
    for v, ip in voters_ips.items():
        run(CUT, "iptables", "-D", "INPUT", "-s", ip, "-j", "DROP")
        run(CUT, "iptables", "-D", "OUTPUT", "-d", ip, "-j", "DROP")
    TL["iptables_after_lift"] = run(CUT, "iptables", "-S")["out"]
    TL["t_lift_done"] = time.time()
    TL["held_s"] = round(t_lift - TL["t_cut_done"], 1)
    say("LIFTED", {"held_s": TL["held_s"], "iptables": TL["iptables_after_lift"].splitlines()})
    save_timeline()

    time.sleep(max(0, TL["t_lift_done"] + args.heal_delays * D - time.time()))
    TL["t_heal_end"] = time.time()
    time.sleep(2.5)
    TL_POLL.stop()
    for h in ev:
        watch.stop(h, "docker events")
    TL["leader_final"] = stable_leader()
    try:
        evs = lib.events_after(lib.cluster("m1"), TL["event_cursor_before"])
        with open(os.path.join(OUT, "committed-events.json"), "w") as f:
            json.dump([{"id": e["id"], "type": e.get("type"), "app_id": e.get("app_id"), "machine_id": e.get("machine_id"),
                        "timestamp": e.get("timestamp"), "data": e.get("data")} for e in evs], f, indent=0, default=str)
        TL["committed_event_types"] = {}
        for e in evs:
            TL["committed_event_types"][e.get("type")] = TL["committed_event_types"].get(e.get("type"), 0) + 1
    except Exception as e:  # noqa: BLE001
        TL["committed_events_error"] = f"{type(e).__name__}: {e}"
    TL["ended"] = time.time()
    TL["samples"] = TL_POLL.count
    save_timeline()
    say("ANALYSE", {})
    return analyse.main(OUT)


if __name__ == "__main__":
    sys.exit(main())
