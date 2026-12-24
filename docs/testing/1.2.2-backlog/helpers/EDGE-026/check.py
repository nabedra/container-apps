#!/usr/bin/env python3
"""EDGE-026: a run of a job with retries 0 (or left out) runs exactly one attempt (admin API v3, live cluster of
~/nca123/bin/live).

    LIVE_PREFIX=nca-bl-edge026 LIVE_SUBNET_PREFIX=172.31.252 python3 check.py OUT_DIR [--phase all|start|finish]
                                                                              [--seeds 20] [--window 1800]

``start`` deploys the jobs, runs every job once by ``jobs.run`` and once by its schedule, and writes state.json.
``finish`` waits until the window after the last run has passed, then judges. ``all`` does both. The expectations and
their tags are in expectations.md. The admin key is read from the cluster work folder and never printed.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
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
ap.add_argument("--phase", choices=["all", "start", "finish"], default="all")
ap.add_argument("--seeds", type=int, default=20)
ap.add_argument("--window", type=int, default=1800)
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

KEY = live.api_key()
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
SEEDS = [26001 + i for i in range(ARGS.seeds)]
CASES = ["a", "b", "c"]
GROUPS = 3
LEAD_S = 75
EXIT1 = ["sh", "-c", "exit 1"]
SLEEP60 = ["sh", "-c", 'trap "exit 143" TERM; sleep 60 & wait $!']
TIMED_OUT = "the run timed out after 5000 ms"
TERMINAL = ("succeeded", "failed", "cancelled", "skipped")

T0 = time.monotonic()
LOG = open(OUT / "check.log", "a" if ARGS.phase == "finish" else "w")
STATE_FILE = OUT / "state.json"
STATE: dict = json.loads(STATE_FILE.read_text()) if ARGS.phase == "finish" else {
    "seeds": SEEDS, "window_s": ARGS.window, "tags": {}, "fails": [], "jobs": {}, "timeline": []}


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(text: str) -> None:
    line = f"[{datetime.now(timezone.utc):%H:%M:%S} +{time.monotonic() - T0:7.1f}s load {load()}] " + text.replace(KEY, "<key>")
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def expect(tag: str, cond: bool, what: str, detail: str = "") -> bool:
    STATE["tags"].setdefault(tag, [0, 0])[0 if cond else 1] += 1
    if not cond:
        STATE["fails"].append(f"{tag} {what}")
    say(("ok   " if cond else "FAIL ") + f"[{tag}] {what}" + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def mark(name: str, **data) -> None:
    STATE["timeline"].append({"t": round(time.time(), 3), "event": name, "load": load(), **data})
    say(f"event {name} {json.dumps(data, default=str)[:300]}")


def jsonl(name: str, row: dict) -> None:
    with open(OUT / name, "a") as f:
        f.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")


CL = {m: nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY) for m in CTRL}


def get(m: str, path: str, query=()):
    """One API read through controller ``m``: the answer's JSON as sent."""
    return CL[m]._transport.request("GET", path, query=list(query))


def every(m: str, path: str, query=()) -> list:
    return list(CL[m]._transport.paginate(path, query=list(query)))


def all_runs(m: str = "m1") -> list:
    return every(m, "/v3/runs")


def docker(m: str, *args: str, check=True) -> str:
    done = subprocess.run(["docker", "exec", live.container(m), "docker", *args], capture_output=True, text=True, timeout=120)
    if check and done.returncode:
        raise RuntimeError(f"{m}: docker {args[0]} exited {done.returncode}: {done.stderr.strip()[:300]}")
    return done.stdout


# ── the runtime's event log ──────────────────────────────────────────────────────────────────────────────

def start_recorders() -> None:
    cmd = ('exec docker events --filter type=container --filter event=create --filter event=start --filter event=die '
           '--filter event=destroy --format "{{json .}}" > /tmp/e26-events.log 2>&1')
    for m in MACHINES:
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "-c", cmd], check=True)


def sentinel(which: str) -> None:
    for m in MACHINES:
        docker(m, "run", "--rm", "--network", "none", "--name", f"e26-sentinel-{which}", IMAGE, "true")


