#!/usr/bin/env python3
"""COR-319 judgement of one collected run (live or in-process), written before the first run.

Usage: analyze.py RAW_DIR [--control]      (RAW_DIR/raw.jsonl; writes RAW_DIR/summary.json and prints the table)
Exit status 0 when every check passes, 1 when one fails. With --control the run is the mutant's: the same checks are
evaluated, and the control's own expectations (C1, C2) are judged as well; exit status 0 when the control failed the way
the record names (the checks failed and the shortfall is at least the pull and startup time).

# What counts (fixed before the first run; the text of the record and its reading are in evidence/COR-319.md)

True interval of an allocation (a pod of an app, an attempt of a job run), from the Raft log, never from the usage rows:
  start  the leader-stamped `at` of the committed entry that PLACES it:
         - an app pod: the `allocate` command (it also emits `pod.scheduled`; its log index is the pod's `allocated_at`);
         - a job attempt (cron or handler run): the first committed `record_job_attempt` of the run that carries a
           machine in a non-terminal state (`state/jobs.rs`: it inserts the allocation row).
  stop   the leader-stamped `at` of the committed entry that MARKS IT STOPPED, i.e. deletes the allocation row:
         - an app pod: the `release` command with `confirmed: true` for that instance, generation and allocated_at
           (it also emits `pod.stopped`); a `release_unacknowledged` entry ends it the same way;
         - a job attempt: the first committed `record_job_attempt` of the run in a terminal state (succeeded, failed,
           cancelled), which deletes the allocation row and calls `usage::allocation_released`.
  An allocation without a stop entry in the log is a failure of the harness or the product (check L0).

Expected reserved usage of a group of allocations (an app or a job; and per machine): cpu * ms core-ms and mem_MiB * ms
MiB-ms and pod_ms = ms, summed over its intervals. Reservations: a319, never319, pend319, lr319: 0.5 core, 256 MiB;
cron319: 1 core, 64 MiB; hdl319: 0.25 core, 64 MiB; trg319: 0.1 core, 16 MiB (`SPECS`, also written by the collector).
Error in ms: (observed - expected) / cpu for CPU, / MiB for memory, observed - expected for pod_ms. Bound: 25 ms per
interval of the group (`BOUND_MS`), also per (group, machine) row for the intervals that were on that machine.

Checks (each a sentence of the record):
  U1  per workload (apps a319, never319, lr319, trg319; jobs cron319, hdl319): cpu_reserved_core_ms,
      memory_reserved_mib_ms and pod_ms, grouped by app_id / job_id, equal the log's within 25 ms * intervals.
  U2  the same per (workload, machine) row of the group `kind,app_id,job_id,machine_id`.
  U3  pend319 (pending for 60 s) adds zero: no allocation in the log, no usage row, its pods read `pending` in every
      sample of the 60 s.
  U4  never319 (the health check never passes): at least one interval, the sum of its intervals is at least 60 s, no
      `pod.ready` event of it; its charge is U1's.
  U5  the pull is charged: the proxy log shows each pulled layer taking between 19 s and 25 s; every healthy pod's
      placement-to-ready time is at least 15 s (the readiness delay); the charge of a319 is U1's (which includes them).
  U6  cron319: its run's JobRun.usage is not null, equals the rows grouped by job_id (all numeric fields, exactly), and
      its cpu/memory/pod_ms equal the log's interval within 25 ms; the interval is at least 30 s.
  U7  hdl319 (a handler is a job in 1.2): one run of at least 10 s, its rows as U1; its JobRun.usage equals its rows.
  U8  keys: the rows of `kind,app_id,job_id,machine_id,label:team` carry label team=cor319 for every workload, and
      their sums per workload equal the sums of U1's grouping (exactly).
  U9  lr319 (a leader restart between its placement and its stop): U1/U2 for it; the leader and the pod machine are
      reported.
  K1  the event log and the Raft log agree: for every app pod the `pod.scheduled` and `pod.stopped` events carry the
      `at` of the `allocate` and of the confirming `release` entry (0 ms).
  S0  the scenario ran as written: pod.ready exists for every a319, lr319 pod; the 3 pods of a319 were placed at three
      different times (at least 8 s apart); the run of cron319 and the handler run ended `succeeded`.

Control (--control): the mutant starts the meter at readiness.
  C1  for every workload with pods that became ready, the shortfall in pod_ms (expected - observed) is at least the
      sum over its pods of (pod.ready - pod.scheduled) minus 25 ms per pod; for never319 (never ready) the shortfall
      is at least its whole interval minus 25 ms.
  C2  U1 fails for a319 and for never319.
"""
import json
import os
import sys
from collections import defaultdict

