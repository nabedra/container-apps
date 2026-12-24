#!/usr/bin/env python3
"""COR-092: a triggered run completes (admin API v3, live cluster of ~/nca123/bin/live).

    LIVE_PREFIX=nca-bl-cor092 LIVE_SUBNET_PREFIX=172.31.233 python3 check.py OUT_DIR [--seeds 1,2,...]

The expectations and their tags are in expectations.md; they were fixed before the counted run. The cluster must be
up (live prepare && live enroll); the check takes the worker m3 out, so that 3 machines remain. The admin key is read
from the cluster work folder and never printed.
"""

from __future__ import annotations

import argparse
import json
import random
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--seeds", default=",".join(str(s) for s in range(1, 21)))
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
SEEDS = [int(s) for s in ARGS.seeds.split(",")]

KEY = live.api_key()
CTRL = ["m1", "m2", "m4"]
ALL = ["m1", "m2", "m3", "m4"]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
RUNS_PER_SEED = 5
POLL_S = 0.1
BOUND_S = 10.0
WAIT_BOUND_S = 1.0
DEADLINE = "30s"
DEADLINE_S = 30.0
RANK = {"pending": 0, "running": 1, "succeeded": 2}

T0 = time.monotonic()
LOG = open(OUT / "check.log", "w")
TAGS: dict[str, list[int]] = {}
FAILS: list[str] = []
RETRIES_503: list[dict] = []


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(text: str) -> None:
    line = f"[{datetime.now(timezone.utc):%H:%M:%S} +{time.monotonic() - T0:6.1f}s load {load()}] " + text.replace(KEY, "<key>")
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def expect(tag: str, cond: bool, what: str, detail: str = "") -> bool:
    TAGS.setdefault(tag, [0, 0])[0 if cond else 1] += 1
    if not cond:
        FAILS.append(f"{tag} {what}")
    say(("ok   " if cond else "FAIL ") + f"[{tag}] {what}" + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def jsonl(name: str, row: dict) -> None:
    with open(OUT / name, "a") as f:
        f.write(json.dumps(row, separators=(",", ":"), default=str).replace(KEY, "<key>") + "\n")


def again(what: str, fn):
    """A 503 that names no leader: the cluster is electing. Wait and send again for up to 30 s, and count it."""
    end = time.monotonic() + 30
    while True:
        try:
            return fn()
        except nca.UnavailableError as err:
            if "leader" not in str(err).lower() or time.monotonic() > end:
                raise
            RETRIES_503.append({"call": what, "at": time.time(), "error": str(err)[:200]})
            time.sleep(1)


def client(m: str):
    return nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY)


def raw_run(cl, run_id: str) -> dict:
    return again("runs.get", lambda: cl._transport.request("GET", f"/v3/runs/{run_id}"))


# ── when the end could first be read ─────────────────────────────────────────────────────────────────────
# Recorded beside the delay of runs.wait, judged by no expectation. Every read of a run is linearizable (the
# controller takes a read index first), so a read sent after the end was committed cannot answer "running". The
# reads are those the check already makes: the 100 ms polls and the requests of runs.wait itself.

def record_reads(cl) -> None:
    """Keeps (sent, answered, state) of every request of ``cl``, a client that only waits."""
    request, cl.reads = cl._transport.request, []

    def timed(method, path, *args, **kw):
        sent = time.time()
        answer = request(method, path, *args, **kw)
        if path.startswith("/v3/runs/"):
            cl.reads.append((sent, time.time(), answer.get("state")))
        return answer

    cl._transport.request = timed