def container_events() -> dict[str, list[dict]]:
    found = {}
    for m in MACHINES:
        rows = []
        for line in live.mx(m, "cat", "/tmp/e26-events.log").splitlines():
            e = json.loads(line)
            attrs = e["Actor"]["Attributes"]
            rows.append({"machine": m, "action": e.get("Action") or e.get("status"), "t": e["timeNano"] / 1e9,
                         "id": e["Actor"]["ID"][:12], "name": attrs.get("name"), "alloc": attrs.get("nca.alloc"),
                         "exit": attrs.get("exitCode")})
        found[m] = rows
    return found


# ── the plan of a seed ───────────────────────────────────────────────────────────────────────────────────

def plan(seed: int) -> dict:
    """Every choice of the seed, drawn in one order so that the seed replays it."""
    rng = random.Random(seed)
    order = rng.sample(CASES, len(CASES))
    before = sorted(rng.sample(CASES, rng.choice([1, 2])))
    return {
        "seed": seed, "order": order, "before": before, "deploy_ctrl": rng.choice(CTRL),
        "trigger_ctrl": {c: rng.choice(CTRL) for c in CASES},
        "read_ctrl": {c: rng.choice(CTRL) for c in CASES},
        "group": (seed - 26001) % GROUPS,
    }


def spec_of(job_id: str, case: str, schedule: str) -> dict:
    kw = dict(image=IMAGE, command=SLEEP60 if case == "c" else EXIT1, reserved_cpu=0.05, reserved_memory="64Mi",
              schedule=schedule)
    if case == "c":
        kw.update(retries=0, timeout="5s")
    elif case == "a":
        kw.update(retries=0)
    spec = nca.Job(job_id, **kw).to_dict()
    if case == "b":
        del spec["retries"]
    return spec


# ── start: deploy, trigger, schedule ─────────────────────────────────────────────────────────────────────

def trigger(job_id: str, ctrl: str, seed: int, when: str) -> None:
    deadline = time.monotonic() + 60
    while True:
        asked = time.time()
        try:
            run = CL[ctrl].jobs.run(job_id)
            break
        except nca.ConflictError as err:
            # a scheduled run of the job is still ending; a refusal commits nothing
            jsonl("calls.jsonl", {"seed": seed, "call": "jobs.run", "job": job_id, "ctrl": ctrl, "asked": asked,
                                  "answered": time.time(), "conflict": str(err)[:200]})
            if time.monotonic() > deadline:
                raise
            time.sleep(1)
    jsonl("calls.jsonl", {"seed": seed, "call": "jobs.run", "when": when, "job": job_id, "ctrl": ctrl, "asked": asked,
                          "answered": time.time(), "run": run.id, "state": run.state, "attempt": run.attempt,
                          "trigger": run.trigger})
    STATE["jobs"][job_id]["manual_run"] = run.id


