#!/usr/bin/env python3
"""COR-093 on a live cluster: the attempts of a job run are distinct and bounded by ``1 + retries``.

Runs on the host (or a runner) against a cluster made by ``~/nca123/bin/live`` (see run.sh).
The record says "cron", ``CronRun.attempt`` and a simulated cluster with seeds. On 1.2.2 a cron is
``Job(schedule=..., retries=r)`` and a ``CronRun`` is a ``JobRun`` (reading table of the backlog
README); the in-process simulated cluster is replaced by the live cluster, as the brief for these
records decides (three controllers m1, m2, m4 and a worker m3, real containers).

Per seed ``s`` (1..50 by default, ``--seeds`` takes a list) the script draws everything from
``random.Random(s)``: the controller the seed talks to, the order the five runs are started in, the
pause between two starts, and for every attempt of every run what it does. Five jobs are deployed
(manual runs of jobs with a yearly schedule, as in the COR-096 check):

    f0   retries=0, every attempt fails          expected: exactly 1 attempt, run failed
    f1   retries=1, every attempt fails          expected: exactly 2 attempts, run failed
    f3   retries=3, every attempt fails          expected: exactly 4 attempts, run failed
    ok3  retries=3, attempts 1 and 2 fail, 3 succeeds   expected: exactly 3 attempts, run succeeded
    okk  retries=3, attempt k succeeds (k = 1 or 2 by the seed), those before it fail
                                                  expected: exactly k attempts, run succeeded

A failing attempt is one of three kinds: a non-zero exit (a code drawn from 1, 2, 3, 42, 125, 126,
127, 130, 137, 255), a timeout (the program sleeps; the job's ``timeout`` is 6 s), or a failed start
(the command does not exist; the seed makes a whole always-failing job fail to start, with
probability 1/4). The program decides what attempt n does from the container's hostname, which the
product sets to ``<job>.<run>-<n>``; the plan of the seed is a ``case`` on that suffix.

On top of the seeds two jobs with the schedule ``* * * * *`` are deployed once (seed 0 in the
data): their first scheduled firing is judged like the others (retries=1 failing, retries=3
succeeding on attempt 3), and each is removed after its first run has been read.

Evidence for every run, from independent sources:
  * the run as the API gives it (``attempts`` with ``created_at``, ``finished_at``, state, message),
    read through the three controllers and again at the end of the whole check;
  * polls of the run through the seed's controller (every 0.25 s) while it runs: the latest
    ``attempt``, the state and the numbers in ``attempts`` at each poll;
  * the committed ``run.*`` events (``cluster.watch``), carrying the run id and the attempt;
  * Docker's own container events on all four machines (``docker events`` inside each machine):
    containers created, started, dead and destroyed, labelled with run and attempt.

Usage: check.py OUT_DIR [--seeds 1,2,3] [--parallel 6] [--no-sched]
Writes OUT_DIR/results.json.gz, per-run rows in runs.csv, seeds.txt and check.log. Exit status 1
when a required check fails. The admin key is read by live.py and never printed.
"""
import argparse
import csv
import gzip
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import Cluster, Job  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--seeds", default=",".join(str(i) for i in range(1, 51)))
ap.add_argument("--parallel", type=int, default=6)
ap.add_argument("--no-sched", action="store_true")
ARGS = ap.parse_args()
OUT = ARGS.out
os.makedirs(OUT, exist_ok=True)
SEEDS = [int(s) for s in ARGS.seeds.split(",") if s.strip()]
MACHINES = ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m4"]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
EXIT_CODES = [1, 2, 3, 42, 125, 126, 127, 130, 137, 255]
TIMEOUT_S = 6
POLL = 0.25
RUN_DEADLINE = 300.0
T0 = time.monotonic()
LOCK = threading.Lock()
CHECKS = []
RUNS = []            # one record per run judged
FAULTS = []          # harness faults (an exception in a worker)
DEPLOYED = []        # (controller, job id) for the removal at the end


def say(text):
    with LOCK:
        print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def check(name, ok, required=True, **data):
    rec = {"check": name, "ok": bool(ok), "required": required, **data}
    CHECKS.append(rec)
    print("CHECK " + json.dumps(rec, sort_keys=True, default=str), flush=True)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