def end_read(polls: list[tuple], waits: list[tuple], finished: float) -> dict:
    """Seconds after ``finished_at``: when a read first answered with the end, and when the last read that still
    answered pending or running was sent (the end was not readable before then)."""
    reads = [(p[0], p[1], p[2], "poll") for p in polls] + [(a, b, c, "wait") for a, b, c in waits]
    ended = sorted((got, sent, who) for sent, got, state, who in reads if state not in ("pending", "running"))
    open_ = sorted((sent, got, who) for sent, got, state, who in reads if state in ("pending", "running"))

    def after(t):
        return round(t - finished, 3)

    return {"first_ended_answer_s": after(ended[0][0]) if ended else None,
            "first_ended_sent_s": after(ended[0][1]) if ended else None,
            "first_ended_by": ended[0][2] if ended else None,
            "last_open_sent_s": after(open_[-1][0]) if open_ else None,
            "last_open_by": open_[-1][2] if open_ else None,
            "wait_reads_sent_answered_state": [(after(a), after(b), c) for a, b, c in waits[-4:]]}


def docker(m: str, *args: str, check=True) -> str:
    done = subprocess.run(["docker", "exec", live.container(m), "docker", *args], capture_output=True, text=True, timeout=120)
    if check and done.returncode:
        raise RuntimeError(f"{m}: docker {args[0]} exited {done.returncode}: {done.stderr.strip()[:300]}")
    return done.stdout


# ── the runtime's event log ──────────────────────────────────────────────────────────────────────────────

def start_recorders() -> None:
    cmd = ('exec docker events --filter type=container --filter event=create --filter event=start --filter event=die '
           '--filter event=destroy --format "{{json .}}" > /tmp/cor092-events.log 2>&1')
    for m in ALL:
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "-c", cmd], check=True)


def sentinel(which: str) -> None:
    for m in ALL:
        docker(m, "run", "--rm", "--network", "none", "--name", f"cor092-sentinel-{which}", IMAGE, "true")


def container_events() -> list[dict]:
    rows = []
    for m in ALL:
        for line in live.mx(m, "cat", "/tmp/cor092-events.log").splitlines():
            e = json.loads(line)
            attrs = e["Actor"]["Attributes"]
            rows.append({"machine": m, "action": e.get("Action") or e.get("status"), "t": e["timeNano"] / 1e9,
                         "id": e["Actor"]["ID"][:12], "name": attrs.get("name"), "alloc": attrs.get("nca.alloc"),
                         "exit": attrs.get("exitCode")})
    return sorted(rows, key=lambda r: r["t"])


def of_run(events: list[dict], job_id: str, run_id: str) -> list[dict]:
    prefix = f"_crons/{job_id}.{run_id}/"
    return [dict(r, attempt=int(r["alloc"][len(prefix):])) for r in events if (r["alloc"] or "").startswith(prefix)]


def listed_containers(job_id: str) -> dict[str, list[str]]:
    """``docker ps -a`` on every machine: the containers of the job's runs, as ``name state``."""
    found = {}
    for m in ALL:
        out = docker(m, "ps", "-a", "--format", '{{.Names}}|{{.State}}|{{.Label "nca.alloc"}}')
        found[m] = [line for line in out.splitlines() if line.split("|")[-1].startswith(f"_crons/{job_id}.")]
    return found


# ── the cluster ──────────────────────────────────────────────────────────────────────────────────────────

def three_machines() -> list[dict]:
    items = live.cli("m1", "machines")["items"]
    if any(x.get("state") == "active" and x.get("role") == "worker" for x in items) or len(items) == 4:
        say("taking the worker m3 out of the cluster (nca machine leave): the record names 3 machines")
        live.mx("m3", "nca", "machine", "leave", timeout=180)

    def three() -> bool:
        rows = live.cli("m1", "machines")["items"]
        return len(rows) == 3 and all(x.get("state") == "active" for x in rows)

    live.wait_until("3 active machines", three, 120)
    return live.cli("m1", "machines")["items"]


# ── one run of the seeded part ───────────────────────────────────────────────────────────────────────────

