#!/usr/bin/env python3
"""Part A: the time columns that compare.py ignores, recorded and today: min and max per group.
Usage: timings.py ASSETS_DIR NEW_DIR"""
import csv
import gzip
import sys
from pathlib import Path

A, N = Path(sys.argv[1]), Path(sys.argv[2])


def load(path):
    return list(csv.DictReader(open(path, encoding="utf-8", errors="replace"), delimiter="\t"))


def span(rows, col, key=None):
    groups = {}
    for r in rows:
        try:
            v = float(r[col])
        except (KeyError, ValueError):
            continue
        groups.setdefault(key(r) if key else "all", []).append(v)
    return {k: (round(min(v), 2), round(max(v), 2), len(v)) for k, v in sorted(groups.items())}


for label, old, new, col, key in (
    ("PYFT-002 elapsed_s by timeout", "PYFT-002/cases.tsv", "PYFT-002/cases.tsv", "elapsed_s", lambda r: r["timeout"]),
    ("PYFT-011 elapsed_s", "PYFT-011/cases.tsv", "PYFT-011/cases.tsv", "elapsed_s", None),
    ("PYFT-006 elapsed_s by attempts", "PYFT-006/cases.tsv", "PYFT-006/cases.tsv", "elapsed_s", lambda r: "attempts=" + r["attempts"]),
):
    print(label)
    print("  recorded:", span(load(A / old), col, key))
    print("  today:   ", span(load(N / new), col, key))
# attempt starts of PYFT-002: second attempt start by timeout (wait between attempts)
import ast


def starts(path):
    out = {}
    for r in load(path):
        try:
            s = ast.literal_eval(r["attempt_starts_s"])
        except Exception:
            continue
        if len(s) > 1:
            out.setdefault(r["timeout"], []).append(round(s[1], 2))
    return {k: (min(v), max(v), len(v)) for k, v in sorted(out.items())}


print("PYFT-002 start of the second attempt by timeout (min, max, n)")
print("  recorded:", starts(A / "PYFT-002/cases.tsv"))
print("  today:   ", starts(N / "PYFT-002/cases.tsv"))
for name in ("PYFT-003",):
    for label, p in (("recorded", A / name / "requests.jsonl.gz"), ("today", N / name / "requests.jsonl.gz")):
        print(name, label, "requests logged:", sum(1 for _ in gzip.open(p, "rt")))