# ------------------------------------------------------------------------------ plans

def draw_failure(rng, hang_p=0.25):
    """What a failing attempt does: ("exit", code) or ("hang",)."""
    if rng.random() < hang_p:
        return ("hang",)
    return ("exit", rng.choice(EXIT_CODES))


def program(plan):
    """The shell program of a job: ``plan`` is the list of what attempts 1, 2, ... do; attempts
    beyond the plan exit 9 (a variant that runs more attempts than allowed meets them)."""
    arms = []
    for n, step in enumerate(plan, start=1):
        if step[0] == "ok":
            body = "exit 0"
        elif step[0] == "exit":
            body = f"exit {step[1]}"
        else:
            body = "exec sleep 600"
        arms.append(f'*-{n}) {body};;')
    arms.append("*) exit 9;;")
    return 'case "$(hostname)" in ' + " ".join(arms) + " esac"


def make_cases(seed):
    """The five cases of a seed, in the order the seed starts them. Everything from the seed."""
    rng = random.Random(seed)
    ctrl = rng.choice(CONTROLLERS)
    k = rng.choice([1, 2])
    cases = []
    for r in (0, 1, 3):
        if rng.random() < 0.25:
            plan, kind, command = None, "badstart", ["/no/such/binary"]
        else:
            plan = [draw_failure(rng) for _ in range(r + 1)]
            kind, command = "mixed", ["sh", "-c", program(plan)]
        cases.append({"name": f"f{r}", "retries": r, "expect_attempts": r + 1, "expect_state": "failed",
                      "plan": plan if plan is not None else ["start-fails"] * (r + 1), "kind": kind, "command": command})
    plan3 = [draw_failure(rng), draw_failure(rng), ("ok",)]
    cases.append({"name": "ok3", "retries": 3, "expect_attempts": 3, "expect_state": "succeeded", "plan": plan3,
                  "kind": "mixed", "command": ["sh", "-c", program(plan3)]})
    plank = [draw_failure(rng) for _ in range(k - 1)] + [("ok",)]
    cases.append({"name": "okk", "retries": 3, "expect_attempts": k, "expect_state": "succeeded", "plan": plank,
                  "kind": "mixed", "command": ["sh", "-c", program(plank)]})
    rng.shuffle(cases)
    gaps = [round(rng.uniform(0.0, 0.6), 3) for _ in cases]
    return ctrl, cases, gaps


def job_for(seed, case):
    return Job(f"s{seed:02d}-{case['name']}", image=IMAGE, command=case["command"], schedule="0 0 1 1 *",
               retries=case["retries"], timeout=f"{TIMEOUT_S}s", stop_timeout="1s",
               reserved_cpu=0.1, reserved_memory="32Mi")


# ------------------------------------------------------------------------------ recorders

class DockerEvents:
    """``docker events`` inside each machine, to a file per machine."""

    def __init__(self):
        self.procs, self.files = {}, {}

    def start(self):
        for m in MACHINES:
            f = open(os.path.join(OUT, f"events-{m}.raw"), "w")
            self.procs[m] = subprocess.Popen(
                ["docker", "exec", live.container(m), "sh", "-c",
                 "exec timeout 3000 docker events --filter type=container --format '{{json .}}'"],
                stdout=f, stderr=subprocess.DEVNULL)
            self.files[m] = f

    def stop(self):
        for p in self.procs.values():
            p.terminate()
        for p in self.procs.values():
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        for f in self.files.values():
            f.close()

    def by_run(self):
        """{run id: [(time_ms, machine, action, container id, attempt, exit code)]}, oldest first."""
        rows = {}
        for m in MACHINES:
            with open(os.path.join(OUT, f"events-{m}.raw")) as f:
                for line in f:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    alloc = ev.get("Actor", {}).get("Attributes", {}).get("nca.alloc", "")
                    mt = re.search(r"\.(r-[0-9a-f]+)/(\d+)$", alloc)
                    if not mt:
                        continue
                    code = ev["Actor"]["Attributes"].get("exitCode")
                    rows.setdefault(mt.group(1), []).append(
                        (ev["timeNano"] / 1e6, m, ev["Action"].split(":")[0], ev["id"][:12], int(mt.group(2)), code))
        for v in rows.values():
            v.sort()
        return rows


