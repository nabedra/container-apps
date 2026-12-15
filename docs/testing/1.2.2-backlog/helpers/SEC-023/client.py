#!/usr/bin/env python3
"""SEC-023 on a live cluster, client side (runs in the client container, read from stdin).

    old       deploys app `old` (2 pods, port 8080, health "/", env S from secret `s`) and job `jold`
              (env S from `s`), then starts one long run of `jold`
    stall     deploys `old` and `jold` again with no reference to `s`; the new `old` never listens, so
              its rollout cannot finish and the earlier pods are not replaced
    slow      deploys app `slow` (1 pod, env S from `s`, stop_timeout 90 s, a process that ignores SIGTERM)
    fresh     deploys app `fresh` (3 pods, env S from secret `s`) and waits until it is ready
    sdk-remove NAME   cluster.secrets.remove(NAME); prints REMOVE_RETURNED the moment the call returns

No secret value is known here: the secrets are set and checked from the host.
"""
import json
import os
import sys
import time

from nabedra_container_apps import App, Cluster, Job, Secret
from nabedra_container_apps.errors import ContainerAppsError

IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
KW = dict(image=IMAGE, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
SERVE = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"


def say(tag, **data):
    print(tag + " " + json.dumps(data, sort_keys=True, default=str), flush=True)


def pods(cluster, app):
    return [{"id": p.id, "slot": p.slot, "machine": p.machine_id, "state": str(p.state), "ready": p.ready,
             "generation": p.generation} for p in cluster.apps.pods(app)]


def old(cluster):
    app = App("old", port=8080, health="/", scale=2, env={"S": Secret("s")},
              command=["sh", "-c", "printenv S | sha256sum; " + SERVE], **KW)
    job = Job("jold", env={"S": Secret("s")}, command=["sh", "-c", "printenv S | sha256sum; exec sleep 900"], **KW)
    d = cluster.deploy(app, job)
    d.wait_ready(timeout="150s")
    say("DEPLOYED", app="old", pods=pods(cluster, "old"))
    run = cluster.jobs.run("jold")
    say("JOB_RUN_STARTED", job="jold", run_id=run.id)
    for _ in range(40):
        r = cluster.jobs.runs.get(run.id)
        if str(r.state) == "running":
            break
        time.sleep(1)
    say("JOB_RUN", run_id=run.id, state=str(r.state))


def stall(cluster):
    app = App("old", port=8080, health="/", scale=2, command=["sh", "-c", "exec sleep 3600"], **KW)
    job = Job("jold", command=["sh", "-c", "exec sleep 900"], **KW)
    d = cluster.deploy(app, job)
    say("REDEPLOYED", deployment=d.id)
    for _ in range(20):
        time.sleep(2)
        st = d.status()
        if str(st.state) not in ("pending", "rolling_out"):
            break
    st = d.status()
    say("DEPLOYMENT", state=str(st.state), message=st.message)
    say("PODS", app="old", pods=pods(cluster, "old"))
    runs = cluster.jobs.runs.list("jold")
    say("JOB_RUNS", runs=[{"id": r.id, "state": str(r.state)} for r in runs])


def slow(cluster):
    # stop_timeout 90 s and a PID 1 that ignores SIGTERM: after the app is removed, the container is still
    # running, with its environment, for up to 90 s.
    app = App("slow", port=None, scale=1, env={"S": Secret("s")},
              command=["sh", "-c", "printenv S | sha256sum; exec sleep 3600"],
              **{**KW, "stop_timeout": "90s"})
    d = cluster.deploy(app)
    d.wait_ready(timeout="150s")
    say("DEPLOYED", app="slow", pods=pods(cluster, "slow"))


def fresh(cluster):
    app = App("fresh", port=None, scale=3, env={"S": Secret("s")},
              command=["sh", "-c", "printenv S | sha256sum; exec sleep 3600"], **KW)
    d = cluster.deploy(app)
    try:
        d.wait_ready(timeout="150s")
        say("DEPLOYMENT_READY", ok=True)
    except ContainerAppsError as e:
        say("DEPLOYMENT_READY", ok=False, error=f"{type(e).__name__}: {str(e)[:200]}")
    say("PODS", app="fresh", pods=pods(cluster, "fresh"))


def sdk_remove(cluster, name):
    cluster.secrets.remove(name)
    say("REMOVE_RETURNED", name=name)


def main():
    cmd = sys.argv[1]
    with Cluster.from_env() as cluster:
        if cmd == "sdk-remove":
            sdk_remove(cluster, sys.argv[2])
        else:
            {"old": old, "stall": stall, "slow": slow, "fresh": fresh}[cmd](cluster)


main()
