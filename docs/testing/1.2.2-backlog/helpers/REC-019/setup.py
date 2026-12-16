#!/usr/bin/env python3
"""REC-019 setup, run once on a fresh three-machine cluster (up.sh): two apps with one route each, three pods each.

  ra   route a.rec019.test (plain HTTP), 3 pods, every pod answers ``route-a slot=N``
  rb   route b.rec019.test (plain HTTP), 3 pods, every pod answers ``route-b slot=N``

The body names the route, so a 2xx from the wrong route's backend cannot be taken for the right one, and the pod's
slot says which backend answered (slot 0, 1, 2 run on m1, m2, m3). Writes OUT/setup.json: placement of every pod (machine, state, ready, address),
what ``Machine.ingress`` says for each machine, and the installed ``machine_reconcile_interval``.
Usage: [FRESH=1] [PLACE=m2,m3] setup.py OUT_DIR
  FRESH=1   remove ra and rb first, so the scheduler places the new pods from scratch (the spread is then one pod per machine)
  PLACE=m2,m3   label those machines ``rec019=pods`` and give both apps ``requires={"rec019": "pods"}`` and scale 2: every pod
                runs on one of the named machines and none on m1
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
import lib  # noqa: E402
from lib import live  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
DOMAINS = {"a": "a.rec019.test", "b": "b.rec019.test"}


def cmd(letter):
    return ["sh", "-c", f"mkdir -p /www; echo \"route-{letter} slot=$NCA_SLOT\" > /www/index.html; httpd -f -p 8080 -h /www & wait $!"]


PLACE = [m for m in os.environ.get("PLACE", "").split(",") if m]


def apps():
    from nabedra_container_apps import App, Route
    kw = {"requires": {"rec019": "pods"}} if PLACE else {}
    return [App(f"r{x}", image=IMG, port=8080, health="/", scale=len(PLACE) or 3, command=cmd(x), reserved_cpu=0.1, reserved_memory="32Mi",
                stop_timeout="3s", routes=[Route(DOMAINS[x], https=False)], **kw) for x in "ab"]


def main():
    c = lib.cluster("m1")
    if os.environ.get("FRESH"):
        # Start from no apps, so the scheduler spreads the pods of a new deployment (one per machine).
        for app in ("ra", "rb"):
            try:
                c.apps.remove(app)
            except Exception as e:  # not there
                lib.log("REMOVE", {"app": app, "error": str(e)[:200]})
        live.wait_until("ra and rb gone", lambda: not [a for a in c.apps.list() if a.id in ("ra", "rb")], 120, every=2)
        time.sleep(5)
    for m in PLACE:
        live.mx("m1", "nca", "machine", "label", "%016d" % int(m[1:]), "rec019=pods")
    c.deploy(*apps()).wait_ready(timeout="240s")
    time.sleep(10)
    pods = {}
    for app in ("ra", "rb"):
        for p in c.apps.pods(app):
            pods[f"{app}/{p.slot}"] = {"machine": "m" + p.machine_id[-1], "state": str(p.state), "ready": p.ready, "addresses": list(p.addresses)}
    machines = live.cli("m1", "machines")
    ingress = {}
    for m in machines["items"]:
        ingress["m" + str(int(m["id"]))] = {"ingress": m.get("ingress"), "role": m.get("role"), "state": m.get("state"), "labels": m.get("labels")}
    cfg = lib.read_config("m1")
    res = {"pods": pods, "machines": ingress, "machine_reconcile_interval": cfg.get("machine_reconcile_interval"), "uptime": " ".join(lib.loadavg())}
    with open(os.path.join(OUT, "setup.json"), "w") as f:
        json.dump(res, f, indent=1, sort_keys=True)
    lib.log("SETUP", res)


main()
