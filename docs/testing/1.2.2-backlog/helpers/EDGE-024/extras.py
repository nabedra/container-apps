#!/usr/bin/env python3
"""Print, from EDGE-024's raw.json, what table.py leaves out: the seconds each deploy took, the full error message
of each answer, and the daemon's accounted disk (allocatable/allocated of every machine) before and after each step.
Usage: extras.py RAW_JSON [RAW_JSON ...]"""
import json
import sys

for path in sys.argv[1:]:
    raw = json.load(open(path))
    print(f"== {path} label={raw['label']}")
    for name, case in raw["cases"].items():
        for st in case["steps"]:
            d = case["deploys"][st["deploy_index"]]
            err = d.get("error") or {}
            b, a = case["snaps"][st["before"]], case["snaps"][st["after"]]

            def disk(s):
                return {m: v["allocated"] for m, v in s["machine_disk"].items() if v["allocated"]}

            print(f"{name}/{st['name']}: ok={d['ok']} seconds={d['seconds']} code={err.get('code')} path={err.get('path')}")
            if err:
                print(f"    message: {err.get('message')}")
            print(f"    allocated.disk before {disk(b)} after {disk(a)}")