class Watched:
    def __init__(self, seed: int, index: int, job_id: str) -> None:
        self.seed, self.index, self.job_id = seed, index, job_id
        self.polls: list[tuple] = []
        self.wait: dict = {}
        self.inspect: dict | None = None
        self.machine_seen = threading.Event()
        self.cancelled_at: float | None = None
        self.poll_errors: list[str] = []


def poller(w: Watched, cl) -> None:
    start = time.monotonic()
    nxt = start
    terminal_at = None
    while True:
        sent = time.time()
        try:
            run = again("runs.get", lambda: cl.jobs.runs.get(w.run_id))
            got = time.time()
            w.polls.append((sent, got, run.state, run.attempt))
            if run.state == "running":
                w.machine_seen.set()
            if run.state not in ("pending", "running", "unknown") and terminal_at is None:
                terminal_at = time.monotonic()
        except Exception as err:  # recorded and judged
            w.poll_errors.append(f"{type(err).__name__}: {str(err)[:200]}")
        now = time.monotonic()
        if (terminal_at is not None and now - terminal_at >= 2.0) or now - start >= DEADLINE_S:
            return
        nxt += POLL_S
        if nxt < now:
            nxt = now
        time.sleep(nxt - now)


def waiter(w: Watched, cl) -> None:
    called = time.time()
    cl.reads.clear()
    try:
        run = cl.jobs.runs.wait(w.run_id, timeout=DEADLINE)
        w.wait = {"called": called, "returned": time.time(), "state": run.state, "attempt": run.attempt}
    except Exception as err:  # recorded and judged
        w.wait = {"called": called, "returned": time.time(), "error": f"{type(err).__name__}: {str(err)[:200]}"}
    w.wait_reads = list(cl.reads)


def inspector(w: Watched) -> None:
    """The container of one run of the seed, while it runs: image, command, env, cpu and memory."""
    w.machine_seen.wait(timeout=DEADLINE_S)
    label = f"label=nca.alloc=_crons/{w.job_id}.{w.run_id}/1"
    for _ in range(5):
        for m in CTRL:
            ids = docker(m, "ps", "-aq", "--filter", label, check=False).split()
            if ids:
                out = docker(m, "inspect", ids[0], check=False)
                if out.strip():
                    d = json.loads(out)[0]
                    host = d["HostConfig"]
                    w.inspect = {"machine": m, "image": d["Config"]["Image"], "cmd": d["Config"]["Cmd"],
                                 "entrypoint": d["Config"].get("Entrypoint"),
                                 "env_seed": [e for e in d["Config"]["Env"] if e.startswith("COR092=")],
                                 "nano_cpus": host.get("NanoCpus"), "cpu_quota": host.get("CpuQuota"),
                                 "cpu_period": host.get("CpuPeriod"), "cpu_shares": host.get("CpuShares"),
                                 "memory": host.get("Memory"), "memory_reservation": host.get("MemoryReservation"),
                                 "restart_policy": host.get("RestartPolicy", {}).get("Name")}
                    return
        time.sleep(0.1)


def job_of_seed(seed: int) -> dict:
    """Odd seeds: a job with schedule None. Even seeds: a job with a yearly schedule that allows overlap."""
    kw = dict(image=IMAGE, command=["sleep", "2"], env={"COR092": f"seed-{seed}"}, reserved_cpu=0.1, max_cpu=0.25,
              reserved_memory="32Mi", max_memory="64Mi")
    if seed % 2 == 0:
        kw.update(schedule="0 0 1 1 *", overlap="allow")
    return kw


