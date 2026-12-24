#!/usr/bin/env python3
"""IDM-011 on a live cluster: a repeated pause or resume loses no occurrence.

Runs on the WSL host against the cluster that up.sh and init.sh made (cron pass every 30 s, pass phase about 7.6 s after every
full minute). The plan, the names and every expectation are in expectations.md, committed before the run.

Usage: check.py OUT_DIR    (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; NCA_BIN only for the record)
Writes OUT_DIR/results.json, prints one CHECK line per judged fact, exit status 1 when a required check fails.
The admin key is read by live.py and never printed.
"""
import json
import os
import random
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import Cluster, Job  # noqa: E402

OUT = sys.argv[1]
CONTROLLERS = ["m1", "m2", "m4"]
REG = f"{live.SUBNET}.29:5000"
IMG = f"{REG}/live/busybox:stable"
SEEDS = list(range(1, 31))
WAVE = 10
SPACING = 180          # seconds between the waves' target occurrences
A_LEAD = 280           # the A jobs are deployed this long before T (second 20 of a minute)
B_LEAD = 122           # the B jobs are deployed this long before T; their first occurrence is T - 120
SLEEP_S = 150
PHASE_LO, PHASE_HI = 7.0, 8.5
LATE_S = 10.0
RESULTS = {"checks": [], "timeline": [], "seeds": {}, "probe": {}}
T0 = time.monotonic()
LOCK = threading.Lock()
KEY = None
TL = threading.local()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def jdefault(v):
    return str(v)


def save():
    with LOCK, open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=jdefault)


def check(name, ok, required=True, **data):
    with LOCK:
        RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
        print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=jdefault), flush=True)


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def note(name, **data):
    with LOCK:
        RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": loadavg(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:400]}")


def client(m):
    if not hasattr(TL, "c"):
        TL.c = {}
    if m not in TL.c:
        TL.c[m] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="20s")
    return TL.c[m]


def sleep_until(t):
    d = t - time.time()
    if d > 0:
        time.sleep(d)


def ts(dt):
    return None if dt is None else dt.timestamp()


def job_view(m, jid):
    j = client(m).jobs.get(jid)
    return {"paused": j.paused, "version": j.version, "incarnation": j.incarnation, "decl": j.to_dict()}


def views(jid):
    return {m: job_view(m, jid) for m in CONTROLLERS}


def run_row(r):
    return {"id": r.id, "scheduled_at": ts(r.scheduled_at), "created_at": ts(r.created_at), "started_at": ts(r.started_at),
            "finished_at": ts(r.finished_at), "state": r.state, "trigger": r.trigger, "attempt": r.attempt, "exit_code": r.exit_code}


def runs_of(m, jid):
    return [run_row(r) for r in client(m).jobs.runs.list(jid)]


def timed(fn, *args):
    """Call fn, return (sent, answered, error text or None)."""
    t0 = time.time()
    try:
        fn(*args)
        err = None
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {str(e)[:200]}"
    return t0, time.time(), err


def sh(*cmd, timeout=60):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def leader_lines():
    out = {}
    for m in CONTROLLERS:
        rc, so, se = sh("docker", "exec", live.container(m), "journalctl", "-u", "nca", "-o", "short-unix", "--no-pager")
        out[m] = [ln.split(" ")[0] for ln in so.splitlines() if "became leader" in ln]
    return out


# ------------------------------------------------------------------------------ plans (every draw is fixed by the seed)

def plan_a(seed, T):
    r = random.Random(f"IDM-011/A/{seed}")
    p1, p2 = r.sample(CONTROLLERS, 2)
    r1, r2 = r.sample(CONTROLLERS, 2)
    dep = r.choice(CONTROLLERS)
    g1 = r.uniform(0, 120)
    j2 = r.uniform(0, 0.4)
    while True:
        g2 = r.uniform(5, 120)
        R1 = T + 5 + j2 - g2
        d = R1 % 60
        if min(d, 60 - d) >= 3:
            break
    return {"seed": seed, "T": T, "deploy_via": dep, "pause1_via": p1, "pause2_via": p2, "resume1_via": r1, "resume2_via": r2,
            "g1": g1, "g2": g2, "j2": j2, "R1": R1, "R2": T + 5 + j2, "reader": r.choice(CONTROLLERS)}


