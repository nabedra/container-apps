#!/usr/bin/env python3
"""EDGE-202: counts from ``calls.tsv`` of a run. Usage: summarize.py RUN_DIR"""

import csv
import collections
import sys
from pathlib import Path

d = Path(sys.argv[1])
rows = list(csv.DictReader(open(d / "calls.tsv"), delimiter="\t"))
print(f"{len(rows)} calls")
by = collections.defaultdict(lambda: [0, 0])
for r in rows:
    k = (r["part"], r["direction"])
    by[k][0] += 1
    by[k][1] += r["ok"] != "True"
for k, (n, f) in sorted(by.items()):
    print(f"  {k[0]:3} {k[1]:22} calls {n:4} not-ok {f}")
for col in ("controller", "form"):
    c = collections.Counter(r[col] for r in rows)
    print(" ", col, dict(c))
e2 = [r for r in rows if r["part"] == "E2"]
variants = sorted({r["variant"] for r in e2})
failed = sorted({r["variant"] for r in e2 if r["ok"] != "True"})
print(f"E2: {len(variants)} variants, {len([r for r in e2 if r['ok'] == 'True'])} of {len(e2)} calls unchanged-as-expected; variants with at least one failed call: {len(failed)}")
for v in failed:
    bad = [r for r in e2 if r["variant"] == v and r["ok"] != "True"]
    print(f"   {v}: {len(bad)} calls, e.g. action {bad[0]['action']} changes {bad[0]['changes']} rev {bad[0]['rev_before']}->{bad[0]['rev_returned']}->{bad[0]['rev_after']} ({bad[0]['direction']}, {bad[0]['form']})")
dirs = collections.defaultdict(set)
for r in e2:
    dirs[r["variant"]].add(r["direction"].split("-")[0] + "-" + r["direction"].split("-")[1] if "-" in r["direction"] else r["direction"])
print("E2 directions per variant (min, max):", min(len(v) for v in dirs.values()), max(len(v) for v in dirs.values()))
e3 = [r for r in rows if r["part"] == "E3"]
print(f"E3: {len(e3)} calls, seeds {len({r['variant'][:6] for r in e3})}, unchanged-as-expected {len([r for r in e3 if r['ok'] == 'True'])}")
e5 = [r for r in rows if r["part"] == "E5"]
print(f"E5: {len(e5)} calls, unchanged-as-expected {len([r for r in e5 if r['ok'] == 'True'])}")
e4 = [r for r in rows if r["part"] == "E4"]
print(f"E4: {len(e4)} calls, as expected {len([r for r in e4 if r['ok'] == 'True'])}")
e6 = [r for r in rows if r["part"] == "E6"]
print(f"E6: {len(e6)} sends, 400 invalid and nothing committed {len([r for r in e6 if r['ok'] == 'True'])}")
loads = [float(r["load1"]) for r in rows if r["load1"]]
print(f"load1 beside the calls: min {min(loads)} max {max(loads)}")