def seeded_part(clients: dict) -> list[Watched]:
    jobs = [nca.Job(f"cor092-s{seed:02d}", **job_of_seed(seed)) for seed in SEEDS]
    again("deploy", lambda: client("m1").deploy(*jobs))
    say(f"deployed {len(jobs)} jobs (odd seeds schedule None, even seeds yearly with overlap allow)")
    everything: list[Watched] = []
    for seed in SEEDS:
        rng = random.Random(seed)
        job_id = f"cor092-s{seed:02d}"
        plan = [{"trigger": rng.choice(CTRL), "poll": rng.choice(CTRL), "wait": rng.choice(CTRL),
                 "pause": round(rng.uniform(0.0, 0.5), 3)} for _ in range(RUNS_PER_SEED)]
        inspected = rng.randrange(RUNS_PER_SEED)
        threads, mine = [], []
        began = load()
        for i, p in enumerate(plan):
            time.sleep(p["pause"])
            w = Watched(seed, i, job_id)
            w.plan = p
            cl = clients[("trigger", p["trigger"])]
            asked = time.time()
            run = again("jobs.run", lambda: cl.jobs.run(job_id))
            answered = time.time()
            w.run_id = run.id
            w.trigger = {"asked": asked, "answered": answered, "state": run.state, "attempt": run.attempt,
                         "trigger": run.trigger, "kind": type(run).__name__}
            mine.append(w)
            ts = [threading.Thread(target=poller, args=(w, clients[("poll", p["poll"], i)])),
                  threading.Thread(target=waiter, args=(w, clients[("wait", p["wait"], i)]))]
            if i == inspected:
                ts.append(threading.Thread(target=inspector, args=(w,)))
            for t in ts:
                t.start()
            threads += ts
        for t in threads:
            t.join()
        for w in mine:
            w.load = (began, load())
            if "state" not in w.wait or w.wait["state"] != "succeeded":
                w.cancelled_at = time.time()
                clients[("trigger", "m1")].jobs.runs.cancel(w.run_id)
                say(f"seed {seed} run {w.index}: not succeeded ({w.wait}); cancelled")
        say(f"seed {seed}: {RUNS_PER_SEED} runs watched; waits {[w.wait.get('state', 'error') for w in mine]}; "
            f"wait-finish load {began} -> {load()}")
        everything += mine
    return everything