def start() -> None:
    status = get("m1", "/v3/cluster/status")
    machines = every("m1", "/v3/machines")
    STATE["leader"] = {m: get(m, "/v3/cluster/status").get("leader_id") for m in CTRL}
    info = get("m1", "/v3/info")
    mark("cluster", voters=status.get("voter_ids"), leader=STATE["leader"], info=info,
         machines=[(x.get("id"), x.get("state")) for x in machines])
    expect("P0", len(status.get("voter_ids") or []) == 3 and len(machines) == 4
           and all(x.get("state") == "active" for x in machines), "3 voters and 4 active machines")

    default = nca.Job("e26-default", image=IMAGE)
    expect("P2", default.retries == 0 and default.to_dict().get("retries") == 0,
           "a Job of the SDK without retries has retries 0 and sends 0", f"attribute {default.retries}, wire {default.to_dict().get('retries')}")

    start_recorders()
    time.sleep(2)
    sentinel("begin")

    now = time.time()
    first = (int(now + LEAD_S) // 60 + 1) * 60
    mark("schedule", first_occurrence=datetime.fromtimestamp(first, timezone.utc).strftime("%H:%M:%S"), groups=GROUPS)

    plans = [plan(s) for s in SEEDS]
    order = random.Random(26000).sample(plans, len(plans))
    bodies_without_retries = 0
    for p in order:
        at = first + 60 * p["group"]
        when = datetime.fromtimestamp(at, timezone.utc)
        schedule = f"{when.minute} {when.hour} * * *"
        resources = []
        for case in p["order"]:
            job_id = f"e26-{p['seed']}-{case}"
            spec = spec_of(job_id, case, schedule)
            if case == "b" and "retries" not in spec:
                bodies_without_retries += 1
            STATE["jobs"][job_id] = {"seed": p["seed"], "case": case, "at": at, "schedule": schedule,
                                     "before": case in p["before"], "trigger_ctrl": p["trigger_ctrl"][case],
                                     "read_ctrl": p["read_ctrl"][case]}
            resources.append({"kind": "job", "spec": spec})
        asked = time.time()
        receipt = CL[p["deploy_ctrl"]]._transport.request(
            "POST", "/v3/deploy", {"resources": resources, "refresh_images": False, "dry_run": False, "adopt": []},
            write="repeatable")
        jsonl("calls.jsonl", {"seed": p["seed"], "call": "deploy", "ctrl": p["deploy_ctrl"], "asked": asked,
                              "answered": time.time(), "revision": receipt.get("revision"), "plan": p, "resources": resources})
    mark("deployed", jobs=len(STATE["jobs"]), b_bodies_without_retries=bodies_without_retries)

    wrong = []
    for job_id, job in STATE["jobs"].items():
        got = get(job["read_ctrl"], f"/v3/jobs/{job_id}")
        want_timeout = 5000 if job["case"] == "c" else 3_600_000
        if not (got.get("retries") == 0 and got.get("schedule") == job["schedule"]
                and got.get("timeout") in (want_timeout, f"{want_timeout}ms", "5s" if job["case"] == "c" else "1h")):
            wrong.append((job_id, got.get("retries"), got.get("timeout"), got.get("schedule")))
    expect("P1", not wrong and bodies_without_retries == len(SEEDS),
           f"all {len(STATE['jobs'])} jobs read back retries 0, their timeout and schedule; {bodies_without_retries} deploy specs of b had no retries member",
           f"deviations {wrong[:5]}" if wrong else "")

    for job_id, job in STATE["jobs"].items():
        if job["before"]:
            trigger(job_id, job["trigger_ctrl"], job["seed"], "before")
    mark("triggered before", count=sum(j["before"] for j in STATE["jobs"].values()))

    # until every job has its two runs ended; the others are triggered once their scheduled run ended
    seen: dict[str, tuple[float, int]] = {}
    ended: set[str] = set()
    last_report = 0.0
    deadline = first + 60 * GROUPS + 420
    while time.time() < deadline:
        runs = all_runs(random.choice(CTRL))
        now = time.time()
        for r in runs:
            # terminal twice, 3 s apart, with the same attempt: a failed attempt with a retry left reads `failed` too
            if r["state"] in TERMINAL:
                since = seen.setdefault(r["id"], (now, r["attempt"]))
                if since[1] != r["attempt"]:
                    seen[r["id"]] = (now, r["attempt"])
                elif now - since[0] >= 3:
                    ended.add(r["id"])
            else:
                seen.pop(r["id"], None)
                ended.discard(r["id"])
        for job_id, job in STATE["jobs"].items():
            if "manual_run" in job or job["before"]:
                continue
            if any(r["job_id"] == job_id and r["trigger"] == "schedule" and r["id"] in ended for r in runs):
                trigger(job_id, job["trigger_ctrl"], job["seed"], "after")
        if now - last_report >= 30:
            last_report = now
            say(f"info runs {len(runs)}, ended {len(ended)}")
        # every job ran both ways and all those runs ended
        have = {(r["job_id"], r["trigger"]) for r in runs if r["id"] in ended}
        if all((j, "manual") in have and (j, "schedule") in have for j in STATE["jobs"]):
            break
        time.sleep(1.5)
    runs = all_runs()
    for r in runs:
        job = STATE["jobs"].get(r["job_id"])
        if job and r["trigger"] == "schedule":
            job["schedule_run"] = r["id"]
    late = []
    for job_id, job in STATE["jobs"].items():
        if job["before"]:
            mine = [r for r in runs if r["id"] == job.get("manual_run")]
            if not (mine and mine[0].get("finished_at") and mine[0]["finished_at"] / 1000 < job["at"]):
                late.append(job_id)
    expect("P3", not late, "every run triggered before the occurrence had ended before the job's scheduled minute",
           f"{late[:5]}" if late else "")
    finished = [r["finished_at"] / 1000 for r in runs if r.get("finished_at")]
    STATE["last_finished"] = max(finished) if finished else time.time()
    mark("runs ended", runs=len(runs), states=sorted({r["state"] for r in runs}), attempts=sorted({r["attempt"] for r in runs}),
         last_finished=datetime.fromtimestamp(STATE["last_finished"], timezone.utc).strftime("%H:%M:%S"))


# ── finish: wait, read, judge ────────────────────────────────────────────────────────────────────────────

def finish() -> None:
    window = STATE["window_s"]
    until = STATE["last_finished"] + window + 10
    mark("wait", window_s=window, until=datetime.fromtimestamp(until, timezone.utc).strftime("%H:%M:%S"))
    want = 2 * len(STATE["jobs"])
    polls, bad_polls = 0, []
    while True:
        runs = all_runs(random.choice(CTRL))
        highest = max((r["attempt"] for r in runs), default=0)
        jsonl("polls.jsonl", {"t": time.time(), "load": load(), "runs": len(runs), "max_attempt": highest})
        polls += 1
        if len(runs) != want or highest != 1:
            bad_polls.append((len(runs), highest))
        if polls % 5 == 1:
            say(f"info poll {polls}: {len(runs)} runs, highest attempt {highest}, {max(0, until - time.time()):.0f} s left")
        if time.time() >= until:
            break
        time.sleep(min(60, max(1, until - time.time())))
    sentinel("end")
    time.sleep(3)

    read_at = time.time()
    runs = all_runs()
    reads = {}
    for r in runs:
        reads[r["id"]] = {m: get(m, f"/v3/runs/{r['id']}") for m in CTRL}
    events = every("m1", "/v3/events", [("types", "run.*"), ("cursor", 0)])
    containers = container_events()
    for m, rows in containers.items():
        for row in rows:
            jsonl("container-events.jsonl", row)
    for e in events:
        jsonl("cluster-events.jsonl", e)

    by_run: dict[str, list[dict]] = {}
    stray = []
    for m, rows in containers.items():
        for row in rows:
            alloc = row["alloc"] or ""
            if not alloc.startswith("_crons/e26-"):
                continue
            owner, attempt = alloc[len("_crons/"):].rsplit("/", 1)
            job_id, run_id = owner.split(".", 1)
            row["attempt"] = int(attempt)
            by_run.setdefault(run_id, []).append(row)
            job = STATE["jobs"].get(job_id, {})
            if int(attempt) != 1 or run_id not in (job.get("manual_run"), job.get("schedule_run")):
                stray.append((m, row["action"], alloc))

    cells: dict[tuple[str, str], dict[str, list]] = {}
    for job_id, job in STATE["jobs"].items():
        for trig in ("manual", "schedule"):
            case = job["case"]
            cell = cells.setdefault((case, trig), {f"E{i}": [] for i in range(1, 10)})
            mine = [r for r in runs if r["job_id"] == job_id and r["trigger"] == trig]
            if len(mine) != 1:
                for tag in cell:
                    cell[tag].append((job_id, False, f"{len(mine)} runs"))
                continue
            run = mine[0]
            rid = run["id"]
            rows = sorted(by_run.get(rid, []), key=lambda x: x["t"])
            creates = [x for x in rows if x["action"] == "create"]
            starts = [x for x in rows if x["action"] == "start"]
            dies = [x for x in rows if x["action"] == "die"]
            life = round(dies[0]["t"] - starts[0]["t"], 2) if starts and dies else None
            mev = [e for e in events if e.get("data", {}).get("run_id") == rid]
            failed = [e for e in mev if e["type"] == "run.failed"]
            attempts = run.get("attempts") or []
            quiet = round(read_at - run["finished_at"] / 1000, 1) if run.get("finished_at") else None
            jsonl("runs.jsonl", {"seed": job["seed"], "case": case, "trigger": trig, "before": job["before"], "run": run,
                                 "containers": [(x["machine"], x["action"], x["attempt"], x["id"], round(x["t"], 3), x["exit"]) for x in rows],
                                 "life_s": life, "events": [(e["id"], e["type"], e["data"]) for e in mev], "quiet_s": quiet})

            def put(tag, ok, detail):
                cell[tag].append((job_id, bool(ok), detail))

            put("E1", run["trigger"] == trig and run["id"] == job.get(f"{trig}_run"), run["trigger"])
            put("E2", run["state"] == "failed", run["state"])
            put("E3", run["attempt"] == 1 and [a["attempt"] for a in attempts] == [1],
                f"attempt {run['attempt']}, attempts {[a['attempt'] for a in attempts]}")
            if case == "c":
                put("E4", run.get("message") == TIMED_OUT, f"exit {run.get('exit_code')} message {run.get('message')}")
            else:
                put("E4", run.get("exit_code") == 1, f"exit {run.get('exit_code')} message {run.get('message')}")
            put("E5", len(creates) == 1 and len(starts) == 1 and creates[0]["attempt"] == 1
                and starts[0]["id"] == creates[0]["id"], f"{len(creates)} create, {len(starts)} start")
            if case == "c":
                put("E6", life is not None and 5.0 <= life < 60, f"lived {life} s")
            else:
                put("E6", bool(dies) and dies[0]["exit"] == "1", f"status {[d['exit'] for d in dies]}")
            put("E7", quiet is not None and quiet >= window and run["attempt"] == 1 and len(attempts) == 1
                and len(starts) == 1, f"quiet {quiet} s, attempt {run['attempt']}")
            put("E8", len(failed) == 1 and failed[0]["data"].get("attempt") == 1
                and all(e["data"].get("attempt") == 1 for e in mev), f"{[(e['type'], e['data'].get('attempt')) for e in mev]}")
            seen = reads[rid]
            put("E9", seen["m1"] == seen["m2"] == seen["m4"], "differs" if not seen["m1"] == seen["m2"] == seen["m4"] else "equal")

    texts = {"E1": "exactly one run with this trigger", "E2": "state failed", "E3": "attempt 1, one entry in attempts",
             "E4": "failed for the case's reason", "E5": "one create and one start, attempt 1",
             "E6": "the container ended as the case says", "E7": f"no attempt 2 in the {window} s after its end",
             "E8": "one run.failed, attempt 1", "E9": "the same through the 3 controllers"}
    summary = {}
    for (case, trig), tags in sorted(cells.items()):
        for tag, rows in tags.items():
            bad = [(j, d) for j, ok, d in rows if not ok]
            summary[f"{case}/{trig}/{tag}"] = {"held": len(rows) - len(bad), "of": len(rows), "first_bad": bad[:3],
                                               "details": sorted({str(d) for _, _, d in rows})[:6]}
            sample = sorted({str(d) for _, _, d in rows})[:2]
            expect(tag, not bad, f"case {case} by {trig}: {texts[tag]}: {len(rows) - len(bad)} of {len(rows)} runs",
                   f"first {bad[:2]}" if bad else f"{sample}")

    expect("G1", len(runs) == want, f"{len(runs)} runs in the cluster, {want} expected")
    expect("G2", not stray, f"no container of an e26 job but attempt 1 of the {want} runs: {len(stray)} other container events",
           f"{stray[:4]}" if stray else "")
    heard = {m: sorted({x["name"] for x in rows if x["action"] == "start" and (x["name"] or "").startswith("e26-sentinel-")})
             for m, rows in containers.items()}
    expect("G3", all(v == ["e26-sentinel-begin", "e26-sentinel-end"] for v in heard.values()),
           "each recorder saw the sentinel before and after", f"{heard}")
    expect("G4", not bad_polls, f"{polls} polls during the wait: {len(bad_polls)} saw other than {want} runs at attempt 1",
           f"{bad_polls[:4]}" if bad_polls else "")
    lives = [d for (c, _), tags in cells.items() if c == "c" for _, _, d in tags["E6"]]
    quiets = [row["quiet_s"] for row in map(json.loads, open(OUT / "runs.jsonl")) if row["quiet_s"] is not None]
    mark("measured", runs=len(runs), polls=polls, min_quiet_s=min(quiets, default=None), max_quiet_s=max(quiets, default=None),
         case_c_lived=[min(lives, default=None), max(lives, default=None)])
    (OUT / "results.json").write_text(json.dumps({"summary": summary, "tags": STATE["tags"], "fails": STATE["fails"],
                                                  "leader": STATE["leader"], "timeline": STATE["timeline"]}, indent=1) + "\n")


mark("phase " + ARGS.phase, seeds=[SEEDS[0], SEEDS[-1]] if ARGS.phase != "finish" else [STATE["seeds"][0], STATE["seeds"][-1]])
try:
    if ARGS.phase in ("all", "start"):
        start()
    if ARGS.phase in ("all", "finish"):
        finish()
finally:
    STATE_FILE.write_text(json.dumps(STATE, indent=1) + "\n")
judged = sum(a + b for a, b in STATE["tags"].values())
say(f"SUMMARY phase {ARGS.phase}: {judged} lines judged, {len(STATE['fails'])} failed; by tag (held, failed): {STATE['tags']}")
sys.exit(1 if STATE["fails"] else 0)
