#!/usr/bin/env python3
"""CON-001: from five idle machines (``fleet.sh up``) make a cluster of 3 controllers (m1 init, m2 and m3 join) and leave m4 and
m5 idle for the live part. The admin key is written to ``$LIVE_WORK/api_key`` (mode 0600) and never printed."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import restore_lib as R  # noqa: E402

key = R.init_cluster("m1", os.environ["LIVE_PREFIX"], tag="src")
with open(os.path.join(R.WORK, "api_key"), "w") as f:
    os.fchmod(f.fileno(), 0o600)
    f.write(key)
for m in ("m2", "m3"):
    t = time.time()
    rc, body, took = R.join(m, "m1", role="controller")
    print(f"join {m} as controller: rc={rc} took={took:.1f}s", flush=True)
    if rc:
        sys.exit(f"join of {m} failed: {str(body)[:200]}")


def ready():
    rc, st = R.nca("m1", "cluster", "status")
    if rc or not isinstance(st, dict):
        return False
    ms = R.nca("m1", "machines")[1]["items"]
    return len(st["voter_ids"]) == 3 and st["quorum_available"] and len(ms) == 3 and all(m["state"] == "active" for m in ms)


if not R.wait_until("3 voters and 3 active machines", ready, 180, every=3, log=print):
    sys.exit("the cluster did not settle")
rc, st = R.nca("m1", "cluster", "status")
print("cluster ready: voters", st["voter_ids"], "leader", st["leader_id"], "machines", st["machine_count"], flush=True)
