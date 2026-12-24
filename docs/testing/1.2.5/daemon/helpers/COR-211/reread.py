#!/usr/bin/env python3
"""COR-211: figures read again from a run's raw data. Written after the counted run; it judges
nothing and changes no check of analyze.py.

Usage: reread.py DIR (holding polls.jsonl.gz and docker.jsonl.gz)
"""

import gzip
import json
import sys
from datetime import datetime, timezone

D = sys.argv[1]
polls = [json.loads(line) for line in gzip.open(f"{D}/polls.jsonl.gz", "rt")]
docker = [json.loads(line) for line in gzip.open(f"{D}/docker.jsonl.gz", "rt")]
deps = {r["id"]: r for r in polls if r["k"] == "dep"}
ps = [r for r in polls if r["k"] == "p"]


def hm(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M:%S.%f")[:-3]


print("== kills of (e): what the receipt that last read ready did after the container died")
events = [r for r in docker if r["k"] == "e"]
answered = {}
for r in docker:
    if r["k"] == "ready":
        answered.setdefault(r["id"], set()).add(r["t"])
for op in [r for r in polls if r["k"] == "op" and r["op"] == "kill" and r.get("ok")]:
    die = next(e["t"] for e in events if e["id"] == op["id"] and e["action"] == "die" and e["t"] >= op["t"] - 0.05)
    app = f"e{op['seed']:02d}"
    mine = sorted((p for p in ps if deps[p["id"]]["tag"].startswith(app + ":") and p["g"].get(app) == op["generation"]),
                  key=lambda p: p["s"])
    before = [p for p in mine if p["r"] <= op["t"]]
    head = f"  seed {op['seed']:2d} {op['alloc']} g{op['generation']}: died {hm(die)};"
    if not before or before[-1]["st"] != "ready":
        print(f"{head} before the kill its receipt read {before[-1]['st'] if before else 'nothing'}")
        continue
    after = [p for p in mine if p["s"] >= die]
    stale = []
    for p in after:
        if p["st"] != "ready":
            break
        stale.append(p)
    turned = after[len(stale)] if len(stale) < len(after) else None
    starts = [e["t"] for e in events if e["id"] == op["id"] and e["action"] == "start" and e["t"] > die]
    again = sorted(t for t in answered.get(op["id"], ()) if t > die)
    line = f"{head} it read ready; {len(stale)} ready polls sent after the death"
    if stale:
        line += f", the last {stale[-1]['s'] - die:.3f} s after"
    line += f"; first {turned['st']} poll sent {turned['s'] - die:.3f} s after" if turned else "; it never turned"
    line += f"; container started again {starts[0] - die:.3f} s after" if starts else "; not started again"
    if again:
        line += f", answered ready {again[0] - die:.3f} s after"
    print(line)

print("== polls per receipt outside (e): count, longest gap, longest window")
for dep in deps.values():
    if dep["tag"].startswith("e"):
        continue
    mine = sorted((p for p in ps if p["id"] == dep["id"]), key=lambda p: p["s"])
    if len(mine) < 2:
        continue
    gap = max(b["s"] - a["s"] for a, b in zip(mine, mine[1:]))
    print(f"  {dep['tag']:28s} {len(mine):5d} polls from {hm(mine[0]['s'])} to {hm(mine[-1]['r'])}, "
          f"longest gap {gap:.2f} s, longest window {max(p['r'] - p['s'] for p in mine):.2f} s")

print("== parts")
for r in polls:
    if r["k"] == "part" and not r["label"].startswith("e seed"):
        print(f"  {r['label']} {r['at']} {hm(r['t'])} load {r['load']}")

print("== (b)")
for name in ("b-held", "b-5s", "b-first"):
    tags = {r["tag"]: r for r in deps.values()}
    v2, v3 = tags[f"{name}:v2"], tags[f"{name}:v3"]
    mine = sorted((p for p in ps if p["id"] == v2["id"]), key=lambda p: p["s"])
    old = [p for p in mine if p["st"] != "superseded"]
    first = next((p for p in mine if p["st"] == "superseded"), None)
    w = next(r for r in polls if r["k"] == "wait" and r["tag"] == f"{name}:v2" and r["name"] == "v2 waiter")
    line = (f"  {name}: v3 sent {hm(v3['sent'])}, its deploy answered +{v3['answered'] - v3['sent']:.3f} s; "
            f"last v2 poll not superseded sent {old[-1]['s'] - v3['sent']:+.3f} s")
    if first:
        line += f", first superseded poll sent {first['s'] - v3['sent']:+.3f} s answered {first['r'] - v3['sent']:+.3f} s"
    print(f"{line}; waiter {w['result']} {w['end'] - v3['sent']:+.3f} s")
