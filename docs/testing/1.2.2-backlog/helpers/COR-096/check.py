#!/usr/bin/env python3
"""COR-096 on a live cluster: the output of a job run stays readable after its container is gone.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). The record says
"cron" and ``crons.runs.logs``; on 1.2.2 that is ``Job(schedule=...)`` and ``cluster.jobs.runs.logs``
(``nca job run logs``), see the reading table of the backlog README.

The job ``lg`` is a scheduled job (a yearly schedule, so it never fires during the check) with
``retries=1``, started by hand with ``cluster.jobs.run``. ``attempt.sh`` is its program: attempt 1
writes 2,000 numbered lines to stdout and 10 to stderr with prefix A (``A out 0001``, ``A err 01``)
and exits 1; attempt 2 writes the same with prefix B and exits 0. The lines are paced (10 lines per
50 ms) so that attempt 2 runs about 10 s and a stream opened at its start sees it run. The program
learns its attempt from the container's hostname, which the product sets to ``<job>.<run>-<attempt>``.

What the script does, in order:
  * records Docker's container events on the four machines (``docker events`` inside each machine);
  * starts the run, and while attempt 1 is the latest attempt reads its output through m1 (once its
    2,010 lines are there and it still runs, and then again and again until attempt 2 is placed);
  * as soon as the run lists attempt 2 as placed on a machine, opens ``logs(follow=True)`` through m1;
  * waits for the run to end and for every container of the run to be gone from every machine
    (``docker ps -a`` on all four, and ``docker inspect`` of both container ids);
  * reads the run's logs through m1, m2 and m4 with the SDK and with ``nca job run logs --json`` run on
    each of those machines, and compares each read with the exact 2,010 lines of attempt 2.

Usage: check.py OUT_DIR       (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Writes OUT_DIR/results.json and prints one CHECK line per judged fact. Exit status 1 when a required
check fails. The admin key is read by live.py and never printed.
"""
import base64
import csv
import gzip
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import Cluster, Job  # noqa: E402

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
MACHINES = ["m1", "m2", "m3", "m4"]
READ_THROUGH = ["m1", "m2", "m4"]  # the controllers: the endpoints that serve the admin API
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
JOB = "lg"
OUT_LINES, ERR_LINES = 2000, 10
# When the follow stream is opened: "placed" = as soon as the run lists attempt 2 on a machine, which
# is before the container exists (the default, as in the first run of this check; on a daemon with
# the fix of PR #244 the follow waits for the container); "running" = only once the run lists attempt 2
# as started (a later opening, kept for a diagnosis; not used in the second attempt).
OPEN_AT = os.environ.get("OPEN_FOLLOW_AT", "placed")
RESULTS = {"checks": [], "timeline": [], "reads": {}}
T0 = time.monotonic()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=str)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str), flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 2), "unix": round(time.time(), 3), "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:300]}")


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


# ---------------------------------------------------------------- what is expected, what was read

def expected(prefix):
    """The lines of one attempt in the order its program wrote them: (stream, message)."""
    seq = []
    for k in range(1, OUT_LINES + 1):
        seq.append(("stdout", f"{prefix} out {k:04d}"))
        if k % 200 == 0:
            seq.append(("stderr", f"{prefix} err {k // 200:02d}"))
    return seq


def judge(records, prefix, attempt):
    """``records``: list of (stream, message, attempt). Judged per stream, as the record asks; the
    interleaving of the two streams is only reported."""
    want = expected(prefix)
    out = [m for s, m, _ in records if s == "stdout"]
    err = [m for s, m, _ in records if s == "stderr"]
    want_out = [m for s, m in want if s == "stdout"]
    want_err = [m for s, m in want if s == "stderr"]
    foreign = [m for _, m, _ in records if not m.startswith(prefix + " ")]
    attempts = sorted({a for _, _, a in records if a is not None})
    err_at = [i for i, (s, _, _) in enumerate(records) if s == "stderr"]
    want_err_at = [i for i, (s, _) in enumerate(want) if s == "stderr"]
    first_bad = next((i for i, (a, b) in enumerate(zip(out, want_out)) if a != b), None)
    ok = (len(records) == OUT_LINES + ERR_LINES and out == want_out and err == want_err
          and not foreign and attempts == [attempt])
    return {"ok": ok, "n": len(records), "stdout": len(out), "stderr": len(err),
            "stdout_in_order": out == want_out, "stderr_in_order": err == want_err,
            "foreign_lines": len(foreign), "foreign_sample": foreign[:3], "attempts": attempts,
            "first_stdout_mismatch": first_bad,
            "interleave_as_written": [(s, m) for s, m, _ in records] == want,
            "stderr_positions": err_at, "stderr_positions_as_written": want_err_at}


