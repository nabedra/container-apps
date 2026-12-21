#!/usr/bin/env python3
"""Numbers for the note from the files a run leaves: python3 summarize.py ASSET_DIR [ASSET_DIR ...]"""
import collections
import json
import statistics
import sys
from pathlib import Path

for d in map(Path, sys.argv[1:]):
    print(f"== {d}")
    calls = d / "calls.tsv"
    if calls.exists():
        rows = [line.rstrip("\n").split("\t") for line in calls.read_text().splitlines()[1:]]
        by = collections.defaultdict(list)
        for r in rows:
            by[r[0]].append(r)
        for block, rs in by.items():
            ms = [float(r[10]) for r in rs]
            print(f"calls {block}: {len(rs)}; actions {dict(collections.Counter(r[5] for r in rs))}; raw actions {dict(collections.Counter(r[9] for r in rs))}; "
                  f"revisions {sorted({int(r[7]) for r in rs})}; raw revisions {sorted({int(r[8]) for r in rs})}; controllers {dict(collections.Counter(r[4] for r in rs))}; "
                  f"kinds {dict(collections.Counter(r[2] for r in rs))}; ms median {statistics.median(ms):.0f} max {max(ms):.0f}")
    seeds = d / "seeds.jsonl"
    if seeds.exists() and seeds.stat().st_size:
        rows = [json.loads(line) for line in seeds.read_text().splitlines()]
        for part in ("2", "3"):
            rs = [r for r in rows if r["part"] == part]
            if not rs:
                continue
            windows = [min(r["end_offset_ms"]) - max(r["start_offset_ms"]) for r in rs]
            span = [max(r["start_offset_ms"]) for r in rs]
            print(f"part {part}: {len(rs)} seeds; overlap in {sum(r['overlap'] for r in rs)}; common window ms min {min(windows):.1f} median {statistics.median(windows):.1f}; "
                  f"start spread ms max {max(span):.2f}; created {sum(r['actions'].get('created', 0) for r in rs)}, unchanged {sum(r['actions'].get('unchanged', 0) for r in rs)}; "
                  f"revisions one per seed: {all(len(r['revs']) == 1 and r['revs'] == r['raw_revs'] for r in rs)}; "
                  f"controllers per seed min {min(min(collections.Counter(r['assign']).values()) for r in rs)}; docker {dict(sum((collections.Counter(r['docker']) for r in rs), collections.Counter()))}; "
                  f"events {dict(sum((collections.Counter(r['events']) for r in rs), collections.Counter()))}")