def plan_b(seed, T):
    r = random.Random(f"IDM-011/B/{seed}")
    b1, b2 = r.sample(CONTROLLERS, 2)
    return {"seed": seed, "T": T, "TB": T - 120, "deploy_via": r.choice(CONTROLLERS), "pause1_via": b1, "pause2_via": b2,
            "r1": r.uniform(3, 10), "gB": r.uniform(0, 120), "reader": r.choice(CONTROLLERS)}


def job_a(jid):
    return Job(jid, image=IMG, command=["sh", "-c", "echo tick"], reserved_cpu=0.1, reserved_memory="32Mi", schedule="1m", timeout="5m")


def job_b(jid):
    return Job(jid, image=IMG, command=["sh", "-c", f"sleep {SLEEP_S}"], reserved_cpu=0.1, reserved_memory="32Mi", schedule="1m", timeout="10m")


def remove_job(jid, via):
    for _ in range(40):
        try:
            client(via).jobs.remove(jid)
            return None
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:160]}"
            time.sleep(1.5)
    return err


# ------------------------------------------------------------------------------ part A

def part_a(seed, plan):
    S = RESULTS["seeds"][str(seed)]["A"] = {"plan": plan}
    T = plan["T"]
    jid = f"idm011-a{seed:02d}"
    S["job"] = jid
    tag = f"seed {seed} A"
    try:
        sleep_until(T - A_LEAD)
        t0 = time.time()
        d = client(plan["deploy_via"]).deploy(job_a(jid))
        S["deploy"] = {"via": plan["deploy_via"], "sent": t0, "answered": time.time(), "action": d.action}
        # pause 1, at once
        s, a, e = timed(client(plan["pause1_via"]).jobs.pause, jid)
        S["pause1"] = {"via": plan["pause1_via"], "sent": s, "answered": a, "error": e}
        v = views(jid)
        S["after_pause1"] = {m: x["paused"] for m, x in v.items()}
        runs0 = runs_of(plan["reader"], jid)
        check(f"{tag}: pause 1 answers success and every controller reads paused true", e is None and all(x["paused"] is True for x in v.values()),
              seed=seed, via=plan["pause1_via"], error=e, paused=S["after_pause1"], runs=len(runs0))
        # pause 2 on a paused job, through another controller, g1 seconds later
        sleep_until(a + plan["g1"])
        before = job_view(plan["reader"], jid)
        s, a2, e = timed(client(plan["pause2_via"]).jobs.pause, jid)
        after = job_view(plan["reader"], jid)
        runs1 = runs_of(plan["reader"], jid)
        S["pause2"] = {"via": plan["pause2_via"], "sent": s, "answered": a2, "error": e, "gap_after_pause1": s - a}
        check(f"{tag}: pause 2 through another controller answers success, changes nothing and the run list stays empty",
              e is None and before == after and after["paused"] is True and plan["pause1_via"] != plan["pause2_via"] and not runs1,
              seed=seed, gap_s=round(s - a, 2), via=plan["pause2_via"], error=e, version_before=before["version"], version_after=after["version"], runs=len(runs1))
        # stay paused until the first resume
        sleep_until(plan["R1"] - 1.0)
        runs2 = runs_of(plan["reader"], jid)
        check(f"{tag}: no occurrence is recorded or skipped while paused (run list empty just before resume 1)", not runs2, seed=seed, runs=len(runs2),
              paused_for_s=round(plan["R1"] - a, 1))
        sleep_until(plan["R1"])
        s, a3, e = timed(client(plan["resume1_via"]).jobs.resume, jid)
        v = views(jid)
        S["resume1"] = {"via": plan["resume1_via"], "sent": s, "answered": a3, "error": e, "views": {m: x["paused"] for m, x in v.items()}}
        check(f"{tag}: resume 1 answers success and every controller reads paused false",
              e is None and all(x["paused"] is False for x in v.values()),
              seed=seed, via=plan["resume1_via"], error=e, before_T_s=round(T - s, 2), paused=S["resume1"]["views"],
              version_before=after["version"], version_after=v[plan["reader"]]["version"])
        # resume 2: 5 s after the occurrence T fell due, before the cron pass records it
        sleep_until(plan["R2"] - 1.0)
        runs_pre = runs_of(plan["reader"], jid)
        before = job_view(plan["reader"], jid)
        sleep_until(plan["R2"])
        s, a4, e = timed(client(plan["resume2_via"]).jobs.resume, jid)
        after = job_view(plan["reader"], jid)
        S["resume2"] = {"via": plan["resume2_via"], "sent": s, "answered": a4, "error": e, "after_T_sent_s": s - T, "after_T_answered_s": a4 - T,
                        "runs_before": [r["scheduled_at"] for r in runs_pre]}
        check(f"{tag}: resume 2 (different controller) is sent 5.0 to 5.4 s after T, answers success and changes nothing",
              e is None and before == after and after["paused"] is False and plan["resume1_via"] != plan["resume2_via"] and 5.0 <= s - T <= 5.9,
              seed=seed, via=plan["resume2_via"], error=e, sent_after_T_s=round(s - T, 3), answered_after_T_s=round(a4 - T, 3),
              version_before=before["version"], version_after=after["version"])
        # read the list when the occurrence has been recorded and its run has finished
        sleep_until(T + 45)
        runs = runs_of(plan["reader"], jid)
        S["runs_final"] = runs
        S["final_via"] = plan["reader"]
        at_T = [r for r in runs if r["scheduled_at"] == float(T)]
        prev = [r for r in runs if r["scheduled_at"] == float(T - 60)]
        others = [r for r in runs if r["scheduled_at"] not in (float(T), float(T - 60))]
        expect_prev = S["resume1"]["answered"] < T - 60
        created_T = at_T[0]["created_at"] if len(at_T) == 1 else None
        check(f"{tag}: the occurrence T appears exactly once in runs.list, scheduled_at T, trigger schedule",
              len(at_T) == 1 and at_T[0]["trigger"] == "schedule", seed=seed, T=T, found=len(at_T), run=at_T[:1])
        check(f"{tag}: non-vacuous: resume 2 was answered before the occurrence T was recorded, and the record is within {LATE_S} s of T",
              created_T is not None and a4 < created_T <= T + LATE_S and s >= T + 5.0,
              seed=seed, resume2_answered_after_T_s=round(a4 - T, 3), recorded_after_T_s=None if created_T is None else round(created_T - T, 3),
              margin_s=None if created_T is None else round(created_T - a4, 3))
        check(f"{tag}: the run of T completes (succeeded, exit 0)", len(at_T) == 1 and at_T[0]["state"] == "succeeded" and at_T[0]["exit_code"] == 0,
              seed=seed, state=[r["state"] for r in at_T], exit=[r["exit_code"] for r in at_T])
        check(f"{tag}: no other run than the occurrences after resume 1 (T-60 only if resume 1 was before it), none skipped, none while paused",
              not others and len(prev) == (1 if expect_prev else 0) and all(r["state"] == "succeeded" for r in prev)
              and all(r["created_at"] >= S["resume1"]["answered"] for r in runs) and all(r["state"] != "skipped" for r in runs),
              seed=seed, expect_prev=expect_prev, runs=[(r["scheduled_at"], r["state"], r["created_at"]) for r in runs])
        err = remove_job(jid, plan["reader"])
        S["removed"] = err is None
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        S["error"] = f"{type(e).__name__}: {e}"
        check(f"{tag}: ran to its end", False, seed=seed, error=S["error"])


