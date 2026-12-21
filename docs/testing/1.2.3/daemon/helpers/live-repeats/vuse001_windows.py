#!/usr/bin/env python3
"""VUSE-001 live repeat, third look at the same received records (offline: reads only assets/batches.ndjson).

The record says `usage` is "the usage between `start` and `end`". This lists, for every record, the length of its
window `end - start` against the quantity it holds, and the seals (the distinct `end` values) with the gaps between
them. Usage: vuse001_windows.py <assets dir>
"""

import json
import os
import sys

d = sys.argv[1]
out = open(os.path.join(d, "windows.txt"), "w")


def say(s):
    print(s)
    out.write(s + "\n")


rows = [json.loads(line) for line in open(os.path.join(d, "batches.ndjson"))]
seen, recs = set(), []
for row in rows:
    b = json.loads(row["body"])
    if b["id"] in seen:
        continue
    seen.add(b["id"])
    for r in b["records"]:
        recs.append(dict(r, _recv=row["recv_ms"], _batch=b["id"]))
t0 = min(r["start"] for r in recs)
ends = sorted({r["end"] for r in recs})
say(f"first record start {t0}; distinct record `end` values (seals), as ms after it and the gap to the one before:")
prev = None
for e in ends:
    say(f"  {e - t0:>8}  gap {'-' if prev is None else e - prev}")
    prev = e

say("")
say("app and job records: window (end - start), pod_ms, pods held x window (what one-pod-per-series would allow at most), excess")
over = 0
for r in sorted(recs, key=lambda r: (r["kind"], r["resource_id"], json.dumps(r["machine_labels"], sort_keys=True), r["start"])):
    if r["kind"] not in ("app", "job"):
        continue
    w = r["end"] - r["start"]
    pm = r["usage"].get("pod_ms", 0)
    flag = "  <- pod_ms above the window" if pm > w + 25 else ("  <- pod_ms below the window" if pm < w - 25 and r["held"]["pods"] else "")
    over += pm > w + 25
    say(f"  {r['kind']:3} {r['resource_id']:10} {json.dumps(r['machine_labels'], sort_keys=True):20} start {r['start'] - t0:>8} end {r['end'] - t0:>8} window {w:>6} pod_ms {pm:>6} held pods {r['held']['pods']}{flag}")
say(f"app/job records with pod_ms above end - start (+25 ms): {over}")

say("")
say("machine records: cpu_capacity_core_ms against allocatable x window (allocatable per machine from machines-after.json)")
ms = json.load(open(os.path.join(d, "machines-after.json")))
alloc = {json.dumps(m["labels"], sort_keys=True): m["resources"]["allocatable"] for m in ms.values()}
bad = 0
for r in sorted((r for r in recs if r["kind"] == "machine"), key=lambda r: (r["resource_id"], r["start"])):
    a = alloc[json.dumps(r["machine_labels"], sort_keys=True)]
    w = r["end"] - r["start"]
    want_cpu = a["cpu"] * w
    got = r["usage"].get("cpu_capacity_core_ms", 0)
    ok = abs(got - want_cpu) <= 1
    bad += not ok
    say(f"  machine {r['resource_id']} window {w:>6} cpu_capacity_core_ms {got:>7} allocatable x window {want_cpu:>10.1f} {'' if ok else '  <- differs'}")
say(f"machine records whose cpu_capacity_core_ms differs from allocatable x window by more than 1: {bad} of {sum(1 for r in recs if r['kind'] == 'machine')}")
