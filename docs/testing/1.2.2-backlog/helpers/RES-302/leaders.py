#!/usr/bin/env python3
"""RES-302: the leader according to the daemons' own journals, read after a run.

Usage: leaders.py OUT_DIR   (reads journal-m1/2/4.txt.gz, or leader-lines.txt.gz, and seeds.jsonl)
The check takes the leader from the status of a follower, which can lag an election. The journals say when each
controller started and stopped its leader tasks (the pass that emits capacity.needed is one of them). Writes
OUT_DIR/leader-lines.txt.gz (those lines only) and prints: for every kill, whether the killed machine led at that
moment; every change of leader, with the fault that explains it or none; for every seed the time between its first
event and t=200 in which some controller ran its leader tasks.
"""
import datetime
import gzip
import json
import os
import re
import sys

OUT = sys.argv[1]
KEEP = re.compile(r"became leader; starting leader tasks|leader term ended|becomes leader|steps down from leader"
                  r"|(Started|Stopped) nca\.service")
# a stop or a start of the daemon ends whatever it was: a killed daemon logs no step down
RESET = re.compile(r"(Started|Stopped) nca\.service")


def when(text):
    return datetime.datetime.fromisoformat(text).timestamp()


def at(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-4]


rows = []
saved = os.path.join(OUT, "leader-lines.txt.gz")
sources = [os.path.join(OUT, f"journal-{m}.txt.gz") for m in ("m1", "m2", "m4")]
if not all(os.path.exists(p) for p in sources):
    sources = [saved]
for path in sources:
    with gzip.open(path, "rt") as f:
        for line in f:
            if KEEP.search(line):
                stamp, machine = line.split()[:2]
                rows.append((when(stamp), machine, line.rstrip("\n")))
rows.sort()
if sources[0] != saved:
    with gzip.open(saved, "wt") as f:
        f.write("".join(line + "\n" for _, _, line in rows))

seeds = sorted((json.loads(x) for x in open(os.path.join(OUT, "seeds.jsonl"))), key=lambda r: r["plan"]["seed"])
kills = [(f["t"], f["machine"], r["plan"]["seed"], f) for r in seeds for f in r["faults"] if f["kind"] == "kill"]
downs = sorted((t, m) for t, m, _, _ in kills)

# spans in which a controller ran its leader tasks: from "became leader" to "leader term ended", or to its kill
spans, running = [], {}
events = [(t, 0 if "became leader" in line else 1, m, line) for t, m, line in rows
          if "became leader" in line or "leader term ended" in line or RESET.search(line)]
events += [(t, 2, m, "kill") for t, m in downs]
for t, kind, machine, _ in sorted(events):
    if kind == 0:
        running[machine] = t
    elif machine in running:
        spans.append((running.pop(machine), t, machine))
for machine, t in running.items():
    spans.append((t, float("inf"), machine))


def merged(items):
    out = []
    for a, b in sorted(items):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


covered = merged((a, b) for a, b, _ in spans)

# the raft leader at a moment: the last "becomes leader" / "steps down" of that machine before it
print("Kills: did the killed machine lead when it was killed?")
wrong = []
for t, machine, seed, f in kills:
    last = [line for u, m, line in rows if m == machine and u <= t and
            ("becomes leader" in line or "steps down from leader" in line or RESET.search(line))]
    led = bool(last) and "becomes leader" in last[-1]
    if not led:
        wrong.append((seed, machine, at(t)))
print(f"  {len(kills) - len(wrong)} of {len(kills)} kills hit the leader; not: {wrong or 'none'}")

print("Changes of leader (a controller became leader):")
faults = [(f["t"], f) for r in seeds for f in r["faults"]]
lo, hi = seeds[0]["t0"], max(f["t"] for _, f in faults) + 120
unexplained = []
changes = [(t, m) for t, m, line in rows if "becomes leader" in line and t >= lo]
explained = 0
for t, machine in changes:
    near = [f for u, f in faults if u - 0.2 <= t <= u + 12 and (f["kind"] == "kill" or f.get("was_leader"))]
    if near:
        explained += 1
    else:
        seed = max((r for r in seeds if r["t0"] <= t), key=lambda r: r["t0"], default=None)
        where = f"seed {seed['plan']['seed']} t+{t - seed['t0']:.1f}" if seed else "before the seeds"
        unexplained.append(f"{at(t)} {machine} ({where})")
print(f"  {len(changes)} from the start of seed {seeds[0]['plan']['seed']}: {explained} within 12 s after a kill or a "
      f"restart of the leader, {len(unexplained)} with neither (t+ counts from the start of the last "
      f"completed seed; past about t+450 it lies between seeds or in an abandoned one):")
for u in unexplained:
    print("   ", u)

print("Per seed, from its first event to t=200: seconds, seconds with no controller running leader tasks, passes of 2 s")
least = []
for r in seeds:
    if not r["events"]:
        continue
    a, b = r["t0"] + r["events"][0]["at_s"], r["t0"] + 200.0
    have = sum(max(0.0, min(y, b) - max(x, a)) for x, y in covered)
    least.append(int(have // 2))
    print(f"  seed {r['plan']['seed']:2d}: {b - a:6.1f} s, without {b - a - have:5.1f} s, at least {int(have // 2)}")
print(f"  least over the seeds: {min(least)}")
