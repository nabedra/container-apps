#!/usr/bin/env python3
"""Prints the tables the COR-037 evidence note quotes, from OUT_DIR/results.json and OUT_DIR/raw/*.log.gz.
Usage: summarize.py OUT_DIR > summary.txt"""
import gzip
import json
import os
import statistics
import sys

out = sys.argv[1]
R = json.load(open(os.path.join(out, "results.json")))
M = ["m1", "m2", "m3", "m4"]
print("meta", json.dumps({k: v for k, v in R["meta"].items() if k != "start_wall"}))
print("placement", json.dumps(R["placement"]))
print()
print("containers at the start of sampling (id12 app state started_at):")
for m in M:
    for r in R["containers_at_start"][m]:
        print(" ", m, *r)
for name in ("a1", "b1"):
    c = R["cases"][name]
    print()
    print(f"== {name} removed via {c['via']}  t0={c['t0']:.3f}  call returned after {c['remove_returned_after']} s  result={c['remove_result']}")
    print("pods before:", [(p["id"], p["machine"][-1], p["state"], p["ready"]) for p in c["pods_before"]])
    print("containers before per machine:", json.dumps(c["containers_before"]))
    print("containers after (docker ps -a, taken after the wait):", json.dumps(c["containers_after_of_removed"]))
    print("api after:", json.dumps(c["api_after"]))
    for m in M:
        g = c["gone"][m]
        print(f"  {m}: last listed (sample start) {g.get('last_listed_start')} s, first later sample without it ended {g.get('first_absent_end')} s, samples after t0 {g['samples_after_t0']}")
    print("  last container listed until", c["last_container_listed_until_s"], "s; all gone by", c["last_container_gone_by_s"], "s after t0")
    print("  SIGTERM to exit:", c["sigterm_to_exit_s"])
    for cid, d in c["docker_events"].items():
        print("  docker events", d["machine"], d["name"], cid[:12], [(e["action"], e.get("signal") or e.get("exit_code"), e["after_t0"]) for e in d["events"]])
    print("  cluster events after:", [(e["id"], e["type"], e["app_id"]) for e in c["events_after"]])
    print("  revision", c["revision_before"], "->", c["revision_after"], " event head before", c["event_head_before"])
    for k in ("second removal", "never existed"):
        print(" ", k, json.dumps(c[k]))
    print("  others before:", json.dumps({m: [(x[0][:12], x[1], x[2]) for x in v] for m, v in c["others_before"].items()}))
a3 = R["cases"]["a3"]
print()
print("== a3 (ignores SIGTERM) removed via sdk")
print("gone:", json.dumps(a3["gone"]))
print("signal gaps:", json.dumps(a3["signal_gaps"]))
print("all gone by", a3["last_container_gone_by_s"], "s")
print()
print("sampler cadence (start to start), seconds:")
for m in M:
    starts = []
    with gzip.open(os.path.join(out, "raw", f"{m}-ps.log.gz"), "rt") as f:
        for line in f:
            p = line.split(" ")
            if len(p) >= 3 and p[1] == "END":
                starts.append(float(p[0]))
    d = [b - a for a, b in zip(starts, starts[1:])]
    print(f"  {m}: {len(starts)} samples, interval median {statistics.median(d):.3f} s, max {max(d):.3f} s")
print()
print("final snapshot (id12 app state):")
for m in M:
    print(" ", m, [(r[0], r[1], r[2]) for r in R["final_snapshot"][m]])
print("required checks failing:", R["summary"])
