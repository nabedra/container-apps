#!/usr/bin/env python3
"""Prints the table of one block of SEC-018 from its results.json:  summarize.py OUT_DIR"""
import collections
import json
import re
import sys

r = json.load(open(sys.argv[1].rstrip("/") + "/results.json"))
print("| rep | flow before T (s) | pods unchanged | delay b/0 (s) | delay b/1 (s) | arrivals after T+5 b/0, b/1 | acks after T+5 (udp) | new connects/datagrams after T+5 | load at T |")
print("|---|---|---|---|---|---|---|---|---|")
for rep in r["reps"]:
    if not rep.get("valid"):
        print(f"| {rep['rep']} | invalid: {rep.get('invalid_reason')} | | | | | | | |")
        continue
    d = rep["delays"]
    out = collections.Counter()
    slow = 0.0
    for p in rep["probe_outcomes"]:
        m = re.match(r"(\w+) errno=\d+\((\w+)\)", p["result"])
        out[m.group(2) if m else p["result"][:30]] += 1
        slow = max(slow, p["elapsed"])
    acks = rep["sender"]["acks_after_T_plus_5"]
    print(f"| {rep['rep']} | {rep['flow_before_T_s']} | {rep['pods_unchanged']} | {d['b/0']['delay_s']} | {d['b/1']['delay_s']} | "
          f"{d['b/0']['arrivals_after_T_plus_5']}, {d['b/1']['arrivals_after_T_plus_5']} | "
          f"{sum(acks.values()) if acks else '-'} | {dict(out)} (slowest {slow} s) | {rep['load_at_T'][0]} |")
print()
for k, v in r["events"]["gaps"].items():
    print(f"stream {k}: {v['arrivals']} arrivals, max gap {v['max_gap']} s, gaps over 0.5 s: {v['gaps_over_bound']}")
st = r["events"].get("stall_explanation", {}).get("all_stalls", [])
print(f"STALL/WSTALL lines: {len(st)} (WSTALL {sum(1 for x in st if x[1] == 'WSTALL')}, longest {max((x[2] for x in st), default=0)} s)")
print("load at the start:", r["events"]["load_start"], " at the end:", r["events"]["load_end"])
print("checks:")
for c in r["checks"]:
    print(("PASS " if c["ok"] else "FAIL ") + c["name"])
