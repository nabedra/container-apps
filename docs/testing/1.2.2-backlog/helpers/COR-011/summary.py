#!/usr/bin/env python3
"""COR-011: the table and the counts of a run, read from seeds.jsonl.   python3 summary.py DIR [DIR ...]"""
import json
import os
import statistics
import sys

for d in sys.argv[1:]:
    rows = [json.loads(line) for line in open(os.path.join(d, "seeds.jsonl"))]
    print(f"== {d}: {len(rows)} seeds")
    print("seed init join1 join2 inv2 | status_all_s first_s | deploys_done_s [d1 d2 d3 s] | gate_wait load_at_start -> end | fails | error")
    keys = {}
    for r in rows:
        j = r.get("judged", {})
        fails = [k for k, v in j.items() if not v]
        for k, v in j.items():
            keys.setdefault(k, [0, 0])[0 if v else 1] += 1
        dep = [x.get("returned_at_s") for x in r.get("deploys", [])]
        print(r["seed"], r.get("init"), r.get("join1"), r.get("join2"), r.get("inviter2"), "|", r.get("status_all_ok_at_s"),
              r.get("status_first_ok_at_s"), "|", r.get("deploys_all_returned_at_s"), dep, "|",
              r.get("gate", {}).get("waited_s"), (r.get("uptime_start") or ["?"])[0], "->", (r.get("uptime_end") or ["?"])[0], "|",
              fails, "|", r.get("error"), r.get("harness_faults") or "")
    print("per expectation (true, false):", {k: tuple(v) for k, v in keys.items()})
    st = [r["status_all_ok_at_s"] for r in rows if r.get("status_all_ok_at_s") is not None]
    dp = [r["deploys_all_returned_at_s"] for r in rows if r.get("deploys_all_returned_at_s") is not None]
    if st:
        print(f"status_all_ok_at_s: n={len(st)} min {min(st)} median {statistics.median(st):.3f} max {max(st)}")
    if dp:
        print(f"deploys_all_returned_at_s: n={len(dp)} min {min(dp)} median {statistics.median(dp):.3f} max {max(dp)}")
    revs = [d.get("receipt_revision") for r in rows for d in r.get("deploys", [])]
    print("receipt revisions seen:", sorted(set(revs), key=lambda x: (x is None, x)))
    loads = [float(r["uptime_start"][0]) for r in rows if r.get("uptime_start")]
    loade = [float(r["uptime_end"][0]) for r in rows if r.get("uptime_end")]
    if loads:
        print(f"1-min load at start of counted part: min {min(loads)} max {max(loads)}; at end: min {min(loade)} max {max(loade)}")
    print("gate: ran anyway", sum(1 for r in rows if r.get("gate", {}).get("ran_anyway")),
          "waited total s", sum(r.get("gate", {}).get("waited_s", 0) for r in rows))
    print("leader = init machine id:", sum(1 for r in rows if r.get("final_cli") and
          all(v.get("leader_id") == r.get("init_machine_id") for v in r["final_cli"].values())), "of", len(rows))
    print("harness faults:", [(r["seed"], r["harness_faults"]) for r in rows if r.get("harness_faults")])
