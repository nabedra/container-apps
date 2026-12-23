#!/usr/bin/env python3
"""The laptop's load beside every count of requests: reads load.log of a run directory.

    python3 -I loads.py <results>/<name> [...]

For each client it prints the count, the failures and the lowest and highest 1-minute load seen
between its first and last request. Reads `name.gz` where a file is kept compressed.
"""
import gzip
import json
import pathlib
import sys


def text_of(path):
    if path.exists():
        return path.read_text(errors="replace")
    packed = path.with_name(path.name + ".gz")
    return gzip.decompress(packed.read_bytes()).decode(errors="replace") if packed.exists() else ""


for directory in sys.argv[1:]:
    d = pathlib.Path(directory)
    samples = []
    for line in text_of(d / "load.log").splitlines():
        p = line.split()
        if len(p) >= 9 and p[1] == "load":
            samples.append((float(p[0]), float(p[2]), int(p[6]), int(p[8])))
    print(f"######## {d.name}")
    for name in ("route", "pod", "deploy"):
        rows = [json.loads(l) for l in text_of(d / f"{name}.jsonl").splitlines() if l.startswith("{")]
        if not rows:
            print(f"  {name}: no rows")
            continue
        first, last = min(r["wall"] for r in rows), max(r["wall"] for r in rows)
        inside = [s for s in samples if first - 5 <= s[0] <= last + 5]
        ok = "deploy_ok" if name == "deploy" else "ok"
        print(f"  {name}: {len(rows)} sent, {sum(not r[ok] for r in rows)} failed; 1-minute load "
              f"{min(s[1] for s in inside):.2f} to {max(s[1] for s in inside):.2f}; "
              f"compile processes seen in {sum(s[2] > 0 for s in inside)} of {len(inside)} samples; "
              f"clusters up {min(s[3] for s in inside)} to {max(s[3] for s in inside)}")
