#!/usr/bin/env python3
"""PYFT-007, diagnostic of P3 (not a criterion of the record): does a controller that was paused for about 45 s come back as ``active``?

In the reported run, ``all machines active`` was still false 120 s after the ``docker unpause`` of m4. This pauses a controller (not the
leader) of a 4-machine cluster (``~/nca123/bin/live prepare && live enroll``: controllers m1, m2, m4, worker m3) for 45 s, unpauses it and
prints the machine states every 5 s for 180 s. Prints no key.

Usage: LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 resume_check.py
"""
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import restore_lib as R  # noqa: E402

key = open(os.path.join(R.WORK, "api_key")).read().strip()
api = R.Api(R.ip("m1"), key)
by_address = {m["address"].rsplit(":", 1)[0]: m["id"] for m in api.items("/v3/machines")}
names = {v: k for k, v in ((f"m{n}", by_address.get(R.ip(f"m{n}"))) for n in (1, 2, 3, 4))}
status = api.get("/v3/cluster/status")
print("leader", names.get(status.get("leader_id")), flush=True)


def states(label):
    items = api.items("/v3/machines")
    text = " ".join(f"{names.get(m['id'], m['id'])}={m['state']}/{m.get('raft_role')}" for m in sorted(items, key=lambda m: m["id"]))
    print(f"{label:>7} {text}", flush=True)


start = time.monotonic()
states("before")
subprocess.run(["docker", "pause", R.ctr("m4")], check=True, capture_output=True)
while time.monotonic() - start < 45:
    time.sleep(5)
    states(f"p{time.monotonic() - start:4.0f}")
subprocess.run(["docker", "unpause", R.ctr("m4")], check=True, capture_output=True)
t0 = time.monotonic()
print("unpaused", flush=True)
while time.monotonic() - t0 < 180:
    time.sleep(5)
    states(f"u{time.monotonic() - t0:4.0f}")
