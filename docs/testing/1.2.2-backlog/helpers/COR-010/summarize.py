#!/usr/bin/env python3
"""Tables from the result files of check.py: python3 summarize.py ASSET_DIR > summary.txt (reads live3.json and seeds.json or seeds.json.gz)"""
import collections
import gzip
import json
import os
import statistics
import sys

d = sys.argv[1]
runs = []
for part in ("live3", "seeds"):
    p = os.path.join(d, f"{part}.json")
    if os.path.exists(p):
        runs += json.load(open(p))
    elif os.path.exists(p + ".gz"):
        runs += json.load(gzip.open(p + ".gz", "rt"))

print("run | join node | role | ingress | peer node (kind, local role) | join s | load at return | first-read state | last_seen null | last_seen non-null s | pod placed s | pod ready s | load at ready")
kinds = collections.Counter()
joins = []
fails = collections.Counter()
for r in runs:
    if "harness_exception" in r:
        print(r["name"], "HARNESS EXCEPTION", r["harness_exception"][-200:])
        continue
    for c in r["checks"]:
        if not c["ok"]:
            fails[(c["check"].split(" ")[0], r["name"])] += 1
    for j in r["joins"]:
        pb = j.get("peer_before", {})
        jn = j.get("join", {})
        pod = j.get("pod", {})
        m = j.get("machine", {})
        joins.append(j)
        kinds[(j["node"], pb.get("kind"))] += 1
        print(f"{r['name']} | {j['node']} | {j['role']} | {j['ingress']} | {j['peer_node']} ({pb.get('kind')}, {pb.get('local_role')}) | {jn.get('seconds')} | {jn.get('load_at_return')} | "
              f"{m.get('state')} | {j.get('last_seen_null_at_first_read')} | {j.get('last_seen_first_non_null_s_after_return')} | {pod.get('placed_s')} | {pod.get('ready_s')} | {pod.get('load_at_ready')}")
print()
print("peer kinds by joining node:", dict(sorted(kinds.items(), key=lambda kv: (kv[0][0], str(kv[0][1])))))
secs = [j["join"]["seconds"] for j in joins if j.get("join")]
print(f"joins {len(secs)}; join seconds min {min(secs)} median {statistics.median(secs)} max {max(secs)}")
for label, sel in (("through leader", "leader"), ("through voter", "voter"), ("through standby", "standby")):
    v = [j["join"]["seconds"] for j in joins if j.get("peer_before", {}).get("kind") == sel and j.get("join")]
    if v:
        print(f"  {label}: {len(v)} joins, min {min(v)} median {statistics.median(v)} max {max(v)}")
rd = [j["pod"]["ready_s"] for j in joins if j.get("pod", {}).get("ready_s") is not None]
print(f"pod ready seconds after the join returned: n {len(rd)} min {min(rd)} median {statistics.median(rd)} max {max(rd)}")
tot = sum(len(r.get("checks", [])) for r in runs)
ok = sum(c["ok"] for r in runs for c in r.get("checks", []))
print(f"checks ok {ok} of {tot}")
print("failed checks (check id, run):", dict(fails))
ls = [j["last_seen_first_non_null_s_after_return"] for j in joins if j.get("last_seen_null_at_first_read")]
print(f"joins whose first read had last_seen null: {len(ls)} of {len(joins)}; first non-null after (s): "
      f"{sorted(x for x in ls if x is not None)} none: {sum(x is None for x in ls)}")
byrole = collections.Counter((j["role"], j.get("last_seen_null_at_first_read")) for j in joins)
print("last_seen null at first read, by role:", dict(byrole))