class RunEvents(threading.Thread):
    """The committed ``run.*`` events from ``cluster.watch`` through one controller."""

    def __init__(self, cluster):
        super().__init__(daemon=True)
        self.cluster, self.rows, self.error, self.stop_flag, self.ready = cluster, [], None, False, threading.Event()
        self.watch = None

    def run(self):
        try:
            self.watch = self.cluster.watch(events=["run.*"])
            self.ready.set()
            for e in self.watch:
                self.rows.append((e.cursor, e.type, e.data.get("run_id"), e.data.get("attempt"), e.timestamp.timestamp()))
        except BaseException as exc:  # noqa: BLE001
            if not self.stop_flag:
                self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.ready.set()

    def stop(self):
        self.stop_flag = True
        if self.watch is not None:
            try:
                self.watch.close()
            except Exception:  # noqa: BLE001
                pass

    def by_run(self):
        out = {}
        for cur, typ, run, att, ts in sorted(self.rows):
            out.setdefault(run, []).append((cur, typ, att))
        return out


# ------------------------------------------------------------------------------ one run

def read_run(c, run_id):
    return c.jobs.runs.get(run_id)


def snap(r):
    """What a read of a run holds, for comparing reads and keeping them."""
    return {"attempt": r.attempt, "state": r.state, "trigger": r.trigger, "exit_code": r.exit_code,
            "message": r.message, "finished": r.finished_at.isoformat() if r.finished_at else None,
            "attempts": [dict(a) for a in r.attempts]}


def observed_kind(a):
    msg = (a.get("message") or "")
    if "timed out" in msg:
        return "timeout"
    if msg.startswith("start failed"):
        return "start-failed"
    if msg.startswith("container exited with code"):
        return "exit"
    if a.get("state") == "succeeded":
        return "succeeded"
    return "other: " + msg[:60]


def drive_runs(c, runs, tag):
    """Poll every run of ``runs`` (a list of dicts with ``run``, ``expect_attempts``, ``retries``) through
    ``c`` until each is done, recording at every poll what it showed. A run that lists more than
    ``1 + retries + 1`` attempts is cancelled so that a variant cannot run forever."""
    t_end = time.monotonic() + RUN_DEADLINE
    open_runs = list(runs)
    while open_runs and time.monotonic() < t_end:
        for rec in list(open_runs):
            try:
                r = read_run(c, rec["run"])
            except Exception as exc:  # noqa: BLE001
                rec["poll_errors"].append(f"{type(exc).__name__}: {exc}"[:200])
                continue
            now = time.time()
            nums = [a["attempt"] for a in r.attempts]
            done = r.state in ("failed", "succeeded", "cancelled") and r.finished_at is not None
            rec["polls"].append((round(now, 3), r.attempt, r.state, tuple(nums), done))
            if len(nums) > rec["retries"] + 2 and not done:
                rec["exceeded_at"] = round(now, 3)
                try:
                    c.jobs.runs.cancel(rec["run"])
                    rec["cancelled_by_check"] = True
                except Exception as exc:  # noqa: BLE001
                    rec["poll_errors"].append(f"cancel: {exc}"[:200])
                open_runs.remove(rec)
                continue
            if done:
                rec["done_at"] = round(now, 3)
                open_runs.remove(rec)
        time.sleep(POLL)
    for rec in open_runs:
        rec["deadline_missed"] = True


