#!/usr/bin/env python3
"""The workloads of SEC-011: documents, deployment and waiting, over direct HTTPS (no SDK).

Six app pods (web1 x2, web2, files, veph, vloc), a cron run (``Job(schedule=...)``) and a handler run
(``Job(on=[...])``, started by redeploying web2). Every command sleeps, so the containers stay up
while they are inspected. Optional extras, each in its own deploy so that a refusal does not stop the
main run: a persistent volume with its volume responder (``infrastructure`` job).
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import api  # noqa: E402
import live  # noqa: E402

IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
SLEEP = ["sleep", "3600"]
MiB = 1 << 20


def app(id, **extra):
    return {"kind": "app", "spec": {"id": id, "image": IMAGE, "command": SLEEP, "port": None,
                                    "reserved_cpu": 0.1, "reserved_memory": 64 * MiB, **extra}}


def job(id, **extra):
    return {"kind": "job", "spec": {"id": id, "image": IMAGE, "command": SLEEP,
                                    "reserved_cpu": 0.1, "reserved_memory": 64 * MiB, **extra}}


def main_documents(web2_env=None):
    return [
        app("web1", scale=2),
        app("web2", env=web2_env or {}),
        app("files", files={"/etc/sec011/conf.txt": "hello from files\n", "/etc/sec011/second.txt": "two\n"}),
        app("veph", volumes={"/scratch": {"name": "scratch", "type": "ephemeral"}}),
        app("vloc", volumes={"/data": {"name": "data", "type": "local", "size": 256 * MiB}}),
        job("cronjob", schedule="* * * * *"),
        job("handler", on=["app.updated"]),
    ]


def deploy(resources, machine="m2"):
    status, body = api.call(machine, "POST", "/v3/deploy", {"resources": resources})
    assert status == 200, (status, body)
    return body


def pods(machine="m2"):
    """Every pod of the cluster as the API lists it, per machine."""
    out = []
    status, ms = api.call(machine, "GET", "/v3/machines")
    assert status == 200, (status, ms)
    for m in ms["items"]:
        status, ps = api.call(machine, "GET", f"/v3/machines/{m['id']}/pods")
        assert status == 200, (status, ps)
        out += [dict(p, machine=m["id"]) for p in ps["items"]]
    return out


def runs(state=None, machine="m2"):
    path = "/v3/runs" + (f"?state={state}" if state else "")
    status, body = api.call(machine, "GET", path)
    assert status == 200, (status, body)
    return body["items"]


def wait(description, predicate, timeout=240, every=3):
    live.wait_until(description, predicate, timeout, every)
