#!/usr/bin/env python3
"""Written after the counted runs, judges nothing: for a seed and voter, the longest request of the `apps.pods` sampler.

    held.py SEEDS_TAR_GZ SEED:VOTER...

A sample carries the time its request was sent. The next one is sent 0.3 s after the answer came, so the answer of
the longest request came about 0.3 s before the next sample's time. Times are seconds after the seed's deploy.
"""
import json
import sys
import tarfile

tar = tarfile.open(sys.argv[1])
for arg in sys.argv[2:]:
    n, v = arg.split(":")
    d = json.load(tar.extractfile(f"seed-{int(n):02d}.json"))
    p, s = d["phases"], d["samples"][v]
    t0 = p["ready"]["t0"]
    i = max(range(len(s) - 1), key=lambda i: s[i + 1][0] - s[i][0])
    print(f"seed {n} {v}: sent {s[i][0] - t0:.2f}, answered about {s[i + 1][0] - 0.3 - t0:.2f}, answer {[(x[2], x[3]) for x in s[i][1]]}; "
          f"kill {p['failed']['kill']['t'] - t0:.2f}, ready again {p['failed']['t_done'] - t0:.2f}, remove {p['stopped']['t0'] - t0:.2f}")
