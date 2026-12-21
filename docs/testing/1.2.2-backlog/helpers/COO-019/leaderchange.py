#!/usr/bin/env python3
"""From the sampler files of a run: when the leader changed during the leave. python3 -I leaderchange.py OUT_DIR"""
import collections
import glob
import gzip
import json
import os
import sys

out = sys.argv[1]
recs = {}
for line in open(os.path.join(out, "seeds.jsonl")):
    r = json.loads(line)
    recs[r["seed"]] = r
print("seed mode init_leader_before leader_at_leave_start -> leader_at_leave_end; first sample (s after leave start) with a leader other than the init machine; samples without answer/leader/quorum")
changed = collections.Counter()
for seed in sorted(recs):
    f = os.path.join(out, f"samples-seed{seed}.json.gz")
    if not os.path.exists(f):
        continue
    d = json.load(gzip.open(f, "rt"))
    r = recs[seed]
    init_id = r["obs"]["ids"][r["plan"]["init"]]
    rows = d["rows"]
    t0, t1 = d["t_leave_start"], d["t_leave_end"]
    first = next((x for x in rows if x[0] >= t0), None)
    last = [x for x in rows if x[0] <= t1][-1]
    change = next((x[0] - t0 for x in rows if x[0] >= t0 and x[2] and x[3] not in (None, init_id)), None)
    bad = sum(1 for x in rows if x[0] >= t0 and not (x[2] and x[3] and x[4]))
    lead_start = first[3] if first else None
    changed[(r["plan"]["mode"], change is not None and lead_start == init_id)] += 1
    print(seed, r["plan"]["mode"], "init", init_id[-1], "leader", (lead_start or "-")[-1:], "->", (last[3] or "-")[-1:],
          "change at", None if change is None else round(change, 2), "bad samples", bad, "of", sum(1 for x in rows if x[0] >= t0))
print("(mode, leader changed away from the init machine during the leave):", dict(changed))
