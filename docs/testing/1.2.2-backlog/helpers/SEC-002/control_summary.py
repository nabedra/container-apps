#!/usr/bin/env python3
"""Which checks of check.py fail on the control build, by role, case and check: control_summary.py DIR (the control's output)."""
import collections
import json
import os
import re
import sys

d = sys.argv[1]
res = json.load(open(os.path.join(d, "results.json")))
cell = collections.defaultdict(lambda: [0, 0])
for r in res:
    m = re.match(r"(worker|controller) (expired|revoked|exhausted|unknown|malformed): (.*)", r["name"])
    if not m or r["part"] != "S":
        continue
    cell[(m.group(1), m.group(2))][0 if r["ok"] else 1] += 1
print("part S, per role and case: checks passing, checks failing")
for k in sorted(cell):
    print(f"  {k[0]:10s} {k[1]:10s} pass {cell[k][0]:4d} fail {cell[k][1]:4d}")
first = collections.Counter()
for r in res:
    m = re.match(r"(worker|controller) (expired|revoked|exhausted): (status 401|code unauthenticated)$", r["name"])
    if m and r["part"] == "S" and not r["ok"]:
        first[(m.group(1), m.group(2), m.group(3))] += 1
print("failing 'status 401' / 'code unauthenticated' checks per role and case (of 20 seeds each):")
for k in sorted(first):
    print("  ", k, first[k])
kinds = collections.Counter()
for r in res:
    if r["part"] == "S" and not r["ok"]:
        n = re.sub(r"^(worker|controller) (expired|revoked|exhausted|unknown|malformed): ", "", r["name"])
        n = re.sub(r"\bm[1-4]\b", "mN", n)
        kinds[n] += 1
print("failing checks by name (S):")
for k, v in sorted(kinds.items()):
    print(f"  {v:4d} {k}")
live = collections.defaultdict(list)
for r in res:
    if r["part"] == "L":
        live[r["ok"]].append(r)
print(f"part L: {len(live[True])} pass, {len(live[False])} fail")
for r in live[False]:
    print("  FAIL", r["name"][:100], "|", r["detail"][:100])
ex = [r for r in res if r["name"] == "EXCEPTION"]
print("exceptions:", len(ex))
st = collections.Counter()
for r in res:
    pass
for line in open(os.path.join(d, "attempts.tsv")):
    f = line.rstrip("\n").split("\t")
    if f[0] == "S":
        st[(f[3], f[4], f[8], f[9])] += 1
print("answers in the seeds (role, case, status, code): count")
for k, v in sorted(st.items()):
    print("  ", k, v)
