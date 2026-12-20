#!/usr/bin/env python3
"""Counts for the SEC-002 note, from one or more output directories of check.py.

    summarize.py DIR [DIR...]      (each DIR holds attempts.tsv, results.json, seeds/, live.json)
A seed that appears in several directories is counted from the last directory that has a complete run of it (no EXCEPTION).
"""
import collections
import glob
import json
import os
import statistics
import sys

dirs = sys.argv[1:]
seed_dir = {}
for d in dirs:
    res = json.load(open(os.path.join(d, "results.json")))
    bad = {r["seed"] for r in res if r["part"] == "S" and r["name"] == "EXCEPTION"}
    for f in glob.glob(os.path.join(d, "seeds", "*.json")):
        s = int(os.path.basename(f)[:-5])
        if s not in bad:
            seed_dir[s] = d
checks = collections.Counter()
fails = []
att = []
for d in dirs:
    res = json.load(open(os.path.join(d, "results.json")))
    for r in res:
        if r["part"] == "S" and seed_dir.get(r["seed"]) != d:
            continue
        checks[(r["part"], r["ok"])] += 1
        if not r["ok"]:
            fails.append((r["part"], r["seed"], r["name"], r["detail"][:120]))
    for line in open(os.path.join(d, "attempts.tsv")):
        f = line.rstrip("\n").split("\t")
        if f[0] == "S" and seed_dir.get(int(f[1])) == d:
            att.append(f)
print(f"seeds counted: {sorted(seed_dir)} ({len(seed_dir)}); directories {dirs}")
print(f"checks: S pass {checks[('S', True)]} fail {checks[('S', False)]}; L pass {checks[('L', True)]} fail {checks[('L', False)]}")
for x in fails:
    print("  FAIL", x)
print(f"refusals in the seeds: {len(att)}")
# fields: part seed tag role case peer leader peer_is_leader status code message margin seconds token_id form install_id uptime
by = collections.defaultdict(list)
for f in att:
    by[(f[3], f[4])].append(f)
print("role case: count; status; code; messages")
for k in sorted(by):
    rows = by[k]
    print(f"  {k[0]:10s} {k[1]:10s} n={len(rows):3d} status={dict(collections.Counter(r[8] for r in rows))} code={dict(collections.Counter(r[9] for r in rows))} msg={dict(collections.Counter(r[10] for r in rows))}")
print("peer used:", dict(collections.Counter(f[5] for f in att)))
print("leader at the time:", dict(collections.Counter(f[6] for f in att)))
print("peer was the leader:", dict(collections.Counter(f[7] for f in att)))
for role in ("worker", "controller"):
    pc = collections.Counter(f[5] for f in att if f[3] == role)
    print(f"  {role}: peers {dict(pc)}; leader/follower {dict(collections.Counter(f[7] for f in att if f[3] == role))}")
mg = [int(f[11]) for f in att if f[4] == "expired"]
print(f"expired margin ms: n={len(mg)} min {min(mg)} median {statistics.median(mg)} max {max(mg)}")
sec = [float(f[12]) for f in att]
print(f"answer time s: min {min(sec)} median {statistics.median(sec)} max {max(sec)}")
ids = [f[15] for f in att]
print(f"install ids: {len(ids)} used, {len(set(ids))} distinct")
forms = collections.Counter(f[14] for f in att if f[4] == "malformed")
print("malformed forms drawn:", dict(sorted(forms.items())))
print("uptime first/last attempt:", att[0][16], "|", att[-1][16])
lj = os.path.join(dirs[-1] if os.path.exists(os.path.join(dirs[-1], "live.json")) else dirs[0], "live.json")
for d in dirs:
    if os.path.exists(os.path.join(d, "live.json")):
        lj = os.path.join(d, "live.json")
live = json.load(open(lj))
print("live part:", {k: v for k, v in live.items() if k not in ("attempts",)})
for a in live.get("attempts", []):
    print(f"  {a['role']:10s} {a['case']:10s} via {a['peer']} (leader {a['leader']}) exit {a['rc']} code {a['code']} '{a['message'][:60]}' {a['seconds']} s margin {a['margin_ms']} joiner {a['joiner']['initialised']} rows {a['joiner']['identity_rows']}")
