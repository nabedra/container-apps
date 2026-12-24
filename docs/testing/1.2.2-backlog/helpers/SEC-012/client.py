#!/usr/bin/env python3
"""SEC-012 on a live cluster, client side (runs in the client container: `python3 - <stage> [args] < client.py`).

Stages:
  prep <machine-id>   label the leader's machine `pool=bomb`; deploy two web apps, `grow` (scale 1), a manual
                      job `jm` and an event job `je` (on app.ready); wait until they are ready
  runjobs             run `jm` once and fire `je` by deploying a throwaway app; print the runs
  bomb                deploy `bomb` (a fork bomb that stays in its container) pinned to the labelled machine
  grow                redeploy `grow` from scale 1 to scale 2 (both pods on the labelled machine) and time it
  move <machine-id>   `pool=bomb` only on that machine; remove the apps and deploy them again there
  shrink              redeploy `grow` at scale 1
  remove-bomb         remove the app `bomb`
Output lines start with CHECK / INFO and hold JSON.
"""
import json
import os
import sys
import time

from nabedra_container_apps import App, Cluster, Job
from nabedra_container_apps.errors import ContainerAppsError

IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
REQ = {"pool": "bomb"}
WEB_FILES = {"/www/index.html": "ok\n"}
WEB_CMD = ["httpd", "-f", "-p", "8080", "-h", "/www"]
KW = dict(image=IMAGE, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def info(tag, **data):
    print(f"{tag} " + json.dumps(data, sort_keys=True), flush=True)


def web(name, scale=1):
    return App(name, port=8080, scale=scale, command=WEB_CMD, files=WEB_FILES, requires=REQ, **KW)


def pods(cluster, app):
    return [{"id": p.id, "slot": p.slot, "machine": p.machine_id, "state": str(p.state), "ready": p.ready}
            for p in cluster.apps.pods(app)]


def prep(cluster, machine_id):
    cluster.machines.label(machine_id, {"pool": "bomb"})
    jm = Job("jm", command=["sh", "-c", "echo manual run; sleep 150"], **KW)
    je = Job("je", on=["app.ready"], command=["sh", "-c", "echo event run $NCA_EVENT; sleep 150"], **KW)
    jc = Job("jc", schedule="* * * * *", command=["sh", "-c", "echo cron run; sleep 1800"], **KW)
    d = cluster.deploy(web("web-a"), web("web-b"), web("grow"), jm, je, jc)
    d.wait_ready(timeout="150s")
    # The scheduled run starts at the next full minute and stays alive for the whole bomb.
    deadline = time.monotonic() + 150
    while not any(getattr(r, "job_id", None) == "jc" and str(r.state) == "running" for r in cluster.jobs.runs.list()):
        if time.monotonic() > deadline:
            raise SystemExit("no scheduled run of jc is running")
        time.sleep(3)
    info("INFO", scheduled_run_of="jc")
    for a in ("web-a", "web-b", "grow"):
        info("INFO", app=a, pods=pods(cluster, a))


def runjobs(cluster):
    run = cluster.jobs.run("jm")
    info("INFO", manual_run=run.id)
    d = cluster.deploy(App("trig", port=None, command=["sleep", "3600"], **KW))
    d.wait_ready(timeout="100s")
    time.sleep(10)
    for r in cluster.jobs.runs.list():
        info("INFO", run=r.id, state=str(r.state), job=getattr(r, "job_id", None))


def bomb(cluster):
    # bomb.c, in an image built FROM the fixture busybox: no file, no socket, children only sleep.
    image = IMAGE.rsplit("/", 1)[0] + "/bomb:1"
    app = App("bomb", image=image, port=None, command=["/bomb"], requires=REQ, reserved_cpu=0.25, max_cpu=0.5,
              reserved_memory="64Mi", max_memory="1Gi", stop_timeout="1s")
    t0 = time.monotonic()
    cluster.deploy(app).wait_ready(timeout="100s")
    info("INFO", bomb_ready_after_s=round(time.monotonic() - t0, 2), pods=pods(cluster, "bomb"))


def grow(cluster):
    t0 = time.monotonic()
    d = cluster.deploy(web("grow", scale=2))
    t_sub = time.monotonic() - t0
    ok = True
    try:
        d.wait_ready(timeout="120s")
    except ContainerAppsError as e:
        ok = False
        info("INFO", error=f"{type(e).__name__}: {str(e)[:200]}")
    dt = time.monotonic() - t0
    info("CHECK", check="grow from scale 1 to 2 completes", ok=ok and dt <= 60, seconds=round(dt, 2),
         submitted_after_s=round(t_sub, 2), pods=pods(cluster, "grow"))


def move(cluster, machine_id):
    for m in cluster.machines.list():
        cluster.machines.label(m.id, {"pool": "bomb" if m.id == machine_id else None})
    for a in ("web-a", "web-b", "grow", "trig"):
        try:
            cluster.apps.remove(a)
        except ContainerAppsError:
            pass
    time.sleep(8)
    cluster.deploy(web("web-a"), web("web-b"), web("grow")).wait_ready(timeout="120s")
    for a in ("web-a", "web-b", "grow"):
        info("INFO", app=a, pods=pods(cluster, a))


def shrink(cluster):
    cluster.deploy(web("grow", scale=1)).wait_ready(timeout="100s")
    info("INFO", grow_pods=pods(cluster, "grow"))


def remove_bomb(cluster):
    cluster.apps.remove("bomb")
    info("INFO", removed="bomb")


def main():
    stage = sys.argv[1]
    with Cluster.from_env() as cluster:
        if stage == "prep":
            prep(cluster, sys.argv[2])
        elif stage == "move":
            move(cluster, sys.argv[2])
        else:
            {"runjobs": runjobs, "bomb": bomb, "grow": grow, "shrink": shrink, "remove-bomb": remove_bomb}[stage](cluster)


main()
