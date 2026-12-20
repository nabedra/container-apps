#!/usr/bin/env python3
"""COR-319: the numbers of one collected run as a table (the event timeline from the Raft log and the usage rows per
interval), for the evidence note. Usage: table.py RAW_DIR. Prints Markdown; judges nothing (analyze.py judges)."""
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze  # noqa: E402


def main(path):
    raw = analyze.load(path)
    meta = raw["meta"][0]
    allocs = [a for a in analyze.allocations(raw["log"]) if a["owner"] in analyze.SPECS]
    t0 = min(a["start"] for a in allocs)
    ev = (raw.get("events") or [{"items": []}])[-1]["items"]
    ready = {e["data"].get("pod_id"): e["timestamp"] for e in ev if e["type"] == "pod.ready"}
    api = {u["group_by"]: u for u in raw["usage_api"]}
    rows = {}
    for r in (api["kind,app_id,job_id,machine_id"]["response"] or {}).get("items", []):
        g = r["group"]
        owner = g.get("app_id") or g.get("job_id")
        if owner in analyze.SPECS and g.get("kind") != "machine":
            rows[(owner, analyze.mid(g.get("machine_id")))] = r
    n = defaultdict(int)
    for a in allocs:
        n[(a["owner"], analyze.mid(a["machine"]))] += 1
    print(f"Run mode {meta.get('mode')}, usage_settle {meta['settle_ms']} ms; times in ms from the first placement ({t0}).\n")
    print("| workload | interval (instance) | machine | placed (+ms) | ready (+ms) | stopped (+ms) | stop entry | true ms | pod_ms | error pod_ms | error cpu (ms) | error memory (ms) |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for a in sorted(allocs, key=lambda a: (a["owner"], a["start"])):
        a["ms"] = a["stop"] - a["start"]
        cpu, mem = analyze.SPECS[a["owner"]]
        key = (a["owner"], analyze.mid(a["machine"]))
        row = rows.get(key)
        slot = a["instance"].split("/")[2] if a["kind"] == "app" else None
        pod_id = f"{a['owner']}:{slot}:{a['idx']}" if a["kind"] == "app" else None
        rdy = ready.get(pod_id)
        if row is None or n[key] != 1:
            obs = err = ec = em = "(shared row)" if row is not None else "no row"
        else:
            obs = row["pod_ms"]
            err = f"{obs - a['ms']:+d}"
            ec = f"{(row['cpu_reserved_core_ms'] - cpu * a['ms']) / cpu:+.0f}"
            em = f"{(row['memory_reserved_mib_ms'] - mem * a['ms']) / mem:+.0f}"
        print(f"| {a['owner']} | {a['instance']} | {analyze.mid(a['machine'])} | {a['start'] - t0} | "
              f"{'' if rdy is None else rdy - t0} | {a['stop'] - t0} | {a['how']} | {a['ms']} | {obs} | {err} | {ec} | {em} |")


if __name__ == "__main__":
    main(sys.argv[1])