def judge_run(rec, final, reads, ev_docker, ev_nca):
    """The per-run checks. Everything here was written before the run (see expectations in the note)."""
    n_exp, r_ret = rec["expect_attempts"], rec["retries"]
    atts = final["attempts"]
    nums = [a["attempt"] for a in atts]
    res = {}
    res["count"] = len(atts) == n_exp and final["attempt"] == n_exp
    res["numbers_1_to_n"] = nums == list(range(1, len(atts) + 1)) and len(set(nums)) == len(nums)
    res["states"] = (final["state"] == rec["expect_state"] and all(a["state"] == "failed" for a in atts[:-1])
                     and bool(atts) and atts[-1]["state"] == rec["expect_state"] and final["finished"] is not None
                     and (rec["expect_state"] != "succeeded" or atts[-1].get("exit_code") == 0))
    # intervals: attempt k+1 is created only after attempt k finished; each attempt in order inside itself
    gaps, disjoint = [], True
    for i, a in enumerate(atts):
        c0, s0, f0 = a.get("created_at"), a.get("started_at"), a.get("finished_at")
        if f0 is None or c0 is None or c0 > f0 or (s0 is not None and not (c0 <= s0 <= f0)):
            disjoint = False
        if i + 1 < len(atts):
            nxt = atts[i + 1].get("created_at")
            if f0 is None or nxt is None or nxt < f0:
                disjoint = False
            else:
                gaps.append(nxt - f0)
    res["intervals_disjoint"] = disjoint
    res["min_gap_ms"] = min(gaps) if gaps else None
    # polls: contiguous numbering at every poll, `attempt` = latest, no step back, nothing past n, not done early
    polls = rec["polls"]
    ok_polls, steps_back, skipped, done_early, max_seen = True, 0, 0, 0, 0
    prev_n = 0
    for _, att, state, pnums, done in polls:
        if list(pnums) != list(range(1, len(pnums) + 1)) or att != (pnums[-1] if pnums else att):
            ok_polls = False
        if att < prev_n:
            steps_back += 1
        if att > prev_n + 1 and prev_n:
            skipped += 1
        prev_n = max(prev_n, att)
        max_seen = max(max_seen, len(pnums), att)
        if done and len(pnums) < n_exp:
            done_early += 1
    res["polls_ok"] = ok_polls and steps_back == 0 and max_seen <= n_exp and done_early == 0 and not rec.get("exceeded_at")
    res["poll_info"] = {"n": len(polls), "steps_back": steps_back, "jumps_over_1": skipped,
                        "done_before_last_attempt": done_early, "max_attempts_seen": max_seen}
    # the three controllers hold the same run
    res["reads_equal"] = len(reads) == 3 and all(x == final for x in reads.values())
    # committed run.* events: numbers distinct and rising in commit order, subset of 1..n, one terminal event
    evs = ev_nca or []
    started = [a for _, t, a in evs if t == "run.started"]
    term = [(t, a) for _, t, a in evs if t in ("run.failed", "run.succeeded", "run.cancelled")]
    want_t = "run.failed" if rec["expect_state"] == "failed" else "run.succeeded"
    res["events_ok"] = (started == sorted(set(started)) and all(a is not None and 1 <= a <= n_exp for a in started)
                        and term == [(want_t, n_exp)])
    res["events_info"] = {"started": started, "terminal": term}
    # Docker: one container per attempt number, attempt k+1's container created after attempt k's died
    rows = ev_docker or []
    creates = {}
    dies = {}
    for t, _, action, cid, att, code in rows:
        if action == "create":
            creates.setdefault(att, []).append(t)
        elif action == "die":
            dies.setdefault(att, []).append(t)
    seq_ok = True
    for k in range(1, n_exp):
        if k in dies and k + 1 in creates and min(creates[k + 1]) < max(dies[k]):
            seq_ok = False
    res["docker_ok"] = (sorted(creates) == list(range(1, n_exp + 1)) and all(len(v) == 1 for v in creates.values()) and seq_ok)
    res["docker_info"] = {"creates": {k: len(v) for k, v in sorted(creates.items())}, "dies": {k: len(v) for k, v in sorted(dies.items())},
                          "gap_die_to_next_create_ms": [round(min(creates[k + 1]) - max(dies[k]), 1)
                                                        for k in range(1, n_exp) if k in dies and k + 1 in creates]}
    res["kinds_observed"] = [observed_kind(a) for a in atts]
    res["exit_codes_observed"] = [a.get("exit_code") for a in atts]
    return res


# ------------------------------------------------------------------------------ a seed

def run_cases(seed, c, jobs_cases, gaps, trigger_expect, tag):
    """Start the runs one after the other with the seed's pauses, then poll them all."""
    runs = []
    for (job_id, case), gap in zip(jobs_cases, gaps):
        run = c.jobs.run(job_id)
        rec = {"seed": seed, "case": case["name"], "job": job_id, "run": run.id, "retries": case["retries"],
               "expect_attempts": case["expect_attempts"], "expect_state": case["expect_state"],
               "plan": [list(p) if isinstance(p, tuple) else p for p in case["plan"]], "kind": case["kind"],
               "trigger": run.trigger, "started_at": round(time.time(), 3), "polls": [], "poll_errors": [], "tag": tag}
        runs.append(rec)
        time.sleep(gap)
    drive_runs(c, runs, tag)
    return runs


