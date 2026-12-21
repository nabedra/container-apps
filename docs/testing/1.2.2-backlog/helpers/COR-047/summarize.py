#!/usr/bin/env python3
"""COR-047: print a plain summary of one run's OUT_DIR (results.json and raw/poll-*.json.gz). Usage: summarize.py OUT_DIR"""
import gzip
import json
import os
import sys

out = sys.argv[1]
r = json.load(open(os.path.join(out, "results.json")))
print("meta", {k: r["meta"].get(k) for k in ("prefix", "nca_bin", "load_start", "load_end")})
print("summary", r.get("summary"))
for c in r["checks"]:
    if c["check"].startswith("R4") and "arm pods say why" in c["check"]:
        print("INFO", c["check"], "messages", c.get("messages"))
    else:
        print("PASS" if c["ok"] else ("FAIL" if c["required"] else "info-false"), "|", c["check"], "|",
              {k: v for k, v in c.items() if k in ("seconds",)})
print("timeline (t, load, event):")
for t in r["timeline"]:
    print(" ", t["t"], t["load"], t["event"])
print("arm reads by phase:")
for name, s in r.get("arm_reads", {}).items():
    print(" ", name, {k: v for k, v in s.items() if k != "messages"})
poll = json.load(gzip.open(os.path.join(out, "raw", "poll-arm.json.gz"), "rt"))
phases = r["phases"]
for name, ph in phases.items():
    reads = [s for s in poll if "error" not in s and ph["t0"] <= s["t0"] <= ph["t1"]]
    placed = [s for s in reads if any(p["machine"] for p in s["pods"])]
    ready = [s for s in reads if any(p["ready"] for p in s["pods"])]
    machines = sorted({p["machine"] for s in reads for p in s["pods"] if p["machine"]})
    first_machine = round(placed[0]["t0"] - ph["t0"], 1) if placed else None
    first_ready = round(ready[0]["t0"] - ph["t0"], 1) if ready else None
    states = sorted({p["state"] for s in reads for p in s["pods"]})
    print(f"  {name}: reads {len(reads)}, reads with a pod that has a machine {len(placed)}, first {first_machine} s after the action; "
          f"first read with a ready pod {first_ready} s; machines used {machines}; pod states seen {states}")
print("per machine:")
for m, v in r.get("per_machine", {}).items():
    print(" ", m, v)
print("events counts:", {k: v for k, v in r.get("event_counts", {}).items() if "pod." in k and k.split("|")[0] in ("arm", "amd", "multi")})
f = r.get("arm_facts")
if f:
    print("arm facts (all phases):", f["all"])
    for name, v in f["phases"].items():
        print("  arm phase", name, v)
    fd = f["first_deploy"]
    print("arm first deploy: settled from the read", fd["settled_first_read_s"], "s after the call; settled read:",
          {k: fd["settled_read"][k] for k in ("status", "pods")} if fd.get("settled_read") else None)
    print("arm events:", {k: v for k, v in f["events"].items() if k != "all"})
    for e in f["events"]["all"]:
        print("   ", {k: e.get(k) for k in ("id", "type", "ts", "time", "app_id", "pod_id", "pod", "machine_id", "message", "data") if k in e})
    print("arm docker per machine:", f["docker"])
    print("last read overall:", f["last_read_overall"])
print("sampler gaps:", r.get("sampler_gaps"))
