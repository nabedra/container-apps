#!/usr/bin/env python3
"""EDGE-012: count the sends of ``refusals.tsv`` and the expectations of ``run.log`` per case, kind and transport.

    python3 summarize.py RUN_DIR      # prints tables; writes RUN_DIR/by-case.tsv
Columns r1..r7 of a send are the checks of ``expectations.md``: not accepted, invalid, names the missing name, names the field,
API state identical, stored state identical, nothing of the document exists.
"""

from __future__ import annotations

import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

run = Path(sys.argv[1])
rows = list(csv.DictReader((run / "refusals.tsv").open(), delimiter="\t"))
checks = [json.loads(line.split(" ", 1)[1]) for line in (run / "run.log").read_text().splitlines() if line.startswith("CHECK ")]
RN = ["not accepted", "invalid", "names missing name", "names field", "API state identical", "stored state identical", "nothing exists"]

by_case = defaultdict(lambda: Counter())
for r in rows:
    key = r["case"]
    by_case[key]["sends"] += 1
    by_case[key]["accepted"] += r["accepted"] == "True"
    for i, ch in enumerate(r["r"]):
        by_case[key][f"r{i + 1}"] += ch == "1"
    by_case[key]["idem_rows"] += sum(json.loads(r["idempotency_rows_added"] or "{}").values())
fails = Counter(c["id"] for c in checks if not c["ok"])
total = Counter(c["id"] for c in checks)
with (run / "by-case.tsv").open("w") as f:
    w = csv.writer(f, delimiter="\t")
    w.writerow(["case", "sends", "accepted"] + [f"r{i + 1} {n}" for i, n in enumerate(RN)] + ["idempotency rows", "checks", "failed"])
    for k in sorted(by_case, key=lambda x: (x[0], int("".join(ch for ch in x if ch.isdigit()) or 0), x)):
        c = by_case[k]
        w.writerow([k, c["sends"], c["accepted"]] + [c[f"r{i}"] for i in range(1, 8)] + [c["idem_rows"], total[k], fails[k]])
print(open(run / "by-case.tsv").read())
t = Counter()
for r in rows:
    t[(r["transport"], r["controller"], r["leader"] == r["controller"])] += 1
print("sends per transport and controller (leader flag):")
for k, v in sorted(t.items()):
    print("  ", k, v)
print("checks", len(checks), "failed", sum(1 for c in checks if not c["ok"]))
print("idempotency rows added in all sends:", sum(sum(json.loads(r["idempotency_rows_added"] or "{}").values()) for r in rows),
      "of", len(rows), "sends")
