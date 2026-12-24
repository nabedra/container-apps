#!/usr/bin/env python3
"""Container events of app-a to app-d in the window of the three identical sets of check (1), read from the raw
logs a run kept (written after the counted run: check.py judged the same window for app-c and app-d only, over the
whole of steps 1 to 4, and for app-a and app-b by container ids and generation).

Usage: window_events.py RUN_DIR      (the folder with results.json.gz and raw/m<n>-events.log.gz)
Prints, per app, the number of create, start, restart, die, kill, stop or destroy events of the four machines
from 0.5 s before the first identical set to the end of the window. Reads no secret value (there is none in the logs).
"""
import gzip
import json
import sys

run = sys.argv[1]
r = json.load(gzip.open(f"{run}/results.json.gz", "rt"))
w = r["steps"]["A"]["identical"]
ta, tb = w["t0"] - 0.5, w["t1"]
ACTIONS = {"create", "start", "restart", "die", "kill", "stop", "destroy"}
count = {}
for m in ("m1", "m2", "m3", "m4"):
    for line in gzip.open(f"{run}/raw/{m}-events.log.gz", "rt"):
        if not line.startswith("{"):
            continue
        e = json.loads(line)
        if e.get("Type") != "container":
            continue
        alloc = e.get("Actor", {}).get("Attributes", {}).get("nca.alloc", "")
        app = alloc.split("/")[0] if alloc else None
        t = e.get("timeNano", 0) / 1e9
        if app in ("app-a", "app-b", "app-c", "app-d") and ta <= t <= tb and e.get("Action", "").split(":")[0] in ACTIONS:
            count[app] = count.get(app, 0) + 1
print(f"window {tb - ta:.1f} s: events per app {json.dumps({a: count.get(a, 0) for a in ('app-a', 'app-b', 'app-c', 'app-d')})}")
