#!/usr/bin/env python3
"""COR-034: three idle machines (``fleet.sh up`` with FLEET_SIZE=3) become one healthy cluster of three controllers:
``nca init`` on m1, m2 and m3 join as controllers, wait for three active machines and three voters.
The admin key is written to ``$LIVE_WORK/api_key`` (mode 0600) and is never printed. Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402


def say(*a):
    print(time_now(), *a, flush=True)


def time_now():
    import time
    return time.strftime("%H:%M:%S")


key = R.init_cluster("m1", R.P, "src")
with open(os.path.join(R.WORK, "api_key"), "w") as f:
    os.fchmod(f.fileno(), 0o600)
    f.write(key)
api = R.Api(R.ip("m1"), key)
for m in ("m2", "m3"):
    rc, body, took = R.join(m, "m1", "controller")
    say(f"{m} joined as a controller: exit {rc}, {took:.1f} s")
    if rc:
        sys.exit(f"join of {m} failed: {str(body)[:200]}")
ok = R.wait_until("3 active machines", lambda: R.machines_active(api, 3), 180, 3, say)
say("three active machines:", bool(ok))
voters = lambda: (lambda cs: len(cs["voter_ids"]) == 3 and cs["voter_ids"])(R.nca("m1", "cluster", "status")[1])  # noqa: E731
v = R.wait_until("3 voters", voters, 240, 3, say)
say("three voters:", v)
rc, st = R.nca("m1", "cluster", "status")
say("cluster status: leader", st.get("leader_id") if isinstance(st, dict) else st, "voters", st.get("voter_ids") if isinstance(st, dict) else "")
sys.exit(0 if ok and v else 1)
