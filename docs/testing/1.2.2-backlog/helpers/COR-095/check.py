#!/usr/bin/env python3
"""COR-095 on a live cluster: cancelling a job run ends it, with no further attempt.

Runs on the host against a cluster made by ``~/nca123/bin/live`` (see run.sh). The record says "cron",
``cluster.crons.runs.cancel`` and a simulated cluster with 20 seeds. On 1.2.2 a cron is a ``Job`` and
``cluster.crons.runs.cancel(run_id)`` is ``cluster.jobs.runs.cancel(run_id)`` (reading table of the backlog
README); the in-process simulated cluster is replaced by the live cluster, as the brief for these records decides
(controllers m1, m2 and m4, worker m3, real containers; one more, larger machine m5 joins later, see below).

Per seed ``s`` (1..20 by default, ``--seeds`` takes a list), two cases run side by side on separate job ids. All the
choices come from ``random.Random(s)``: the controller that starts the run, the one that cancels it, the one that is
polled, the start offset (0 to 3 s), the time the pending run waits before it is cancelled (3 to 8 s) and the
controller of the repeated cancel.

  A (running)  ``Job(c95-sNN-r, retries=3, schedule="0 0 1 1 *")`` whose container is
               ``sh -c "trap '' TERM; sleep 600"``: it ignores SIGTERM and sleeps 600 s. Default ``stop_timeout`` (30 s).
               ``cluster.jobs.run``; the run is polled every 0.5 s; 2.0 s after the first poll that shows it running it is
               cancelled with ``cluster.jobs.runs.cancel``. Then it is polled until 105 s after the cancel (the 45 s of the
               record plus "60 s more").
  B (pending)  ``Job(c95-sNN-p, retries=3)`` with ``reserved_cpu=3``, more than every machine of the cluster has (the
               fixture's machines have 2 CPUs, allocatable 1.75; m5 has 8). The run stays pending; after its dwell it is
               cancelled. After every A case has ended and every B run is cancelled, machine m5 (8 CPUs) joins as a
               worker: that is the capacity added. The B runs are watched for 60 s from the moment m5 is active, and
               until the end of the check. A witness run of the same request, not cancelled, must start on m5 (the
               capacity really fits the request).

Evidence from independent sources:
  * the run as the API gives it (state, ``attempt``, ``attempts``), polled through one controller of the seed and read
    through all three controllers at the end;
  * Docker's own container events on every machine (``docker events``: create, kill with its signal, die with its exit
    code, destroy), labelled ``nca.alloc`` with the run and the attempt, one kernel clock for all machines;
  * the container list of the machine (``docker ps -a``) 45 s after the cancel;
  * the committed ``run.*`` events (``cluster.watch``).

Usage: check.py OUT_DIR [--seeds 1,2,3] [--no-capacity]
Exit status 1 when a required check fails. The admin key is read by live.py and never printed.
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
ap.add_argument("--seeds", default=",".join(str(i) for i in range(1, 21)))
ap.add_argument("--no-capacity", action="store_true", help="skip the m5 join (harness shake-out only)")
ARGS = ap.parse_args()
OUT = ARGS.out
os.makedirs(OUT, exist_ok=True)
SEEDS = [int(s) for s in ARGS.seeds.split(",") if s.strip()]
MACHINES = ["m1", "m2", "m3", "m4", "m5"]
CONTROLLERS = ["m1", "m2", "m4"]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
COMMAND = ["sh", "-c", "trap '' TERM; sleep 600"]
BOUND_S = 45.0          # "gone within 45 s"
MORE_S = 60.0           # "stays 1 for 60 s more" / "0 attempts within 60 s"
A_WINDOW_S = BOUND_S + MORE_S
CANCEL_AFTER_RUNNING_S = 2.0
PENDING_CPU = 3.0
POLL = 0.5
T0 = time.monotonic()
LOCK = threading.Lock()
CHECKS = []
A_RECS, B_RECS, EXTRA_RECS = [], [], []
FAULTS = []
DEPLOYED = []
END = threading.Event()
LOAD = []   # (epoch, 1-minute load average)


def say(text):
    with LOCK:
        print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def check(name, ok, required=True, **data):
    rec = {"check": name, "ok": bool(ok), "required": required, **data}
    CHECKS.append(rec)
    print("CHECK " + json.dumps(rec, sort_keys=True, default=str), flush=True)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def load1():
    with open("/proc/loadavg") as f:
        return float(f.read().split()[0])


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


def snap(r):
    """What a read of a run holds, to compare reads."""
    return {"attempt": r.attempt, "state": r.state, "revision": r.revision, "exit_code": r.exit_code, "message": r.message,
            "created": r.created_at.isoformat(), "started": r.started_at.isoformat() if r.started_at else None,
            "finished": r.finished_at.isoformat() if r.finished_at else None, "attempts": [dict(a) for a in r.attempts]}


def machine_name(machine_id):
    return None if not machine_id else "m" + str(int(machine_id, 16))


# ------------------------------------------------------------------------------ recorders

class DockerEvents:
    """``docker events`` inside each machine, to a file per machine. m5 is included when its container exists."""

    def __init__(self):
        self.procs, self.files = {}, {}

    def start(self):
        for m in MACHINES:
            if subprocess.run(["docker", "inspect", live.container(m)], capture_output=True).returncode:
                continue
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
        """{run id: [(time_ms, machine, action, container id, attempt, exit code, signal)]}, oldest first."""
        rows = {}
        for m in self.files:
            with open(os.path.join(OUT, f"events-{m}.raw")) as f:
                for line in f:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    attrs = ev.get("Actor", {}).get("Attributes", {})
                    mt = re.search(r"\.(r-[0-9a-f]+)/(\d+)$", attrs.get("nca.alloc", ""))
                    if not mt:
                        continue
                    rows.setdefault(mt.group(1), []).append(
                        (ev["timeNano"] / 1e6, m, ev["Action"].split(":")[0], ev["id"][:12], int(mt.group(2)),
                         attrs.get("exitCode"), attrs.get("signal")))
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
            out.setdefault(run, []).append((cur, typ, att, ts))
        return out


def load_sampler():
    while not END.is_set():
        LOAD.append((time.time(), load1()))
        END.wait(10)


def load_near(t):
    if not LOAD:
        return None
    return min(LOAD, key=lambda x: abs(x[0] - t))[1]


# ------------------------------------------------------------------------------ plans

def plan(seed):
    rng = random.Random(seed)
    return {"ctrl_run": rng.choice(CONTROLLERS), "ctrl_cancel": rng.choice(CONTROLLERS), "ctrl_poll": rng.choice(CONTROLLERS),
            "offset_s": round(rng.uniform(0.0, 3.0), 3), "dwell_s": round(rng.uniform(3.0, 8.0), 3),
            "ctrl_again": rng.choice(CONTROLLERS)}


def job_a(seed):
    return Job(f"c95-s{seed:02d}-r", image=IMAGE, command=COMMAND, schedule="0 0 1 1 *", retries=3,
               reserved_cpu=0.1, reserved_memory="32Mi")


def job_b(seed):
    return Job(f"c95-s{seed:02d}-p", image=IMAGE, command=COMMAND, schedule="0 0 1 1 *", retries=3,
               reserved_cpu=PENDING_CPU, reserved_memory="32Mi")


def rd(c, run_id, rec):
    try:
        return c.jobs.runs.get(run_id)
    except Exception as exc:  # noqa: BLE001
        rec["poll_errors"].append(f"{type(exc).__name__}: {exc}"[:200])
        return None


def note_poll(rec, r):
    now = time.time()
    rec["polls"].append((round(now, 3), r.attempt, r.state, tuple(a["attempt"] for a in r.attempts),
                         tuple(a["state"] for a in r.attempts), tuple(a.get("started_at") for a in r.attempts),
                         tuple(a.get("machine_id") for a in r.attempts)))
    return now


# ------------------------------------------------------------------------------ case A: running

def case_a(seed, pl, clusters):
    rec = {"seed": seed, "case": "A", "job": f"c95-s{seed:02d}-r", **pl, "polls": [], "poll_errors": [], "errors": []}
    A_RECS.append(rec)
    cr, cc, cp = clusters[pl["ctrl_run"]], clusters[pl["ctrl_cancel"]], clusters[pl["ctrl_poll"]]
    time.sleep(pl["offset_s"])
    d = cr.deploy(job_a(seed))
    DEPLOYED.append(rec["job"])
    d.wait_ready(timeout="180s")
    rec["t_run_call"] = time.time()
    run = cr.jobs.run(rec["job"])
    rec["run"] = run.id
    rec["t_run_answer"] = time.time()
    deadline = time.monotonic() + 180
    t_running = None
    while time.monotonic() < deadline:
        r = rd(cp, run.id, rec)
        if r is not None:
            now = note_poll(rec, r)
            if r.state == "running":
                t_running = now
                rec["running_snapshot"] = snap(r)
                break
            if r.state not in ("pending",):
                rec["errors"].append(f"run left pending for {r.state} before it was seen running")
                break
        time.sleep(POLL)
    if t_running is None:
        rec["errors"].append("never seen running")
        return
    rec["t_running_seen"] = t_running
    time.sleep(max(0.0, t_running + CANCEL_AFTER_RUNNING_S - time.time()))
    rec["load_at_cancel"] = load1()
    rec["t_cancel_call"] = time.time()
    try:
        cc.jobs.runs.cancel(run.id)
    except Exception as exc:  # noqa: BLE001
        rec["errors"].append(f"cancel: {type(exc).__name__}: {exc}"[:200])
    rec["t_cancel_answer"] = time.time()
    t_c = rec["t_cancel_call"]
    snapped = False
    while time.time() < t_c + A_WINDOW_S:
        r = rd(cp, run.id, rec)
        if r is not None:
            note_poll(rec, r)
        if not snapped and time.time() >= t_c + BOUND_S:
            snapped = True
            att = rec["running_snapshot"]["attempts"][0] if rec["running_snapshot"]["attempts"] else {}
            mach = machine_name(att.get("machine_id"))
            rec["snap45_machine"] = mach
            rec["t_snap45"] = time.time()
            try:
                out = live.mx(mach, "docker", "ps", "-a", "--format", '{{.ID}} {{.Label "nca.alloc"}} {{.Status}}', timeout=60)
                rec["snap45_ps"] = [ln for ln in out.splitlines() if run.id in ln]
            except Exception as exc:  # noqa: BLE001
                rec["errors"].append(f"snap45: {type(exc).__name__}: {exc}"[:200])
        time.sleep(POLL)
    rec["t_window_end"] = time.time()
    # reads through the three controllers, then a repeated cancel through another controller, then reads again
    time.sleep(1.0)
    rec["reads"] = {m: snap(rd(cl, run.id, rec)) for m, cl in clusters.items() if rd(cl, run.id, rec) is not None}
    try:
        clusters[pl["ctrl_again"]].jobs.runs.cancel(run.id)
        rec["again_ok"] = True
    except Exception as exc:  # noqa: BLE001
        rec["again_ok"] = False
        rec["errors"].append(f"cancel again: {type(exc).__name__}: {exc}"[:200])
    time.sleep(1.0)
    rec["reads_after_again"] = {m: snap(rd(cl, run.id, rec)) for m, cl in clusters.items() if rd(cl, run.id, rec) is not None}


# ------------------------------------------------------------------------------ case B: pending

def case_b(seed, pl, clusters, cancelled_evt):
    rec = {"seed": seed, "case": "B", "job": f"c95-s{seed:02d}-p", **pl, "polls": [], "poll_errors": [], "errors": []}
    B_RECS.append(rec)
    try:
        cr, cc, cp = clusters[pl["ctrl_run"]], clusters[pl["ctrl_cancel"]], clusters[pl["ctrl_poll"]]
        time.sleep(pl["offset_s"])
        d = cr.deploy(job_b(seed))
        DEPLOYED.append(rec["job"])
        d.wait_ready(timeout="180s")
        rec["t_run_call"] = time.time()
        run = cr.jobs.run(rec["job"])
        rec["run"] = run.id
        t_dwell = time.time() + pl["dwell_s"]
        while time.time() < t_dwell:
            r = rd(cp, run.id, rec)
            if r is not None:
                note_poll(rec, r)
            time.sleep(POLL)
        pre = rd(cp, run.id, rec)
        rec["pre_cancel"] = snap(pre) if pre is not None else None
        rec["t_cancel_call"] = time.time()
        try:
            cc.jobs.runs.cancel(run.id)
        except Exception as exc:  # noqa: BLE001
            rec["errors"].append(f"cancel: {type(exc).__name__}: {exc}"[:200])
        rec["t_cancel_answer"] = time.time()
    except BaseException as exc:  # noqa: BLE001
        rec["errors"].append(f"{type(exc).__name__}: {exc}"[:300])
        FAULTS.append({"seed": seed, "case": "B", "error": f"{type(exc).__name__}: {exc}"[:300], "trace": traceback.format_exc()[-1200:]})
        cancelled_evt.set()
        return
    cancelled_evt.set()
    while not END.is_set():
        r = rd(cp, run.id, rec)
        if r is not None:
            note_poll(rec, r)
        END.wait(1.0)
    time.sleep(1.0)
    rec["reads"] = {m: snap(rd(cl, run.id, rec)) for m, cl in clusters.items() if rd(cl, run.id, rec) is not None}
    try:
        clusters[pl["ctrl_again"]].jobs.runs.cancel(run.id)
    except Exception as exc:  # noqa: BLE001
        rec["errors"].append(f"cancel again: {type(exc).__name__}: {exc}"[:200])
    time.sleep(1.0)
    rec["reads_after_again"] = {m: snap(rd(cl, run.id, rec)) for m, cl in clusters.items() if rd(cl, run.id, rec) is not None}


def a_worker(seed, clusters):
    try:
        case_a(seed, plan(seed), clusters)
        say(f"seed {seed} case A done")
    except BaseException as exc:  # noqa: BLE001
        FAULTS.append({"seed": seed, "case": "A", "error": f"{type(exc).__name__}: {exc}"[:300], "trace": traceback.format_exc()[-1200:]})
        say(f"seed {seed} case A FAULT {type(exc).__name__}: {exc}")


# ------------------------------------------------------------------------------ terminal runs (spec: a terminal run is unchanged)

def terminal_extras(clusters):
    c = clusters["m2"]
    cases = [("c95-t-ok", ["sh", "-c", "exit 0"], "succeeded"), ("c95-t-fail", ["sh", "-c", "exit 1"], "failed")]
    for jid, cmd, want in cases:
        rec = {"job": jid, "want": want, "errors": []}
        EXTRA_RECS.append(rec)
        try:
            d = c.deploy(Job(jid, image=IMAGE, command=cmd, schedule="0 0 1 1 *", retries=0, reserved_cpu=0.1, reserved_memory="32Mi"))
            DEPLOYED.append(jid)
            d.wait_ready(timeout="120s")
            run = c.jobs.run(jid)
            rec["run"] = run.id
            t_end = time.time() + 120
            while time.time() < t_end:
                r = c.jobs.runs.get(run.id)
                if r.state in ("succeeded", "failed", "cancelled"):
                    break
                time.sleep(0.5)
            time.sleep(1.5)
            before = {m: snap(cl.jobs.runs.get(run.id)) for m, cl in clusters.items()}
            rec["t_cancel_call"] = time.time()
            clusters["m4"].jobs.runs.cancel(run.id)
            rec["t_cancel_answer"] = time.time()
            time.sleep(1.5)
            after = {m: snap(cl.jobs.runs.get(run.id)) for m, cl in clusters.items()}
            rec["before"], rec["after"] = before, after
        except BaseException as exc:  # noqa: BLE001
            rec["errors"].append(f"{type(exc).__name__}: {exc}"[:300])


# ------------------------------------------------------------------------------ capacity

def machines_now():
    return live.cli("m1", "machines")["items"]


def add_capacity():
    """m5 joins as a worker. Returns (t_join_call, t_join_done, t_active, allocatable cpu of m5)."""
    env = dict(os.environ)
    t_call = time.time()
    p = subprocess.run(["bash", os.path.join(HERE, "addmachine.sh"), "join"], capture_output=True, text=True, env=env, timeout=300)
    t_done = time.time()
    say(f"m5 join command exit {p.returncode}: {p.stdout.strip()[-120:]} {p.stderr.strip()[-200:]}")
    t_active, cpu = None, None
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            for m in machines_now():
                if m["id"].endswith("5") and int(m["id"], 16) == 5 and m["state"] == "active":
                    cpu = m["resources"]["allocatable"]["cpu"]
                    t_active = time.time()
        except Exception:  # noqa: BLE001
            pass
        if t_active:
            break
        time.sleep(1.0)
    return t_call, t_done, t_active, cpu, p.returncode


# ------------------------------------------------------------------------------ judging

def container_rows(evd, run_id):
    return evd.get(run_id, [])


def judge_a(rec, evd, evn):
    j = {}
    if "t_cancel_call" not in rec or "t_running_seen" not in rec:
        return {"incomplete": True}
    t_c = rec["t_cancel_call"]
    rows = container_rows(evd, rec["run"])
    creates = [r for r in rows if r[2] == "create"]
    destroys = [r for r in rows if r[2] == "destroy"]
    dies = [r for r in rows if r[2] == "die"]
    kills = [(r[6], round((r[0] / 1000 - t_c), 3)) for r in rows if r[2] == "kill"]
    j["containers_created"] = len(creates)
    j["attempts_with_container"] = sorted({r[4] for r in creates})
    j["kills_signal_at_s"] = kills
    j["die_exit_codes"] = [r[5] for r in dies]
    j["die_at_s"] = [round(r[0] / 1000 - t_c, 3) for r in dies]
    j["destroy_at_s"] = [round(r[0] / 1000 - t_c, 3) for r in destroys]
    j["gone_s"] = max(j["destroy_at_s"]) if destroys and len(destroys) >= len(creates) else None
    j["gone_within_45"] = j["gone_s"] is not None and j["gone_s"] <= BOUND_S and len(creates) >= 1
    # the premise: the container ignored SIGTERM and was ended by SIGKILL
    sig15 = [t for s, t in kills if s == "15"]
    sig9 = [t for s, t in kills if s == "9"]
    j["sigterm_at_s"], j["sigkill_at_s"] = (sig15[0] if sig15 else None), (sig9[0] if sig9 else None)
    j["premise_ignored_sigterm"] = bool(dies) and all(x == "137" for x in j["die_exit_codes"]) and min(j["die_at_s"]) >= 25.0
    # independent snapshot of `docker ps -a` 45 s after the cancel
    j["snap45_lines"] = rec.get("snap45_ps")
    j["snap45_gone"] = rec.get("snap45_ps") is not None and rec["snap45_ps"] == []
    j["snap45_delay_s"] = round(rec["t_snap45"] - t_c, 2) if "t_snap45" in rec else None
    # polls
    polls = rec["polls"]
    after = [p for p in polls if p[0] >= t_c]
    first_cancelled = next((p for p in after if p[2] == "cancelled"), None)
    j["first_cancelled_after_cancel_s"] = round(first_cancelled[0] - t_c, 2) if first_cancelled else None
    at45 = next((p for p in after if p[0] >= t_c + BOUND_S), None)
    j["state_at_45"] = at45[2] if at45 else None
    seen_cancelled = False
    back = running_after = 0
    for p in polls:
        if p[2] == "cancelled":
            seen_cancelled = True
        elif seen_cancelled:
            back += 1
            running_after += p[2] == "running"
    j["polls"] = len(polls)
    j["polls_not_cancelled_after_cancelled"] = back
    j["polls_with_running_after_cancelled"] = running_after
    j["max_attempt_in_polls"] = max([p[1] for p in polls] + [max(p[3]) if p[3] else 0 for p in polls])
    j["polls_attempts_always_1"] = all(p[1] == 1 and tuple(p[3]) == (1,) for p in polls)
    j["window_covered_s"] = round(polls[-1][0] - t_c, 1) if polls else None
    # final reads
    fin = rec.get("reads", {})
    j["final_states"] = {m: (v["state"], v["attempt"], len(v["attempts"])) for m, v in fin.items()}
    j["final_cancelled"] = len(fin) == 3 and all(v["state"] == "cancelled" and v["attempt"] == 1 and len(v["attempts"]) == 1
                                                 and v["finished"] is not None for v in fin.values())
    j["final_equal"] = len(fin) == 3 and len({json.dumps(v, sort_keys=True) for v in fin.values()}) == 1
    j["again_unchanged"] = bool(rec.get("again_ok")) and rec.get("reads_after_again") == fin and len(fin) == 3
    # committed events
    evs = evn.get(rec["run"], [])
    j["events"] = [(t, a) for _, t, a, _ in evs]
    j["no_later_attempt_event"] = all(a in (None, 1) for _, t, a, _ in evs if t in ("run.started", "run.failed", "run.succeeded", "run.cancelled"))
    j["no_failed_event"] = not any(t == "run.failed" for _, t, _, _ in evs)
    return j


def judge_b(rec, evd, evn, t_cap_active):
    j = {}
    if "t_cancel_call" not in rec or "pre_cancel" not in rec:
        return {"incomplete": True}
    pre = rec["pre_cancel"] or {}
    j["pre_state"] = pre.get("state")
    j["pre_attempt_started"] = any(a.get("started_at") or a.get("machine_id") or a.get("pod_id") for a in pre.get("attempts", []))
    polls = rec["polls"]
    t_c = rec["t_cancel_call"]
    first_cancelled = next((p for p in polls if p[0] >= t_c and p[2] == "cancelled"), None)
    j["first_cancelled_after_cancel_s"] = round(first_cancelled[0] - t_c, 2) if first_cancelled else None
    seen, back = False, 0
    for p in polls:
        if p[2] == "cancelled":
            seen = True
        elif seen:
            back += 1
    j["polls"] = len(polls)
    j["polls_not_cancelled_after_cancelled"] = back
    j["polls_ever_running"] = sum(1 for p in polls if p[2] == "running")
    j["polls_with_started_attempt"] = sum(1 for p in polls if any(p[5]) or any(p[6]))
    j["max_attempt_in_polls"] = max([p[1] for p in polls] + [max(p[3]) if p[3] else 0 for p in polls] or [0])
    if t_cap_active:
        j["polls_in_60s_window"] = sum(1 for p in polls if t_cap_active <= p[0] <= t_cap_active + MORE_S)
        j["polls_in_window_not_cancelled"] = sum(1 for p in polls if t_cap_active <= p[0] <= t_cap_active + MORE_S and p[2] != "cancelled")
        j["last_poll_after_window_s"] = round(polls[-1][0] - t_cap_active, 1) if polls else None
    rows = container_rows(evd, rec["run"])
    j["docker_events_for_run"] = len(rows)
    j["containers_created"] = sum(1 for r in rows if r[2] == "create")
    evs = evn.get(rec["run"], [])
    j["events"] = [(t, a) for _, t, a, _ in evs]
    j["started_events"] = sum(1 for _, t, _, _ in evs if t == "run.started")
    fin = rec.get("reads", {})
    j["final_states"] = {m: (v["state"], v["attempt"], len(v["attempts"])) for m, v in fin.items()}
    j["final_cancelled_no_attempt"] = len(fin) == 3 and all(
        v["state"] == "cancelled" and v["attempt"] == 1 and len(v["attempts"]) == 1 and v["started"] is None
        and all(a.get("started_at") is None and a.get("machine_id") is None and a.get("pod_id") is None for a in v["attempts"])
        for v in fin.values())
    j["final_equal"] = len(fin) == 3 and len({json.dumps(v, sort_keys=True) for v in fin.values()}) == 1
    j["again_unchanged"] = len(fin) == 3 and rec.get("reads_after_again") == fin
    return j


# ------------------------------------------------------------------------------ main

def main():
    say("start " + uptime())
    status = live.cli("m1", "cluster", "status")
    leader = status.get("leader_id")
    leader_machine = {f"{int(m[1:]):016x}": m for m in CONTROLLERS}.get(leader, leader)
    say(f"leader {leader_machine} ({leader}), voters {status.get('voter_ids')}")
    with open(os.path.join(OUT, "seeds.txt"), "w") as f:
        f.write(f"seeds {SEEDS}\nleader {leader_machine}\ncluster machines {[(m['id'], m['state'], m['resources']['allocatable']['cpu']) for m in machines_now()]}\n")
        for s in SEEDS:
            f.write(f"seed {s} {plan(s)}\n")
    threading.Thread(target=load_sampler, daemon=True).start()
    dock = DockerEvents()
    dock.start()
    clusters = {m: cluster_at(m) for m in CONTROLLERS}
    nca = RunEvents(clusters["m4"])
    nca.start()
    nca.ready.wait(30)
    time.sleep(1.5)
    say(f"recorders up (Docker events on {sorted(dock.files)}, run.* events through m4); load {load1()}")

    # the witness: a run of the same request as case B, never cancelled; it must start once capacity is added
    wit = {"job": "c95-witness", "errors": [], "polls": []}
    try:
        d = clusters["m2"].deploy(Job("c95-witness", image=IMAGE, command=COMMAND, schedule="0 0 1 1 *", retries=0,
                                       reserved_cpu=PENDING_CPU, reserved_memory="32Mi"))
        DEPLOYED.append("c95-witness")
        d.wait_ready(timeout="120s")
        wit["run"] = clusters["m2"].jobs.run("c95-witness").id
    except BaseException as exc:  # noqa: BLE001
        wit["errors"].append(f"{type(exc).__name__}: {exc}"[:300])

    t_start = time.time()
    a_threads, b_threads, b_evts = [], [], {}
    for s in SEEDS:
        a_threads.append(threading.Thread(target=a_worker, args=(s, clusters), daemon=True))
        evt = threading.Event()
        b_evts[s] = evt
        b_threads.append(threading.Thread(target=case_b, args=(s, plan(s), clusters, evt), daemon=True))
    for t in a_threads + b_threads:
        t.start()
    say(f"{len(SEEDS)} seeds started (cases A and B each); load {load1()}")
    # terminal runs (the repeated cancel of a succeeded and a failed run), from the main thread
    terminal_extras(clusters)
    for t in a_threads:
        t.join()
    say(f"all A cases done after {time.time() - t_start:.1f} s; load {load1()}")
    for s, evt in b_evts.items():
        evt.wait(300)
    say("all B runs cancelled")

    t_join_call = t_join_done = t_active = cpu5 = None
    if not ARGS.no_capacity:
        t_join_call, t_join_done, t_active, cpu5, rc = add_capacity()
        say(f"capacity: m5 active at {t_active}, allocatable cpu {cpu5}")
        if t_active:
            # the witness must start; then wait out the 60 s window
            t_w = None
            while time.time() < t_active + MORE_S:
                try:
                    r = clusters["m2"].jobs.runs.get(wit["run"])
                    wit["polls"].append((round(time.time(), 3), r.state, r.attempt, tuple(a.get("machine_id") for a in r.attempts)))
                    if r.state == "running" and t_w is None:
                        t_w = time.time()
                        wit["t_running"] = t_w
                except Exception as exc:  # noqa: BLE001
                    wit["errors"].append(f"{type(exc).__name__}: {exc}"[:200])
                time.sleep(1.0)
            wit["running_after_capacity_s"] = round(wit["t_running"] - t_active, 2) if "t_running" in wit else None
            say("60 s window after capacity over; witness " + str(wit.get("running_after_capacity_s")))
    END.set()
    for t in b_threads:
        t.join()
    say("B threads done")
    # the witness is cancelled so that nothing keeps running
    try:
        if "run" in wit:
            clusters["m2"].jobs.runs.cancel(wit["run"])
    except Exception as exc:  # noqa: BLE001
        wit["errors"].append(f"cancel witness: {exc}"[:200])
    time.sleep(5.0)
    dock.stop()
    nca.stop()
    evd, evn = dock.by_run(), nca.by_run()

    # ---- judge
    for rec in A_RECS:
        rec["judge"] = judge_a(rec, evd, evn)
    for rec in B_RECS:
        rec["judge"] = judge_b(rec, evd, evn, t_active)
    A = [r for r in A_RECS if not r["judge"].get("incomplete")]
    B = [r for r in B_RECS if not r["judge"].get("incomplete")]
    n = len(SEEDS)

    def cnt(rs, f):
        return sum(1 for r in rs if f(r["judge"]))

    check("harness: no worker fault, every seed ran both cases to the end, no poll error",
          not FAULTS and len(A) == n and len(B) == n and not any(r["errors"] for r in A_RECS + B_RECS)
          and not any(r["poll_errors"] for r in A_RECS + B_RECS),
          faults=FAULTS, a_complete=len(A), b_complete=len(B), seeds=n,
          errors=[(r["case"], r["seed"], r["errors"][:2]) for r in A_RECS + B_RECS if r["errors"]][:6],
          poll_errors=sum(len(r["poll_errors"]) for r in A_RECS + B_RECS))
    check("premise A: the container ignored SIGTERM (alive 25 s or more after the cancel, SIGKILL exit code 137)",
          len(A) == n and cnt(A, lambda j: j["premise_ignored_sigterm"]) == n,
          runs=len(A), n_ok=cnt(A, lambda j: j["premise_ignored_sigterm"]),
          sigterm_at_s=[min(x), max(x)] if (x := [r["judge"]["sigterm_at_s"] for r in A if r["judge"]["sigterm_at_s"] is not None]) else None,
          sigkill_at_s=[min(y), max(y)] if (y := [r["judge"]["sigkill_at_s"] for r in A if r["judge"]["sigkill_at_s"] is not None]) else None)
    gone = [r["judge"]["gone_s"] for r in A if r["judge"]["gone_s"] is not None]
    check("A: the container is gone within 45 s of the cancel (Docker destroy event)",
          len(A) == n and cnt(A, lambda j: j["gone_within_45"]) == n,
          runs=len(A), n_ok=cnt(A, lambda j: j["gone_within_45"]), gone_s_min=min(gone) if gone else None,
          gone_s_max=max(gone) if gone else None, gone_s_median=sorted(gone)[len(gone) // 2] if gone else None,
          loads_at_cancel=sorted(round(r.get("load_at_cancel", -1), 2) for r in A)[-3:])
    check("A: `docker ps -a` on the machine 45 s after the cancel lists no container of the run",
          len(A) == n and cnt(A, lambda j: j["snap45_gone"]) == n, runs=len(A), n_ok=cnt(A, lambda j: j["snap45_gone"]),
          delays_s=[min(r["judge"]["snap45_delay_s"] for r in A), max(r["judge"]["snap45_delay_s"] for r in A)] if A else None)
    check("A: the run is `cancelled` (at 45 s, in every later poll, in the final read of all three controllers)",
          len(A) == n and cnt(A, lambda j: j["state_at_45"] == "cancelled" and j["final_cancelled"] and j["final_equal"]) == n,
          runs=len(A), n_ok=cnt(A, lambda j: j["state_at_45"] == "cancelled" and j["final_cancelled"] and j["final_equal"]),
          first_cancelled_after_cancel_s=sorted(r["judge"]["first_cancelled_after_cancel_s"] for r in A if r["judge"]["first_cancelled_after_cancel_s"] is not None)[-3:])
    check("A: the attempt count stays 1 until 105 s after the cancel (polls, final reads, Docker creates one container, no later attempt event)",
          len(A) == n and cnt(A, lambda j: j["polls_attempts_always_1"] and j["containers_created"] == 1 and j["attempts_with_container"] == [1]
                              and j["no_later_attempt_event"] and j["no_failed_event"] and (j["window_covered_s"] or 0) >= A_WINDOW_S - 1.5) == n,
          runs=len(A), n_ok=cnt(A, lambda j: j["polls_attempts_always_1"] and j["containers_created"] == 1 and j["attempts_with_container"] == [1]
                              and j["no_later_attempt_event"] and j["no_failed_event"] and (j["window_covered_s"] or 0) >= A_WINDOW_S - 1.5),
          max_attempt_in_polls=max([r["judge"]["max_attempt_in_polls"] for r in A] or [0]),
          polls=sum(r["judge"]["polls"] for r in A), window_covered_s_min=min([r["judge"]["window_covered_s"] or 0 for r in A] or [0]))
    check("A: `cancelled` is final: no poll shows the run not cancelled after the first `cancelled`",
          len(A) == n and cnt(A, lambda j: j["polls_not_cancelled_after_cancelled"] == 0) == n,
          runs=len(A), n_ok=cnt(A, lambda j: j["polls_not_cancelled_after_cancelled"] == 0),
          polls_running_after_cancelled=sum(r["judge"]["polls_with_running_after_cancelled"] for r in A))
    check("B: the pending run (request of 3 CPUs, more than every machine) was pending, not started, when cancelled, and is `cancelled`",
          len(B) == n and cnt(B, lambda j: j["pre_state"] == "pending" and not j["pre_attempt_started"]
                              and j["first_cancelled_after_cancel_s"] is not None) == n,
          runs=len(B), n_ok=cnt(B, lambda j: j["pre_state"] == "pending" and not j["pre_attempt_started"] and j["first_cancelled_after_cancel_s"] is not None),
          first_cancelled_after_cancel_s_max=max([r["judge"]["first_cancelled_after_cancel_s"] or -1 for r in B] or [0]))
    check("premise B: capacity was added (m5, 8 CPUs, active) and the witness run of the same request started on it",
          t_active is not None and cpu5 is not None and cpu5 >= PENDING_CPU and "running_after_capacity_s" in wit
          and wit.get("running_after_capacity_s") is not None and not wit["errors"],
          m5_allocatable_cpu=cpu5, join_call_s=None if t_join_done is None else round(t_join_done - t_join_call, 1),
          witness_running_after_capacity_s=wit.get("running_after_capacity_s"), witness_errors=wit["errors"])
    check("B: after capacity was added, 0 attempts start within 60 s (and until the end of the check)",
          t_active is not None and len(B) == n and cnt(B, lambda j: j["polls_ever_running"] == 0 and j["polls_with_started_attempt"] == 0
                                                       and j["max_attempt_in_polls"] <= 1 and j["containers_created"] == 0
                                                       and j["docker_events_for_run"] == 0 and j["started_events"] == 0
                                                       and j["polls_in_window_not_cancelled"] == 0 and j["polls_in_60s_window"] >= 40
                                                       and j["final_cancelled_no_attempt"] and j["final_equal"]) == n,
          runs=len(B), n_ok=cnt(B, lambda j: j["polls_ever_running"] == 0 and j["polls_with_started_attempt"] == 0
                              and j["max_attempt_in_polls"] <= 1 and j["containers_created"] == 0 and j["docker_events_for_run"] == 0
                              and j["started_events"] == 0 and j["polls_in_window_not_cancelled"] == 0 and j["polls_in_60s_window"] >= 40
                              and j["final_cancelled_no_attempt"] and j["final_equal"]),
          polls_in_window_min=min([r["judge"].get("polls_in_60s_window", 0) for r in B] or [0]),
          docker_events_for_runs=sum(r["judge"]["docker_events_for_run"] for r in B))
    ex_ok = []
    for e in EXTRA_RECS:
        ex_ok.append(not e["errors"] and e.get("before") is not None and e["before"] == e["after"]
                     and all(v["state"] == e["want"] for v in e["before"].values()) and len({json.dumps(v, sort_keys=True) for v in e["before"].values()}) == 1)
    check("spec: cancelling a run that is already terminal changes nothing (cancelled A and B runs again, a succeeded and a failed run)",
          len(A) == n and len(B) == n and cnt(A, lambda j: j["again_unchanged"]) == n and cnt(B, lambda j: j["again_unchanged"]) == n
          and len(ex_ok) == 2 and all(ex_ok),
          a_ok=cnt(A, lambda j: j["again_unchanged"]), b_ok=cnt(B, lambda j: j["again_unchanged"]), extras=ex_ok,
          extras_errors=[e["errors"] for e in EXTRA_RECS if e["errors"]])
    used = {}
    for r in A_RECS + B_RECS:
        for k in ("ctrl_run", "ctrl_cancel", "ctrl_poll", "ctrl_again"):
            used.setdefault(k, {}).setdefault(r[k], 0)
            used[k][r[k]] += 1
    # concurrency: how many cancelled-A containers were still alive at the same time, and how many cancel calls overlapped in time
    spans = [(r["t_cancel_call"], r["t_cancel_call"] + (r["judge"]["gone_s"] or 0)) for r in A]
    edges = sorted([(s, 1) for s, e in spans] + [(e, -1) for s, e in spans])
    cur = peak = 0
    for _, d in edges:
        cur += d
        peak = max(peak, cur)
    calls = [(r["t_cancel_call"], r["t_cancel_answer"]) for r in A_RECS + B_RECS if "t_cancel_answer" in r]
    ov = 0
    for i, (s1, e1) in enumerate(calls):
        for s2, e2 in calls[i + 1:]:
            if s1 < e2 and s2 < e1:
                ov += 1
    check("concurrency (information): cancelled containers were alive at the same time; cancel requests overlapped",
          peak > 1, required=False, peak_cancelled_containers_alive_together=peak, cancel_call_pairs_overlapping=ov,
          cancel_calls=len(calls), controllers_used=used, leader=leader_machine,
          cancel_call_durations_ms=[round((b - a) * 1000) for a, b in calls][:6])
    check("load (information)", True, required=False, load_start=LOAD[0][1] if LOAD else None, load_max=max(x[1] for x in LOAD) if LOAD else None,
          load_end=LOAD[-1][1] if LOAD else None, samples=len(LOAD))

    # ---- raw data
    def keep_changes(rec):
        out, prev = [], None
        for p in rec["polls"]:
            if p[1:] != prev:
                out.append(p)
            prev = p[1:]
        return {**rec, "polls_total": len(rec["polls"]), "polls": out}

    with gzip.open(os.path.join(OUT, "results.json.gz"), "wt") as f:
        json.dump({"checks": CHECKS, "A": [keep_changes(r) for r in A_RECS], "B": [keep_changes(r) for r in B_RECS],
                   "extras": EXTRA_RECS, "witness": wit, "faults": FAULTS, "leader": leader_machine, "seeds": SEEDS,
                   "capacity": {"t_join_call": t_join_call, "t_join_done": t_join_done, "t_active": t_active, "cpu": cpu5},
                   "load": LOAD}, f, default=str)
    with open(os.path.join(OUT, "runs.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["seed", "case", "ctrl_run", "ctrl_cancel", "ctrl_poll", "run", "t_cancel_call", "cancel_call_ms", "load_at_cancel",
                    "containers", "sigterm_at_s", "sigkill_at_s", "die_exit", "die_at_s", "gone_s", "snap45_gone", "state_at_45",
                    "final_state", "final_attempt", "attempts_listed", "polls", "max_attempt_in_polls"])
        for r in A_RECS:
            j = r["judge"]
            fin = r.get("reads", {}).get("m1", {})
            w.writerow([r["seed"], "A", r["ctrl_run"], r["ctrl_cancel"], r["ctrl_poll"], r.get("run"), r.get("t_cancel_call"),
                        round((r["t_cancel_answer"] - r["t_cancel_call"]) * 1000) if "t_cancel_answer" in r else None, r.get("load_at_cancel"),
                        j.get("containers_created"), j.get("sigterm_at_s"), j.get("sigkill_at_s"), "|".join(map(str, j.get("die_exit_codes", []))),
                        "|".join(map(str, j.get("die_at_s", []))), j.get("gone_s"), j.get("snap45_gone"), j.get("state_at_45"),
                        fin.get("state"), fin.get("attempt"), len(fin.get("attempts", [])), j.get("polls"), j.get("max_attempt_in_polls")])
        for r in B_RECS:
            j = r["judge"]
            fin = r.get("reads", {}).get("m1", {})
            w.writerow([r["seed"], "B", r["ctrl_run"], r["ctrl_cancel"], r["ctrl_poll"], r.get("run"), r.get("t_cancel_call"),
                        round((r["t_cancel_answer"] - r["t_cancel_call"]) * 1000) if "t_cancel_answer" in r else None, None,
                        j.get("containers_created"), None, None, None, None, None, None, None,
                        fin.get("state"), fin.get("attempt"), len(fin.get("attempts", [])), j.get("polls"), j.get("max_attempt_in_polls")])
    for m in dock.files:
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
        END.set()
        try:
            c = cluster_at("m1")
            for jid in DEPLOYED:
                try:
                    c.jobs.remove(jid)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
    sys.exit(code)