BOUND_MS = 25
SPECS = {"a319": (0.5, 256), "never319": (0.5, 256), "pend319": (0.5, 256), "lr319": (0.5, 256),
         "cron319": (1.0, 64), "hdl319": (0.25, 64), "trg319": (0.1, 16)}
APPS = ("a319", "never319", "lr319", "trg319")
JOBS = ("cron319", "hdl319")
TERMINAL = ("succeeded", "failed", "cancelled")
NUM = ("pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms", "cpu_burst_core_ms", "memory_reserved_mib_ms",
       "memory_used_mib_ms", "memory_burst_mib_ms", "disk_mib_ms")


def load(path):
    out = defaultdict(list)
    with open(os.path.join(path, "raw.jsonl")) as f:
        for line in f:
            line = line.strip()
            if line:
                o = json.loads(line)
                out[o["kind"]].append(o["data"])
    return out


def mid(x):
    """Machine ids compare as integers (the log writes 16 hex-looking digits; the API the same)."""
    try:
        return int(str(x))
    except ValueError:
        return str(x)


def allocations(log):
    """Every allocation of the run with its true interval, from the log."""
    allocs, open_pods, open_runs = [], {}, {}
    # The log index of every placement the machines acknowledged: `record_pod_detail` names the `allocated_at` of the
    # allocation it is about. A job attempt is placed by the first committed entry with a machine for that run and
    # attempt whose index is one of these (a cron attempt: `record_job_attempt` with a machine; an event job:
    # `dispatch_event_job`, whose run id has no job name, so the name comes from any other entry of that run).
    placed_idx = {op.get("allocated_at") for e in log for op in e["ops"]
                  if op.get("type") == "record_pod_detail" and op.get("allocated_at") is not None}
    run_job = {}
    for e in log:
        for op in e["ops"]:
            if op.get("run") and op.get("job"):
                run_job[op["run"]] = op["job"]
            inst = op.get("instance") or ""
            if inst.startswith("_crons/") and "." in inst:
                run_job.setdefault(inst.split("/")[1].split(".", 1)[1], inst.split("/")[1].split(".", 1)[0])
    for e in log:
        for op in e["ops"]:
            t = op.get("type")
            if t == "dispatch_event_job":
                key = (op.get("run"), op.get("attempt"))
                if key not in open_runs and op.get("machine") and e["idx"] in placed_idx:
                    job = run_job.get(op["run"])
                    a = {"kind": "job", "owner": job, "instance": f"{job}.{op['run']}/{op['attempt']}",
                         "generation": op["attempt"], "machine": op["machine"], "idx": e["idx"], "start": e["at"],
                         "stop": None, "how": None, "run": op["run"], "placed_by": "dispatch_event_job"}
                    allocs.append(a)
                    open_runs[key] = a
                continue
            if t == "allocate":
                inst = op["instance"]
                a = {"kind": "app", "owner": inst.split("/")[0], "instance": inst, "generation": op["generation"],
                     "machine": op["machine"], "idx": e["idx"], "start": e["at"], "stop": None, "how": None}
                allocs.append(a)
                open_pods[(inst, op["generation"], e["idx"])] = a
            elif t == "release" and op.get("confirmed"):
                key = (op["instance"], op["generation"], op.get("allocated_at"))
                a = open_pods.pop(key, None)
                if a is None:  # a confirmation that names no allocated_at: the open one of that instance and generation
                    cands = [k for k in open_pods if k[0] == op["instance"] and k[1] == op["generation"]]
                    a = open_pods.pop(max(cands, key=lambda k: k[2])) if cands else None
                if a is not None:
                    a["stop"], a["how"] = e["at"], "release(confirmed)"
            elif t == "release_unacknowledged":
                a = open_pods.pop((op["instance"], op["generation"], op.get("allocated_at")), None)
                if a is not None:
                    a["stop"], a["how"] = e["at"], "release_unacknowledged"
            elif t == "record_job_attempt":
                key = (op.get("run"), op.get("attempt"))
                st = op.get("state")
                if key not in open_runs and op.get("machine") and st not in TERMINAL and st != "unknown" \
                        and e["idx"] in placed_idx:
                    a = {"kind": "job", "owner": op.get("job"), "instance": f"{op.get('job')}.{op.get('run')}/{op.get('attempt')}",
                         "generation": op.get("attempt"), "machine": op["machine"], "idx": e["idx"], "start": e["at"],
                         "stop": None, "how": None, "run": op.get("run")}
                    allocs.append(a)
                    open_runs[key] = a
                elif key in open_runs and st in TERMINAL:
                    a = open_runs.pop(key)
                    a["stop"], a["how"] = e["at"], f"record_job_attempt({st})"
    return allocs


