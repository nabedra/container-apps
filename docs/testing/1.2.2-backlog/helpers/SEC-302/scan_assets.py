#!/usr/bin/env python3
"""SEC-302 timing part: after the run, before the cluster is removed, look for every run key and the admin key (and their segments) in the files
of the evidence folder, gunzipping the .gz files. Prints counts only.

    LIVE_PREFIX=nca-bl-sec302 LIVE_SUBNET_PREFIX=172.31.236 python3 -B scan_assets.py ASSET_DIR

The run keys are read from the receiver's own file in the client container (the one place that holds them); the admin key from the work folder.
"""
import gzip
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "shared"), HERE]
import restore_lib as R  # noqa: E402
import scan  # noqa: E402

root = sys.argv[1]
s = scan.Scanner()
raw = subprocess.run(["docker", "exec", R.CLIENT, "cat", "/tmp/sec302/out/key.jsonl"], capture_output=True, timeout=60).stdout
rows = [json.loads(l) for l in raw.decode().splitlines() if l.strip()]
for r in rows:
    s.add(f"key:runkey#{r['n']}", r["value"], "key")
s.add("key:admin", R.read_key("main"), "key")
items = size = flagged = 0
for d, _, files in os.walk(root):
    for f in sorted(files):
        p = os.path.join(d, f)
        data = gzip.open(p, "rb").read() if f.endswith(".gz") else open(p, "rb").read()
        items += 1
        size += len(data)
        hits = s.find(data)
        if hits:
            flagged += 1
            print("HIT", os.path.relpath(p, root), sorted(hits))
print(f"files {items}, bytes {size}, run keys {len(rows)}, needles {len(s.needles)}, files with a hit {flagged}")