def sdk_records(logs):
    return [(l.stream, l.message, l.attempt) for l in logs]


def sdk_read(cluster, run_id, **kw):
    with cluster.jobs.runs.logs(run_id, **kw) as stream:
        return list(stream)


def cli_read(m, run_id):
    """``nca --json job run logs RUN`` on machine m: the API's NDJSON, one record per line."""
    text = live.mx(m, "nca", "--json", "job", "run", "logs", run_id, timeout=120)
    recs = [json.loads(line) for line in text.splitlines() if line.strip()]
    return recs, text


# ---------------------------------------------------------------- Docker's own events

class Events:
    def __init__(self):
        self.procs, self.files = {}, {}

    def start(self):
        for m in MACHINES:
            path = os.path.join(OUT, f"events-{m}.raw")
            f = open(path, "w")
            p = subprocess.Popen(
                ["docker", "exec", live.container(m), "sh", "-c",
                 "exec timeout 1500 docker events --filter type=container --format '{{json .}}'"],
                stdout=f, stderr=subprocess.DEVNULL)
            self.procs[m], self.files[m] = p, f

    def stop(self):
        for m, p in self.procs.items():
            p.terminate()
        for p in self.procs.values():
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        for f in self.files.values():
            f.close()

    def of_run(self, run_id):
        """The events of the containers of this run, oldest first:
        (time_ns, machine, action, container id, attempt, exit code or None)."""
        rows = []
        for m in MACHINES:
            with open(os.path.join(OUT, f"events-{m}.raw")) as f:
                for line in f:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    attrs = ev.get("Actor", {}).get("Attributes", {})
                    alloc = attrs.get("nca.alloc", "")
                    if run_id not in alloc:
                        continue
                    n = re.search(r"(\d+)$", alloc)
                    rows.append((int(ev["timeNano"]), m, ev["Action"].split(":")[0], ev["id"],
                                 int(n.group(1)) if n else None, attrs.get("exitCode"), alloc))
        rows.sort()
        return rows


def ps_all(run_id):
    """``docker ps -a`` of every machine: (lines mentioning the run, full text per machine)."""
    mine, full = {}, {}
    for m in MACHINES:
        text = live.mx(m, "docker", "ps", "-a", "--no-trunc", "--format",
                       '{{.ID}} {{.Names}} {{.Status}} alloc={{.Label "nca.alloc"}}')
        full[m] = text
        mine[m] = [l for l in text.splitlines() if run_id in l]
    return mine, full


# ---------------------------------------------------------------- the follow stream

class Follow(threading.Thread):
    """``runs.logs(follow=True)`` through one controller, every record stamped on arrival."""

    def __init__(self, cluster, run_id):
        super().__init__(daemon=True)
        self.cluster, self.run_id = cluster, run_id
        self.arrivals = []   # (arrival ns, stream, message, attempt)
        self.opened_ns = None
        self.closed_ns = None
        self.error = None
        self.reopened = 0
        self.first_done = threading.Event()

    def run(self):
        try:
            while True:
                self.arrivals.clear()
                self.opened_ns = time.time_ns()
                with self.cluster.jobs.runs.logs(self.run_id, follow=True) as stream:
                    for log in stream:
                        self.arrivals.append((time.time_ns(), log.stream, log.message, log.attempt))
                        if len(self.arrivals) == 1:
                            self.first_done.set()
                            if log.attempt != 2 and self.reopened < 5:
                                break  # a stream of attempt 1: it was opened before attempt 2 was the latest
                self.closed_ns = time.time_ns()
                if self.arrivals and self.arrivals[0][3] != 2 and self.reopened < 5:
                    self.reopened += 1
                    time.sleep(0.1)
                    continue
                return
        except BaseException as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            self.closed_ns = time.time_ns()
        finally:
            self.first_done.set()


