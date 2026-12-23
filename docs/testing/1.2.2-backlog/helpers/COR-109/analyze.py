#!/usr/bin/env python3
"""COR-109 reading aid, not a check: where the receipts that are late or doubled come from.

    analyze.py OUTDIR

Per seed: the receipts later than 5 s after the commit, split into those that waited for an earlier event of the same webhook
(the previous receipt of the seed's path arrived after this event was committed: a queue) and those that did not (the sender
was free when the event was committed); the peak number of matching events committed in one second; the gap between two
receipts minus the receiver's pause (what the daemon needs per event); the ids received twice, with both receipts; the
load average at the start of the seed. Writes analysis.json.
"""
import collections
import gzip
import json
import re
import sys
from pathlib import Path

OUT = Path(sys.argv[1])


def read(name):
    for p in (OUT / name, OUT / (name + ".gz")):
        if p.exists():
            return (gzip.open(p, "rt", encoding="utf-8") if p.suffix == ".gz" else open(p, encoding="utf-8")).read()
    raise FileNotFoundError(name)


SEEDS = json.loads(read("seeds.json"))["seeds"]
rx = [json.loads(x) for x in read("rx.jsonl").splitlines() if x.strip()]
load = {}
for line in read("uptime.txt").splitlines():
    m = re.match(r"seed (\d+) start: .*load average: ([\d.]+), ([\d.]+), ([\d.]+)", line)
    if m:
        load[int(m.group(1))] = [float(m.group(2)), float(m.group(3)), float(m.group(4))]
res = {}
for seed in SEEDS:
    rd = json.loads(read(f"round-{seed:02d}.json"))
    types = rd["plan"]["events"]
    ev = {e["id"]: e for e in rd["events"]}
    rows = sorted((r for r in rx if r["path"] == f"/s{seed:02d}"), key=lambda r: r["n"])
    lat, prev_in = [], None
    for r in rows:
        b = json.loads(r["body"])
        e = ev[b["id"]]
        queued = prev_in is not None and prev_in > e["timestamp"]
        lat.append({"id": b["id"], "type": e["type"], "ms": r["t_in_ns"] / 1e6 - e["timestamp"], "queued": queued})
        prev_in = r["t_in_ns"] / 1e6
    gaps = sorted((b["t_in_ns"] - a["t_in_ns"]) / 1e6 - a["delay_ms"] for a, b in zip(rows, rows[1:]))
    ts = sorted(e["timestamp"] for e in ev.values() if e["type"] in types)
    peak, j = 0, 0
    for i in range(len(ts)):
        while ts[i] - ts[j] > 1000:
            j += 1
        peak = max(peak, i - j + 1)
    over = [x for x in lat if x["ms"] > 5000]
    idle = [x["ms"] for x in lat if not x["queued"]]
    queued = [x["ms"] for x in lat if x["queued"]]
    ids = [x["id"] for x in lat]
    dups = {}
    for i, c in collections.Counter(ids).items():
        if c > 1:
            dups[i] = [{"n": r["n"], "ms_after_commit": round(r["t_in_ns"] / 1e6 - ev[i]["timestamp"], 1),
                        "answered_in_ms": round((r["t_out_ns"] - r["t_in_ns"]) / 1e6, 1)}
                       for r in rows if json.loads(r["body"])["id"] == i]
    res[seed] = {"load_at_start": load.get(seed), "matching": len(rows), "over_5s": len(over), "over_5s_queued": sum(1 for x in over if x["queued"]),
                 "max_ms": round(max(x["ms"] for x in lat), 1), "max_ms_when_sender_free": round(max(idle), 1) if idle else None,
                 "max_ms_when_queued": round(max(queued), 1) if queued else None, "receipts_when_sender_free": len(idle),
                 "peak_matching_per_s": peak, "daemon_ms_per_event_median": round(gaps[len(gaps) // 2], 1),
                 "daemon_ms_per_event_p90": round(gaps[int(len(gaps) * 0.9)], 1), "duplicates": dups,
                 "events_per_s_committed_over_span": round(len(ts) / max((ts[-1] - ts[0]) / 1000, 1), 2)}
all_lat, all_gaps = [], []
for seed in SEEDS:
    ev = {e["id"]: e for e in json.loads(read(f"round-{seed:02d}.json"))["events"]}
    rows = sorted((r for r in rx if r["path"] == f"/s{seed:02d}"), key=lambda r: r["n"])
    all_lat += [r["t_in_ns"] / 1e6 - ev[json.loads(r["body"])["id"]]["timestamp"] for r in rows]
    all_gaps += [(b["t_in_ns"] - a["t_in_ns"]) / 1e6 - a["delay_ms"] for a, b in zip(rows, rows[1:])]
all_lat.sort()
all_gaps.sort()
q = lambda xs, p: round(xs[min(len(xs) - 1, int(len(xs) * p))], 1)  # noqa: E731
res["overall"] = {"receipts": len(all_lat), "latency_ms": {"median": q(all_lat, 0.5), "p90": q(all_lat, 0.9), "p99": q(all_lat, 0.99), "max": q(all_lat, 1.0)},
                  "over_5s": sum(1 for x in all_lat if x > 5000), "seeds_with_over_5s": sum(1 for v in res.values() if isinstance(v, dict) and v.get("over_5s")),
                  "daemon_ms_per_event": {"median": q(all_gaps, 0.5), "p90": q(all_gaps, 0.9), "p99": q(all_gaps, 0.99)}}
(OUT / "analysis.json").write_text(json.dumps({str(k): v for k, v in res.items()}, indent=1, sort_keys=True))
print("overall", res["overall"])
for s, v in res.items():
    if s == "overall":
        continue
    print(f"seed {s:2d} load={v['load_at_start']} matching={v['matching']} over5s={v['over_5s']} (queued {v['over_5s_queued']}) max={v['max_ms']} ms "
          f"max_sender_free={v['max_ms_when_sender_free']} ms max_queued={v['max_ms_when_queued']} ms peak/s={v['peak_matching_per_s']} "
          f"daemon per event median={v['daemon_ms_per_event_median']} p90={v['daemon_ms_per_event_p90']} ms dups={list(v['duplicates'])}")
