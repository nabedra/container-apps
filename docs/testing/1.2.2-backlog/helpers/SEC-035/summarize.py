#!/usr/bin/env python3
"""Tally of a run directory: for every phase log, the statements of the last run of that phase only (a phase that was rerun for a
fault in the harness appears more than once in its log). Prints a table and writes results-final.jsonl.

    summarize.py OUT
"""
import json
import os
import re
import sys

out = sys.argv[1]
final = []
print(f"{'phase':10} {'hold':>5} {'fail':>5}   (last run of each phase)")
for fn in sorted(os.listdir(out)):
    if not fn.endswith(".log") or fn.startswith(("wsock-run1",)) or "-run1" in fn:
        continue
    ph = fn[:-4]
    lines = open(os.path.join(out, fn)).read().splitlines()
    start = max((i for i, l in enumerate(lines) if re.match(r"\[\d\d:\d\d:\d\d\] phase " + re.escape(ph) + r" load", l)), default=0)
    rows = []
    for l in lines[start:]:
        m = re.match(r"\[(\d\d:\d\d:\d\d)\] (HOLDS|FAILS) \| (.*?) \| (.*)$", l)
        if m:
            rows.append({"phase": ph, "time": m[1], "holds": m[2] == "HOLDS", "statement": m[3], "detail": m[4]})
    h = sum(r["holds"] for r in rows)
    print(f"{ph:10} {h:5} {len(rows) - h:5}")
    final += rows
with open(os.path.join(out, "results-final.jsonl"), "w") as f:
    for r in final:
        f.write(json.dumps(r) + "\n")
print(f"{'total':10} {sum(r['holds'] for r in final):5} {sum(not r['holds'] for r in final):5}")
for r in final:
    if not r["holds"]:
        print("FAILS:", r["phase"], "|", r["statement"][:170])
