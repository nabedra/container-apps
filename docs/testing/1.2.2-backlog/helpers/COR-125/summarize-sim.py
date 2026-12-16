#!/usr/bin/env python3
"""Reads sim.log (the output of run-sim.sh) and prints the numbers the evidence note quotes."""
import collections
import json
import sys

steps, seeds, leaves, joins, wrote = [], [], [], {}, collections.Counter()
states = []
for line in open(sys.argv[1]):
    if not line.startswith("COR125 "):
        continue
    d = json.loads(line[7:])
    k, x = d["kind"], d["data"]
    if k == "step":
        steps.append(x)
    elif k == "seed_done":
        seeds.append(x)
    elif k == "leave":
        leaves.append((x["seed"], x["role"]))
    elif k == "seed":
        joins[x["seed"]] = x["worker_node"]
    elif k == "background_writes_during_reads":
        wrote.update(x["kinds"])
    elif k == "leave_states":
        states.append((x["seed"], tuple(x["states_seen"])))
print("seeds", len(seeds), "checks", sum(s["checks"] for s in seeds), "failures", sum(s["failures"] for s in seeds))
print("steps", len(steps), "controller answers", sum(len(s["answers"]) for s in steps),
      "standby answers", sum(1 for s in steps for a in s["answers"] if a["role"] == "standby"),
      "voter answers", sum(1 for s in steps for a in s["answers"] if a["role"] == "voter"))
print("steps read more than once", sum(1 for s in steps if s["read_attempts"] > 1))
print("quiet wait ms: min", min(s["waited_ms"] for s in steps), "max", max(s["waited_ms"] for s in steps))
print("leaver roles", dict(collections.Counter(r for _, r in leaves)))
print("worker joined as node", dict(collections.Counter(joins.values())))
print("leave states seen", dict(collections.Counter(s for _, s in states)))
pend = [s for s in steps if any(a["listed"]["per_app"].get("p") for a in s["answers"])]
print("steps with the pending app p listed", len(pend), "of", len(steps), "; steps with p and pod_count counting it:",
      sum(1 for s in pend if all(a["status"]["pod_count"] == a["listed"]["pods"] for a in s["answers"])))
print("page requests per controller answer: min", min(a["listed"]["page_calls"] for s in steps for a in s["answers"]),
      "max", max(a["listed"]["page_calls"] for s in steps for a in s["answers"]))
rev = collections.defaultdict(set)
for s in steps:
    rev[s["step"].split(" ")[0]].add(s["expected_revision"])
print("expected revision by step number", {k: sorted(v) for k, v in sorted(rev.items(), key=lambda kv: int(kv[0]))})
print("committed log entries by kind, from the start of each quiet window to the end of its reads:", dict(wrote))
