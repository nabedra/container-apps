#!/usr/bin/env python3
"""FT-026 setup: the app `web` on the five-machine cluster made by up.sh.

  web   scale 2, one pod on each member (m4 and m5), two routes:
          Route("web.ft026.test",   https="internal")   the proxy's own local certificate authority
          Route("plain.ft026.test", https=False)        HTTP only
        Placement is by the machine label ft026=member (set by up.sh on m4 and m5 only) and
        `requires={"ft026": "member"}`, the documented placement of docs/api/v3.md ("requires"). The scheduler spreads the
        two pods over the two members; the voters (m1 m2 m3) carry the label no pod needs.

Only "internal" and False are used: no test domain can reach a certificate authority. The pods run backend.py of COR-080
(standard library, port 8080, answers 200 with one JSON line naming the pod).

Usage: setup.py [GENERATION [SCALE]]   GENERATION (default 1) goes into the app's environment, a new value is a new pod
generation; SCALE defaults to 2. Between the phases the run puts one pod back on each member by deploying scale 0, waiting
until no pod is left, and deploying scale 2: the scheduler places two fresh pods of one app by its rule "spread an app's pods
across machines" (a rolling redeploy does not: it placed both on m4 in a trial).
Prints the placement as one JSON line. Run on the WSL host with LIVE_PREFIX and LIVE_SUBNET_PREFIX set.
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
from nabedra_container_apps import App, Route  # noqa: E402

IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
HTTPS_DOMAIN = "web.ft026.test"
HTTP_DOMAIN = "plain.ft026.test"
MEMBERS = {"0000000000000004": "m4", "0000000000000005": "m5"}


def app(generation, scale=2):
    src = open(os.path.join(HERE, "..", "COR-080", "backend.py")).read()
    return App("web", image=IMAGE, command=["python3", "-u", "-c", src], port=8080, health="/__nca_health", scale=scale,
               env={"APP_NAME": "web", "GEN": str(generation)}, requires={"ft026": "member"},
               routes=[Route(HTTPS_DOMAIN, https="internal"), Route(HTTP_DOMAIN, https=False)],
               reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s")


def placement(cluster):
    pods = cluster.apps.pods("web")
    return [{"id": p.id, "machine": MEMBERS.get(p.machine_id, p.machine_id), "ready": bool(p.ready),
             "state": str(getattr(p, "state", ""))} for p in pods]


def balanced(rows):
    ready = collections.Counter(r["machine"] for r in rows if r["ready"])
    return len(rows) == 2 and ready == collections.Counter({"m4": 1, "m5": 1})


def main():
    generation = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    scale = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    cluster = lib.cluster("m1")
    started = time.time()
    cluster.deploy(app(generation, scale)).wait_ready(timeout="300s")
    if scale == 0:
        live.wait_until("no pod of web left", lambda: not cluster.apps.pods("web"), 120, every=2)
    rows = placement(cluster)
    lib.log("SETUP", {"generation": generation, "seconds": round(time.time() - started, 1), "pods": rows,
                      "one_ready_pod_per_member": balanced(rows), "load": lib.loadavg()})
    return 0 if (balanced(rows) if scale == 2 else not rows) else 1


if __name__ == "__main__":
    sys.exit(main())
