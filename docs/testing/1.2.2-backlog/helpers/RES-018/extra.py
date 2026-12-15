#!/usr/bin/env python3
"""RES-018: figures the evidence note quotes that check.py does not judge by itself, read from a results.json
(plain or .gz). Usage: extra.py results.json[.gz]"""
import gzip
import json
import sys

path = sys.argv[1]
r = json.load(gzip.open(path, "rt") if path.endswith(".gz") else open(path))
exp = r["state"]["exp_ret"]
ids = {e["id"] for e in exp.values()}
polls = [p for p in r["polls"] if not p.get("tag")]
print("polls in the window:", len(polls), "from", polls[0]["t_start"], "to", polls[-1]["t_start"], "s;",
      "longest poll", round(max(p["t_end"] - p["t_start"] for p in polls), 2), "s")
sets = {"sdk_list_retained": [0, 0], "sdk_list_all": [0, 0], "cli_list_retained": [0, 0]}
for p in polls:
    for iface in ("sdk", "cli"):
        for m, v in p[iface].items():
            if not isinstance(v, dict):
                continue
            for kind in ("list_retained", "list_all"):
                if kind in v and isinstance(v[kind], dict):
                    name = f"{iface}_{kind}"
                    sets[name][1] += 1
                    # every retained id listed is one of the three, and all three are listed
                    got = {i for i, row in v[kind].items() if row[0] == "retained"}
                    sets[name][0] += got == ids
print("answers whose retained set is exactly the expected ids [equal, total]:", sets)
msgs = {}
for p in polls:
    for m, v in p["sdk"].items():
        if isinstance(v, dict):
            for k, row in v["get"].items():
                if isinstance(row, list) and row[4]:
                    msgs.setdefault((k, row[4]), 0)
                    msgs[(k, row[4])] += 1
print("sdk get answers that carried a message:", msgs)
print("leader as each controller reports it, by poll:",
      [(p["k"], sorted({v["leader_id"][-1] for v in p["sdk"].values() if isinstance(v, dict) and isinstance(v.get("leader_id"), str) and v["leader_id"][-1:].isdigit()})) for p in polls])
disk = {}
for p in polls:
    d = json.dumps((p.get("machines") or {}).get("disk"), sort_keys=True)
    disk.setdefault(d, []).append(p["k"])
print("machines' allocated disk, distinct values over the polls:", {k: (v[0], v[-1], len(v)) for k, v in disk.items()})
