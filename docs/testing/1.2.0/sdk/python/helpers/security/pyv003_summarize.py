#!/usr/bin/env python3
"""Tally the HIT events of a pyv003_live.py trace by context and marker family (no credential text)."""

import collections
import json
import re
import sys


def family(label):
    return re.sub(r"-(c\d+|bundle-\w+)", "", label)


for path in sys.argv[1:]:
    rows = [json.loads(line) for line in open(path) if line.startswith("{")]
    tally = collections.Counter()
    for row in rows:
        if row["event"] == "HIT":
            tally[(row["context"], tuple(sorted({family(m) for m in row["markers"]})))] += 1
    print(path)
    for (context, markers), count in sorted(tally.items(), key=lambda item: (-item[1], item[0])):
        print(f"  {count:4d}  {context}: {', '.join(markers)}")
    for row in rows:
        if row["event"] == "summary":
            print("  failed checks:", row["failed"])
