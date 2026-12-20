#!/usr/bin/env python3
"""Numbers for the COR-022 note from ``steps.jsonl`` and ``seeds.json`` of one run: python3 summarize.py <asset dir>."""
import collections
import gzip
import json
import re
import statistics
import sys
from pathlib import Path

d = Path(sys.argv[1])
steps = d / "steps.jsonl"
rows = [json.loads(line) for line in (gzip.open(str(steps) + ".gz", "rt").read() if not steps.exists() else steps.read_text()).splitlines()]
seeds = json.loads((d / "seeds.json").read_text())
ex = [r for r in rows if r.get("kind") == "expect"]
print(f"judged lines {len(ex)}, ok {sum(r['ok'] for r in ex)}, failed {sum(not r['ok'] for r in ex)}; seeds {len(seeds)}; first {seeds[0]['seed']}, last {seeds[-1]['seed']}")
per = collections.Counter(r["seed"] for r in ex)
print("judged lines per seed:", sorted(set(per.values())))
by = collections.OrderedDict()
for r in ex:
    key = r["what"].split(":")[0]
    key = re.sub(r" (stale|rollback|remove|preview|deploy|batch).*", "", key)
    by.setdefault(key, [0, 0])
    by[key][0] += 1
    by[key][1] += r["ok"]
print("lines by step label (judged, ok):", {k: tuple(v) for k, v in by.items()})
reads = sum(int(re.match(r"D2: (\d+) read-only", r["what"]).group(1)) for r in ex if r["what"].startswith("D2:"))
print("read-only calls in D2:", reads)
conf = [r for r in ex if "raises exactly ConflictError" in r["what"]]
print("refused calls:", len(conf), "ok", sum(r["ok"] for r in conf), collections.Counter(r["what"].split(":")[0] for r in conf))
plans = collections.Counter()
lead = collections.Counter(s["leader"] for s in seeds)
for s in seeds:
    for t, (m, sc) in s["plan"].items():
        plans[(t, m)] += 1
print("trials by controller:", collections.Counter(m for (_, m) in plans.elements()), "by trial and controller:", dict(plans))
print("scale-only target scale:", collections.Counter(sc for s in seeds for (_, sc) in s["plan"].values()))
print("leader at the start of each seed:", dict(lead))
print("orders:", collections.Counter(tuple(s["order"]) for s in seeds).most_common(3), "distinct", len({tuple(s['order']) for s in seeds}))
info = [r for r in rows if r.get("kind") == "info"]
st = [r["seconds"] for r in info if r["what"].startswith("settle")]
print(f"settle waits: n {len(st)}, median {statistics.median(st):.1f} s, max {max(st):.1f} s")
w = []
for r in ex:
    m = re.search(r"waits ([0-9.]+)/([0-9.]+) s", r.get("detail", ""))
    if m:
        w += [float(m.group(1)), float(m.group(2))]
print(f"stored-state waits for convergence of the three controllers: n {len(w)}, max {max(w):.1f} s")
cv = []
for r in ex:
    m = re.search(r"after ([0-9.]+) s", r.get("detail", ""))
    if m and "within 5 s" in r["what"]:
        cv.append(float(m.group(1)))
print(f"status().revision equal on m1, m2 and m4 after a trial: n {len(cv)}, max {max(cv):.2f} s")
eq = tot = 0
for r in info:
    if r["what"] in ("D5 values", "B1 values", "U1 values"):
        tot += 1
        eq += int(r.get("version_after_scale", r.get("v2", r.get("version_after"))) == r["r2"])
    if r["what"] in ("D7 values", "B3 values"):
        tot += 1
        eq += int(r["version"] == r["r3"])
print(f"app version equal to the cluster revision of its last commit: {eq} of {tot} readings")
loads = [float(r["load"].split()[0]) for r in rows if "load" in r]
print(f"load average (1 min) during the run: min {min(loads):.1f}, max {max(loads):.1f}; run time {rows[-1]['t']:.0f} s")
