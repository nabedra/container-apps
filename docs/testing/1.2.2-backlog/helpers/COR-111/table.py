#!/usr/bin/env python3
"""COR-111: the gap table of a run, from gaps.json (written by check.py).

    table.py OUTDIR            prints, per gap and mode, the count within, below 1.0, above 1.25, and min/median/max of gap and ratio
"""
import json
import statistics
import sys
from pathlib import Path

rows = json.loads((Path(sys.argv[1]) / "gaps.json").read_text())
print("gap nominal mode    n within below1.0 above1.25   min_s  med_s  max_s   min_r  med_r  max_r   arrival-gap med_s")
for k in range(1, 6):
    for mode in ("err", "refuse", "both"):
        sel = [r for r in rows if r["k"] == k and (mode == "both" or r["mode"] == mode)]
        if not sel:
            continue
        g = [r["gap_s"] for r in sel]
        q = [r["ratio"] for r in sel]
        print(f"{k:>3} {sel[0]['nominal']:>7.0f} {mode:<6} {len(sel):>3} {sum(r['within'] for r in sel):>6} {sum(r['ratio'] < 1.0 for r in sel):>8} "
              f"{sum(r['ratio'] > 1.25 for r in sel):>8} {min(g):>7.3f} {statistics.median(g):>6.3f} {max(g):>6.3f} {min(q):>7.3f} {statistics.median(q):>6.3f} {max(q):>6.3f}"
              f"   {statistics.median(r['arrival_gap_s'] for r in sel):>8.3f}")
tot = len(rows)
print(f"all {tot} gaps: within {sum(r['within'] for r in rows)}, below 1.0 {sum(r['ratio'] < 1.0 for r in rows)}, above 1.25 {sum(r['ratio'] > 1.25 for r in rows)}")