def finish_runs(runs, clusters):
    time.sleep(1.0)   # the followers have applied the last commit before the three reads
    for rec in runs:
        reads = {}
        for m, cl in clusters.items():
            try:
                reads[m] = snap(read_run(cl, rec["run"]))
            except Exception as exc:  # noqa: BLE001
                reads[m] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        rec["reads"] = reads


def seed_worker(queue, results_lock):
    clusters = {m: cluster_at(m) for m in CONTROLLERS}
    while True:
        with results_lock:
            if not queue:
                return
            seed = queue.pop(0)
        try:
            ctrl, cases, gaps = make_cases(seed)
            c = clusters[ctrl]
            say(f"seed {seed} controller {ctrl} order {[x['name'] for x in cases]}")
            jobs = [(job_for(seed, case), case) for case in cases]
            d = c.deploy(*[j for j, _ in jobs])
            for j, _ in jobs:
                DEPLOYED.append((ctrl, j.id))
            d.wait_ready(timeout="180s")
            runs = run_cases(seed, c, [(j.id, case) for j, case in jobs], gaps, "manual", "seed")
            for rec in runs:
                rec["controller"] = ctrl
                rec["gap_s"] = gaps
            finish_runs(runs, clusters)
            with LOCK:
                RUNS.extend(runs)
            say(f"seed {seed} done: " + ", ".join(f"{r['case']}={len(r['polls'][-1][3]) if r['polls'] else '?'}" for r in runs))
        except BaseException as exc:  # noqa: BLE001
            with LOCK:
                FAULTS.append({"seed": seed, "error": f"{type(exc).__name__}: {exc}"[:300], "trace": traceback.format_exc()[-1500:]})
            say(f"seed {seed} FAULT {type(exc).__name__}: {exc}")


def sched_worker(clusters):
    """Two jobs on ``* * * * *``: the first run of each is judged, then the jobs are removed."""
    try:
        c = clusters["m2"]
        specs = [
            ("sched-f1", {"name": "sf1", "retries": 1, "expect_attempts": 2, "expect_state": "failed",
                          "plan": [("exit", 2), ("exit", 1)]}),
            ("sched-ok3", {"name": "sok3", "retries": 3, "expect_attempts": 3, "expect_state": "succeeded",
                           "plan": [("exit", 3), ("hang",), ("ok",)]}),
        ]
        jobs = []
        for jid, case in specs:
            case["kind"], case["command"] = "mixed", ["sh", "-c", program(case["plan"])]
            jobs.append(Job(jid, image=IMAGE, command=case["command"], schedule="* * * * *", retries=case["retries"],
                            timeout=f"{TIMEOUT_S}s", stop_timeout="1s", reserved_cpu=0.1, reserved_memory="32Mi"))
        for j in jobs:
            DEPLOYED.append(("m2", j.id))
        d = c.deploy(*jobs)
        d.wait_ready(timeout="180s")
        say("scheduled jobs deployed, waiting for the first firing")
        found = {}
        t_end = time.monotonic() + 150
        while time.monotonic() < t_end and len(found) < len(specs):
            for jid, _ in specs:
                if jid in found:
                    continue
                items = c.jobs.runs.list(jid, limit=5)
                first = sorted(items, key=lambda x: x.created_at)
                if first:
                    found[jid] = first[0]
            time.sleep(1.0)
        recs = []
        for jid, case in specs:
            if jid not in found:
                FAULTS.append({"seed": 0, "error": f"no scheduled run of {jid} within 150 s"})
                continue
            run = found[jid]
            rec = {"seed": 0, "case": case["name"], "job": jid, "run": run.id, "retries": case["retries"],
                   "expect_attempts": case["expect_attempts"], "expect_state": case["expect_state"],
                   "plan": [list(p) for p in case["plan"]], "kind": "mixed", "trigger": run.trigger,
                   "started_at": round(time.time(), 3), "polls": [], "poll_errors": [], "tag": "scheduled",
                   "controller": "m2"}
            recs.append(rec)
        drive_runs(c, recs, "scheduled")
        finish_runs(recs, clusters)
        time.sleep(3.0)
        for rec in recs:
            rec["late"] = snap(read_run(c, rec["run"]))
        for jid, _ in specs:
            try:
                c.jobs.remove(jid)
            except Exception as exc:  # noqa: BLE001
                say(f"remove {jid}: {exc}")
        with LOCK:
            RUNS.extend(recs)
        say("scheduled runs done: " + ", ".join(f"{r['job']}:{r['trigger']}" for r in recs))
    except BaseException as exc:  # noqa: BLE001
        with LOCK:
            FAULTS.append({"seed": 0, "error": f"{type(exc).__name__}: {exc}"[:300], "trace": traceback.format_exc()[-1500:]})


