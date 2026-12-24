#!/usr/bin/env python3
"""SEC-202 diagnosis: watch the `token` table of controller m1 (rows without a run key) after a seed has ended, with no call made.

Usage (env as run.sh): token_gc_probe.py MINUTES. Every 20 s a backup of m1 is read; a row is shown by the first 8 characters of its
id, its state and the time left to its confirmation deadline. No value of any row is printed."""
import os
import sqlite3
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib202 as L  # noqa: E402
import restore_lib as R  # noqa: E402


def rows():
    name = f"sec202-probe-{uuid.uuid4().hex[:8]}.db"
    rc, out = R.nca("m1", "cluster", "backup", "--out", f"/root/{name}", timeout=120)
    local = L.WORK / name
    R.run(["docker", "cp", f"{R.ctr('m1')}:/root/{name}", str(local)])
    R.mx("m1", "rm", "-f", f"/root/{name}")
    con = sqlite3.connect(f"file:{local}?mode=ro", uri=True)
    res = {r[0][:8]: (r[1], r[2], r[3]) for r in con.execute(
        "select id, state, pending_until, scope from token where run is null")}
    con.close()
    for p in (local, str(local) + "-wal", str(local) + "-shm"):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    return res


prev = rows()
t0 = time.time()
print(f"{time.strftime('%H:%M:%S')} start: {len(prev)} rows; states {sorted({v[0] for v in prev.values()})}", flush=True)
while time.time() - t0 < float(sys.argv[1]) * 60:
    time.sleep(20)
    cur = rows()
    gone, new = sorted(set(prev) - set(cur)), sorted(set(cur) - set(prev))
    if gone or new:
        now_ms = int(time.time() * 1000)
        info = {i: (prev[i][0], prev[i][2], round((prev[i][1] - now_ms) / 1000) if prev[i][1] else None) for i in gone}
        print(f"{time.strftime('%H:%M:%S')} rows {len(prev)} -> {len(cur)}; gone {info}; new {new}", flush=True)
    prev = cur
print(f"{time.strftime('%H:%M:%S')} end: {len(prev)} rows", flush=True)
