#!/usr/bin/env python3
"""SEC-028 negative control: the answers per block and machine of one seed, from cells-seed-NN.tsv.gz of a control run.

    python3 control-summary.py OUT_DIR SEED > control-summary.txt
"""
import collections
import csv
import gzip
import sys
from pathlib import Path

out, seed = Path(sys.argv[1]), int(sys.argv[2])
rows = list(csv.DictReader(gzip.open(out / f"cells-seed-{seed:02d}.tsv.gz", "rt"), delimiter="\t"))
blocks = collections.OrderedDict()
for r in rows:
    blocks.setdefault(r["block"], []).append(r)
print(f"seed {seed}: {len(rows)} cells in the file\n")
print("Answers per block and machine (status x count). Blocks '<slot>:<kind>' are the record's matrix; socket, join-no-version-header and peer are supplementary.\n")
for b, rs in blocks.items():
    per = collections.defaultdict(collections.Counter)
    for r in rs:
        per[r["machine"]][r["status"]] += 1
    print(b + ": " + "; ".join(f"{m} " + ",".join(f"{s} x{n}" for s, n in sorted(c.items())) for m, c in sorted(per.items())))
print("\nCells of the members m6 and m7 in the record's matrix that were answered 2xx (block, route, method, machine, status):\n")
n = 0
for r in rows:
    if r["role"] == "member" and r["status"].startswith("2") and r["block"][0].isdigit():
        n += 1
        print(f"- {r['block']} | {r['route']} | {r['method']} | {r['machine']} | {r['status']}")
print(f"\n{n} such cells")
