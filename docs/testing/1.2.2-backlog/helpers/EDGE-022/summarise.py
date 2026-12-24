#!/usr/bin/env python3
"""The totals of one EDGE-022 run: ``summarise.py OUT_DIR`` reads live.json, seeds/*.json, results-*.json and check.log.

A piece that is stopped writes no results-*.json: the seeds it finished have their observations in seeds/ and their number of
failing checks in the ``seed N done`` lines of check.log."""
import glob
import ipaddress
import json
import os
import re
import sys

out = sys.argv[1]
results = [r for f in sorted(glob.glob(os.path.join(out, "results-*.json"))) for r in json.load(open(f))]
seeds = {}
for f in glob.glob(os.path.join(out, "seeds", "*.json")):
    d = json.load(open(f))
    seeds[d["seed"]] = d
print(f"checks {len(results)}, failed {sum(not r['ok'] for r in results)}")
for r in results:
    if not r["ok"]:
        print("  failed:", r["part"], r["seed"], r["name"], json.dumps(r["value"])[:300])
with open(os.path.join(out, "check.log")) as f:
    log = f.read().splitlines()
done = {}
for line in log:
    m = re.search(r"=== seed (\d+) done: (\d+) failing checks", line)
    if m:
        done[int(m[1])] = int(m[2])
with_results = {r["seed"] for r in results if r["part"] == "S"}
print(f"check.log: 'seed N done' for {len(done)} seeds, {sum(done.values())} failing checks in them; FAIL lines "
      f"{sum(' FAIL ' in line for line in log)}; seeds without a results file: {sorted(set(done) - with_results)}")
print(f"  checks in the results files per seed: {sorted({sum(r['seed'] == s for r in results) for s in with_results})}")


def moment(fill):
    """The pending moment of one fill: (placed, pending, runtime == API, addresses per machine, complete blocks, distinct)."""
    last = fill["steps"][-1]
    ms = fill.get("machines", {}).values()
    every = [a for v in ms for a in v["runtime"]]
    full = all(set(v["runtime"]) == {str(h) for h in list(ipaddress.ip_network(v["subnet"]).hosts())[1:]} for v in ms)
    return (last["placed"], last["pending"], all(v["runtime"] == v["api"] for v in ms), tuple(len(v["runtime"]) for v in ms),
            full, len(set(every)))


def rows(label, items):
    if not items:
        return
    fills = [d["fill"] for d in items if "fill" in d]
    rolls = [d["roll"] for d in items if "roll" in d]
    ev = [d["events"] for d in items if "events" in d]
    surges = [s for e in ev for s in e["surges"]]
    print(f"{label}: {len(items)} run(s), exceptions {sum('exception' in d for d in items)}")
    print(f"  pending scale: {sorted({f.get('scale') for f in fills})}; steps of the fill {sum(len(f['steps']) for f in fills)}")
    print(f"  pending reasons: {sorted({p['message'] for f in fills for p in f.get('pending_pod', [])})}")
    free = sorted({(round(r['available']['cpu'], 3), r['available']['memory']) for f in fills for r in f.get('room', {}).values()})
    print(f"  free (CPU cores, memory bytes) on a machine at the pending moment: {free[:6]}")
    print(f"  block address sets at the pending moment: {sorted({(m, v['subnet'], tuple(v['runtime'])) for f in fills for m, v in f.get('machines', {}).items()})}")
    print(f"  pending moment (placed, pending, runtime == API, addresses per machine, each block complete, distinct): "
          f"{sorted({moment(f) for f in fills if 'machines' in f})}")
    downs = [d["down"] for d in items if "down" in d]
    print(f"  scale two lower: {len(downs)} run(s); (scale, result, placed per machine, runtime == API): "
          + str(sorted({(d['scale'], d['result'], tuple(sorted(len(v['runtime']) for v in d['machines'].values())),
                         all(v['runtime'] == v['api'] for v in d['machines'].values())) for d in downs})))
    print(f"  rolling updates ready: {sum(r['deployment'] == 'ready' for r in rolls)} of {len(rolls)}; "
          f"seconds {min((r['s'] for r in rolls), default=None)} to {max((r['s'] for r in rolls), default=None)}; "
          f"samples {sum(r['samples'] for r in rolls)}; max placed pods in a sample {max((r['max_listed_placed'] for r in rolls), default=None)}; "
          f"max pending in a sample {max((r['max_pending_in_a_sample'] for r in rolls), default=None)}")
    print(f"  surge pods {len(surges)}; on an address free at their commit {sum(s['was_free'] for s in surges)}; "
          f"with exactly one free address in the cluster {sum(s['free_addresses_before'] == 1 for s in surges)}; "
          f"on an address released earlier in the seed {sum(s['last_released_at_seq'] is not None for s in surges)}")
    print(f"  surge pods per machine: { {m: sum(s['machine'] == m for s in surges) for m in sorted({s['machine'] for s in surges})} }")
    print(f"  committed pod events {sum(d['event_count'] for d in items if 'event_count' in d)}")
    print(f"  seconds per run {min(d.get('s', 0) for d in items)} to {max(d.get('s', 0) for d in items)}")


path = os.path.join(out, "live.json")
if os.path.exists(path):
    live = json.load(open(path))
    rows("part L", [live])
    for key in ("full_rolling", "cron_and_handler", "no_max_cpu"):
        v = live.get(key, {})
        if key == "full_rolling" and v:
            v = {"samples (s, placed, pending, same old pods, all up, containers)": v["samples"][:2] + v["samples"][-2:],
                 "count": len(v["samples"]), "deployment_after_30s": v["deployment_after_30s"], "pending_pod": v["pending_pod"]}
        if key == "cron_and_handler" and v:
            v = dict(v, while_full=v.get("while_full", [])[:2] + v.get("while_full", [])[-1:])
        print(f"  {key}: {json.dumps(v)[:1500]}")
rows("seeds", [seeds[k] for k in sorted(seeds)])
print("seed numbers:", len(seeds), min(seeds, default=None), max(seeds, default=None))
