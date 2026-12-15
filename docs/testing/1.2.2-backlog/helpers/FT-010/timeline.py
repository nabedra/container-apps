#!/usr/bin/env python3
"""Reads pods-1s.jsonl(.gz) of a run and prints, per app, every change of the pod's state, message and readiness,
and every change of the deployment's state and message (the deployment is sampled every 5 s).
Usage: timeline.py RUN_DIR   (the directory check.py wrote)"""
import gzip
import json
import os
import sys
from datetime import datetime, timezone

d = sys.argv[1]
p = os.path.join(d, "pods-1s.jsonl")
f = gzip.open(p + ".gz", "rt") if not os.path.exists(p) else open(p)
rows = [json.loads(x) for x in f]
t0 = {}
for app in sorted({r["app"] for r in rows}):
    mine = [r for r in rows if r["app"] == app and r.get("pods")]
    if not mine:
        continue
    t0 = mine[0]["t"]
    print(f"== {app}: first sample with a pod at {datetime.fromtimestamp(t0, timezone.utc):%H:%M:%S.%f}")
    last = None
    for r in mine:
        pod = r["pods"][0]
        key = (pod["state"], pod["ready"], pod["message"])
        if key != last:
            print(f"  pod  t+{r['t'] - t0:7.1f}s  state={pod['state']:9} ready={pod['ready']!s:5} message={(pod['message'] or '')[:110]}")
            last = key
    last = None
    for r in rows:
        dep = r.get("deployment")
        if r["app"] != app or not isinstance(dep, dict):
            continue
        a = dep["apps"][0] if dep.get("apps") else {}
        key = (dep.get("state"), a.get("state"), a.get("ready_pods"), a.get("message"))
        if key != last:
            print(f"  dep  t+{r['t'] - t0:7.1f}s  deployment={dep.get('state'):11} app={a.get('state')} ready_pods={a.get('ready_pods')} message={(a.get('message') or '')[:100]}")
            last = key
