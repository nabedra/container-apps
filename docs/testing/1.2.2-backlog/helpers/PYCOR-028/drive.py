#!/usr/bin/env python3
"""PYCOR-028 live step: register the webhook and cause events of several types.

Runs in the client container. Argv: signing key value, receiver URL. Prints one line per step.
Types caused: app.created, app.updated, app.ready, app.degraded, app.stopped, app.deleted, pod.scheduled,
pod.started, pod.ready, pod.failed, pod.draining, pod.stopped, run.started, run.succeeded, run.failed
(whatever the daemon emits for these actions; the receiver and the watch log show which).
"""

import os
import sys
import time

from nabedra_container_apps import App, Cluster, Job, Secret, Webhook

KEY, URL = sys.argv[1], sys.argv[2]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]


def step(text):
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


with Cluster.from_env() as cluster:
    cluster.secrets.set("pycor028-key", KEY)
    cluster.deploy(Webhook("pycor028", url=URL, events=["app.*", "pod.*", "run.*"], secret=Secret("pycor028-key")))
    step("webhook registered")
    check = cluster.webhooks.test("pycor028")
    step(f"webhooks.test ok={check.ok}")

    sleeper = ["sh", "-c", "sleep 3600"]
    d = cluster.deploy(App("p28web", image=IMAGE, port=None, command=sleeper, scale=1))
    d.wait_ready(timeout="3m")
    step("p28web ready (app.created, pod.*, app.ready)")
    d = cluster.deploy(App("p28web", image=IMAGE, port=None, command=sleeper, scale=2))
    d.wait_ready(timeout="3m")
    step("p28web scale 2 (app.updated)")
    d = cluster.deploy(App("p28web", image=IMAGE, port=None, command=["sh", "-c", "sleep 3601"], scale=2))
    d.wait_ready(timeout="3m")
    step("p28web new command (rollout: pod.draining, pod.stopped)")

    job = Job("p28job", image=IMAGE, command=["sh", "-c", "echo p28"])
    bad = Job("p28bad", image=IMAGE, command=["sh", "-c", "exit 3"], retries=0)
    cluster.deploy(job, bad)
    for job_id in ("p28job", "p28bad"):
        run = cluster.jobs.run(job_id)
        result = cluster.jobs.runs.wait(run.id, timeout="3m")
        step(f"{job_id} run {run.id}: {result.state}")

    cluster.deploy(App("p28crash", image=IMAGE, port=None, command=["sh", "-c", "sleep 2; exit 3"], scale=1))
    time.sleep(25)
    step("p28crash ran and exited (pod.failed, app.degraded)")
    cluster.apps.remove("p28crash")
    cluster.apps.stop("p28web")
    time.sleep(8)
    step("p28web stopped (app.stopped)")
    cluster.apps.start("p28web")
    time.sleep(12)
    cluster.apps.remove("p28web")
    step("p28web removed (app.deleted)")
    time.sleep(5)
    for delivery in cluster.webhooks.deliveries("pycor028", limit=500)[::-1]:
        print("delivery", delivery, flush=True)
step("driver done")
