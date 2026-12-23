#!/usr/bin/env python3
"""COR-047: print a plain summary of one run's OUT_DIR (results.json). Usage: summarize.py OUT_DIR"""
import json
import os
import sys

r = json.load(open(os.path.join(sys.argv[1], "results.json")))
print("meta", {k: r["meta"].get(k) for k in ("prefix", "nca_bin", "load_start", "load_end", "machine_docker")})
print("summary", r.get("summary"), "first deploy call", r.get("first_deploy_call"))
for c in r["checks"]:
    if not c["check"].startswith("FACT"):
        print("PASS" if c["ok"] else ("FAIL" if c["required"] else "info-false"), "|", c["check"], "|",
              {k: v for k, v in c.items() if k == "seconds"})
print("timeline (t, load, event):")
for t in r["timeline"]:
    print(" ", t["t"], t["load"], t["event"])
for app, phases in r.get("arm_reads", {}).items():
    print(app)
    for name, s in phases.items():
        print(" ", name, {k: v for k, v in s.items() if k not in ("first_read_with_pods", "last_read")})
    print("  first read with pods:", phases["all"].get("first_read_with_pods"))
    print("  last read:", phases["all"].get("last_read"))
for m, v in r.get("per_machine", {}).items():
    print(" ", m, v)
print("events:", r.get("event_counts"))
for c in r["checks"]:
    if c["check"].startswith("FACT") and "all reads" not in c["check"]:
        print(c["check"], c.get("data"), c.get("docker", ""))
