#!/usr/bin/env python3
"""COR-094: a timed out attempt is stopped and counted (admin API v3, live cluster of ~/nca123/bin/live).

    LIVE_PREFIX=nca-bl-cor094 LIVE_SUBNET_PREFIX=172.31.252 python3 check.py OUT_DIR [--part all|seeds|live]
                                                          [--seeds 94001,...] [--quiet-wait 1800]

The expectations and their tags are in expectations.md. The admin key is read from the cluster work folder and is
never printed.
"""

from __future__ import annotations

import argparse
import json
import random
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
ap.add_argument("--part", choices=["all", "seeds", "live"], default="all")
ap.add_argument("--seeds", default=",".join(str(94001 + i) for i in range(20)))
ap.add_argument("--quiet-wait", type=int, default=1800)
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

KEY = live.api_key()
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
SEEDS = [int(s) for s in ARGS.seeds.split(",") if s]
PASS_S = 1.0  # cron_interval, daemon/src/lib.rs:498
TERMINAL = ("succeeded", "failed", "cancelled", "skipped")
COMMAND = {"a": ["sh", "-c", "trap '' TERM; exec sleep 600"], "b": ["sleep", "3"], "c": ["sleep", "120"],
           "live": ["sleep", "600"]}
TIMED_OUT = "the run timed out after {} ms"

T0 = time.monotonic()
LOG = open(OUT / "check.log", "w")
TAGS: dict[str, list[int]] = {}
FAILS: list[str] = []
RETRIES_503: list[dict] = []
JOBS: dict[str, dict] = {}
LOCK = threading.Lock()


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(text: str) -> None:
    line = f"[{datetime.now(timezone.utc):%H:%M:%S} +{time.monotonic() - T0:7.1f}s load {load()}] " + text.replace(KEY, "<key>")
    print(line, flush=True)
    with LOCK:
        LOG.write(line + "\n")
        LOG.flush()


def expect(tag: str, cond: bool, what: str, detail: str = "") -> bool:
    TAGS.setdefault(tag, [0, 0])[0 if cond else 1] += 1
    if not cond:
        FAILS.append(f"{tag} {what}: {detail}")
    say(("ok   " if cond else "FAIL ") + f"[{tag}] {what}" + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def jsonl(name: str, row: dict) -> None:
    with LOCK:
        with open(OUT / name, "a") as f:
            f.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")


def io_pressure() -> str:
    """Share of the last 10 s in which some task waited for the disk (context only; nothing is judged on it)."""
    with open("/proc/pressure/io") as f:
        return f.readline().split()[1].split("=")[1]


def sample_load() -> None:
    while True:
        jsonl("load.jsonl", {"t": round(time.time(), 2), "load": load(), "io_some_avg10": io_pressure()})
        time.sleep(1)


def leader_log() -> None:
    """The lines of the controllers' daemon logs about elections and a leader that lost its quorum."""
    lines = []
    for m in CTRL:
        out = live.mx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso-precise", check=False)
        lines += [f"{m} {x[:220]}" for x in out.splitlines()
                  if any(k in x for k in ("becomes leader", "became leader", "without_ms", "leader term ended",
                                          "election timeout expired"))]
    (OUT / "leader-log.txt").write_text("\n".join(lines).replace(KEY, "<key>") + "\n")


def quiet(part: str) -> None:
    deadline = time.monotonic() + ARGS.quiet_wait
    while float(load().split()[0]) >= 8 and time.monotonic() < deadline:
        say(f"info {part}: waiting for a 1-minute load below 8")
        time.sleep(30)
    now = float(load().split()[0])
    say(f"info {part}: start, 1-minute load {now}" + ("" if now < 8 else " (NOT below 8; running anyway)"))


CL = {m: nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY) for m in CTRL}


def call(what: str, fn):
    """``fn()``, sent again for up to 30 s while the answer is that there is no leader. Every retry is counted."""
    deadline = time.monotonic() + 30
    while True:
        try:
            return fn()
        except (nca.UnavailableError, *([nca.TransportError] if what.startswith(("GET ", "LIST ")) else [])) as err:
            RETRIES_503.append({"t": time.time(), "call": what, "error": str(err)[:200], "load": load()})
            jsonl("calls.jsonl", RETRIES_503[-1])
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def get(m: str, path: str, query=()):
    return call(f"GET {path} {m}", lambda: CL[m]._transport.request("GET", path, query=list(query)))


