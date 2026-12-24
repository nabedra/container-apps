#!/usr/bin/env python3
"""COR-109: puts the output directories of the split run together, for one judgement over all of it by check.py.

    merge.py OUTDIR DIR...     the DIRs must hold the 20 seeds once each and the live part once

round-NN and state-NN are per seed and copied; rx.jsonl, uptime.txt and timeline.jsonl are joined (every seed has a receiver
path of its own); live.json comes from the one DIR that ran it; stall.json files are joined.
"""
import gzip
import json
import sys
from pathlib import Path

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)


def read(d, name):
    for p in (d / name, d / (name + ".gz")):
        if p.exists():
            return (gzip.open(p, "rt", encoding="utf-8") if p.suffix == ".gz" else open(p, encoding="utf-8")).read()
    raise FileNotFoundError(f"{d}/{name}")


seeds, lives, joined, stall = [], 0, {"rx.jsonl": "", "uptime.txt": "", "timeline.jsonl": ""}, {}
for d in map(Path, sys.argv[2:]):
    ran = json.loads(read(d, "seeds.json"))
    seeds += ran["seeds"]
    for s in ran["seeds"]:
        for name in (f"round-{s:02d}.json", f"state-{s:02d}.json"):
            (OUT / name).write_text(read(d, name))
    if ran["live"]:
        lives += 1
        (OUT / "live.json").write_text(read(d, "live.json"))
    for name in joined:
        joined[name] += read(d, name)
    stall.update(json.loads(read(d, "stall.json")))
assert sorted(seeds) == list(range(1, 21)), sorted(seeds)
assert lives == 1, lives
for name, text in joined.items():
    (OUT / name).write_text(text)
(OUT / "stall.json").write_text(json.dumps(stall, indent=1, sort_keys=True))
(OUT / "seeds.json").write_text(json.dumps({"seeds": sorted(seeds), "live": True}))
