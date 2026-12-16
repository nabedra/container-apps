#!/usr/bin/env python3
"""FT-017: lines per minute per message of the daemon's journal over the hold.

Usage: journal_rates.py JOURNAL.txt.gz T0_EPOCH   (the epoch of the first sample at 0 bytes free, `first_zero_epoch` of FREE_SUMMARY)
Prints a TSV: minute since T0, message (module and first 60 characters, digits and instance names folded), lines.
"""
import collections
import gzip
import re
import sys

path, t0 = sys.argv[1], float(sys.argv[2])
rows = collections.defaultdict(collections.Counter)
total = collections.Counter()
for line in gzip.open(path, "rt"):
    m = re.match(r"^(\d+\.\d+) \S+ \S+?: (.*)$", line)
    if not m:
        continue
    t, msg = float(m.group(1)), m.group(2)
    k = re.search(r"\b(?:TRACE|DEBUG|INFO|WARN|ERROR)\s+(\S+?):\s+(.*)$", msg)
    if k:
        text = re.sub(r"instance=\S+ generation=\d+", "instance=*", k.group(2))
        text = re.sub(r"container=\w+", "container=*", text)
        key = f"{k.group(1).split('::')[-1]}: " + re.sub(r"\d+", "N", text)[:60]
    else:
        key = "other: " + re.sub(r"\d+", "N", msg)[:60]
    minute = int((t - t0) // 60)
    rows[minute][key] += 1
    total[key] += 1
print("minute\tlines\tmessage")
for minute in sorted(rows):
    print(f"{minute}\t{sum(rows[minute].values())}\t(all messages)")
    for key, n in rows[minute].most_common():
        print(f"{minute}\t{n}\t{key}")