def every(m: str, path: str, query=()) -> list:
    return call(f"LIST {path} {m}", lambda: list(CL[m]._transport.paginate(path, query=list(query))))


def docker(m: str, *args: str) -> str:
    return live.mx(m, "docker", *args)


# ── the runtime's event log ──────────────────────────────────────────────────────────────────────────────

def start_recorders() -> None:
    cmd = ('exec docker events --filter type=container --filter event=create --filter event=start '
           '--filter event=kill --filter event=die --filter event=destroy --format "{{json .}}" '
           '> /tmp/c94-events.log 2>&1')
    for m in MACHINES:
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "-c", cmd], check=True)


def sentinel(which: str) -> None:
    for m in MACHINES:
        docker(m, "run", "--rm", "--network", "none", "--name", f"c94-sentinel-{which}", IMAGE, "true")


def events_of(machine: str) -> list[dict]:
    rows = []
    for line in live.mx(machine, "cat", "/tmp/c94-events.log").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue  # a line still being written
        attrs = e["Actor"]["Attributes"]
        rows.append({"machine": machine, "action": e.get("Action") or e.get("status"), "t": e["timeNano"] / 1e9,
                     "id": e["Actor"]["ID"][:12], "name": attrs.get("name"), "alloc": attrs.get("nca.alloc"),
                     "signal": attrs.get("signal"), "exit": attrs.get("exitCode")})
    return rows


def container_events() -> list[dict]:
    return [row for m in MACHINES for row in events_of(m)]


def by_attempt(rows: list[dict], job_id: str, run_id: str) -> dict[int, list[dict]]:
    found: dict[int, list[dict]] = {}
    for row in sorted(rows, key=lambda x: x["t"]):
        alloc = row["alloc"] or ""
        if alloc.startswith(f"_crons/{job_id}.{run_id}/"):
            found.setdefault(int(alloc.rsplit("/", 1)[1]), []).append(row)
    return found


def facts(rows: list[dict]) -> dict:
    """What the runtime saw of one attempt's containers."""
    def first(action, signal=None):
        return next((x["t"] for x in rows if x["action"] == action and (signal is None or x["signal"] == signal)), None)

    start, term, kill, die, destroy = (first("start"), first("kill", "15"), first("kill", "9"), first("die"),
                                       first("destroy"))

    def since(a, b):
        return None if a is None or b is None else round(a - b, 3)

    return {"machine": sorted({x["machine"] for x in rows}), "containers": len({x["id"] for x in rows}),
            "creates": sum(x["action"] == "create" for x in rows), "starts": sum(x["action"] == "start" for x in rows),
            "dies": sum(x["action"] == "die" for x in rows), "kills": [x["signal"] for x in rows if x["action"] == "kill"],
            "exit": next((x["exit"] for x in rows if x["action"] == "die"), None),
            "start": start, "term": term, "kill": kill, "die": die, "destroy": destroy,
            "term_after_start": since(term, start), "kill_after_term": since(kill, term),
            "die_after_start": since(die, start), "destroy_after_start": since(destroy, start),
            "die_after_kill": since(die, kill)}


def load_at(t: float | None) -> str | None:
    if t is None:
        return None
    best = None
    with LOCK:
        lines = (OUT / "load.jsonl").read_text().splitlines()
    for line in lines:
        row = json.loads(line)
        if row["t"] <= t + 0.5:
            best = f"{row['load']}, io {row['io_some_avg10']}%"
    return best


# ── the seeds ────────────────────────────────────────────────────────────────────────────────────────────

def plan(seed: int) -> dict:
    """Every choice of the seed, drawn in one order so that the seed replays it."""
    rng = random.Random(seed)
    order = rng.sample(["a", "b", "c"], 3)
    return {"seed": seed, "trigger": "schedule" if seed % 5 == 0 else "manual", "order": order,
            "deploy_ctrl": rng.choice(CTRL), "trigger_ctrl": {c: rng.choice(CTRL) for c in order},
            "pause_s": {c: round(rng.uniform(0, 0.6), 2) for c in order}, "read_ctrl": rng.choice(CTRL)}


def declare(job_id: str, case: str, schedule: str):
    kw = dict(image=IMAGE, command=COMMAND[case], schedule=schedule, reserved_cpu=0.05, reserved_memory="64Mi")
    if case == "a":
        kw.update(timeout="5s", retries=1)
    elif case == "b":
        kw.update(timeout="5s")
    elif case == "live":
        kw.update(timeout="10s")
    return nca.Job(job_id, **kw)


