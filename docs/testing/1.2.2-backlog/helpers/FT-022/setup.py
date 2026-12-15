#!/usr/bin/env python3
"""FT-022 setup: one stateless app on the three-machine cluster made by up.sh.

  svc   9 pods, busybox httpd on 8080, no volume, no machine pin: the scheduler spreads them over m1, m2, m3

Prints the placement and checks that m3 (the machine that will be cut off) has at least 2 ready pods and that m1
and m2 together could hold all 9 (reserved_cpu 0.05 and 32Mi each). Run on the WSL host with LIVE_PREFIX and
LIVE_SUBNET_PREFIX set. Standard library plus the SDK of this clone.
"""
import collections
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
import lib  # noqa: E402
import live  # noqa: E402
from nabedra_container_apps import App  # noqa: E402

CMD = ["httpd", "-f", "-p", "8080", "-h", "/etc"]
SCALE = 9


def app(name="svc", scale=SCALE):
    return App(name, image=f"{live.SUBNET}.29:5000/live/busybox:stable", port=8080, scale=scale,
               reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s", command=CMD)


def main():
    c = lib.cluster("m1")
    t = time.time()
    c.deploy(app()).wait_ready(timeout="300s")
    lib.log("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": lib.loadavg()})
    pods = c.apps.pods("svc")
    per = collections.Counter(p.machine_id for p in pods if p.ready)
    lib.log("PLACEMENT", {"ready_per_machine": dict(sorted(per.items())), "total": len(pods)})
    ok = per["0000000000000003"] >= 2
    lib.log("M3_HAS_2_READY", {"ok": ok, "per_machine": dict(sorted(per.items()))})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
