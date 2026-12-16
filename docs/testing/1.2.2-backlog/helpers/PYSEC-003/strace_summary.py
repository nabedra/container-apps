#!/usr/bin/env python3
"""Reads an strace file made with `strace -f -qq -e trace=connect` and ports.json of check.py; prints every distinct
connect() destination with its count, and the comparison with the connections the listeners accepted.
Exit 1 when any destination other than the configured endpoint (L1) appears, or when the number of connect() calls
to L1 differs from the connections L1 accepted."""
import json
import re
import sys
from collections import Counter

trace, ports = sys.argv[1], json.load(open(sys.argv[2]))
dest, other = Counter(), []
for line in open(trace, encoding="utf-8", errors="replace"):
    if "connect(" not in line:
        continue
    m = re.search(r'connect\(\d+, \{sa_family=AF_INET, sin_port=htons\((\d+)\), sin_addr=inet_addr\("([\d.]+)"\)\}', line)
    if m:
        dest[(m.group(2), int(m.group(1)))] += 1
    else:
        other.append(line.strip()[:160])
l1 = tuple(ports["l1"])
print("connect() calls by destination:")
for (addr, port), n in sorted(dest.items()):
    tag = "L1 (the configured endpoint)" if (addr, port) == (l1[0], l1[1]) else ("L2" if [addr, port] == ports["l2"] else ("L3" if [addr, port] == ports["l3"] else "other"))
    print(f"  {addr}:{port}  {n}  {tag}")
print(f"connect() calls that are not AF_INET: {len(other)}")
for line in other[:10]:
    print("  " + line)
bad = 0
foreign = {d: n for d, n in dest.items() if d != l1}
print(f"destinations other than the configured endpoint: {len(foreign)} ({sum(foreign.values())} calls)")
bad += bool(foreign) + bool(other)
to_l1 = dest.get(l1, 0)
print(f"connect() calls to L1 {to_l1}; connections accepted by L1 {ports['accepted']['l1']}; by L2 {ports['accepted']['l2']}; by L3 {ports['accepted']['l3']}")
if to_l1 != ports["accepted"]["l1"]:
    print("MISMATCH: connect() calls to L1 differ from the connections L1 accepted")
    bad += 1
sys.exit(1 if bad else 0)
