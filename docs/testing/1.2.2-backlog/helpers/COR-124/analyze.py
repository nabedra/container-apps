#!/usr/bin/env python3
"""COR-124: a table of one run from its seed-NN.json.gz files. Usage: analyze.py RUN_DIR  (prints TSV)."""
import glob
import gzip
import json
import os
import sys

run = sys.argv[1]
print("\t".join(["seed", "kind", "backup_s", "calls", "acked_before_cmd", "calls_overlapping", "longest_overlapping_call_s",
                 "median_call_s", "R", "max_acked", "R_minus_max_acked", "max_sent_before_exit", "persistent_pods",
                 "events_persistent", "events_other_pods", "restore_s", "failed_checks"]))
fails = {}
res = os.path.join(run, "results.json")
if os.path.exists(res):
    for r in json.load(open(res)):
        if not r["ok"]:
            fails.setdefault(r["seed"], []).append(r["name"][:40])
for f in sorted(glob.glob(os.path.join(run, "seed-*.json.gz"))):
    r = json.load(gzip.open(f, "rt"))
    if "backup" not in r:
        print(r["seed"], "no data", r.get("exception"))
        continue
    b = r["backup"]
    calls = r.get("calls") or []
    init = r.get("init") or []
    allc = init + calls
    acked = [c["rev"] for c in allc if c["te"] < b["t_cmd"]]
    ov = [c for c in calls if c["ts"] < b["t_end"] and c["te"] > b["t_cmd"]]
    dur = sorted(c["te"] - c["ts"] for c in calls)
    sent = [c["rev"] for c in allc if c.get("ok", True) and c["ts"] < b["t_end"]]
    R = (r.get("restored") or {}).get("revision")
    print("\t".join(str(x) for x in (
        r["seed"], r["kind"], b["seconds"], len(calls), len(acked), len(ov), round(max((c["te"] - c["ts"] for c in ov), default=0), 3),
        round(dur[len(dur) // 2], 3) if dur else None, R, max(acked) if acked else None,
        R - max(acked) if R and acked else None, max(sent) if sent else None, len((r.get("pods") or {}).get("persistent", [])),
        len((r.get("pods") or {}).get("events_persistent", [])), sum(((r.get("pods") or {}).get("events_other_pods") or {}).values()),
        (r.get("restore") or {}).get("seconds"), ",".join(fails.get(r["seed"], [])) or 0)))