# ------------------------------------------------------------------------------ main

def main():
    say("start " + uptime())
    status = live.cli("m1", "cluster", "status")
    leader = status.get("leader_id")
    voters = status.get("voter_ids")
    leader_machine = {f"{int(m[1:]):016x}": m for m in CONTROLLERS}.get(leader, leader)
    say(f"leader {leader_machine} ({leader}), voters {voters}")
    with open(os.path.join(OUT, "seeds.txt"), "w") as f:
        f.write(f"seeds {SEEDS}\nleader {leader_machine}\nparallel {ARGS.parallel}\n")
        for s in SEEDS:
            ctrl, cases, gaps = make_cases(s)
            f.write(f"seed {s} controller {ctrl} order {[(c['name'], c['plan']) for c in cases]} start gaps {gaps}\n")

    dock = DockerEvents()
    dock.start()
    clusters = {m: cluster_at(m) for m in CONTROLLERS}
    nca = RunEvents(clusters["m4"])
    nca.start()
    nca.ready.wait(30)
    time.sleep(1.5)
    say("recorders up (Docker events on 4 machines, run.* events through m4)")

    queue = list(SEEDS)
    qlock = threading.Lock()
    threads = [threading.Thread(target=seed_worker, args=(queue, qlock), daemon=True) for _ in range(min(ARGS.parallel, len(SEEDS)))]
    if not ARGS.no_sched:
        threads.append(threading.Thread(target=sched_worker, args=(clusters,), daemon=True))
    t_run0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    t_run1 = time.time()
    say(f"all seeds done in {t_run1 - t_run0:.1f} s, quiet window before the last read")
    time.sleep(5.0)

    # the last read of every run, through m1: nothing was added after the run ended
    for rec in RUNS:
        try:
            rec["last"] = snap(read_run(clusters["m1"], rec["run"]))
        except Exception as exc:  # noqa: BLE001
            rec["last"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    time.sleep(1.0)
    dock.stop()
    nca.stop()
    ev_docker, ev_nca = dock.by_run(), nca.by_run()

    # ---- judge
    peak = 0
    spans = []
    for rec in RUNS:
        final = rec["reads"].get("m1", {})
        if "error" in final:
            rec["judge"] = {"error": final["error"]}
            continue
        rec["judge"] = judge_run(rec, final, rec["reads"], ev_docker.get(rec["run"]), ev_nca.get(rec["run"]))
        rec["judge"]["last_equal"] = rec.get("last") == final
        rec["judge"]["late_equal"] = ("late" not in rec) or rec["late"] == final
        a = final["attempts"]
        if a:
            spans.append((a[0]["created_at"], a[-1]["finished_at"] or a[-1]["created_at"], rec["run"]))
    edges = sorted([(s, 1) for s, e, _ in spans] + [(e, -1) for s, e, _ in spans])
    cur = 0
    for _, d in edges:
        cur += d
        peak = max(peak, cur)

    def sel(**kw):
        return [r for r in RUNS if all(r.get(k) == v for k, v in kw.items()) and "error" not in r.get("judge", {})]

    def count(rs, key):
        return sum(1 for r in rs if r["judge"].get(key))

    seeded = [r for r in RUNS if r["seed"] != 0]
    check("harness: no worker fault, every run read through 3 controllers",
          not FAULTS and all("error" not in r.get("judge", {}) for r in RUNS), faults=FAULTS, runs=len(RUNS),
          expected_runs=5 * len(SEEDS) + (0 if ARGS.no_sched else 2))
    check("harness: no run missed its deadline, none was cancelled by the check, no poll errors",
          not any(r.get("deadline_missed") or r.get("cancelled_by_check") for r in RUNS),
          missed=[r["run"] for r in RUNS if r.get("deadline_missed")],
          cancelled=[(r["case"], r["seed"]) for r in RUNS if r.get("cancelled_by_check")],
          poll_errors=sum(len(r["poll_errors"]) for r in RUNS))
    for name, label, want in (("f0", "retries=0, always failing", 1), ("f1", "retries=1, always failing", 2),
                              ("f3", "retries=3, always failing", 4)):
        rs = sel(case=name, tag="seed")
        ok = [r for r in rs if r["judge"]["count"] and r["judge"]["states"]]
        hist = {}
        for r in rs:
            n = len(r["reads"]["m1"]["attempts"])
            hist[n] = hist.get(n, 0) + 1
        check(f"{label}: exactly {want} attempt(s), run failed", len(rs) == len(SEEDS) and len(ok) == len(SEEDS),
              runs=len(rs), runs_ok=len(ok), attempts_histogram=hist, retries=int(name[1:]), expected_attempts=want)
    rs = sel(case="ok3", tag="seed")
    ok = [r for r in rs if r["judge"]["count"] and r["judge"]["states"]]
    check("retries=3, succeeding on attempt 3: exactly 3 attempts, run succeeded", len(rs) == len(SEEDS) and len(ok) == len(SEEDS),
          runs=len(rs), runs_ok=len(ok))
    rs = sel(case="okk", tag="seed")
    ok = [r for r in rs if r["judge"]["count"] and r["judge"]["states"]]
    check("retries=3, succeeding on attempt k (1 or 2): exactly k attempts, no attempt k+1", len(rs) == len(SEEDS) and len(ok) == len(SEEDS),
          runs=len(rs), runs_ok=len(ok), k_histogram={k: sum(1 for r in rs if r["expect_attempts"] == k) for k in (1, 2)})
    j = [r for r in RUNS if "error" not in r.get("judge", {})]
    check("attempt numbers 1, 2, 3 ... in order, none used twice (final read, every poll)",
          len(j) == len(RUNS) and count(j, "numbers_1_to_n") == len(j) and count(j, "polls_ok") == len(j),
          runs=len(j), numbering_ok=count(j, "numbers_1_to_n"), polls_ok=count(j, "polls_ok"),
          polls=sum(r["judge"]["poll_info"]["n"] for r in j),
          jumps_over_1_between_polls=sum(r["judge"]["poll_info"]["jumps_over_1"] for r in j),
          steps_back=sum(r["judge"]["poll_info"]["steps_back"] for r in j))
    check("each attempt starts only after the previous one has ended (API intervals disjoint)",
          len(j) == len(RUNS) and count(j, "intervals_disjoint") == len(j),
          runs=len(j), runs_ok=count(j, "intervals_disjoint"),
          min_gap_ms=min([r["judge"]["min_gap_ms"] for r in j if r["judge"]["min_gap_ms"] is not None] or [None]))
    check("Docker: one container per attempt, attempt k+1's created after attempt k's died",
          len(j) == len(RUNS) and count(j, "docker_ok") == len(j), runs=len(j), runs_ok=count(j, "docker_ok"),
          min_die_to_next_create_ms=min([g for r in j for g in r["judge"]["docker_info"]["gap_die_to_next_create_ms"]] or [None]),
          nca_event_error=nca.error)
    check("committed run.* events: attempts rising, one terminal event with the last attempt",
          len(j) == len(RUNS) and count(j, "events_ok") == len(j), runs=len(j), runs_ok=count(j, "events_ok"))
    check("the three controllers hold the same run", len(j) == len(RUNS) and count(j, "reads_equal") == len(j),
          runs=len(j), runs_ok=count(j, "reads_equal"))
    check("nothing changed after the runs ended (reads 5 s and more after the last end)",
          len(j) == len(RUNS) and all(r["judge"]["last_equal"] and r["judge"]["late_equal"] for r in j),
          runs=len(j), runs_ok=sum(1 for r in j if r["judge"]["last_equal"] and r["judge"]["late_equal"]))
    if not ARGS.no_sched:
        sc = [r for r in RUNS if r["tag"] == "scheduled"]
        check("scheduled firing: both first runs judged (trigger schedule, attempts as expected)",
              len(sc) == 2 and all(r["trigger"] != "manual" and r["judge"]["count"] and r["judge"]["states"] and r["judge"]["intervals_disjoint"]
                                   and r["judge"]["docker_ok"] and r["judge"]["events_ok"] for r in sc),
              triggers=[r["trigger"] for r in sc], attempts=[len(r["reads"]["m1"]["attempts"]) for r in sc])
    kinds = {}
    plan_mismatch = 0
    for r in j:
        for a, obs in zip(range(len(r["reads"]["m1"]["attempts"])), r["judge"]["kinds_observed"]):
            key = obs.split(":")[0]
            kinds[key] = kinds.get(key, 0) + 1
    for r in j:
        for step, obs in zip(r["plan"], r["judge"]["kinds_observed"]):
            planned = {"exit": "exit", "hang": "timeout", "ok": "succeeded", "start-fails": "start-failed"}[step[0] if isinstance(step, list) else step]
            if planned != obs:
                plan_mismatch += 1
    exit_codes = sorted({c for r in j for c in r["judge"]["exit_codes_observed"] if c not in (None, 0)})
    check("failure kinds exercised: non-zero exits, timeouts, failed starts", all(kinds.get(k, 0) > 0 for k in ("exit", "timeout", "start-failed")),
          attempts_by_observed_kind=kinds, exit_codes_seen=exit_codes)
    check("planned kind of every attempt equals the observed kind (information)", plan_mismatch == 0, required=False, mismatches=plan_mismatch)
    check("concurrency: runs of different seeds overlapped in time (information)", peak > 1, required=False,
          peak_runs_in_flight=peak, run_span_s=round(t_run1 - t_run0, 1), seeds=len(SEEDS), parallel=ARGS.parallel)

    # ---- raw data
    saved = []
    for rec in RUNS:   # keep the polls only where something changed
        keep, prev = [], None
        for p in rec["polls"]:
            if p[1:] != prev:
                keep.append(p)
            prev = p[1:]
        saved.append({**rec, "polls_total": len(rec["polls"]), "polls": keep})
    with gzip.open(os.path.join(OUT, "results.json.gz"), "wt") as f:
        json.dump({"checks": CHECKS, "runs": saved, "faults": FAULTS, "leader": leader_machine, "seeds": SEEDS}, f, default=str)
    with open(os.path.join(OUT, "runs.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["seed", "controller", "case", "trigger", "retries", "run", "expected_attempts", "attempts", "state",
                    "kinds", "exit_codes", "count_ok", "disjoint_ok", "docker_ok", "events_ok", "polls", "min_gap_ms"])
        for r in RUNS:
            jd, fin = r.get("judge", {}), r["reads"].get("m1", {})
            w.writerow([r["seed"], r.get("controller"), r["case"], r["trigger"], r["retries"], r["run"], r["expect_attempts"],
                        len(fin.get("attempts", [])), fin.get("state"), "|".join(jd.get("kinds_observed", [])),
                        "|".join(str(x) for x in jd.get("exit_codes_observed", [])), jd.get("count"), jd.get("intervals_disjoint"),
                        jd.get("docker_ok"), jd.get("events_ok"), jd.get("poll_info", {}).get("n"), jd.get("min_gap_ms")])
    for m in MACHINES:   # the raw Docker events are large: keep them compressed
        p = os.path.join(OUT, f"events-{m}.raw")
        with open(p, "rb") as src, gzip.open(p + ".gz", "wb") as dst:
            dst.write(src.read())
        os.remove(p)
    bad = [c for c in CHECKS if c["required"] and not c["ok"]]
    say("uptime " + uptime())
    print(f"REQUIRED CHECKS FAILED: {len(bad)} of {sum(1 for c in CHECKS if c['required'])}" if bad else
          f"all {sum(1 for c in CHECKS if c['required'])} required checks passed", flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        try:
            c = cluster_at("m1")
            for _, jid in DEPLOYED:
                try:
                    c.jobs.remove(jid)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
    sys.exit(code)