def judge_seeded(watched: list[Watched], reader, clients: dict, machines: list[dict]) -> dict:
    events = container_events()
    per: dict[str, list[tuple[str, bool, str]]] = {}
    delays, spans, gaps, latencies, die_to_finish, wait_after_die = [], [], [], [], [], []
    placed: dict[str, int] = {}
    first_ended, last_open = [], []
    for w in watched:
        final = raw_run(reader, w.run_id)
        others = {m: raw_run(clients[("trigger", m)], w.run_id) for m in CTRL}
        rows = of_run(events, w.job_id, w.run_id)
        if w.cancelled_at:
            rows_before = [r for r in rows if r["t"] < w.cancelled_at]
        else:
            rows_before = rows
        creates = [r for r in rows_before if r["action"] == "create"]
        starts = [r for r in rows_before if r["action"] == "start"]
        dies = [r for r in rows_before if r["action"] == "die"]
        destroys = [r for r in rows if r["action"] == "destroy"]
        attempts = final.get("attempts") or []
        finished = (final.get("finished_at") or 0) / 1000
        started = (attempts[0].get("started_at") or 0) / 1000 if attempts else 0
        first_ok = next((p[1] for p in w.polls if p[2] == "succeeded"), None)
        dstart = starts[0]["t"] if starts else None
        span = {"finish_minus_docker_start": round(finished - dstart, 3) if dstart and finished else None,
                "finish_minus_attempt_started": round(finished - started, 3) if started and finished else None,
                "poll_succeeded_minus_docker_start": round(first_ok - dstart, 3) if dstart and first_ok else None}
        delay = round(w.wait["returned"] - finished, 3) if finished and w.wait.get("state") == "succeeded" else None

        def put(tag, ok, detail):
            per.setdefault(tag, []).append((f"s{w.seed}r{w.index}", bool(ok), detail))

        put("S1", final["state"] == "succeeded" and all(v is not None and v <= BOUND_S for v in span.values()),
            f"state {final['state']} {span}")
        put("S2", final["attempt"] == 1 and [a["attempt"] for a in attempts] == [1] and len(creates) == 1
            and len(starts) == 1 and all(r["attempt"] == 1 for r in rows),
            f"attempt {final['attempt']}, listed {[a['attempt'] for a in attempts]}, {len(creates)} create, {len(starts)} start")
        seq = [(w.trigger["state"], w.trigger["attempt"])] + [(p[2], p[3]) for p in w.polls]
        states = [s for s, _ in seq]
        ranks = [RANK.get(s, -1) for s in states]
        tries = [a for _, a in seq]
        changes = [s for i, s in enumerate(states) if i == 0 or s != states[i - 1]]
        put("S3", -1 not in ranks and ranks == sorted(ranks) and tries == sorted(tries) and max(tries) <= 1
            and final["state"] == "succeeded" and not w.poll_errors and len(w.polls) >= 10,
            f"states {changes} attempts {sorted(set(tries))} errors {w.poll_errors[:2]}")
        put("S4", changes == ["pending", "running", "succeeded"], f"{changes}")
        end = end_read(w.polls, w.wait_reads, finished) if finished else {}
        if end.get("first_ended_answer_s") is not None:
            first_ended.append(end["first_ended_answer_s"])
        if end.get("last_open_sent_s") is not None:
            last_open.append(end["last_open_sent_s"])
        put("W1", delay is not None and delay <= WAIT_BOUND_S, f"wait returned {delay} s after finished_at {w.wait.get('error', '')} end read {end}")
        put("W2", w.wait.get("state") == "succeeded" and delay is not None and delay >= -0.005,
            f"{w.wait.get('state')} {delay}")
        put("T1", w.trigger["kind"] == "JobRun" and w.trigger["state"] == "pending" and w.trigger["trigger"] == "manual"
            and w.trigger["answered"] < (dies[0]["t"] if dies else 0),
            f"{w.trigger['state']} after {round(w.trigger['answered'] - w.trigger['asked'], 3)} s")
        put("R1", len(destroys) >= 1 and len({r["id"] for r in rows if r["action"] == "create"})
            == len({r["id"] for r in destroys}), f"{len(destroys)} destroy")
        put("P1", bool(starts) and starts[0]["machine"] in CTRL, f"{starts[0]['machine'] if starts else None}")
        put("X1", [d["exit"] for d in dies] == ["0"], f"exit codes {[d['exit'] for d in dies]}")
        same = all((o["state"], o["attempt"], o.get("finished_at"), o.get("attempts")) ==
                   (final["state"], final["attempt"], final.get("finished_at"), final.get("attempts")) for o in others.values())
        put("E1", same, "equal" if same else "differs")
        if starts:
            placed[starts[0]["machine"]] = placed.get(starts[0]["machine"], 0) + 1
        if w.inspect is not None:
            i = w.inspect
            cpu = i["nano_cpus"] / 1e9 if i["nano_cpus"] else (i["cpu_quota"] / i["cpu_period"] if i["cpu_period"] else None)
            # the daemon passes the job's command to Docker as the entrypoint, with no cmd
            put("I1", i["image"].split("@")[0] in (IMAGE, IMAGE.rsplit(":", 1)[0])
                and (i["entrypoint"] or []) + (i["cmd"] or []) == ["sleep", "2"]
                and i["env_seed"] == [f"COR092=seed-{w.seed}"] and cpu == 0.25 and i["memory"] == 64 * 1024 * 1024,
                f"{i}")
        if delay is not None:
            delays.append(delay)
        if span["finish_minus_docker_start"] is not None:
            spans.append(span)
        if dies and finished:
            die_to_finish.append(round(finished - dies[0]["t"], 3))
            if w.wait.get("state") == "succeeded":
                wait_after_die.append(round(w.wait["returned"] - dies[0]["t"], 3))
        gaps += [round(b[0] - a[0], 3) for a, b in zip(w.polls, w.polls[1:])]
        latencies.append(round(w.trigger["answered"] - w.trigger["asked"], 3))
        base = w.trigger["asked"]
        jsonl("runs.jsonl", {
            "seed": w.seed, "run": w.index, "job": w.job_id, "run_id": w.run_id, "plan": w.plan, "load": w.load,
            "asked": round(base, 3), "trigger": w.trigger, "final": final, "wait": w.wait, "wait_delay_s": delay, "end_read": end,
            "span_s": span, "cancelled_at": w.cancelled_at,
            "polls_ms_state_attempt": [(round((p[1] - base) * 1000), p[2], p[3]) for p in w.polls],
            "containers": [(r["machine"], r["action"], r["attempt"], r["id"], round((r["t"] - base) * 1000), r["exit"]) for r in rows],
            "inspect": w.inspect})

    def stat(v):
        s = sorted(v)
        return {"n": len(s), "min": s[0], "median": s[len(s) // 2], "p95": s[int(len(s) * 0.95) - 1], "max": s[-1]} if s else {"n": 0}

    measured = {
        "wait_returned_after_finished_at_s": stat(delays),
        "wait_returned_after_container_die_s": stat(wait_after_die),
        "end_first_answered_after_finished_at_s": stat(first_ended),
        "end_last_read_open_sent_after_finished_at_s": stat(last_open),
        "finished_at_after_container_die_s": stat(die_to_finish),
        "finished_at_after_docker_start_s": stat([x["finish_minus_docker_start"] for x in spans]),
        "finished_at_after_attempt_started_at_s": stat([x["finish_minus_attempt_started"] for x in spans if x["finish_minus_attempt_started"] is not None]),
        "first_succeeded_poll_after_docker_start_s": stat([x["poll_succeeded_minus_docker_start"] for x in spans if x["poll_succeeded_minus_docker_start"] is not None]),
        "poll_interval_s": stat(gaps), "trigger_answer_s": stat(latencies),
        "polls": sum(len(w.polls) for w in watched), "waits_over_1s": sum(d > WAIT_BOUND_S for d in delays),
        "placed": placed, "containers_inspected": sum(w.inspect is not None for w in watched)}
    say("measured " + json.dumps(measured))
    texts = {
        "S1": f"succeeded within {BOUND_S:.0f} s of the attempt starting",
        "S2": "exactly 1 attempt (run record 1, and one container create and one start)",
        "S3": "polled state and attempt never go back",
        "S4": "polled states are pending, running, succeeded, each seen",
        "W1": f"runs.wait returned within {WAIT_BOUND_S:.0f} s of completion (finished_at)",
        "W2": "runs.wait returned a terminal run, not before it completed",
        "T1": "the trigger returned a pending JobRun before the container ended",
        "R1": "every container of the run was destroyed",
        "P1": "the attempt ran on one of the 3 machines",
        "X1": "one container exit, code 0",
        "E1": "the finished run reads the same through the 3 controllers",
        "I1": "the container has the job's image, command, env, cpu limit and memory limit"}
    summary = {}
    for tag in texts:
        rows = per.get(tag, [])
        bad = [(n, d) for n, ok, d in rows if not ok]
        summary[tag] = {"held": len(rows) - len(bad), "of": len(rows), "bad": bad[:10]}
        expect(tag, bool(rows) and not bad, f"{texts[tag]}: {len(rows) - len(bad)} of {len(rows)}",
               f"first {bad[:2]}" if bad else "")
    return {"summary": summary, "measured": measured}


def late_checks(watched: list[Watched], reader) -> None:
    time.sleep(10)
    runs = again("runs.list", lambda: list(reader._transport.paginate("/v3/runs")))
    seeded = [r for r in runs if r["job_id"].startswith("cor092-s")]
    per_job = {}
    for r in seeded:
        per_job[r["job_id"]] = per_job.get(r["job_id"], 0) + 1
    expect("G1", len(seeded) == len(watched) and set(per_job.values()) == {RUNS_PER_SEED}
           and all(r["attempt"] == 1 and len(r.get("attempts") or []) == 1 for r in seeded),
           f"10 s after the last seed: {len(seeded)} runs of {len(per_job)} jobs, attempts {sorted({r['attempt'] for r in seeded})}")
    events = container_events()
    mine = [r for r in events if (r["alloc"] or "").startswith("_crons/cor092-s")]
    known = {f"_crons/{w.job_id}.{w.run_id}/1" for w in watched}
    counts = {a: sum(r["action"] == a for r in mine) for a in ("create", "start", "die", "destroy")}
    expect("G2", {r["alloc"] for r in mine} == known and set(counts.values()) == {len(watched)},
           f"Docker on every machine: {counts} for {len(watched)} runs, none for an unknown run or attempt")
    left = [x for w_job in sorted({w.job_id for w in watched}) for v in listed_containers(w_job).values() for x in v]
    expect("G3", not left, f"docker ps -a on every machine lists {len(left)} containers of the seeded jobs", f"{left[:3]}")


# ── the live part ────────────────────────────────────────────────────────────────────────────────────────

def live_part(reader) -> None:
    value = "hello-cor092-" + secrets.token_hex(4)
    job = nca.Job("cor092-live", image=IMAGE, command=["sh", "-c", "echo $GREETING"], env={"GREETING": value},
                  reserved_cpu=0.1, reserved_memory="32Mi")
    again("deploy", lambda: client("m1").deploy(job))
    stored = reader._transport.request("GET", "/v3/jobs/cor092-live")
    expect("L1", stored.get("schedule") is None and stored.get("command") == ["sh", "-c", "echo $GREETING"]
           and stored.get("env") == {"GREETING": value}, "the job is stored with schedule None, the command and the env value",
           f"schedule {stored.get('schedule')} command {stored.get('command')} value {value}")
    began = load()
    asked = time.time()
    answer = live.cli("m1", "job", "trigger", "cor092-live")
    answered = time.time()
    run_id = answer["id"]
    expect("L2", answer["state"] == "pending" and answer["trigger"] == "manual",
           f"nca job trigger on m1 returned run {run_id} in state {answer['state']} after {answered - asked:.3f} s (load {began})")
    waits_as = client("m1")
    record_reads(waits_as)
    try:
        run = waits_as.jobs.runs.wait(run_id, timeout=DEADLINE)
        returned = time.time()
        waited = {"state": run.state, "attempt": run.attempt, "exit_code": run.exit_code}
    except Exception as err:
        returned = time.time()
        waited = {"error": f"{type(err).__name__}: {str(err)[:200]}"}
    got = raw_run(reader, run_id)
    delay = round(returned - got["finished_at"] / 1000, 3) if got.get("finished_at") else None
    end_seen = end_read([], waits_as.reads, got["finished_at"] / 1000) if got.get("finished_at") else {}
    ok = expect("L3", waited.get("state") == "succeeded" and got["state"] == "succeeded" and got.get("exit_code") == 0,
                f"the run succeeded: wait {waited}, get {got['state']}; wait returned {delay} s after finished_at (load {load()})")

    def lines() -> list[str]:
        with reader.jobs.runs.logs(run_id) as stream:
            return [x.message for x in stream]

    try:
        first = lines()
    except Exception as err:
        first = [f"{type(err).__name__}: {str(err)[:200]}"]
    expect("L4", value in first, f"runs.logs right after the wait holds the value: {first[:5]}")

    events = container_events()
    created = [r for r in of_run(events, "cor092-live", run_id) if r["action"] == "create"]
    machine = created[0]["machine"] if created else None
    gone_at = None
    end = time.monotonic() + 30
    listed = None
    while time.monotonic() < end:
        listed = listed_containers("cor092-live")
        if not any(listed.values()):
            gone_at = time.time()
            break
        time.sleep(0.5)
    since = round(gone_at - got["finished_at"] / 1000, 2) if gone_at and got.get("finished_at") else None
    expect("L5", machine in CTRL and gone_at is not None and listed.get(machine) == [],
           f"docker ps -a on its machine {machine} lists no container of the run (first empty listing {since} s after finished_at; all machines {listed})")
    try:
        second = lines()
    except Exception as err:
        second = [f"{type(err).__name__}: {str(err)[:200]}"]
    expect("L6", value in second, f"runs.logs after the container is gone holds the value: {second[:5]}")
    time.sleep(15)
    later = raw_run(reader, run_id)
    rows = of_run(container_events(), "cor092-live", run_id)
    counts = {a: sum(r["action"] == a for r in rows) for a in ("create", "start", "die", "destroy")}
    expect("L7", later["attempt"] == 1 and [a["attempt"] for a in later.get("attempts") or []] == [1]
           and counts["create"] == 1 and counts["start"] == 1 and counts["destroy"] == 1,
           f"15 s later: attempt {later['attempt']}, listed {[a['attempt'] for a in later.get('attempts') or []]}, containers {counts}")
    jsonl("live.jsonl", {"run_id": run_id, "value": value, "load": (began, load()), "asked": asked, "answered": answered,
                         "trigger_answer": answer, "waited": waited, "returned": returned, "wait_delay_s": delay, "end_read": end_seen,
                         "final": later, "logs_first": first[:20], "logs_second": second[:20], "listed": listed,
                         "gone_after_finish_s": since, "containers": rows})
    if not ok:
        reader.jobs.runs.cancel(run_id)
        say("live run not succeeded; cancelled")


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────

say(f"seeds {SEEDS}, {RUNS_PER_SEED} runs per seed, polls every {int(POLL_S * 1000)} ms")
machines = three_machines()
reader = client("m1")
status = live.cli("m1", "cluster", "status")
say(f"cluster: voters {status.get('voter_ids')}, leader {status.get('leader_id')}, machines "
    f"{[(x.get('id'), x.get('role'), x.get('state')) for x in machines]}")
expect("P0", len(status.get("voter_ids") or []) == 3 and len(machines) == 3 and all(x.get("state") == "active" for x in machines),
       "3 machines, all active controllers")
clients = {}
for m in CTRL:
    clients[("trigger", m)] = client(m)
    for i in range(RUNS_PER_SEED):
        clients[("poll", m, i)] = client(m)
        clients[("wait", m, i)] = client(m)
        record_reads(clients[("wait", m, i)])
for c in clients.values():
    again("jobs.list", lambda: c.jobs.list())
start_recorders()
time.sleep(2)
sentinel("begin")
say(f"seeded part start, load {load()}")
watched = seeded_part(clients)
say(f"seeded part end, load {load()}")
result = judge_seeded(watched, reader, clients, machines)
late_checks(watched, reader)
say(f"live part start, load {load()}")
live_part(reader)
say(f"live part end, load {load()}")
sentinel("end")
time.sleep(3)
events = container_events()
heard = {m: sorted({r["name"] for r in events if r["machine"] == m and r["action"] == "start"
                    and (r["name"] or "").startswith("cor092-sentinel-")}) for m in ALL}
expect("G4", all(v == ["cor092-sentinel-begin", "cor092-sentinel-end"] for v in heard.values()),
       "each recorder saw the sentinel before and after", f"{heard}")
for r in events:
    jsonl("container-events.jsonl", r)
result.update({"tags": TAGS, "fails": FAILS, "retries_503": RETRIES_503, "seeds": SEEDS})
(OUT / "results.json").write_text(json.dumps(result, indent=1, default=str) + "\n")
judged = sum(a + b for a, b in TAGS.values())
say(f"SUMMARY: {judged} checks, {len(FAILS)} failed: {FAILS}; 503-no-leader retries {len(RETRIES_503)}")
sys.exit(1 if FAILS else 0)