def main(path, control):
    raw = load(path)
    meta = raw["meta"][0]
    log = raw["log"]
    results = []

    def res(i, ok, text):
        results.append((i, bool(ok), text))
        print(f"{i} {'PASS' if ok else 'FAIL'}  {text}")

    allocs = [a for a in allocations(log) if a["owner"] in SPECS]
    unresolved = [a for a in allocs if a["stop"] is None]
    res("L0", not unresolved and allocs,
        f"{len(allocs)} allocations of the record's workloads in the log, {len(unresolved)} without a stop entry"
        + "".join(f" [{a['instance']} idx {a['idx']}]" for a in unresolved))
    for a in allocs:
        a["ms"] = (a["stop"] - a["start"]) if a["stop"] is not None else 0
    by_owner = defaultdict(list)
    for a in allocs:
        by_owner[a["owner"]].append(a)
    for owner in sorted(by_owner):
        for a in by_owner[owner]:
            print(f"   interval {owner:9s} {a['instance']:34s} machine {mid(a['machine'])} idx {a['idx']:>6} "
                  f"placed {a['start']} stopped {a['stop']} ({a['how']}) = {a['ms']} ms")

    # ── the usage rows ──
    api = {u["group_by"]: u for u in raw["usage_api"]}

    def rows(group):
        u = api.get(group, {})
        return (u.get("response") or {}).get("items") or []

    by_app = {r["group"].get("app_id"): r for r in rows("app_id") if r["group"].get("app_id")}
    by_job = {r["group"].get("job_id"): r for r in rows("job_id") if r["group"].get("job_id")}
    per_machine = defaultdict(lambda: defaultdict(int))
    per_machine_rows = {}
    for r in rows("kind,app_id,job_id,machine_id"):
        g = r["group"]
        owner = g.get("app_id") or g.get("job_id")
        if owner in SPECS and g.get("kind") != "machine":
            per_machine_rows[(owner, mid(g.get("machine_id")))] = r

    def judge(i, owner, row, intervals, label):
        cpu, mem = SPECS[owner]
        ms = sum(a["ms"] for a in intervals)
        n = len(intervals)
        bound = BOUND_MS * n
        if row is None:
            res(i, False, f"{label}: no usage row; expected {ms} ms over {n} interval(s)")
            return None
        e_cpu = (row["cpu_reserved_core_ms"] - cpu * ms) / cpu
        e_mem = (row["memory_reserved_mib_ms"] - mem * ms) / mem
        e_pod = row["pod_ms"] - ms
        ok = abs(e_cpu) <= bound and abs(e_mem) <= bound and abs(e_pod) <= bound
        res(i, ok, f"{label}: {n} interval(s) = {ms} ms; observed pod_ms {row['pod_ms']} ({e_pod:+d} ms), cpu_reserved "
                   f"{row['cpu_reserved_core_ms']} vs {cpu * ms:.0f} ({e_cpu:+.1f} ms), memory_reserved "
                   f"{row['memory_reserved_mib_ms']} vs {mem * ms} ({e_mem:+.1f} ms); bound {bound} ms")
        return {"owner": owner, "n": n, "expected_ms": ms, "e_cpu_ms": e_cpu, "e_mem_ms": e_mem, "e_pod_ms": e_pod, "ok": ok}

    judged = {}
    for owner in APPS + JOBS:
        row = (by_app if owner in APPS else by_job).get(owner)
        judged[owner] = judge("U1", owner, row, by_owner.get(owner, []), f"{owner} total")
    for owner, machine in sorted({(o, mid(a["machine"])) for o in SPECS for a in by_owner.get(o, [])}, key=str):
        ivs = [a for a in by_owner[owner] if mid(a["machine"]) == machine]
        judge("U2", owner, per_machine_rows.get((owner, machine)), ivs, f"{owner} on machine {machine}")
    extra = sorted((o, m) for (o, m) in per_machine_rows if not any(mid(a["machine"]) == m for a in by_owner.get(o, [])))
    res("U2x", not extra, f"rows on machines that held none of the workload's allocations: {extra}")

    # U3 pending
    pend_alloc = [a for a in allocations(log) if a["owner"] == "pend319"]
    pend_row = by_app.get("pend319")
    pend_nonzero = pend_row is not None and any(pend_row[k] for k in NUM)
    samples = [(p["t"], p["apps"].get("pend319")) for p in raw.get("pods", []) if "pend319" in p.get("apps", {})]
    phases = {p["name"]: p for p in raw["phase"]}
    t_dep = phases.get("T: deploy a319 (1 pod), never319, pend319", {}).get("t")
    t_rm = phases.get("remove pend319 (60 s after its deployment)", {}).get("t")
    window = [(t, s) for t, s in samples if t_dep and t_rm and t_dep <= t <= t_rm]
    states = [[p[1] for p in s] if isinstance(s, list) else ["error"] for t, s in window]
    span = (window[-1][0] - window[0][0]) if len(window) > 1 else 0
    all_pending = bool(window) and all(st and all(x == "pending" for x in st) for st in states)
    res("U3", not pend_alloc and not pend_nonzero and all_pending and span >= 55000 and t_dep and t_rm and t_rm - t_dep >= 59500,
        f"pend319: {len(pend_alloc)} allocation(s) in the log, usage row {'none' if pend_row is None else pend_row}; "
        f"{len(window)} pod samples over {span} ms, all pending: {all_pending}; deployed {t_dep}, removed {t_rm}")

    # events
    ev = (raw.get("events") or [{"items": []}])[-1]["items"]
    ready_ev = {e["data"].get("pod_id"): e["timestamp"] for e in ev if e["type"] == "pod.ready"}
    sched_ev = {e["data"].get("pod_id"): e["timestamp"] for e in ev if e["type"] == "pod.scheduled"}
    stop_ev = {e["data"].get("pod_id"): e["timestamp"] for e in ev if e["type"] == "pod.stopped"}
    for a in allocs:
        if a["kind"] == "app":
            slot = a["instance"].split("/")[2]
            a["pod_id"] = f"{a['owner']}:{slot}:{a['idx']}"
            a["ready"] = ready_ev.get(a["pod_id"])
    nr = [a for a in by_owner.get("never319", [])]
    res("U4", nr and sum(a["ms"] for a in nr) >= 60000 and not any(a["ready"] for a in nr),
        f"never319: {len(nr)} interval(s) {[a['ms'] for a in nr]} ms (sum {sum(a['ms'] for a in nr)}), pod.ready events: "
        f"{[a['ready'] for a in nr]}")

    # K1
    bad = []
    for a in allocs:
        if a["kind"] != "app" or a["stop"] is None:
            continue
        if sched_ev.get(a["pod_id"]) != a["start"] or stop_ev.get(a["pod_id"]) != a["stop"]:
            bad.append((a["pod_id"], sched_ev.get(a["pod_id"]), a["start"], stop_ev.get(a["pod_id"]), a["stop"]))
    res("K1", not bad and any(a["kind"] == "app" for a in allocs),
        f"pod.scheduled / pod.stopped events equal the allocate / release entries' times for {sum(a['kind'] == 'app' for a in allocs)} pods; differences: {bad}")

    # D1 (a diagnostic: nothing passes or fails on it) where the containers died and were destroyed against the commits
    dev = [e for d in raw.get("docker_events", []) for e in d.get("items", [])]
    if dev:
        for a in allocs:
            label = a["instance"] if a["kind"] == "app" else f"_crons/{a['owner']}.{a['run']}/{a['generation']}"
            mine = [e for e in dev if e.get("alloc") == label]
            t = {x["action"]: x["timeNano"] / 1e6 for x in sorted(mine, key=lambda x: x["timeNano"])}
            if a["stop"] is not None and mine:
                print(f"   D1 {a['instance']:34s} commit placed {a['start']}: create {t.get('create', 0) - a['start']:+.0f} ms, start "
                      f"{t.get('start', 0) - a['start']:+.0f} ms; commit stopped {a['stop']}: die {t.get('die', 0) - a['stop']:+.0f} ms, "
                      f"destroy {t.get('destroy', 0) - a['stop']:+.0f} ms")

    # U5
    proxy = (raw.get("proxy") or [{"lines": []}])[-1]["lines"]
    blobs = [p for p in proxy if p["throttled"]]
    durs = [(p["client"], p["path"].split("/")[3] if p["path"].count("/") > 3 else p["path"], p["t1"] - p["t0"], p["bytes"]) for p in blobs]
    print("   throttled layer blobs (client, repository, ms, bytes):", durs)
    pulls = defaultdict(lambda: [None, None])
    for p in proxy:
        if p["method"] == "GET" and "/manifests/" in p["path"] and p["status"] == 200:
            k = (p["client"], p["path"].split("/")[3])
            pulls[k][0] = p["t0"] if pulls[k][0] is None else min(pulls[k][0], p["t0"])
        if p["throttled"]:
            k = (p["client"], p["path"].split("/")[3])
            pulls[k][1] = max(pulls[k][1] or 0, p["t1"])
    pull_ms = {f"{c}/{r}": (e - s) for (c, r), (s, e) in pulls.items() if s and e}
    print("   measured pull time per machine and image (first manifest request to last layer byte, ms):", pull_ms)
    healthy = [a for a in allocs if a["kind"] == "app" and a["owner"] in ("a319", "lr319") and a["stop"] is not None]
    ready_lag = {a["pod_id"]: (a["ready"] - a["start"]) if a["ready"] else None for a in healthy}
    if meta.get("mode") == "sim":
        holds = raw.get("hold", [])
        res("U5", holds and all(19000 <= h["pull_ms"] <= 25000 for h in holds) and healthy
            and all(v is not None and v >= 35000 for v in ready_lag.values()),
            f"stand-in for the pull: {len(holds)} held container creation(s) of {[h['pull_ms'] for h in holds]} ms (bound 19000..25000); "
            f"placement-to-ready of the healthy pods {ready_lag} (at least 35000 = the held pull and the 15 s readiness delay)")
    else:
        res("U5", durs and all(19000 <= d[2] <= 25000 for d in durs) and healthy
            and all(v is not None and v >= 15000 for v in ready_lag.values())
            and any(v is not None and v >= 35000 for v in ready_lag.values()),
            f"{len(durs)} layer pull(s) took {[d[2] for d in durs]} ms (bound 19000..25000); placement-to-ready of the healthy pods {ready_lag} "
            f"(every one at least 15000, the pod that pulled at least 35000 = pull and readiness delay)")

    # S0
    a_starts = sorted(a["start"] for a in by_owner.get("a319", []))
    gaps = [b - a for a, b in zip(a_starts, a_starts[1:])]
    runs = {r["name"]: r["run"] for r in raw.get("runs", [])}
    run_states = {k: v.get("state") for k, v in runs.items()}
    res("S0", len(a_starts) == 3 and all(g >= 8000 for g in gaps) and all(a["ready"] for a in healthy)
        and all(s == "succeeded" for s in run_states.values()) and len(run_states) == 2,
        f"a319 placements {a_starts} (gaps {gaps}); every healthy pod became ready: {all(a['ready'] for a in healthy)}; runs {run_states}")

    # U6 / U7
    sums = lambda r: {k: r[k] for k in NUM if k in r}  # noqa: E731
    for owner, name, minimum in (("cron319", "run", 30000), ("hdl319", "handler_run", 10000)):
        run = runs.get(name)
        ivs = by_owner.get(owner, [])
        if run is None or run.get("usage") is None:
            res("U6" if owner == "cron319" else "U7", False, f"{owner}: the run has no usage ({'no run' if run is None else 'usage null'})")
            continue
        u = run["usage"]
        total = by_job.get(owner)
        cpu, mem = SPECS[owner]
        ms = sum(a["ms"] for a in ivs)
        equal = total is not None and all(u.get(k) == total.get(k) for k in NUM)
        e_cpu = (u["cpu_reserved_core_ms"] - cpu * ms) / cpu
        e_mem = (u["memory_reserved_mib_ms"] - mem * ms) / mem
        e_pod = u["pod_ms"] - ms
        bound = BOUND_MS * len(ivs)
        ok = (equal and ivs and abs(e_cpu) <= bound and abs(e_mem) <= bound and abs(e_pod) <= bound
              and ms >= minimum and run.get("state") == "succeeded")
        res("U6" if owner == "cron319" else "U7", ok,
            f"{owner}: JobRun.usage {sums(u)} group {u.get('group')} equals the rows by job_id: {equal}; interval {ms} ms "
            f"(at least {minimum}); errors pod {e_pod:+d} ms, cpu {e_cpu:+.1f} ms, memory {e_mem:+.1f} ms; bound {bound}; run state {run.get('state')}")
    res("U7b", all(r["group"].get("app_id") != "hdl319" for r in rows("app_id")),
        "the handler's time is not in any app_id group of its own (a handler is a job in 1.2: its rows are the job_id group `hdl319`, kind "
        f"{[r['group'].get('kind') for r in rows('kind,app_id,job_id') if r['group'].get('job_id') == 'hdl319']})")

    # U8
    lab = {}
    for r in rows("kind,app_id,job_id,machine_id,label:team"):
        g = r["group"]
        owner = g.get("app_id") or g.get("job_id")
        if owner in SPECS and g.get("kind") != "machine":
            lab.setdefault(owner, []).append(r)
    ok8 = True
    notes = []
    for owner in APPS + JOBS:
        rs = lab.get(owner, [])
        labels = {r["group"].get("label:team") for r in rs}
        total_pod = sum(r["pod_ms"] for r in rs)
        ref = (by_app if owner in APPS else by_job).get(owner)
        good = bool(rs) and labels == {"cor319"} and ref is not None and total_pod == ref["pod_ms"] \
            and sum(r["cpu_reserved_core_ms"] for r in rs) == ref["cpu_reserved_core_ms"] \
            and sum(r["memory_reserved_mib_ms"] for r in rs) == ref["memory_reserved_mib_ms"]
        ok8 &= good
        notes.append(f"{owner}: labels {sorted(map(str, labels))}, rows {len(rs)}, pod_ms {total_pod} vs {None if ref is None else ref['pod_ms']}")
    res("U8", ok8, "; ".join(notes))

    # U9
    lead = (raw.get("leader") or [{}])[-1]
    res("U9", judged.get("lr319") is not None and judged["lr319"]["ok"],
        f"lr319 across a restart of the leader's daemon: leader {lead.get('leader')}, pod machine(s) {lead.get('lr319_pod_machines')}; "
        f"result as U1: {judged.get('lr319')}")

    # ── the control ──
    summary = {"settle_ms": meta["settle_ms"], "allocations": [{k: v for k, v in a.items()} for a in allocs],
               "pull_ms": pull_ms, "results": [{"id": i, "ok": ok, "text": t} for i, ok, t in results]}
    failed = [r for r in results if not r[1]]
    if control:
        c_ok = True
        for owner in ("a319", "lr319", "never319"):
            ivs = by_owner.get(owner, [])
            exp = sum(a["ms"] for a in ivs)
            row = by_app.get(owner)
            obs = row["pod_ms"] if row else 0
            short = exp - obs
            if owner == "never319":
                need = exp - BOUND_MS * len(ivs)
            else:
                need = sum((a["ready"] - a["start"]) for a in ivs if a.get("ready")) - BOUND_MS * len(ivs)
            ok = short >= need
            c_ok &= ok
            res("C1", ok, f"{owner}: shortfall {short} ms (expected {exp}, observed {obs}); the pull and startup time (placement to ready) "
                          f"{'= its whole interval' if owner == 'never319' else 'summed over its pods'} less 25 ms per pod is {need} ms")
        u1_failed = {r[2].split(" ")[0] for r in results if r[0] == "U1" and not r[1]}
        c2 = {"a319", "never319"} <= u1_failed
        res("C2", c2, f"U1 failed for {sorted(u1_failed)}")
        verdict = c_ok and c2
        print("CONTROL " + ("FAILED THE WAY THE RECORD NAMES: the meter that starts at readiness is caught" if verdict else "NOT CAUGHT"))
        summary["control_caught"] = verdict
        with open(os.path.join(path, "summary.json"), "w") as f:
            json.dump(summary, f, indent=1, default=str)
        return 0 if verdict else 1
    with open(os.path.join(path, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, default=str)
    print(f"{len(results) - len(failed)} of {len(results)} checks pass" + ("" if not failed else "; failed: " + ", ".join(sorted({r[0] for r in failed}))))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], "--control" in sys.argv[2:]))
