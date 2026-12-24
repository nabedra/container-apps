#!/usr/bin/env python3
"""Enrol a cluster of idle machines made by shared/fleet.sh, with the daemon logging at debug level.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 enroll.py A   # m1 init; m2, m4 controllers; m3, m5 workers
    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 enroll.py B   # m1 init; m2 controller; m3 worker

The admin key goes to $LIVE_WORK/key-admin (mode 0600) and is never printed. NCA_LOG=debug makes the daemon's
journal show "swim: authenticated packet accepted" and "swim: packet dropped" for every datagram it receives, which
is the product's own admission record.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

PLANS = {
    "A": [("m1", None, None), ("m2", "m1", "controller"), ("m3", "m2", "worker"), ("m4", "m2", "controller"),
          ("m5", "m4", "worker")],
    "B": [("m1", None, None), ("m2", "m1", "controller"), ("m3", "m2", "worker")],
}


def debug_logging(m):
    script = ("mkdir -p /etc/systemd/system/nca.service.d && "
              "printf '[Service]\\nEnvironment=NCA_LOG=debug\\nLogRateLimitIntervalSec=0\\n"
              "LogFilterPatterns=nabedra_container_apps::(swim|machine::authorization)\\n' > /etc/systemd/system/nca.service.d/log.conf && "
              "systemctl daemon-reload && systemctl restart nca")
    rc, _, err = R.mx(m, "sh", "-ec", script)
    if rc:
        raise SystemExit(f"debug logging on {m}: rc {rc} {err.decode()[:200]}")
    if not R.wait_until("socket " + m, lambda: R.mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0, 60):
        raise SystemExit(f"{m}: no socket after restart")


def main():
    plan = PLANS[sys.argv[1]]
    if len(sys.argv) > 2 and sys.argv[2] == "logging-only":
        for m, _, _ in plan:
            debug_logging(m)
        return
    for m, _, _ in plan:
        debug_logging(m)
    for m, peer, role in plan:
        if peer is None:
            R.init_cluster(m, R.P, tag="admin")
            print("init", m)
        else:
            rc, body, took = R.join(m, peer, role=role)
            print("join", m, "via", peer, role, "rc", rc, f"{took:.1f}s")
            if rc:
                raise SystemExit(str(body)[:200])
    n = len(plan)
    ok = R.wait_until("all active", lambda: (lambda ms: len(ms) == n and all(x["state"] == "active" for x in ms))(
        R.nca("m1", "machines")[1]["items"]), 180, every=3)
    print("active", bool(ok), "load", R.load())


if __name__ == "__main__":
    main()
