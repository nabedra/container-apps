#!/usr/bin/env python3
"""Groups the STALL / WSTALL lines of one block (stalls.py OUT_DIR) into clusters (events less than 1 s apart) and
prints, for each, the number of processes that logged it, the longest write, and the pressure-stall (PSI) line of
the host nearest in time from load.tsv."""
import glob
import os
import sys

d = sys.argv[1]
ev = []
for f in sorted(glob.glob(d + "/recv-*.log") + glob.glob(d + "/sender-*.log")):
    for line in open(f):
        p = line.split()
        if len(p) >= 4 and p[0] == "L" and p[1] in ("STALL", "WSTALL"):
            ev.append((float(p[2]), p[1], float(p[3]), os.path.basename(f)))
ev.sort()
load = []
for line in open(d + "/load.tsv"):
    parts = line.rstrip("\n").split("\t")
    load.append((float(parts[0]), parts[1:]))
clusters = []
for e in ev:
    if clusters and e[0] - clusters[-1][-1][0] < 1.0:
        clusters[-1].append(e)
    else:
        clusters.append([e])
print(f"{len(ev)} lines in {len(clusters)} clusters; longest single {max((e[2] for e in ev), default=0)} s")
for c in clusters:
    t = c[0][0]
    near = min(load, key=lambda x: abs(x[0] - t))
    files = sorted({e[3].replace('recv-nca-', '').replace('sender-', 's-').replace('.log', '') for e in c})
    kinds = sorted({e[1] for e in c})
    print(f"{t:.1f} {'+'.join(kinds)} lines={len(c)} processes={len(files)} longest={max(e[2] for e in c)} s | {near[1][-1] if len(near[1]) > 1 else near[1]}")
