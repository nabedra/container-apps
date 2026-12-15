#!/usr/bin/env python3
"""COR-036: where the samplers, the request client and the control plane stalled in one run.

Usage: stalls.py RUN_DIR   (raw.json and requests.jsonl, gunzipped). Prints, relative to the first restart call:
every gap over 1 s between two reads of a sampler, every gap over 0.5 s between two requests, the requests slower
than 0.3 s, the three phases' call and completion times, and the ``pod.*`` events of ``web`` in phase A.
"""
import json
import sys

d = sys.argv[1]
raw = json.load(open(d + "/raw.json"))
ph = raw["phases"]
t0 = ph["A"]["calls"]["web"]["t_call"]
for app, ss in raw["samples"].items():
    ts = [(s["t0"], s["t1"]) for s in ss]
    for (a0, a1), (b0, b1) in zip(ts, ts[1:]):
        if b0 - a0 > 1.0:
            print(app, "gap", round(b0 - a0, 3), "from", round(a0 - t0, 3), "to", round(b0 - t0, 3), "duration of the first read", round(a1 - a0, 3))
reqs = sorted((json.loads(line) for line in open(d + "/requests.jsonl")), key=lambda r: r["t"])
for a, b in zip(reqs, reqs[1:]):
    if b["t"] - a["t"] > 0.5:
        print("request gap", round(b["t"] - a["t"], 3), "at", round(a["t"] - t0, 3))
slow = [r for r in reqs if r["dt"] > 0.3]
print("slow requests", len(slow), [(round(r["t"] - t0, 2), round(r["dt"], 2)) for r in slow[:20]])
for k in ("A", "B", "C"):
    print(k, "t_call", round(ph[k]["calls"][list(ph[k]["calls"])[0]]["t_call"] - t0, 3), "t_complete", round(ph[k]["t_complete"] - t0, 3))
for e in raw["pod_events"]:
    if e["app_id"] == "web" and t0 - 1 < e["ts"] < t0 + ph["A"]["t_end"] - t0:
        print(round(e["ts"] - t0, 3), e["type"], e["data"])
