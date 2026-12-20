#!/usr/bin/env python3
"""IDM-204: numbers of the note, read from the run log and the case rows.

    python3 analyse.py ASSETS_DIR            (run.log.gz and cases.jsonl.gz in it)
"""
import collections
import gzip
import json
import re
import sys
from pathlib import Path

d = Path(sys.argv[1])
lines = gzip.open(d / "run.log.gz", "rt").read().splitlines()
rows = [json.loads(x) for x in gzip.open(d / "cases.jsonl.gz", "rt")]
exp = [x for x in lines if x.startswith(("ok   ", "FAIL "))]
print("expectation lines:", len(exp), " FAIL:", sum(1 for x in exp if x.startswith("FAIL")))
tags = collections.Counter()
for x in exp:
    w = x.split(None, 1)[1].split(" ")
    tag = (w[2] if w[0] == "seed" else w[0]).rstrip(":")
    tags[(tag, x.startswith("ok"))] += 1
for tag in sorted({t for t, _ in tags}):
    print(f"  {tag}: ok {tags[(tag, True)]} fail {tags[(tag, False)]}")

p1 = [r for r in rows if r["part"] == "P1"]
print("P1 tokens:", len(p1), "by kind", collections.Counter(r["kind"] for r in p1), "issued via", collections.Counter(r["issue_via"] for r in p1))
print("P1 dropped call seconds: min %.1f max %.1f" % (min(r["call_s"] for r in p1), max(r["call_s"] for r in p1)),
      "; issue requests per call", collections.Counter(r["requests"] for r in p1), "; confirms seen at the proxy", sum(r["confirms_at_proxy"] for r in p1))
acc = [s for r in p1 for s in r["accepted_after_s"]]
print("1.6 seconds to the first accepted request after the confirm, per controller: n %d, max %.2f, over 0.5 s: %d" % (len(acc), max(acc), sum(1 for s in acc if s > 0.5)))
p3 = [r for r in rows if r["part"] == "P3"]
ref = [s for r in p3 for s in r["refused_after_s"]]
print("P3 cases:", collections.Counter(r["case"] for r in p3), "; 3.4 seconds from first revoke answer to 401: n %d, max %.2f" % (len(ref), max(ref)))
print("3.2 revoke calls:", sum(len(r["calls"]) for r in p3), "exceptions:", sum(1 for r in p3 for c in r["calls"] if c["exc"] != "none"),
      "; calls per controller", collections.Counter(c["m"] for r in p3 for c in r["calls"]))
conc = [x for x in exp if " 3.2 " in x and "concurrent" in x]
print("3.2 concurrent cases:", len(conc), "with a common instant:", sum(1 for x in conc if x.endswith("common instant: True")))
spans = []
for x in conc:
    m = re.search(r"windows \(ms from the first start\) (\[.*\]); common", x)
    w = eval(m.group(1))
    spans.append(min(e for _, e in w) - max(s for s, _ in w))
print("3.2 common window (ms): min %d median %d max %d" % (min(spans), sorted(spans)[len(spans) // 2], max(spans)))
loads = [r["load"] for r in rows]
print("load average (1 min) at the rows: min %.1f median %.1f max %.1f" % (min(loads), sorted(loads)[len(loads) // 2], max(loads)))
for x in lines:
    if x.startswith("FAIL"):
        print(x[:400])
for x in lines:
    if x.startswith(("uptime", "binary", "commit", "IDM-204 check", "expectations ", "exit code", "PASS", "FAIL:")):
        print(x[:300])
