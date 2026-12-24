#!/usr/bin/env python3
"""RES-302: the per-seed tables of a run. Usage: summarise.py OUT_DIR   (reads seeds.jsonl and checks.txt)."""
import gzip
import json
import os
import sys

OUT = sys.argv[1]


def lines(name):
    path = os.path.join(OUT, name)
    if os.path.exists(path):
        with open(path) as f:
            return f.read().splitlines()
    with gzip.open(path + ".gz", "rt") as f:
        return f.read().splitlines()


seeds = [json.loads(x) for x in lines("seeds.jsonl")]
checks = [x.split(" ", 3) for x in lines("checks.txt") if x.startswith("CHECK ")]

print("Events per seed: seconds after the seed's start (after what starts its bound); shortage id.")
print("| Seed | E1 first (after deploy) | E2 grown | E3 join | E4 repeat (after E3) | E5 new episode | E6 zone | "
      "events | ids A / B / C |")
print("|---|---|---|---|---|---|---|---:|---|")
for r in sorted(seeds, key=lambda r: r["plan"]["seed"]):
    ev = r["events"]
    cells = ["-"] * 6
    if len(ev) == 6:
        e = ev[:4] + sorted(ev[4:], key=lambda x: x["required_zone"] is not None)
        a = r["actions"]
        starts = [a["two pods pending"][0], a["third pod pending"][0], r["joined_at_s"], e[2]["at_s"],
                  a["new pods pending"][0], a["new pods pending"][0]]
        cells = [f"{x['at_s']:.1f} ({x['at_s'] - s:.1f})" for x, s in zip(e, starts)]
        ids = (f"{'/'.join(sorted({x['shortage_id'] for x in e[:4]}))} / {e[4]['shortage_id']} / "
               f"{e[5]['shortage_id']} zone {e[5]['required_zone']}")
    else:
        ids = ",".join(x["shortage_id"] for x in ev)
    print(f"| {r['plan']['seed']} | " + " | ".join(cells) + f" | {len(ev)} | {ids} |")

print()
print("| Seed | kill 1: at, without a leader | kill 2: at, without a leader | daemon restart | passes (at least) | "
      "responder runs | unscripted leader changes | load at E1..E6 |")
print("|---|---|---|---|---:|---|---|---|")
for r in sorted(seeds, key=lambda r: r["plan"]["seed"]):
    kills = [f for f in r["faults"] if f["kind"] == "kill"]
    k = [f"t+{f['t'] - r['t0']:.0f} {f['machine']}, {f.get('leaderless_s')} s" for f in kills] + ["-", "-"]
    rs = [f"{f['machine']} t+{f['t'] - r['t0']:.0f}{' (leader)' if f['was_leader'] else ''}"
          for f in r["faults"] if f["kind"] == "restart"] + ["-"]
    loads = [float(e["load"]) for e in r["events"] if "load" in e]
    print(f"| {r['plan']['seed']} | {k[0]} | {k[1]} | {rs[0]} | {r.get('passes')} | {r.get('handler_runs')} | "
          f"{len(r['unscripted_leader_changes'])} | {min(loads, default='-')} to {max(loads, default='-')} |")

print()
n = len(seeds)
kill_rows = [f for r in seeds for f in r["faults"] if f["kind"] == "kill" and f.get("leaderless_s") is not None]
spans = sorted(f["leaderless_s"] for f in kill_rows)
if spans:
    print(f"seeds {n}; kills {len(kill_rows)}; without a leader after a kill: min {spans[0]}, "
          f"median {spans[len(spans) // 2]}, max {spans[-1]} s")
print(f"capacity.needed per seed: {sorted({len(r['events']) for r in seeds})}; total "
      f"{sum(len(r['events']) for r in seeds)}")
print(f"at least passes: min {min(r.get('passes', 0) for r in seeds)}")
print(f"unscripted leader changes: {sum(len(r['unscripted_leader_changes']) for r in seeds)}")
print(f"join attempts beyond the first: {sum(len(r['joins']) - 1 for r in seeds)}")
print(f"requests sent again: {sum(len(r.get('retries', [])) for r in seeds)}")
late = {}
for r in seeds:
    ev = r["events"]
    if len(ev) != 6:
        continue
    a = r["actions"]
    e = ev[:4] + sorted(ev[4:], key=lambda x: x["required_zone"] is not None)
    for key, val in (("E1", e[0]["at_s"] - a["two pods pending"][0]), ("E2", e[1]["at_s"] - a["third pod pending"][0]),
                     ("E3", e[2]["at_s"] - r["joined_at_s"]), ("E4", e[3]["at_s"] - e[2]["at_s"]),
                     ("E5", e[4]["at_s"] - a["new pods pending"][0]), ("E6", e[5]["at_s"] - a["new pods pending"][0])):
        late.setdefault(key, []).append(val)
for key, vals in late.items():
    print(f"{key}: {min(vals):.2f} to {max(vals):.2f} s")
failed = [c for c in checks if c[2] != "PASS"]
print(f"checks: {len(checks)}, failed: {len(failed)}")
for c in failed:
    print("  " + " ".join(c))
for c in checks:
    if c[1] == "zones":
        print("zones step: " + c[2] + " " + c[3])
