#!/usr/bin/env python3
"""SEC-205: the timing of denied and admitted TCP connects per phase, from a product run directory.
Usage: reset_times.py RUN_DIR   (reads RUN_DIR/results-product.json and RUN_DIR/phases/<tag>.jsonl.gz)
Per phase: denied TCP connects to pods (count, reset, within 1 s, median, 99th percentile, slowest, load at start and end), admitted TCP connects
(count, over 100 ms, over 1 s, slowest), connects to addresses no pod holds (other machine's block, own machine's block, outcomes) and the
connects toward a machine that holds no pod in that phase."""
import collections
import gzip
import json
import os
import sys


def pct(v, q):
    v = sorted(v)
    return v[min(len(v) - 1, int(q * len(v)))] if v else None


run = sys.argv[1]
res = json.load(open(os.path.join(run, "results-product.json")))
tot = collections.Counter()
print(f"{'phase':14} {'denied':>6} {'reset':>5} {'<=1s':>5} {'median':>7} {'p99':>7} {'slowest':>8} | {'adm':>5} {'>100ms':>6} {'>1s':>4} {'slowest':>8} | load start / end")
for tag, s in res["phases"].items():
    if not (isinstance(s, dict) and "denied_tcp" in s):
        continue
    rows = [json.loads(l) for l in gzip.open(os.path.join(run, "phases", tag + ".jsonl.gz"), "rt")]
    den = [r for r in rows if r["proto"] == "tcp" and not r["expected"] and r["dst_app"] is not None]
    rst = [r["ms"] for r in den if r["outcome"] == "reset"]
    adm = [r["ms"] for r in rows if r["proto"] == "tcp" and r["expected"] and r["dst_app"] is not None and r["outcome"] == "ok"]
    ok1 = sum(1 for m in rst if m <= 1000)
    print(f"{tag:14} {len(den):6} {len(rst):5} {ok1:5} {pct(rst, .5):7.1f} {pct(rst, .99):7.1f} {max(rst):8.1f} | {len(adm):5} {sum(1 for m in adm if m > 100):6} "
          f"{sum(1 for m in adm if m > 1000):4} {max(adm):8.1f} | {s['load_start']} / {s['load_end']}")
    tot["denied"] += len(den); tot["reset"] += len(rst); tot["within"] += ok1
    tot["adm"] += len(adm); tot["adm_over_1s"] += sum(1 for m in adm if m > 1000)
    un = [r for r in rows if r["proto"] == "tcp" and r["dst_app"] is None]
    other = [r for r in un if not r["same_machine"]]
    own = [r for r in un if r["same_machine"]]
    tot["unassigned_other"] += len(other); tot["unassigned_other_reset_1s"] += sum(1 for r in other if r["outcome"] == "reset" and r["ms"] <= 1000)
    tot["unassigned_own"] += len(own)
    for r in own:
        tot["own_" + r["outcome"]] += 1
    # the targets named unassigned@mN: the machine's block with no pod toward it
    mach = collections.Counter(r["dst"] for r in other)
    pods_on = collections.Counter(r["dst"].split("@")[1].split(".")[0] for r in rows if r.get("dst") and r["dst_app"] is not None)
    empty = [m for m in ("m1", "m2", "m3") if pods_on[m] == 0]
    if empty:
        for r in other:
            if r["dst"].endswith("@" + empty[0]):
                tot["toward_empty_machine"] += 1
                tot["toward_empty_machine_" + r["outcome"]] += 1
                print(f"   {tag}: {empty[0]} holds no pod; {r['id']} -> {r['outcome']} {r['ms']} ms")
print("TOTAL", dict(tot))