def next_minute() -> datetime:
    return datetime.fromtimestamp((int(time.time() + 12) // 60 + 1) * 60, timezone.utc)


def start_seed(p: dict) -> None:
    seed = p["seed"]
    when = next_minute() if p["trigger"] == "schedule" else None
    schedule = f"{when.minute} {when.hour} * * *" if when else "0 0 1 1 *"
    jobs = {c: f"c94-{seed}-{c}" for c in p["order"]}
    asked = time.time()
    specs = [declare(jobs[c], c, schedule) for c in p["order"]]
    call("deploy", lambda: CL[p["deploy_ctrl"]].deploy(*specs))
    jsonl("calls.jsonl", {"seed": seed, "call": "deploy", "ctrl": p["deploy_ctrl"], "asked": asked,
                          "answered": time.time(), "plan": p, "schedule": schedule,
                          "specs": [s.to_dict() for s in specs]})
    for c, job_id in jobs.items():
        JOBS[job_id] = {"seed": seed, "case": c, "trigger": p["trigger"], "read_ctrl": p["read_ctrl"], "run": None}
    if p["trigger"] == "manual":
        for c in p["order"]:
            job_id, ctrl = jobs[c], p["trigger_ctrl"][c]
            asked = time.time()
            run = call(f"jobs.run {job_id}", lambda: CL[ctrl].jobs.run(job_id))
            JOBS[job_id]["run"] = run.id
            jsonl("calls.jsonl", {"seed": seed, "call": "jobs.run", "job": job_id, "ctrl": ctrl, "asked": asked,
                                  "answered": time.time(), "run": run.id})
            time.sleep(p["pause_s"][c])
    else:
        say(f"info seed {seed}: scheduled for {when:%H:%M:%S}")
        deadline = when.timestamp() + 30
        while any(JOBS[j]["run"] is None for j in jobs.values()) and time.time() < deadline:
            for job_id in jobs.values():
                runs = every(p["read_ctrl"], "/v3/runs", [("job_id", job_id)])
                if runs:
                    JOBS[job_id]["run"] = runs[-1]["id"]
            time.sleep(0.5)


def follow(job_ids: list[str], deadline_s: float) -> None:
    """Poll the runs until each has ended; every change of state or attempt goes to polls.jsonl."""
    deadline = time.monotonic() + deadline_s
    seen: dict[str, tuple] = {}
    left = {j for j in job_ids if JOBS[j]["run"]}
    while left and time.monotonic() < deadline:
        for job_id in sorted(left):
            r = get(JOBS[job_id]["read_ctrl"], f"/v3/runs/{JOBS[job_id]['run']}")
            now = (r["state"], r["attempt"], r.get("finished_at") is not None)
            if seen.get(job_id) != now:
                seen[job_id] = now
                jsonl("polls.jsonl", {"t": time.time(), "load": load(), "job": job_id, "state": r["state"],
                                      "attempt": r["attempt"], "finished": now[2]})
            if r["state"] in TERMINAL and r.get("finished_at") is not None:
                left.discard(job_id)
        time.sleep(0.5)
    if left:
        say(f"info runs not ended after {deadline_s} s: {sorted(left)}")


def settle(job_ids: list[str], wait_s: float) -> None:
    """Wait until no machine holds a container of these jobs (a dead attempt is destroyed after its die)."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        names = "".join(docker(m, "ps", "-a", "--format", '{{.Label "nca.alloc"}}') for m in MACHINES)
        if not any(f"_crons/{j}." in names for j in job_ids):
            return
        time.sleep(1)


def judge_seed(p: dict) -> None:
    seed = p["seed"]
    jobs = {c: f"c94-{seed}-{c}" for c in ("a", "b", "c")}
    rows = container_events()
    result = {}
    for c, job_id in jobs.items():
        run_id = JOBS.get(job_id, {}).get("run")
        listed = every(p["read_ctrl"], "/v3/runs", [("job_id", job_id)])
        if run_id is None or len(listed) != 1 or listed[0]["id"] != run_id:
            expect({"a": "E1", "b": "E7", "c": "E8"}[c], False, f"seed {seed} {c}: one run", f"{len(listed)} runs")
            continue
        reads = {m: get(m, f"/v3/runs/{run_id}") for m in CTRL}
        run = reads[p["read_ctrl"]]
        attempts = run.get("attempts") or []
        seen = {n: facts(v) for n, v in by_attempt(rows, job_id, run_id).items()}
        for f in seen.values():
            f["load_at_start"], f["load_at_term"] = load_at(f["start"]), load_at(f["term"])
        result[c] = {"run": run, "docker": seen}
        jsonl("runs.jsonl", {"seed": seed, "case": c, "job": job_id, "trigger": p["trigger"], "run": run, "docker": seen})
        expect("E9", reads["m1"] == reads["m2"] == reads["m4"], f"seed {seed} {c}: the same through 3 controllers")
        decl = get(p["read_ctrl"], f"/v3/jobs/{job_id}")
        want = {"a": (5000, 1), "b": (5000, 0), "c": (3_600_000, 0)}[c]
        expect("E10", (decl.get("timeout"), decl.get("retries")) == want, f"seed {seed} {c}: declaration",
               f"timeout {decl.get('timeout')} retries {decl.get('retries')}")
        if c == "a":
            expect("E1", run["attempt"] == 2 and [x["attempt"] for x in attempts] == [1, 2] and sorted(seen) == [1, 2]
                   and all(f["creates"] == f["starts"] == f["dies"] == 1 for f in seen.values()),
                   f"seed {seed} a: attempts 1 and 2, one container each",
                   f"run attempts {[x['attempt'] for x in attempts]}, docker {sorted(seen)}")
            for n in (1, 2):
                f = seen.get(n) or facts([])
                on = f"seed {seed} a attempt {n} on {f['machine']}"
                expect("E2", f["term_after_start"] is not None and 5.0 <= f["term_after_start"] <= 5 + PASS_S + 2,
                       f"{on}: SIGTERM after start", f"{f['term_after_start']} s, load {f.get('load_at_term')}")
                expect("E3", f["kill_after_term"] is not None and 29.9 <= f["kill_after_term"] <= 31.0,
                       f"{on}: SIGKILL after SIGTERM", f"{f['kill_after_term']} s")
                expect("E4", f["exit"] == "137" and f["die_after_kill"] is not None and f["die_after_kill"] >= 0,
                       f"{on}: died of SIGKILL", f"status {f['exit']}, die - kill9 {f['die_after_kill']} s")
            expect("E5", run["state"] == "failed" and run.get("message") == TIMED_OUT.format(5000)
                   and [x.get("state") for x in attempts] == ["failed", "failed"], f"seed {seed} a: recorded as failed",
                   f"run {run['state']} '{run.get('message')}', attempts {[x.get('state') for x in attempts]}")
            gap = (None if not (seen.get(1) and seen.get(2) and seen[1]["die"] and seen[2]["start"])
                   else round(seen[2]["start"] - seen[1]["die"], 3))
            expect("E6", gap is not None and gap > 0, f"seed {seed} a: attempt 2 starts after attempt 1 died", f"{gap} s")
        else:
            tag, least = ("E7", 3.0) if c == "b" else ("E8", 120.0)
            f = seen.get(1) or facts([])
            expect(tag, run["state"] == "succeeded" and run["attempt"] == 1 and len(attempts) == 1
                   and run.get("exit_code") == 0 and sorted(seen) == [1] and f["creates"] == f["starts"] == f["dies"] == 1
                   and not f["kills"] and f["exit"] == "0" and f["die_after_start"] is not None
                   and f["die_after_start"] >= least, f"seed {seed} {c}: succeeded, never signalled",
                   f"run {run['state']} attempt {run['attempt']}, lived {f['die_after_start']} s, kills {f['kills']}, "
                   f"status {f['exit']}")


def seed_part() -> None:
    quiet("seed part")
    plans = [plan(s) for s in SEEDS]
    pending: list[dict] = []

    def judge(q: dict) -> None:
        try:
            settle([f"c94-{q['seed']}-{k}" for k in "abc"], 45)
            judge_seed(q)
        except Exception as err:  # reported as a fault of the run, never silently skipped
            expect("H", False, f"seed {q['seed']}: judged", f"{type(err).__name__}: {str(err)[:300]}")

    for p in plans:
        say(f"info seed {p['seed']}: {p['trigger']}, order {p['order']}, deploy via {p['deploy_ctrl']}")
        try:
            start_seed(p)
            follow([f"c94-{p['seed']}-{c}" for c in ("a", "b")], 180)
        except Exception as err:
            expect("H", False, f"seed {p['seed']}: started and followed", f"{type(err).__name__}: {str(err)[:300]}")
        pending.append(p)
        # judge the seeds whose 120 s sleep has ended
        for q in list(pending):
            c = JOBS.get(f"c94-{q['seed']}-c") or {}
            run = get(q["read_ctrl"], f"/v3/runs/{c['run']}") if c.get("run") else None
            if run is None or (run["state"] in TERMINAL and run.get("finished_at") is not None):
                judge(q)
                pending.remove(q)
    for q in pending:
        c = f"c94-{q['seed']}-c"
        if c in JOBS:
            follow([c], 200)
        judge(q)
    say("info seed part: end")


# ── the live part ────────────────────────────────────────────────────────────────────────────────────────

def live_part() -> None:
    quiet("live part")
    job_id = "c94-live"
    spec = declare(job_id, "live", "0 0 1 1 *")
    call("deploy", lambda: CL["m1"].deploy(spec))
    run = call("jobs.run", lambda: CL["m1"].jobs.run(job_id))
    JOBS[job_id] = {"seed": None, "case": "live", "trigger": "manual", "read_ctrl": "m1", "run": run.id}
    start = None
    deadline = time.monotonic() + 60
    while start is None and time.monotonic() < deadline:
        for found in by_attempt(container_events(), job_id, run.id).values():
            start = facts(found)["start"]
        time.sleep(0.5)
    if start is None:
        expect("L1", False, "live: a container started", "none within 60 s")
        return
    bound = start + 10 + PASS_S + 42
    say(f"info live: container started, load {load()}; bound at start + {10 + PASS_S + 42:.0f} s")
    time.sleep(max(0, bound - time.time()))
    asked = time.time()
    left = {m: [x for x in docker(m, "ps", "-a", "--format", '{{.Names}} {{.Status}} {{.Label "nca.alloc"}}').splitlines()
                if f"_crons/{job_id}." in x] for m in MACHINES}
    answered = time.time()
    follow([job_id], 120)
    settle([job_id], 45)
    time.sleep(10)
    seen = {n: facts(v) for n, v in by_attempt(container_events(), job_id, run.id).items()}
    for f in seen.values():
        f["load_at_start"], f["load_at_term"] = load_at(f["start"]), load_at(f["term"])
    f = seen.get(1) or facts([])
    end = get("m1", f"/v3/runs/{run.id}")
    jsonl("runs.jsonl", {"seed": None, "case": "live", "job": job_id, "trigger": "manual", "run": end, "docker": seen,
                         "ps_at_bound": left, "ps_asked_after_start": round(asked - start, 3),
                         "ps_answered_after_start": round(answered - start, 3)})
    expect("L1", not any(left.values()) and f["destroy_after_start"] is not None and f["destroy_after_start"] <= 53.0,
           "live: no container left 53 s after start",
           f"ps -a asked {asked - start:.3f} to {answered - start:.3f} s after start: {left}; SIGTERM at "
           f"{f['term_after_start']} s, SIGKILL {f['kill_after_term']} s later, destroyed at {f['destroy_after_start']} s, "
           f"load {f.get('load_at_term')}")
    expect("L2", end["state"] == "failed" and end["attempt"] == 1 and sorted(seen) == [1]
           and end.get("message") == TIMED_OUT.format(10000), "live: one attempt, recorded as failed",
           f"{end['state']} attempt {end['attempt']} '{end.get('message')}', containers of attempts {sorted(seen)}")
    say("info live part: end")


# ── what Docker says of each kill ───────────────────────────────────────────────────────────────────────

DECISION = "using the force"


def rfc3339(stamp: str) -> float:
    main_part, _, frac = stamp.rstrip("Z").partition(".")
    whole = datetime.strptime(main_part, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    return whole + float("0." + (frac or "0")[:9])


def kill_log(rows: list[dict]) -> None:
    """Records, judges nothing: dockerd's journal of each machine, and for every kill event of the runs the
    line with which dockerd decided on SIGKILL, beside the time of the signal. dockerd logs no line for the
    SIGTERM, which it sends on the daemon's stop call."""
    journals = {}
    for m in MACHINES:
        out = live.mx(m, "journalctl", "-u", "docker", "--no-pager", "-o", "short-iso-precise", check=False)
        journals[m] = out.replace(KEY, "<key>").splitlines()
    (OUT / "dockerd-journal.txt").write_text("".join(f"{m} {x}\n" for m, v in journals.items() for x in v))
    terms = {(r["machine"], r["id"]): r["t"] for r in rows if r["action"] == "kill" and r["signal"] == "15"}
    for row in sorted(rows, key=lambda x: x["t"]):
        if row["action"] != "kill" or not (row["alloc"] or "").startswith("_crons/c94-"):
            continue
        kill = {"machine": row["machine"], "alloc": row["alloc"], "container": row["id"], "signal": row["signal"],
                "signal_t": row["t"], "load_at_signal": load_at(row["t"])}
        if row["signal"] == "9":
            lines = [x for x in journals[row["machine"]] if DECISION in x and f"container={row['id']}" in x]
            kill["dockerd_lines"] = lines
            stamp = lines[0].split('time="', 1)[1].split('"', 1)[0] if lines else None
            decided = rfc3339(stamp) if stamp else None
            term = terms.get((row["machine"], row["id"]))
            kill["decision_t"] = decided
            kill["term_to_decision_s"] = None if None in (term, decided) else round(decided - term, 3)
            kill["decision_to_signal_s"] = None if decided is None else round(row["t"] - decided, 3)
            kill["term_to_signal_s"] = None if term is None else round(row["t"] - term, 3)
            say(f"info kill 9 {row['machine']} {row['alloc']}: SIGTERM->decision {kill['term_to_decision_s']} s, "
                f"decision->SIGKILL {kill['decision_to_signal_s']} s, decision at {stamp}")
        jsonl("kills.jsonl", kill)


# ── all ──────────────────────────────────────────────────────────────────────────────────────────────────

def main() -> None:
    threading.Thread(target=sample_load, daemon=True).start()
    time.sleep(1.2)
    status = get("m1", "/v3/cluster/status")
    machines = every("m1", "/v3/machines")
    say(f"info voters {status.get('voter_ids')} leader {status.get('leader_id')} info {get('m1', '/v3/info')} "
        f"machines {[(x.get('id'), x.get('state')) for x in machines]} seeds {SEEDS}")
    expect("G0", len(status.get("voter_ids") or []) == 3 and len(machines) == 4
           and all(x.get("state") == "active" for x in machines), "3 voters and 4 active machines")
    start_recorders()
    time.sleep(2)
    sentinel("begin")
    if ARGS.part in ("all", "seeds"):
        seed_part()
    if ARGS.part in ("all", "live"):
        live_part()
    time.sleep(5)
    sentinel("end")
    time.sleep(3)
    rows = container_events()
    for row in rows:
        jsonl("container-events.jsonl", row)
    for e in every("m1", "/v3/events", [("types", "run.*"), ("cursor", 0)]):
        jsonl("cluster-events.jsonl", e)
    runs = every("m1", "/v3/runs")
    mine = {x["run"] for x in JOBS.values()}
    stray = []
    for row in rows:
        alloc = row["alloc"] or ""
        if alloc.startswith("_crons/c94-"):
            job_id, run_id = alloc[len("_crons/"):].rsplit("/", 1)[0].split(".", 1)
            if JOBS.get(job_id, {}).get("run") != run_id:
                stray.append((row["machine"], row["action"], alloc))
    extra = [r["id"] for r in runs if r["id"] not in mine]
    expect("G1", not stray and not extra and len(runs) == len(JOBS), f"{len(runs)} runs for {len(JOBS)} jobs, no other container",
           f"stray {stray[:4]} extra {extra[:4]}" if stray or extra else "")
    heard = {m: sorted({x["name"] for x in rows if x["machine"] == m and x["action"] == "start"
                        and (x["name"] or "").startswith("c94-sentinel-")}) for m in MACHINES}
    expect("G2", all(v == ["c94-sentinel-begin", "c94-sentinel-end"] for v in heard.values()),
           "each recorder saw the sentinel before and after", f"{heard}")
    leader_log()
    try:
        kill_log(rows)
    except Exception as err:  # a record of what was seen; it changes no judged line
        say(f"info kill log not written: {type(err).__name__}: {str(err)[:300]}")
    status = get("m1", "/v3/cluster/status")
    (OUT / "results.json").write_text(json.dumps({"tags": TAGS, "fails": FAILS, "retries_unavailable": RETRIES_503,
                                                  "leader_at_end": status.get("leader_id"), "seeds": SEEDS}, indent=1) + "\n")
    judged = sum(a + b for a, b in TAGS.values())
    say(f"SUMMARY part {ARGS.part}: {judged} lines judged, {len(FAILS)} failed; by tag (held, failed): {TAGS}; "
        f"calls sent again for no leader: {len(RETRIES_503)}; leader at end {status.get('leader_id')}")


main()
sys.exit(1 if FAILS else 0)
