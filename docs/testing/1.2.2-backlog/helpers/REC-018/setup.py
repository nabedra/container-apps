#!/usr/bin/env python3
"""REC-018 setup on the four-machine cluster made by up.sh (m1 m2 m4 voters, m3 an ingress worker).

Machine m3 (id 0000000000000003) is the machine under test, called M. This script

  1. labels M `rec018=target`,
  2. deploys the apps of apps.py (web, stubborn, probe: stateless and spread; vol, keep: a local volume, pinned to M),
  3. installs on M the units of common.py (docker ps sampler, view and ingress sampler, route sampler, dns log follower,
     docker events, daemon journal, and the cut script).

Run on the WSL host with LIVE_PREFIX and LIVE_SUBNET_PREFIX set. Standard library plus the SDK of this clone.
"""
import json
import subprocess
import sys
import time

import common
from common import live, lib, M, mid
import apps as workload


PY_IMAGE = "4c2cf9917bd1"   # python:3.13.5-slim-bookworm, already in the local Docker (not built, not pulled)


def push_python():
    """Put the local python image into the cluster's fixture registry and pull it on each machine."""
    port = subprocess.run(["docker", "port", live.container("registry"), "5000/tcp"], capture_output=True, text=True, check=True).stdout.split()[0]
    ref = f"{port}/live/python:rec018"
    subprocess.run(["docker", "tag", PY_IMAGE, ref], check=True)
    subprocess.run(["docker", "push", ref], check=True, capture_output=True)
    subprocess.run(["docker", "image", "rm", ref], check=False, capture_output=True)
    for m in common.ALL:
        live.mx(m, "docker", "pull", f"{live.SUBNET}.29:5000/live/python:rec018", timeout=300)
    lib.log("PYTHON_IMAGE", {"id": subprocess.run(["docker", "image", "inspect", PY_IMAGE, "--format", "{{.Id}}"], capture_output=True, text=True).stdout.strip()})


def main():
    lib.log("SETUP", {"machine_under_test": M, "id": mid(M)})
    r = common.nca("m1", "machine", "label", mid(M), "rec018=target")
    lib.log("LABEL", {"rc": r["rc"], "err": r["err"][:200]})
    if r["rc"]:
        return 1
    push_python()
    c = common.sdk()
    t = time.time()
    c.deploy(*workload.apps(f"{live.SUBNET}.29:5000")).wait_ready(timeout="300s")
    lib.log("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": lib.loadavg()})
    common.install_units()
    snap = common.pods_state(c)
    lib.log("PODS", {a: [(p["id"], p["machine_id"][-2:], p["ready"]) for p in rows] for a, rows in snap["pods"].items()})
    cfg = {m: json.loads(live.mx(m, "cat", "/etc/nca/config.json")) for m in common.ALL}
    lib.log("CONFIG", {m: {k: v for k, v in c_.items() if k in ("reschedule_delay", "view_poll_timeout", "machine_reconcile_interval", "reconcile_interval", "stop_grace")}
                       for m, c_ in cfg.items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
