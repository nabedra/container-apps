#!/usr/bin/env python3
"""Control check of COR-040: the mutant turns a pod that has been `ready` for 3 s into `starting`. Of the pods whose first `ready`
reading lies more than 3.8 s (3 s plus 0.8 s for the poll and the commit) before their first `draining`/`stopped` reading (or the
end of the listing), how many does each observer show with the step `ready` -> `starting`?   python3 control_pods.py OUT_DIR"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import judge  # noqa: E402

out = sys.argv[1]
lines = judge.read_log(os.path.join(out, "polls.jsonl.gz"))
rounds = [json.loads(x) for x in open(os.path.join(out, "rounds.jsonl")) if x.strip()]
for obs in ("leader", "follower", "cli"):
    long_ready = flagged = 0
    miss = []
    for r in rounds:
        if r["kind"] not in ("seed", "canon", "ignore"):
            continue
        for pid, p in judge.timelines(lines, obs, r["spec"]["id"]).items():
            st = p["steps"]
            first = next((s[0] for s in st if s[2] == "ready"), None)
            end = next((s[0] for s in st if s[2] in ("draining", "stopped")), p["gone"])
            if first is None or end is None or end - first <= 3.8:
                continue
            long_ready += 1
            if any(a[2] == "ready" and b[2] == "starting" for a, b in zip(st, st[1:])):
                flagged += 1
            else:
                miss.append(f"{pid} {end - first:.1f} s before retirement: " + ">".join(judge.sequence(st)))
    print(f"{obs}: {long_ready} pods with more than 3.8 s between their first ready reading and their retirement; {flagged} show "
          f"ready -> starting; {long_ready - flagged} do not {miss[:6]}")
