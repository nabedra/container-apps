#!/usr/bin/env python3
"""COR-109 record of each seed beside its receipts: did the leader or its lease change, and what was the host's load.

    stall.py OUTDIR      needs seeds.json, timeline.jsonl, load.txt, journal-m1|m2|m4.txt(.gz), rx.jsonl, round-NN.json

A seed's window runs from its `seed start` to its `seed done` in timeline.jsonl. Counted in the three controllers' journals
inside the window: a node became leader; a leader's term ended; an election was triggered; `no quorum confirmed` (the lease ran
out for a request); `a quorum acknowledges this leader again` (the lease ran out and came back); a heartbeat that was not
sent. "changed" is yes when any of the first five is above 0, or the three controllers do not all name the same leader at the
start and at the end. Heartbeats alone are listed and do not make it yes. Writes stall.json; prints one line per seed. It judges
nothing: a receipt later than 5 s is a miss whatever this says.
"""
import collections
import datetime as dt
import gzip
import json
import re
import sys
from pathlib import Path

OUT = Path(sys.argv[1])
KINDS = {"became_leader": "became leader; starting leader tasks", "term_ended": "leader term ended",
         "election": "triggering election", "no_quorum": "no quorum confirmed",
         "quorum_again": "a quorum acknowledges this leader again", "heartbeat_failed": "failed to send a heartbeat"}


def read(name):
    for p in (OUT / name, OUT / (name + ".gz")):
        if p.exists():
            return (gzip.open(p, "rt", encoding="utf-8") if p.suffix == ".gz" else open(p, encoding="utf-8")).read()
    raise FileNotFoundError(name)


journal = []
for m in ("m1", "m2", "m4"):
    for x in read(f"journal-{m}.txt").splitlines():
        t = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)", x)
        if t:
            journal.append((dt.datetime.fromisoformat(t.group(1)).replace(tzinfo=dt.timezone.utc).timestamp() * 1e9, m, x))
load = [(int(a), float(b)) for a, b in (x.split() for x in read("load.txt").splitlines() if len(x.split()) == 2)]
timeline = [json.loads(x) for x in read("timeline.jsonl").splitlines() if x.strip()]
rx = [json.loads(x) for x in read("rx.jsonl").splitlines() if x.strip()]
res = {}
for seed in json.loads(read("seeds.json"))["seeds"]:
    start = next(r for r in timeline if r["event"] == "seed start" and r["seed"] == seed)
    done = next(r for r in timeline if r["event"] == "seed done" and r["seed"] == seed)
    lines = [(m, x) for t, m, x in journal if start["ns"] <= t <= done["ns"]]
    n = {k: sum(1 for _, x in lines if v in x) for k, v in KINDS.items()}
    views = list(start["leaders"].values()) + list(done["leaders"].values())
    changed = any(n[k] for k in ("became_leader", "term_ended", "election", "no_quorum", "quorum_again")) or len(set(views)) != 1 or views[0] is None
    samples = [v for t, v in load if start["ns"] <= t <= done["ns"]]
    ev = {e["id"]: e for e in json.loads(read(f"round-{seed:02d}.json"))["events"]}
    rows = [r for r in rx if r["path"] == f"/s{seed:02d}"]
    ids = collections.Counter(json.loads(r["body"])["id"] for r in rows)
    lat = [r["t_in_ns"] / 1e6 - ev[json.loads(r["body"])["id"]]["timestamp"] for r in rows]
    res[seed] = {"leader_start": start["leaders"], "leader_end": done["leaders"], **n, "leader_or_lease_changed": changed,
                 "load_start": float(re.search(r"load average: ([\d.]+)", start["uptime"]).group(1)),
                 "load_end": float(re.search(r"load average: ([\d.]+)", done["uptime"]).group(1)),
                 "load_max": max(samples, default=None), "seconds": done["seconds"], "receipts": len(rows),
                 "over_5s": sum(1 for x in lat if x > 5000), "max_ms": round(max(lat, default=0), 1),
                 "twice": sum(c - 1 for c in ids.values())}
(OUT / "stall.json").write_text(json.dumps({str(k): v for k, v in res.items()}, indent=1, sort_keys=True))
for s, v in res.items():
    print(f"STALL seed {s:2d} changed={'yes' if v['leader_or_lease_changed'] else 'no'} leader={sorted(set(map(str, v['leader_start'].values())))}->"
          f"{sorted(set(map(str, v['leader_end'].values())))} became_leader={v['became_leader']} term_ended={v['term_ended']} election={v['election']} "
          f"no_quorum={v['no_quorum']} quorum_again={v['quorum_again']} heartbeat_failed={v['heartbeat_failed']} "
          f"load={v['load_start']}/{v['load_end']} max={v['load_max']} seconds={v['seconds']} receipts={v['receipts']} over5s={v['over_5s']} "
          f"max_ms={v['max_ms']} twice={v['twice']}")
