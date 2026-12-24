#!/usr/bin/env python3
"""CON-001: tables from seeds.jsonl.gz, cases.tsv and live.json of an assets folder. Usage: summarize.py ASSETS_DIR > summary.txt"""
import gzip
import json
import statistics as st
import sys
from collections import Counter, defaultdict
from pathlib import Path

d = Path(sys.argv[1])


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def dist(xs, unit=""):
    if not xs:
        return "n=0"
    return (f"n={len(xs)} min={min(xs):.1f} median={st.median(xs):.1f} p95={pct(xs, 0.95):.1f} p99={pct(xs, 0.99):.1f} "
            f"max={max(xs):.1f}{unit}")


seeds = [json.loads(line) for line in gzip.open(d / "seeds.jsonl.gz", "rt")]
by = defaultdict(lambda: defaultdict(list))
kinds = defaultdict(Counter)
status = defaultdict(Counter)
wins = defaultdict(Counter)
for r in seeds:
    for p in r["plan"]:
        if "joiners_out" not in p:
            continue
        g = p["group"]
        by[g]["client_spread_us"].append(p["spread_us"])
        if p.get("server_spread_us") is not None:
            by[g]["server_spread_us"].append(p["server_spread_us"])
        if p.get("first_answer_after_last_send_us") is not None:
            by[g]["overlap_us"].append(p["first_answer_after_last_send_us"])
        for j in p["joiners_out"]:
            status[g][j["status"]] += 1
            if j.get("arrive_ns"):
                by[g]["client_to_server_us"].append((j["arrive_ns"] - j["t_send_ns"]) / 1000.0)
            if j["status"] != 200:
                m = j["message"] or j["error"] or ""
                k = "state machine" if "the join token has no uses left" in m else "receiving node" if "join token has no uses left" in m else m[:60]
                kinds[g][f"{j['status']} {k}"] += 1
        wins[g][p["answers"]["ok"]] += 1
print("Seeds:", len(seeds), " groups:", sum(len(r["plan"]) for r in seeds), " joiners:", sum(len(p.get("joiners_out", [])) for r in seeds for p in r["plan"]))
print()
print("Per kind of token: number of 200 answers per group (count of groups), statuses, kind of rejection")
for g, label in (("W2", "worker, max uses 2, 6 joiners"), ("W1", "worker, max uses 1, 5 joiners"),
                 ("C2", "controller, max uses 2, 6 joiners"), ("C1", "controller, max uses 1, 5 joiners")):
    print(f"  {g} ({label}): 200s per group {dict(wins[g])}; statuses {dict(status[g])}; rejections {dict(kinds[g])}")
print()
print("Spread of the request writes on the client, microseconds (the record: 5000):")
allc = [x for g in by for x in by[g]["client_spread_us"]]
print("  all groups:", dist(allc), "; groups above 5000:", sum(1 for x in allc if x > 5000))
for g in sorted(by):
    print(f"  {g}:", dist(by[g]["client_spread_us"]))
print("Spread of the arrival of the requests at the controllers (packet captures), microseconds:")
alls = [x for g in by for x in by[g]["server_spread_us"]]
print("  all groups:", dist(alls), "; groups above 5000:", sum(1 for x in alls if x > 5000))
for g in sorted(by):
    print(f"  {g}:", dist(by[g]["server_spread_us"]))
print("Client write to arrival at the controller, microseconds:", dist([x for g in by for x in by[g]["client_to_server_us"]]))
print("Last request written to first answer byte of the group, microseconds (positive: every request was out before any answer):",
      dist([x for g in by for x in by[g]["overlap_us"]]))
print("Settle time until the 3 controllers agreed, seconds:", dist([r["settle_s"] for r in seeds if "settle_s" in r]))
loads = [float(r["uptime_start"]) for r in seeds]
print("Load average at the start of a seed:", dist(loads))
bad = [(r["seed"], p["group"], p["spread_us"], p.get("load")) for r in seeds for p in r["plan"] if p.get("spread_us", 0) > 5000]
print("Groups with a client spread above 5000 us (seed, group, spread, load at the release):", bad)
ms = []
for r in seeds:
    for p in r["plan"]:
        for j in p.get("joiners_out", []):
            if j["status"] == 200:
                ms.append(int(j["machine"], 16))
print("Machine ids handed out in the seeds:", len(ms), "distinct", len(set(ms)), "range", hex(min(ms)), "to", hex(max(ms)))
rows = [json.loads(json.dumps(x)) for x in []]
if (d / "live.json").exists():
    lv = json.load(open(d / "live.json"))
    print()
    print("Live part:")
    for r in lv["rows"]:
        print(" ", "PASS" if r["ok"] else "FAIL", r["name"], r["detail"])
    for m, j in lv["joiners"].items():
        print(f"  {m}: exit {j['rc']} stdout {j['stdout'].strip()!r} stderr {j['stderr'].strip()[:200]!r}")
    for m, p in lv["packets_from_joiners"].items():
        print(f"  packets of application data from {m} to the controllers (ms after process start, controller, payload bytes):",
              [(x["ms_after_start"], x["controller"], x["bytes"]) for x in p])
