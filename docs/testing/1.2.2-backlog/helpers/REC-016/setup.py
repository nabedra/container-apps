#!/usr/bin/env python3
"""REC-016 setup on the five-machine cluster made by up.sh (m1 m2 m3 voters, m4 m5 members).

Machine m4 (id 0000000000000004) is the machine under test, called M. This script

  1. labels M `rec016=target`,
  2. deploys two apps that both `requires={"rec016": "target"}`, so both pods live on M and come back to it:
       stateful   scale 1, a `local` volume at /data (a persistent volume of the machine), busybox httpd
       stateless  scale 1, no volume, busybox httpd
  3. installs on M four small units that survive the restart of the machine container (see UNITS in common.py):
       rec016-cut      applies the voter cut at boot, before docker and the daemon, when the flag file exists
       rec016-sampler  writes the container list of M's own docker every second
       rec016-events   writes M's docker events
  4. puts a counting rule (`-s <M> -m comment`, no target) in INPUT on each voter, to count what M sends them.

Run on the WSL host with LIVE_PREFIX and LIVE_SUBNET_PREFIX set. Standard library plus the SDK of this clone.
"""
import json
import sys
import time

import common
from common import live, lib, M, VOTERS, SF, SL, mid
from nabedra_container_apps import App, Volume

CMD_SF = ["sh", "-c", "echo started >> /data/boots; exec httpd -f -p 8080 -h /etc"]
CMD_SL = ["httpd", "-f", "-p", "8080", "-h", "/etc"]
REQ = {"rec016": "target"}


def apps():
    img = f"{live.SUBNET}.29:5000/live/busybox:stable"
    return [
        App(SF, image=img, port=8080, scale=1, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s",
            command=CMD_SF, volumes={"/data": Volume("data", type="local", size="64Mi")}, requires=REQ),
        App(SL, image=img, port=8080, scale=1, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s",
            command=CMD_SL, requires=REQ),
    ]


def main():
    lib.log("SETUP", {"machine_under_test": M, "id": mid(M)})
    r = common.nca("m1", "machine", "label", mid(M), "rec016=target")
    lib.log("LABEL", {"rc": r["rc"], "err": r["err"][:200]})
    if r["rc"]:
        return 1
    c = common.sdk()
    t = time.time()
    c.deploy(*apps()).wait_ready(timeout="300s")
    lib.log("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": lib.loadavg()})
    common.install_units()
    common.install_counters()
    snap = common.state(c)
    lib.log("STATE", snap)
    ok = common.ready_on_m(snap)
    lib.log("READY_ON_M", {"ok": ok})
    cfg = [json.loads(live.mx(m, "cat", "/etc/nca/config.json"))["reschedule_delay"] for m in common.ALL]
    lib.log("RESCHEDULE_DELAY", cfg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