# ---------------------------------------------------------------- the run

def main():
    note("start", uptime=uptime())
    clusters = {m: cluster_at(m) for m in READ_THROUGH}
    c1 = clusters["m1"]
    program = base64.b64encode(open(os.path.join(HERE, "attempt.sh"), "rb").read()).decode()
    job = Job(JOB, image=IMAGE, command=["sh", "-c", f"echo {program} | base64 -d > /a.sh; exec sh /a.sh"],
              schedule="0 0 1 1 *", retries=1, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
    d = c1.deploy(job)
    d.wait_ready(timeout="180s")
    stored = c1.jobs.get(JOB)
    note("job deployed", schedule=stored.schedule, retries=stored.retries, timeout=str(stored.timeout))

    events = Events()
    events.start()
    time.sleep(1.0)
    note("events recorded on 4 machines", uptime=uptime())

    run = c1.jobs.run(JOB)
    t_trigger = time.time()
    run_id = run.id
    note("run started by hand", run=run_id, trigger=run.trigger, state=run.state)

    # --- while attempt 1 is the latest attempt
    read1 = None            # the read of attempt 1 while it runs, complete
    partial = []            # (seconds since trigger, lines) of the reads before that
    gap = []                # reads after read1, until attempt 2 is placed
    placed2 = None
    follow = None
    waited_for_start = False
    deadline = time.time() + 240
    while time.time() < deadline:
        r = c1.jobs.runs.get(run_id)
        att2 = next((a for a in r.attempts if a.get("attempt") == 2 and a.get("machine_id")), None)
        if att2 is not None:
            started = bool(att2.get("started_at")) or att2.get("state") == "running"
            if OPEN_AT == "placed" or started:
                placed2 = {"t": time.time(), "attempt": att2}
                follow = Follow(c1, run_id)   # opened the moment the run lists attempt 2 as started (or placed)
                follow.start()
                note("follow opened", open_at=OPEN_AT, machine=att2.get("machine_id"), attempt_state=att2.get("state"),
                     started_at=att2.get("started_at"), attempts=len(r.attempts))
                break
            if not waited_for_start:
                waited_for_start = True
                note("attempt 2 placed, not started yet", attempt_state=att2.get("state"))
            time.sleep(0.05)
            continue
        if r.attempt == 1 and r.state in ("running", "failed", "pending") and read1 is None:
            if r.state == "running":
                t = time.time()
                recs = sdk_records(sdk_read(c1, run_id))
                r_after = c1.jobs.runs.get(run_id)
                if len(recs) >= OUT_LINES + ERR_LINES:
                    read1 = {"t": t, "state_before": r.state, "state_after": r_after.state,
                             "attempt_after": r_after.attempt, "records": recs}
                    note("read of attempt 1 while it runs", lines=len(recs), state_after=r_after.state, attempt_after=r_after.attempt)
                else:
                    partial.append((round(t - t_trigger, 2), len(recs)))
        elif read1 is not None:
            t = time.time()
            try:
                recs = sdk_records(sdk_read(c1, run_id))
                err = None
            except Exception as exc:  # noqa: BLE001
                recs, err = [], f"{type(exc).__name__}: {exc}"
            r_after = c1.jobs.runs.get(run_id)
            gap.append({"t": t, "since_trigger": round(t - t_trigger, 2), "run_attempt_before": r.attempt, "state_before": r.state,
                        "run_attempt_after": r_after.attempt, "state_after": r_after.state, "n": len(recs), "error": err,
                        "attempts": sorted({a for _, _, a in recs}), "judged": judge(recs, "A", 1)["ok"] if recs else None,
                        "placed2_after": any(a.get("attempt") == 2 and a.get("machine_id") for a in r_after.attempts)})
        time.sleep(0.2)
    if follow is None:
        note("attempt 2 was never placed")
    else:
        follow.join(timeout=180)
    final = c1.jobs.runs.wait(run_id, timeout="120s")
    note("run ended", state=final.state, attempt=final.attempt, exit_code=final.exit_code, attempts=[
        {k: a.get(k) for k in ("attempt", "state", "machine_id", "exit_code", "message")} for a in final.attempts])

    # --- both containers gone from every machine
    gone_at = None
    mine, full = {}, {}
    for _ in range(120):
        mine, full = ps_all(run_id)
        if not any(mine.values()):
            gone_at = time.time()
            break
        time.sleep(1.0)
    rows = events.of_run(run_id)
    ids = sorted({(r[1], r[3]) for r in rows})
    inspect = {}
    for m, cid in ids:
        res = subprocess.run(["docker", "exec", live.container(m), "docker", "inspect", cid], capture_output=True, text=True)
        inspect[cid[:12]] = {"machine": m, "returncode": res.returncode, "stderr": res.stderr.strip()[:200]}
    for m in MACHINES:
        with open(os.path.join(OUT, f"ps-a-{m}.txt"), "w") as f:
            f.write(full[m])
    note("containers", gone_after_s=None if gone_at is None else round(gone_at - t_trigger, 2),
         run_lines_in_ps_a={m: len(v) for m, v in mine.items()}, inspect=inspect, uptime=uptime())

    # --- the three reads, SDK and CLI, after both containers are gone
    reads = {}
    for m in READ_THROUGH:
        t = time.time()
        try:
            recs = sdk_records(sdk_read(clusters[m], run_id))
            err = None
        except Exception as exc:  # noqa: BLE001
            recs, err = [], f"{type(exc).__name__}: {exc}"
        reads[f"sdk-{m}"] = {"t": t, "records": recs, "error": err}
    for m in READ_THROUGH:
        t = time.time()
        try:
            wire, text = cli_read(m, run_id)
            recs = [(w.get("stream"), w.get("message"), w.get("attempt")) for w in wire]
            err = None
        except Exception as exc:  # noqa: BLE001
            recs, err, text = [], f"{type(exc).__name__}: {exc}", ""
        reads[f"cli-{m}"] = {"t": t, "records": recs, "error": err}
        if m == "m1":
            try:
                plain = live.mx("m1", "nca", "job", "run", "logs", run_id, timeout=120)
            except Exception as exc:  # noqa: BLE001
                plain = f"error: {exc}"
            with open(os.path.join(OUT, "cli-plain-m1-sample.txt"), "w") as f:
                lines = plain.splitlines()
                f.write(f"lines: {len(lines)}\n" + "\n".join(lines[:8] + ["..."] + lines[-8:]) + "\n")
            RESULTS["cli_plain_m1_lines"] = len(lines)
    try:
        recs1 = sdk_records(sdk_read(c1, run_id, attempt=1))
        err1 = None
    except Exception as exc:  # noqa: BLE001
        recs1, err1 = [], f"{type(exc).__name__}: {exc}"
    j1 = judge(recs1, "A", 1)
    check("attempt=1 read through m1 after its container is gone: exactly attempt 1's 2,010 lines, nothing of attempt 2",
          j1["ok"] and err1 is None, required=False, judged=j1, error=err1)
    final_after = c1.jobs.runs.get(run_id)
    note("reads done", state=final_after.state, uptime=uptime())

    # --- judge
    events_rows = events.of_run(run_id)
    events.stop()
    ev = [{"t_ns": r[0], "machine": r[1], "action": r[2], "container": r[3][:12], "attempt": r[4], "exitCode": r[5], "alloc": r[6]}
          for r in events_rows]
    RESULTS["events"] = ev
    with open(os.path.join(OUT, "events-run.json"), "w") as f:
        json.dump(ev, f, indent=1)
    for fn in MACHINES:
        os.remove(os.path.join(OUT, f"events-{fn}.raw"))
    check("run: two attempts, 1 failed with exit 1, 2 succeeded with exit 0 (retries=1)",
          final_after.state == "succeeded" and [(a.get("attempt"), a.get("state"), a.get("exit_code")) for a in final_after.attempts] ==
          [(1, "failed", 1), (2, "succeeded", 0)], attempts=final_after.attempts, trigger=final_after.trigger)
    placements = {a.get("attempt"): a.get("machine_id") for a in final_after.attempts}
    note("attempt placement", placements=placements)
    both_gone = gone_at is not None and all(v["returncode"] != 0 for v in inspect.values()) and len(ids) == 2
    check("both containers of the run are gone from every machine (docker ps -a, docker inspect)",
          both_gone, containers=len(ids), inspect=inspect, ps_a_lines_of_run={m: len(v) for m, v in mine.items()})

    # attempt 1 as the latest attempt
    if read1 is None:
        check("attempt 1 read in full while it was the latest attempt", False, partial=partial[:20])
    else:
        j = judge(read1["records"], "A", 1)
        check("attempt 1 read in full while it runs: exactly its 2,010 lines, prefix A, attempt 1", j["ok"] and read1["attempt_after"] == 1,
              judged=j, state_before=read1["state_before"], state_after=read1["state_after"], attempt_after=read1["attempt_after"])
    RESULTS["partial_reads_of_attempt_1"] = partial
    RESULTS["gap_reads"] = gap
    exit1 = next((r for r in events_rows if r[2] == "die" and r[4] == 1), None)
    destroy1 = next((r for r in events_rows if r[2] == "destroy" and r[4] == 1), None)
    start2 = next((r for r in events_rows if r[2] == "start" and r[4] == 2), None)
    exit2 = next((r for r in events_rows if r[2] == "die" and r[4] == 2), None)
    destroy2 = next((r for r in events_rows if r[2] == "destroy" and r[4] == 2), None)
    after_removal = [g for g in gap if g["t"] * 1e9 > destroy1[0] and not g["placed2_after"]] if destroy1 else []
    after_exit = [g for g in gap if exit1 and g["t"] * 1e9 > exit1[0]]
    note("gap reads", n=len(gap), after_exit_of_attempt_1=len(after_exit), after_removal_of_attempt_1=len(after_removal),
         attempt_1_die_ns=exit1 and exit1[0], attempt_1_destroy_ns=destroy1 and destroy1[0])
    mixed = [g for g in gap if len(g["attempts"]) > 1]
    check("every read between attempt 1 and attempt 2 holds only attempt 1 and, when complete, its exact lines", not mixed and all(
        g["judged"] for g in gap if g["n"] and g["attempts"] == [1] and g["n"] >= 2010), required=False, reads=len(gap),
          mixed=len(mixed), complete=sum(1 for g in gap if g["judged"]), empty=sum(1 for g in gap if not g["n"]),
          errors=[g["error"] for g in gap if g["error"]][:3], first=gap[:1], last=gap[-1:])
    if after_removal:
        complete = [g for g in after_removal if g["judged"]]
        check("a read after attempt 1's container was removed and before attempt 2 started returns attempt 1's 2,010 lines",
              len(complete) == len(after_removal), reads=len(after_removal), complete=len(complete), sample=after_removal[:2])
    else:
        check("a read after attempt 1's container was removed and before attempt 2 started returns attempt 1's 2,010 lines",
              False, note="no read fell between the removal of attempt 1's container and the run's next attempt", required=False)

    # the final reads
    for name, rd in reads.items():
        j = judge(rd["records"], "B", 2)
        rd["judged"] = j
        check(f"{name}: exactly the 2,010 lines of attempt 2, in stream order, none of attempt 1", j["ok"] and rd["error"] is None,
              judged=j, error=rd["error"])
    base = reads["sdk-m1"]["records"]
    equal = all(reads[k]["records"] == base for k in reads)
    check("the six final reads are equal record for record", equal, required=False,
          sizes={k: len(v["records"]) for k, v in reads.items()})
    RESULTS["reads"] = {k: {"judged": v["judged"], "error": v["error"], "at": v["t"]} for k, v in reads.items()}
    interleave = {k: v["judged"]["interleave_as_written"] for k, v in reads.items()}
    note("interleaving of stdout and stderr (reported, not judged)", as_written=interleave,
         stderr_positions=reads["sdk-m1"]["judged"]["stderr_positions"], written=reads["sdk-m1"]["judged"]["stderr_positions_as_written"])

    # the follow stream
    if follow is None:
        check("follow stream opened at the start of attempt 2", False)
    else:
        arr = follow.arrivals
        recs = [(s, m, a) for _, s, m, a in arr]
        jf = judge(recs, "B", 2)
        last_line_ns = arr[-1][0] if arr else None
        die = exit2[0] if exit2 else None
        started = start2[0] if start2 else None
        closed = follow.closed_ns
        d_close_exit = None if die is None or closed is None else (closed - die) / 1e9
        d_close_last = None if last_line_ns is None or closed is None else (closed - last_line_ns) / 1e9
        d_exit_last = None if die is None or last_line_ns is None else (die - last_line_ns) / 1e9
        d_open_start = None if started is None else (follow.opened_ns - started) / 1e9
        check("follow: all 2,010 lines of attempt 2, in stream order, none of attempt 1", jf["ok"] and follow.error is None,
              judged=jf, error=follow.error, reopened=follow.reopened)
        check("follow: the stream closed within 5 s of the container's exit (Docker's die event)",
              d_close_exit is not None and abs(d_close_exit) <= 5.0 and follow.error is None,
              seconds_close_minus_exit=d_close_exit, seconds_close_minus_last_line=d_close_last,
              seconds_exit_minus_last_line=d_exit_last, last_line_unix=None if last_line_ns is None else last_line_ns / 1e9,
              exit_unix=None if die is None else die / 1e9, closed_unix=None if closed is None else closed / 1e9)
        check("follow: opened at the start of attempt 2 (before its first line, after the run listed it as placed)",
              d_open_start is not None and arr and follow.opened_ns <= arr[0][0], required=False,
              seconds_open_minus_container_start=d_open_start, first_line_unix=arr[0][0] / 1e9 if arr else None,
              lines_before_first_arrival=0 if not arr else None)
        spread = (arr[-1][0] - arr[0][0]) / 1e9 if arr else None
        check("follow: lines arrived while the attempt ran, not all at the end", spread is not None and spread > 5.0, required=False,
              seconds_first_to_last_arrival=spread)
        with gzip.open(os.path.join(OUT, "follow.csv.gz"), "wt", newline="") as f:
            w = csv.writer(f)
            w.writerow(["n", "arrival_unix", "stream", "attempt", "message"])
            for i, (t, s, m, a) in enumerate(arr, 1):
                w.writerow([i, f"{t / 1e9:.6f}", s, a, m])
        RESULTS["follow"] = {"opened_unix": follow.opened_ns / 1e9, "closed_unix": closed / 1e9 if closed else None, "error": follow.error,
                             "reopened": follow.reopened, "n": len(arr), "judged": jf}
    # control: the product keeps one attempt per read and the stored copy does not leak across attempts
    with open(os.path.join(OUT, "read-sdk-m1-sample.txt"), "w") as f:
        recs = reads["sdk-m1"]["records"]
        f.write(f"records: {len(recs)}\n")
        for s, m, a in recs[:6] + [("...", "...", "...")] + recs[-6:]:
            f.write(f"{a} {s} {m}\n")
    RESULTS["trigger_unix"] = t_trigger
    RESULTS["run_id"] = run_id
    RESULTS["uptime_end"] = uptime()
    save()
    bad = [c["check"] for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    print(f"REQUIRED CHECKS FAILED: {len(bad)} of {sum(1 for c in RESULTS['checks'] if c['required'])}")
    for b in bad:
        print("  FAILED:", b)
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        save()
    sys.exit(code)
