#!/usr/bin/env python3
"""Held and missed times of a COR-094 output directory by 1-minute load at the judged moment.
Nothing is judged here; it splits the lines check.py judged. python3 COR-094-split.py OUT_DIR"""
import json
import sys
from pathlib import Path

out = Path(sys.argv[1])
rows = [json.loads(x) for x in (out / "runs.jsonl").read_text().splitlines()]
loads = [json.loads(x) for x in (out / "load.jsonl").read_text().splitlines()]


def ld(t):
    best = loads[0]
    for r in loads:
        if r["t"] <= t + 0.5:
            best = r
    return float(best["load"].split()[0]), float(best["io_some_avg10"])


for name, test in (("load < 8", lambda v: v < 8), ("load 8 to 12", lambda v: 8 <= v < 12),
                   ("load 12 to 20", lambda v: 12 <= v < 20), ("load >= 20", lambda v: v >= 20)):
    att = [(r["seed"], n, f) for r in rows if r["case"] == "a" for n, f in r["docker"].items()]
    e2 = [f["term_after_start"] for _, _, f in att if test(ld(f["term"])[0])]
    e3 = [f["kill_after_term"] for _, _, f in att if test(ld(f["kill"])[0])]
    b = [r for r in rows if r["case"] == "b" and test(ld(r["docker"]["1"]["die"])[0])]
    print(name, "| SIGTERM: n", len(e2), "held", sum(5 <= x <= 8 for x in e2), "range", (min(e2), max(e2)) if e2 else None,
          "| SIGKILL: n", len(e3), "held", sum(29.9 <= x <= 31 for x in e3), "range", (min(e3), max(e3)) if e3 else None,
          "| sleep 3: n", len(b), "succeeded", sum(r["run"]["state"] == "succeeded" for r in b))
att = [f for r in rows if r["case"] == "a" for f in r["docker"].values()]
for label, sel in (("E2 held", [f for f in att if 5 <= f["term_after_start"] <= 8]),
                   ("E2 missed", [f for f in att if not 5 <= f["term_after_start"] <= 8])):
    if not sel:
        print(label, 0)
        continue
    io = sorted(ld(f["term"])[1] for f in sel)
    lo = sorted(ld(f["term"])[0] for f in sel)
    print(label, len(sel), "io some avg10 at SIGTERM min/median/max", io[0], io[len(io) // 2], io[-1],
          "load min/median/max", lo[0], lo[len(lo) // 2], lo[-1])
