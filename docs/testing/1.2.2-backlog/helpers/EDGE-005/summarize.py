#!/usr/bin/env python3
"""Summary of one run: python3 summarize.py ASSET_DIR. Prints, per check name, how many seeds passed and failed, the
seeds' choices, the timing of the refusals and the first message of each kind."""
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

d = Path(sys.argv[1])
import gzip

p = d / "result.json"
r = json.loads(p.read_text() if p.exists() else gzip.open(str(p) + ".gz", "rt").read())
by = defaultdict(lambda: [0, 0])
for c in r["checks"]:
    by[c["check"].split(":")[0][:80]][0 if c["ok"] else 1] += 1
print(f"mode {r['mode']}; checks {len(r['checks'])}; failed {r['summary']['failed_count']}")
for k, (ok, bad) in sorted(by.items()):
    print(f"  {k:70s} ok {ok:3d} failed {bad:3d}")
print("seeds:")
orders = Counter()
for s, v in sorted(r["seeds"].items(), key=lambda kv: int(kv[0])):
    orders[tuple(v["order"])] += 1
    print(f"  seed {s:>2}: order {''.join(v['order'])} scale {v['scale']} write_first {v['write_first']} load {v.get('load_start')}->{v.get('load_end')} {v.get('seconds')} s")
print("orders used:", dict(orders))
secs = defaultdict(list)
for c in r["checks"]:
    if c["check"].startswith(("E2", "E3")) and "seconds" in c:
        secs[c["check"][:2] + " " + c["check"].split(" ", 1)[1].split(":")[0]].append(c["seconds"])
for k, v in sorted(secs.items()):
    print(f"  {k:40s} n={len(v)} min {min(v):.3f} max {max(v):.3f} s")
msgs = {}
for c in r["checks"]:
    if c["check"].startswith("E3") and c["seed"] == 0:
        msgs[c["check"].split(" ", 1)[1].split(":")[0]] = c.get("message")
for k, v in msgs.items():
    print(f"  message {k}: {v}")
w = [c["first_write_after_last_refusal_s"] for c in r["checks"] if c["check"].startswith("E7") and "first_write_after_last_refusal_s" in c]
if w:
    print(f"first write after the last refusal: min {min(w)} max {max(w)} s")
print("notes:", r["notes"])
