#!/usr/bin/env python3
"""PYCOR-004: numbers for the note, read back from the tables a run wrote.

    analyze.py live RUN_DIR      calls per kind, durations, the calls around each reset, the peak of calls at once
    analyze.py scripted RUN_DIR  verdicts per kind and the most common error texts (the control's table)
"""

import collections
import gzip
import json
import re
import sys
from pathlib import Path

mode, run = sys.argv[1], Path(sys.argv[2])


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))] if values else None


if mode == "live":
    rows = []
    with gzip.open(run / "live-calls.tsv.gz", "rt") as f:
        header = f.readline().rstrip("\n").split("\t")
        for line in f:
            rows.append(dict(zip(header, line.rstrip("\n").split("\t"))))
    for r in rows:
        r["t0"], r["t1"], r["ms"] = float(r["t0"]), float(r["t1"]), float(r["ms"])
    summary = json.load(open(run / "live-summary.json"))
    main = [r for r in rows if r["main"] == "True"]
    print(f"calls: {len(main)} of the mix, {len(rows)} in all; threads of the mix: {len({r['thread'] for r in main})}")
    for kind in ("status", "apps.get", "secrets.list", "deploy", "apps.get(own)", "runs.get", "runs.list", "runs.logs"):
        ms = [r["ms"] for r in rows if r["kind"] == kind]
        print(f"  {kind}: {len(ms)} calls, p50 {pct(ms, 0.5)} p95 {pct(ms, 0.95)} p99 {pct(ms, 0.99)} max {max(ms) if ms else None} ms")
    slow = [r for r in main if r["ms"] >= 450]
    print(f"calls of the mix that took 450 ms or more: {len(slow)} ({collections.Counter(r['kind'] for r in slow)})")
    events = [(r["t0"], 1) for r in main] + [(r["t1"], -1) for r in main]
    now = peak = 0
    for _, d in sorted(events):
        now += d
        peak = max(peak, now)
    print(f"peak of calls of the mix in flight at once: {peak}")
    first = min(r["t0"] for r in rows)
    for n, rs in enumerate(summary["resets"], 1):
        t = rs["t_reset"]
        near = [r for r in rows if r["t0"] < t + 3.0 and r["t1"] > t - 0.05]
        print(f"reset {n} at {t - first:.1f} s into the table: relay {{connections reset {rs['n_reset']}, busy {rs['busy_at_reset']}, "
              f"dropped chunks {rs.get('dropped_chunks')}, opened before {rs.get('opened_before')}, opened 2 s after {rs.get('opened_2s_after')}}}")
        for r in sorted(near, key=lambda r: r["t0"]):
            where = "IN FLIGHT" if r["t0"] < t < r["t1"] else ("before" if r["t1"] <= t else "after")
            print(f"    {where:9s} {r['kind']:14s} {r['detail']:14s} {r['verdict']:4s} {r['ms']:8.1f} ms  start {r['t0'] - t:+.3f} s end {r['t1'] - t:+.3f} s")
else:
    rows = []
    with gzip.open(run / "scripted-calls.tsv.gz", "rt") as f:
        header = f.readline().rstrip("\n").split("\t")
        for line in f:
            rows.append(dict(zip(header, line.rstrip("\n").split("\t"))))
    print(f"calls {len(rows)}")
    by = collections.Counter((r["kind"], r["verdict"]) for r in rows)
    for kind in ("get", "deploy", "list", "status"):
        print(f"  {kind}: " + ", ".join(f"{v} {by[(kind, v)]}" for v in ("ok", "mismatch", "exc-cae", "exc-other") if by[(kind, v)]))
    texts = collections.Counter(re.sub(r"[0-9a-f]{8,}|\d+", "N", r["note"])[:110] for r in rows if r["verdict"] == "exc-cae")
    for text, n in texts.most_common(6):
        print(f"  {n:5d}  {text}")
    slow = [r for r in rows if float(r["ms"]) > 30000]
    print(f"calls longer than 30 s: {len(slow)} ({[(r['seed'], r['kind'], r['ms']) for r in slow][:8]})")
