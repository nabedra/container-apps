#!/usr/bin/env python3
"""Reads of the docker event logs of a COR-038 run: python3 analyze.py OUT_DIR  (events-m*.log, results.json, rounds.jsonl).

1. SIGTERM to exit of every container of an app (docker `kill` signal 15 to `die`), for the directed apps and the sequences.
2. For every round that missed the record's bound (120 s up, 60 s down): the docker events of the app's containers
   against the end of the last deploy call, to see whether the time was spent in the containers or elsewhere.
3. The order of the first stops of the directed app `web` (observation only).
"""
import json
import os
import statistics
import sys

out = sys.argv[1]
res = json.load(open(os.path.join(out, "results.json")))
rounds = [json.loads(line) for line in open(os.path.join(out, "rounds.jsonl"))]
ev = {}
for m in ("m1", "m2", "m3", "m4"):
    path = os.path.join(out, f"events-{m}.log")
    for line in open(path):
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        ev.setdefault(e["Actor"]["ID"], []).append((e["timeNano"] / 1e9, e.get("Action", "").split(":")[0], a.get("signal"), a.get("nca.alloc"), a.get("exitCode"), m))
for lst in ev.values():
    lst.sort()

print("1. SIGTERM (kill signal 15) to die, per group of apps")
groups = {"web": [], "lv": [], "sequences": []}
codes, k9, labelled = {}, 0, 0
for cid, lst in ev.items():
    alloc = lst[0][3]
    if not alloc:
        continue
    labelled += 1
    if any(x[1] == "kill" and x[2] == "9" for x in lst):
        k9 += 1
    k15 = [x for x in lst if x[1] == "kill" and x[2] == "15"]
    die = [x for x in lst if x[1] == "die"]
    if k15 and die:
        g = "web" if alloc.startswith("web/") else "lv" if alloc.startswith("lv/") else "sequences"
        groups[g].append(die[0][0] - k15[0][0])
        codes[die[0][4]] = codes.get(die[0][4], 0) + 1
for g, v in groups.items():
    if not v:
        continue
    v.sort()
    print(f"  {g}: containers {len(v)}, median {statistics.median(v):.2f} s, p90 {v[int(0.9 * (len(v) - 1))]:.2f} s, max {v[-1]:.2f} s, over 2 s {sum(1 for x in v if x > 2)}, over 5 s {sum(1 for x in v if x > 5)}")
print(f"  exit codes at die: {codes}; containers with a SIGKILL event: {k9} of {labelled} labelled containers")

print("\n2. Rounds over the bound of the record: events of the app's containers, seconds after the end of the last deploy call")
bad = [r for r in rounds if r.get("within_bound") is False]
print(f"  {len(bad)} rounds")
for r in bad:
    t0 = r["sent"][-1]["t_return"]
    rows = []
    for cid, lst in ev.items():
        if lst[0][3] and lst[0][3].startswith(r["app"] + "/main/"):
            rows += [(round(x[0] - t0, 1), x[1], x[3]) for x in lst if t0 - 5 <= x[0] <= t0 + r["settle_s"] + 10 and x[1] in ("kill", "die", "destroy")]
    last_destroy = max([x[0] for x in rows if x[1] == "destroy"] or [None]) if any(x[1] == "destroy" for x in rows) else None
    first_kill = min([x[0] for x in rows if x[1] == "kill"] or [None]) if any(x[1] == "kill" for x in rows) else None
    print(f"  {r['app']} seed {r['seed']} round {r['round']} {r['m']}->{r['steps']}: settled after {r['settle_s']} s; first kill {first_kill} s, last destroy {last_destroy} s")

print("\n3. First stops of web (wall clock, machine, slot):", res.get("release_kill_order_web", [])[:6])