# ------------------------------------------------------------------------------ part B

def part_b(seed, plan):
    S = RESULTS["seeds"][str(seed)]["B"] = {"plan": plan}
    T, TB = plan["T"], plan["TB"]
    jid = f"idm011-b{seed:02d}"
    S["job"] = jid
    tag = f"seed {seed} B"
    rd = plan["reader"]
    try:
        sleep_until(T - B_LEAD)
        t0 = time.time()
        d = client(plan["deploy_via"]).deploy(job_b(jid))
        S["deploy"] = {"via": plan["deploy_via"], "sent": t0, "answered": time.time(), "action": d.action}
        # wait for the run of TB to run
        seen = None
        deadline = TB + 75
        while time.time() < deadline:
            rs = runs_of(rd, jid)
            if any(r["state"] == "running" for r in rs):
                seen = time.time()
                break
            time.sleep(0.5)
        runs = runs_of(rd, jid)
        S["seen_running"] = seen
        check(f"{tag}: the run of the first occurrence is seen running", seen is not None and len(runs) == 1 and runs[0]["scheduled_at"] == float(TB),
              seed=seed, seen_after_TB_s=None if seen is None else round(seen - TB, 2), runs=runs)
        if seen is None:
            return
        sleep_until(seen + plan["r1"])
        s, a, e = timed(client(plan["pause1_via"]).jobs.pause, jid)
        v = views(jid)
        S["pause1"] = {"via": plan["pause1_via"], "sent": s, "answered": a, "error": e}
        check(f"{tag}: pause 1 answers success with the run in progress, every controller reads paused true",
              e is None and all(x["paused"] is True for x in v.values()), seed=seed, via=plan["pause1_via"], error=e, paused={m: x["paused"] for m, x in v.items()})
        sleep_until(a + plan["gB"])
        r_before = runs_of(rd, jid)
        jv_before = job_view(rd, jid)
        s, a2, e = timed(client(plan["pause2_via"]).jobs.pause, jid)
        r_at = runs_of(rd, jid)
        jv_after = job_view(rd, jid)
        time.sleep(1.5)
        r_later = runs_of(rd, jid)
        S["pause2"] = {"via": plan["pause2_via"], "sent": s, "answered": a2, "error": e, "gap_after_pause1": s - a,
                       "run_before": r_before, "run_at": r_at, "run_later": r_later}
        states = [x[0]["state"] if len(x) == 1 else None for x in (r_before, r_at, r_later)]
        attempts = [x[0]["attempt"] if len(x) == 1 else None for x in (r_before, r_at, r_later)]
        check(f"{tag}: pause 2 (different controller) answers success, changes nothing, and the run is running before, at and 1.5 s after it",
              e is None and jv_before == jv_after and jv_after["paused"] is True and plan["pause1_via"] != plan["pause2_via"]
              and states == ["running"] * 3 and attempts == [1] * 3,
              seed=seed, gap_s=round(s - a, 2), via=plan["pause2_via"], error=e, states=states, attempts=attempts,
              version_before=jv_before["version"], version_after=jv_after["version"])
        # the run ends
        end_by = time.time() + SLEEP_S + 60
        final = None
        while time.time() < end_by:
            rs = runs_of(rd, jid)
            if len(rs) == 1 and rs[0]["state"] not in ("pending", "running"):
                final = rs
                break
            time.sleep(1.0)
        final = final or runs_of(rd, jid)
        S["runs_final"] = final
        r = final[0] if len(final) == 1 else {}
        dur = (r.get("finished_at") or 0) - (r.get("started_at") or 0) if r else None
        check(f"{tag}: the run in progress when pause 2 landed ends succeeded (exit 0, 1 attempt, ran at least 148 s), and pause 2 landed before it ended",
              bool(r) and r["state"] == "succeeded" and r["exit_code"] == 0 and r["attempt"] == 1 and dur is not None and dur >= 148.0 and a2 < r["finished_at"],
              seed=seed, run=r, duration_s=None if dur is None else round(dur, 1), pause2_answered_before_end_s=None if not r else round(r["finished_at"] - a2, 1))
        check(f"{tag}: runs.list holds exactly that one run (no occurrence while paused)", len(final) == 1, seed=seed, runs=len(final))
        err = remove_job(jid, rd)
        S["removed"] = err is None
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        S["error"] = f"{type(e).__name__}: {e}"
        check(f"{tag}: ran to its end", False, seed=seed, error=S["error"])


