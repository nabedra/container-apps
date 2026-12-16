#!/usr/bin/env python3
"""Numbers for the PYCOR-018 note, from the checks.jsonl files of the runs: python3 summarize.py ASSETS_DIR"""
import json
import os
import sys


def load(path):
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def stats(values):
    values = [v for v in values if v is not None]
    return f"min {min(values)} max {max(values)} (n={len(values)})" if values else "none"


def section(title, path, wanted):
    rows = load(path)
    print(f"== {title}: {len(rows)} checks, {sum(not r['ok'] for r in rows)} failed")
    by = {}
    for r in rows:
        by.setdefault(r["check"], []).append(r)
    for name in sorted(by):
        rs = by[name]
        print(f"  {name}: {sum(r['ok'] for r in rs)}/{len(rs)}")
    for name, key, fn in wanted:
        vals = [fn(r) for r in rows if r["check"] == name]
        print(f"  [{name}] {key}: {stats(vals)}")


def main(base):
    for title, sub in (("full run (X, Y, Z)", "live"), ("Z rerun", "live-z-rerun"), ("control (X on mutant)", "control/live")):
        path = os.path.join(base, sub, "checks.jsonl")
        if not os.path.exists(path):
            continue
        wanted = [
            ("X6: stopped, no pod, same revision for 20 s", "polls", lambda r: r.get("polls")),
            ("X6: stopped, no pod, same revision for 20 s", "seconds", lambda r: r.get("seconds")),
            ("X6: Docker watch saw no pod of the app (>= 15 s, all 4 machines)", "sweeps per machine",
             lambda r: min(r["sweeps"].values()) if r.get("sweeps") else None),
            ("Y2: stays stopped, no pod, desired 3, revision constant for 20 s", "polls", lambda r: r.get("polls")),
            ("Y2: Docker watch saw no pod of the app (>= 15 s, all 4 machines)", "sweeps per machine",
             lambda r: min(r["sweeps"].values()) if r.get("sweeps") else None),
            ("Z3: 3 pods, same pods, same revision and generation for 60 s", "polls", lambda r: r.get("polls")),
            ("Z3: 3 pods, same pods, same revision and generation for 60 s", "seconds", lambda r: r.get("seconds")),
            ("Z3: no container of the app created or started, exactly 3 running in every 2 s bin", "bins",
             lambda r: len(r.get("bins") or [])),
            ("Z3: no container of the app created or started, exactly 3 running in every 2 s bin", "sweeps per machine",
             lambda r: min(r["sweeps"].values()) if r.get("sweeps") else None),
            ("Z3: pushes kept coming (none failed, longest gap < 30 s)", "pushes", lambda r: r.get("pushes_ok")),
            ("Z3: pushes kept coming (none failed, longest gap < 30 s)", "longest gap s", lambda r: r.get("longest_gap")),
            ("Z2: held at 3 pods by the pushed metric", "seconds to 3 ready pods after the deploy was ready",
             lambda r: r.get("seconds")),
            ("X7: start makes it ready", "seconds", lambda r: r.get("seconds")),
            ("X8: restart deployment ready", "seconds", lambda r: r.get("seconds")),
        ]
        section(title, path, wanted)
        facts = os.path.join(base, sub, "facts.json")
        if os.path.exists(facts):
            f = json.load(open(facts))
            gens = [(k, v.get("G_b")) for k, v in f.items() if "G_b" in v]
            if gens:
                print(f"  generations after B's env change (G_b): {sorted(set(g for _, g in gens))}")
            z = [(k, v.get("status_before")) for k, v in f.items() if "status_before" in v]
            if z:
                print(f"  Z status before the redeploy: " + "; ".join(f"{k}: {s}" for k, s in z[:3]) + " ...")


if __name__ == "__main__":
    main(sys.argv[1])
