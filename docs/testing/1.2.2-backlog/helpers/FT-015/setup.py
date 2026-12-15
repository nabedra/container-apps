#!/usr/bin/env python3
"""FT-015 setup: two apps on the five-machine cluster made by up.sh.

  svc     25 pods, busybox httpd on 8080: the watched set (5 per machine if the scheduler spreads evenly)
  victim   5 pods, the same: the app whose scale a stuck leader is asked to set to 0 (kept out of the watched set)

Prints the placement and checks every worker has at least 3 ready pods. Run on the WSL host with LIVE_PREFIX and
LIVE_SUBNET_PREFIX set. Standard library plus the SDK of this clone.
"""
import collections
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
import lib  # noqa: E402
import live  # noqa: E402
from nabedra_container_apps import App  # noqa: E402

CMD = ["httpd", "-f", "-p", "8080", "-h", "/etc"]


def app(name, scale):
    return App(name, image=f"{live.SUBNET}.29:5000/live/busybox:stable", port=8080, scale=scale,
               reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s", command=CMD)


def main():
    c = lib.cluster("m1")
    t = time.time()
    c.deploy(app("svc", 25), app("victim", 5)).wait_ready(timeout="300s")
    lib.log("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": lib.loadavg()})
    ok = True
    for name in ("svc", "victim"):
        pods = c.apps.pods(name)
        per = collections.Counter(p.machine_id for p in pods if p.ready)
        lib.log("PLACEMENT", {"app": name, "ready_per_machine": dict(sorted(per.items())), "total": len(pods)})
    allp = [p for n in ("svc", "victim") for p in c.apps.pods(n)]
    per = collections.Counter(p.machine_id for p in allp if p.ready)
    for m in ("0000000000000004", "0000000000000005"):
        ok &= per[m] >= 3
    lib.log("WORKERS_HAVE_3_READY", {"ok": ok, "per_machine": dict(sorted(per.items()))})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