# ------------------------------------------------------------------------------ main

def main():
    global KEY
    os.makedirs(OUT, exist_ok=True)
    KEY = live.api_key()
    c = client("m1")
    st = c.status()
    leader_before = leader_lines()
    now = time.time()
    T_first = (int((now + 420) // 60) + 1) * 60
    waves = [T_first + SPACING * w for w in range(len(SEEDS) // WAVE)]
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "load_start": open("/proc/loadavg").read().strip(),
                       "start_wall": now, "leader_id": st.leader_id, "voters": st.voter_ids, "waves": waves, "image": IMG,
                       "leader_became_leader_lines_before": leader_before}
    note("cluster", leader=st.leader_id, voters=st.voter_ids, revision=st.revision, waves=waves)
    print(f"seeds {SEEDS[0]}..{SEEDS[-1]}; waves at {waves}", flush=True)
    # the probe job (never paused): its runs give the pass phase of every minute
    t0 = time.time()
    d = c.deploy(Job("idm011-probe", image=IMG, command=["sh", "-c", "true"], reserved_cpu=0.1, reserved_memory="32Mi", schedule="1m", timeout="5m"))
    note("probe deployed", action=d.action, at=t0)
    plansA, plansB = {}, {}
    for i, seed in enumerate(SEEDS):
        T = waves[i // WAVE]
        plansA[seed], plansB[seed] = plan_a(seed, T), plan_b(seed, T)
        RESULTS["seeds"][str(seed)] = {"wave": i // WAVE, "T": T}
    threads = []
    for seed in SEEDS:
        threads.append(threading.Thread(target=part_a, args=(seed, plansA[seed]), name=f"A{seed}"))
        threads.append(threading.Thread(target=part_b, args=(seed, plansB[seed]), name=f"B{seed}"))
    # gate: the pass phase measured on the probe before the first seed starts
    sleep_until(waves[0] - A_LEAD - 5)
    pr = [run_row(r) for r in c.jobs.runs.list("idm011-probe")]
    phase = [round(r["created_at"] - r["scheduled_at"], 3) for r in pr]
    RESULTS["probe"]["before"] = pr
    note("probe phase before the seeds", phases=phase)
    ok = len(phase) >= 2 and all(PHASE_LO <= p <= PHASE_HI for p in phase) and max(phase) - min(phase) < 1.0
    check("S1: pass phase from the probe before the first seed: every minute inside 7.0 to 8.5 s, spread under 1.0 s", ok, phases=phase)
    if not ok:
        print("GATE: phase not as planned, no seed started", flush=True)
        save()
        sys.exit(3)
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # probe: the phase of every minute during the run
    sleep_until(waves[-1] + 80)
    pr = [run_row(r) for r in c.jobs.runs.list("idm011-probe")]
    RESULTS["probe"]["after"] = pr
    phase_all = [round(r["created_at"] - r["scheduled_at"], 3) for r in pr]
    wave_phase = []
    for T in waves:
        m = [r for r in pr if r["scheduled_at"] == float(T)]
        wave_phase.append(round(m[0]["created_at"] - T, 3) if m else None)
    check("S1: pass phase from the probe at every minute of the run (7.0 to 8.5 s, spread under 1.0 s) and at each wave's T",
          all(PHASE_LO <= p <= PHASE_HI for p in phase_all) and max(phase_all) - min(phase_all) < 1.0 and all(w is not None and PHASE_LO <= w <= PHASE_HI for w in wave_phase),
          n=len(phase_all), min=min(phase_all), max=max(phase_all), at_waves=wave_phase)
    remove_job("idm011-probe", "m1")
    st2 = client("m1").status()
    leader_after = leader_lines()
    RESULTS["meta"]["leader_became_leader_lines_after"] = leader_after
    RESULTS["meta"]["leader_id_after"] = st2.leader_id
    RESULTS["meta"]["load_end"] = open("/proc/loadavg").read().strip()
    check("S2: the leader and its term did not change during the check",
          st.leader_id == st2.leader_id and {m: len(v) for m, v in leader_before.items()} == {m: len(v) for m, v in leader_after.items()},
          leader_before=st.leader_id, leader_after=st2.leader_id, became_leader_before={m: len(v) for m, v in leader_before.items()},
          became_leader_after={m: len(v) for m, v in leader_after.items()})
    save()
    bad = [x for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    good = [x for x in RESULTS["checks"] if x["required"] and x["ok"]]
    print(f"required checks: {len(good)} held, {len(bad)} failed", flush=True)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
