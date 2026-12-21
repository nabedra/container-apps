#!/usr/bin/env python3
"""Counts of what a COR-106 run covered: stats.py RUN_DIR [RUN_DIR ...]  (seed 0 and unlisted seeds are skipped by the caller's choice of dirs)."""
import glob
import gzip
import json
import os
import re
import sys
from collections import Counter

seeds = []
for d in sys.argv[1:]:
    for p in glob.glob(os.path.join(d, "seeds", "*.json.gz")):
        if re.fullmatch(r"\d+\.json\.gz", os.path.basename(p)):
            seeds.append(json.load(gzip.open(p, "rt")))
seeds.sort(key=lambda s: (s["seed"], s["B"]))
c = Counter()
limits, ntypes = Counter(), Counter()
for s in seeds:
    c["seeds"] += 1
    c["events"] += s["N"]
    c["contiguous"] += s["oracle"]["contiguous"]
    c["strict"] += s["oracle"]["strict"]
    c["reconnects"] += sum(s["reconnects"].values())
    c["requests"] += sum(s["requests"].values())
    for cb in s["combos"]:
        c["combos"] += 1
        c["types_empty"] += not cb["types"]
        c["cursor_B"] += cb["cursor"] == s["B"]
        c["cursor_H"] += cb["cursor"] == s["H"]
        c["empty_expected"] += not cb["expected_n"]
        limits["1"] += cb["limit"] == 1
        limits["1000"] += cb["limit"] == 1000
        limits["2..999"] += 1 < cb["limit"] < 1000
        ntypes[len(cb["types"])] += 1
    for m, rs in s["results"].items():
        for r in rs:
            c["sequences"] += 1
            c["equal"] += r["equal"]
            c["multi_page"] += r["pages"] > 1
            c["max_pages"] = max(c["max_pages"], r["pages"])
            c["items_read"] += r["n"]
            c["dup_or_below"] += bool(r["dups"] or r["at_or_below_cursor"])
            c["not_increasing"] += not r["increasing"]
            c["errors"] += bool(r["error"])
print(dict(c)); print("limits", dict(limits)); print("types per list", dict(sorted(ntypes.items())))
print("seeds", [(s["seed"], s["B"], s["N"]) for s in seeds])
