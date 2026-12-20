#!/usr/bin/env python3
"""SEC-205: the numbers of the two time bounds (reset within 1 s, admission within 5 s) from a product run directory.
Usage: run_numbers.py RUN_DIR   (reads RUN_DIR/results-product.json and RUN_DIR/phases/*.jsonl.gz)"""
import glob
import gzip
import json
import os
import sys

run = sys.argv[1]
res = json.load(open(os.path.join(run, "results-product.json")))
phases = res["phases"]
print("== denied TCP connects per phase: to pods (reset within 1 s / total, slowest reset ms), to unassigned addresses, loads")
tot = {"pods": 0, "pods_ok": 0, "all": 0, "all_ok": 0, "late": 0}
slow = (0, None)
order = [t for t in phases if isinstance(phases[t], dict) and "denied_tcp" in phases[t]]
for tag in order:
    s = phases[tag]
    rows = [json.loads(l) for l in gzip.open(os.path.join(run, "phases", tag + ".jsonl.gz"), "rt")]
    den = [r for r in rows if r["proto"] == "tcp" and not r["expected"]]
    pods = [r for r in den if r["dst_app"] is not None]
    resets = [r for r in pods if r["outcome"] == "reset"]
    late = [r for r in resets if r["ms"] > 1000]
    notreset = [r for r in pods if r["outcome"] != "reset"]
    mx = max((r["ms"] for r in resets), default=None)
    mx_all = s["denied_tcp_reset_ms_max"]
    print(f"{tag:14} pods {len(pods):5} reset {len(resets):5} within1s {len(resets) - len(late):5} late {len(late):3} notreset {len(notreset)} "
          f"slowest {mx} ms (all denied incl. unassigned: {mx_all}) load start {s['load_start']} end {s['load_end']}  "
          f"unassigned other-machine {s['denied_tcp_unassigned_other_machine']} reset<=1s {s['denied_tcp_unassigned_other_reset_within_1s']}; own-machine {s['denied_tcp_unassigned_same_machine']} {s['denied_tcp_unassigned_same_outcomes']}")
    tot["pods"] += len(pods)
    tot["pods_ok"] += len(resets) - len(late)
    tot["late"] += len(late)
    tot["all"] += s["denied_tcp"]
    tot["all_ok"] += s["denied_tcp_reset_within_1s"]
    for r in resets:
        if r["ms"] > slow[0]:
            slow = (r["ms"], (tag, r["id"] if "id" in r else None))
print("TOTAL", tot, "slowest reset to a pod", slow)
print("== admissions")
ev = phases.get("events", {})
for k, v in ev.items():
    print(f"{k:22} pairs {v['pairs']} admitted {v['admitted']} failed-before {v['failed_before_first_ok']} max after return {v['max_after_returned']:.2f} s, after call {v['max_after_called']:.2f} s, attempts<= {v['attempts_max']} load start {v.get('load_start')} end {v.get('load_end')}")
rt = phases.get("runtime", {})
for k, v in rt.items():
    print(k, v["label"], "pre", v["pre"], "post", v["post"], "call_ms", v["deploy"]["call_ms"])
print("== load gate")
for g in res.get("load_gate", []):
    print(g)
print("== failed checks")
for c in res["checks"]:
    if not c["ok"]:
        print("FAIL", c["name"][:230])
