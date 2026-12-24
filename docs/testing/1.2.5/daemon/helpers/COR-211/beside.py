#!/usr/bin/env python3
"""COR-211: figures that are reported and judge nothing (EXPECTED.md, "Reported, not judged").

Usage: beside.py DIR (holding polls.jsonl.gz and docker.jsonl.gz)
"""

import gzip
import json
import sys

D = sys.argv[1]


def read(name):
    with gzip.open(f"{D}/{name}", "rt") as file:
        return [json.loads(line) for line in file if line.strip()]


DRIVER, DOCKER = read("polls.jsonl.gz"), read("docker.jsonl.gz")
deps = {r["id"]: r for r in DRIVER if r["k"] == "dep"}
polls = sorted((r for r in DRIVER if r["k"] == "p"), key=lambda p: p["s"])
events = sorted((r for r in DOCKER if r["k"] == "e"), key=lambda r: r["t"])


def spread(values):
    if not values:
        return "none"
    values = sorted(values)
    return (f"n {len(values)}, min {values[0]:.3f} s, median {values[len(values) // 2]:.3f} s, "
            f"max {values[-1]:.3f} s")


kills = [r for r in DRIVER if r["k"] == "op" and r["op"] == "kill" and r.get("ok")]
on_ready, turned, last_stale, stale_polls = 0, [], [], 0
for op in kills:
    die = next((e["t"] for e in events
                if e["id"] == op["id"] and e["action"] == "die" and e["t"] >= op["t"] - 0.05), None)
    if die is None:
        print(f"BESIDE (e) seed {op['seed']}: no die event for the kill of {op['id']}")
        continue
    app = f"e{op['seed']:02d}"
    mine = [p for p in polls if deps[p["id"]]["tag"].startswith(app + ":") and p["g"].get(app) == op["generation"]]
    for receipt in sorted({p["id"] for p in mine}):
        own = [p for p in mine if p["id"] == receipt]
        before = [p for p in own if p["r"] <= op["t"]]
        if not before or before[-1]["st"] != "ready":
            continue
        on_ready += 1
        after = [p for p in own if p["s"] >= die]
        stale = []
        for p in after:
            if p["st"] != "ready":
                break
            stale.append(p)
        stale_polls += len(stale)
        if stale:
            last_stale.append(stale[-1]["s"] - die)
        line = f"BESIDE (e) seed {op['seed']:2d} {op['alloc']} receipt {receipt}: {len(stale)} ready polls sent after the death"
        if len(stale) < len(after):
            lag = after[len(stale)]["s"] - die
            turned.append(lag)
            line += f", first '{after[len(stale)]['st']}' poll sent {lag:.3f} s after it"
        else:
            line += ", it never turned"
        print(line)
print(f"BESIDE (e) kills done {len(kills)}; kills that found a receipt reading ready {on_ready}; "
      f"ready polls sent after a death {stale_polls}")
print(f"BESIDE (e) death to the first poll that no longer read ready: {spread(turned)}")
print(f"BESIDE (e) death to the last stale ready poll (where there was one): {spread(last_stale)}")

batch = next((r for r in deps.values() if r["tag"] == "d:batch"), None)
if batch:
    mine = [p for p in polls if p["id"] == batch["id"]]
    failed = next((p for p in mine if p["st"] == "failed"), None)
    b = [e for e in events if e["alloc"].startswith("d-b/")]
    created = next((e["t"] for e in b if e["action"] == "create"), None)
    if failed and created:
        dies = [e for e in b if e["action"] == "die" and e["t"] <= failed["r"]]
        message = next((p["msg"] for p in mine if p["st"] == "failed" and "msg" in p), None)
        print(f"BESIDE (d) first failed poll answered {failed['r'] - batch['sent']:.3f} s after the batch deploy was "
              f"sent, {failed['r'] - created:.3f} s after the first container of d-b was created; exits of d-b "
              f"containers before it: {len(dies)}; message: {message}")
    else:
        print(f"BESIDE (d) failed poll {bool(failed)}, d-b container created {bool(created)}")
