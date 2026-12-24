#!/usr/bin/env python3
"""COR-111: the gap table per phase beside an earlier run's, and for every gap outside the bound what the daemon's
stored attempt rows say about the same retry. Information, it judges nothing (check.py does).

    outside.py OUTDIR [EARLIERDIR]     reads gaps.json(.gz), per-run.json, localdb-*.json; writes outside.json

A stored row's `at` is the daemon's clock when the attempt ended, so at(k+1) - at(k) is the delay before attempt
k+1 plus the time attempt k+1 itself took.
"""
import gzip
import json
import statistics
import sys
from pathlib import Path

OUT = Path(sys.argv[1])
NOMINAL = [1, 2, 4, 8, 16]


def load(d, name):
    p = d / name
    if p.exists():
        return json.loads(p.read_text())
    return json.loads(gzip.decompress((d / (name + ".gz")).read_bytes()))


def table(title, rows):
    print(title)
    print("  phase   gap nominal   n  min_ratio  median  max_ratio  below_1.0  above_1.25  outside")
    for mode in ("err", "refuse", "both"):
        for k in range(1, 6):
            q = [r["ratio"] for r in rows if r["k"] == k and mode in (r["mode"], "both")]
            if not q:
                continue
            lo, hi = sum(x < 1.0 for x in q), sum(x > 1.25 for x in q)
            out = sum(not r["within"] for r in rows if r["k"] == k and mode in (r["mode"], "both"))
            print(f"  {mode:<7} {k:>3} {NOMINAL[k - 1]:>6}s {len(q):>4} {min(q):>9.3f} {statistics.median(q):>7.3f} {max(q):>10.3f} {lo:>10} {hi:>11} {out:>8}")
    print(f"  all {len(rows)} gaps: outside {sum(not r['within'] for r in rows)}")


gaps = load(OUT, "gaps.json")
table("this run", gaps)
if len(sys.argv) > 2:
    table("earlier run", load(Path(sys.argv[2]), "gaps.json"))

per = load(OUT, "per-run.json")
local = []
for m in ("m1", "m2", "m4"):
    local += load(OUT, f"localdb-{m}.json")


def rows_of(mode, seed):
    first = per[f"{mode}-{seed}"]["first"]
    wid = f"cor111-s{seed:02d}-{mode}"
    return sorted((r for r in local if r["webhook"] == wid and r["event_seq"] == first), key=lambda r: r["attempt"])


all_rows, outside = [], []
for g in gaps:
    lr = rows_of(g["mode"], g["seed"])
    k = g["k"]
    by = {r["attempt"]: r for r in lr}
    row_gap = (by[k + 1]["at"] - by[k]["at"]) / 1000 if k in by and k + 1 in by else None
    if row_gap is not None:
        all_rows.append({"mode": g["mode"], "k": k, "ratio": row_gap / g["nominal"], "within": g["nominal"] <= row_gap <= 1.25 * g["nominal"]})
    if not g["within"]:
        outside.append({"mode": g["mode"], "seed": g["seed"], "k": k, "receiver_gap_s": g["gap_s"], "receiver_ratio": g["ratio"],
                        "row_at_gap_s": row_gap, "row_ratio": round(row_gap / g["nominal"], 4) if row_gap is not None else None,
                        "rows": [{x: by[a].get(x) for x in ("attempt", "status", "error", "at")} for a in (k, k + 1) if a in by]})
table("the same retries by the stored rows: at(k+1) - at(k)", all_rows)
(OUT / "outside.json").write_text(json.dumps(outside, indent=0))
print(f"gaps outside the bound: {len(outside)}")
for o in outside:
    print(f"  {o['mode']:<6} seed {o['seed']:>2} gap {o['k']}: receiver {o['receiver_gap_s']}s ({o['receiver_ratio']}), rows {o['row_at_gap_s']}s ({o['row_ratio']}), "
          + "; ".join(f"row {r['attempt']} status {r['status']} {(r['error'] or '')[:40]}" for r in o["rows"]))
