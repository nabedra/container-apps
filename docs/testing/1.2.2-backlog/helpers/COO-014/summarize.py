#!/usr/bin/env python3
"""Summary of COO-014 runs. Usage: summarize.py OUT_DIR [OUT_DIR ...]   (reads results.jsonl of each; prints a per-seed table and figures)."""
import json
import statistics
import sys
from pathlib import Path

rows = []
for d in sys.argv[1:]:
    p = Path(d) / "results.jsonl"
    if p.exists():
        rows += [json.loads(line) for line in p.open() if line.strip()]
rows.sort(key=lambda r: r["seed"])


def f(x):
    return "-" if x is None else f"{x:.2f}"


def load1(s):
    return (s or "").split(" ")[0]


print(f"{'seed':>4} {'kind':8} {'leaver':>6} {'load':>6} {'cmd_s':>6} {'prom':>6} {'voters':>6} {'left':>6} {'absent':>6} {'goal':>6} {'local':>6} {'rc':>3} pre  new")
for r in rows:
    l = r.get("leave")
    if not l:
        print(f"{r['seed']:>4} {r.get('kind', '')} ERROR {r.get('error')}")
        continue
    ft = l["first_true_s"]
    print(f"{r['seed']:>4} {r['kind']:8} {r['leaver']:>6} {load1(l['load_at_command']):>6} {f(l['seconds']):>6} {f(ft.get('promoted')):>6} {f(ft.get('voters')):>6} "
          f"{f(ft.get('left')):>6} {f(ft.get('record_absent')):>6} {f(l.get('t_goal_s')):>6} {f(ft.get('local_left')):>6} {l['rc']!s:>3} "
          f"{'ok ' if r.get('pre_ok') else 'BAD'} {r.get('new_voter')}")
print()
for kind in ("leader", "follower"):
    sel = [r for r in rows if r.get("leave") and r["kind"] == kind]
    if not sel:
        continue
    print(f"--- {kind}: {len(sel)} seeds")
    for name, get in (("command seconds", lambda l: l["seconds"]), ("promoted", lambda l: l["first_true_s"].get("promoted")),
                      ("3 voters", lambda l: l["first_true_s"].get("voters")), ("record left", lambda l: l["first_true_s"].get("left")),
                      ("record absent", lambda l: l["first_true_s"].get("record_absent")), ("goal (G5)", lambda l: l.get("t_goal_s")),
                      ("local left (X2)", lambda l: l["first_true_s"].get("local_left"))):
        v = [get(r["leave"]) for r in sel]
        got = [x for x in v if x is not None]
        miss = len(v) - len(got)
        if got:
            print(f"  {name:18} n={len(got):2} (missing {miss}) min {min(got):6.2f} median {statistics.median(got):6.2f} max {max(got):6.2f}; above 30 s: {sum(1 for x in got if x > 30)}")
        else:
            print(f"  {name:18} none seen ({miss} missing)")
    loads = [float(load1(r["leave"]["load_at_command"])) for r in sel]
    print(f"  load at the command: min {min(loads):.2f} median {statistics.median(loads):.2f} max {max(loads):.2f}")
checks = {}
for d in sys.argv[1:]:
    p = Path(d) / "checks.json"
    if p.exists():
        for c in json.loads(p.read_text()):
            k = c["check"].split(" ")[0]
            a = checks.setdefault(k, [0, 0])
            a[0] += 1
            a[1] += 1 if c["ok"] else 0
print()
print("checks (ok/total):", {k: f"{v[1]}/{v[0]}" for k, v in sorted(checks.items())})
