#!/usr/bin/env python3
"""EDGE-010 diagnosis (not part of the check): on a cluster that receives no write, which keys of ``state_meta`` change by themselves, and when.

Samples ``lib.meta_all()`` (every key of ``state_meta`` of the 3 controllers, all values are integers) every 3 s for ``--seconds``
and writes a line for every key that differs from the sample before. Usage: ``idle_meta.py --out FILE [--seconds 420]``.
"""

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lib  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--seconds", type=int, default=420)
args = ap.parse_args()
t0 = time.monotonic()
prev = lib.meta_all()
with open(args.out, "w") as f:
    f.write(f"{time.strftime('%H:%M:%S')} first sample: {len(prev['m1'])} keys on m1\n")
    f.write(f"first sample, m1: {prev['m1']}\n")
    f.flush()
    while time.monotonic() - t0 < args.seconds:
        time.sleep(3)
        cur = lib.meta_all()
        ch = lib.meta_changes(prev, cur)
        if ch:
            f.write(f"{time.strftime('%H:%M:%S')} +{time.monotonic() - t0:.0f}s changed: {ch}\n")
            f.flush()
        prev = cur
    f.write(f"{time.strftime('%H:%M:%S')} done after {args.seconds} s\n")
