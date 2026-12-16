#!/usr/bin/env python3
"""PYCMP-005: one end-to-end script that uses every public call of the Python SDK against a live cluster.

Run by run.sh inside a venv that holds the installed wheel (python -I -B e2e.py --out FILE). Needs NCA_ENDPOINT,
NCA_API_KEY, NCA_FIXTURE_IMAGE (an image the machines can pull), PYCMP5_EXPECTED (the path of
helpers/PYCOR-012/expected.txt: the list of public calls) and PYCMP5_WORK (a scratch directory for a throw-away
certificate). The key is read from the environment, is never printed and never written to the output.

The script is written once and runs unchanged on 3.11, 3.12, 3.13 and 3.14. It prints one line per check:

    CHECK <id> PASS <token>      token = a short, deterministic word that says what was observed
    CHECK <id> FAIL <message>

A check passes when every assertion in its function held. At the end it prints the coverage of the public calls
(every row of expected.txt that is a method, classmethod or classcall is wrapped and counted) and one SUMMARY line.
The exit code is 0 only when every check of PLAN passed and every public call of the list was invoked at least once.

Calls that would damage the fixture if they succeeded (machines.drain and machines.remove) are made with the id of a
machine that does not exist; volumes.done and volumes.failed with a request id that does not exist. What the cluster
answers is recorded as the token of the check (E14, E33) and must be the same on every Python version.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import nabedra_container_apps as nca
from nabedra_container_apps import (
    App, Autoscale, Cluster, ContainerAppsError, Job, MachineScale, Metric, Price, PriceSheet, PrivateImage,
    Route, Secret, Volume, Webhook,
)
from nabedra_container_apps import errors as E
from nabedra_container_apps.aws import IAM, infra as aws_infra

ENDPOINT = os.environ["NCA_ENDPOINT"]
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
EXPECTED = Path(os.environ["PYCMP5_EXPECTED"])
WORK = Path(os.environ["PYCMP5_WORK"])
TAG = os.urandom(3).hex()
WEB, DB, SCALER, JOB, LONG, HOOK = (f"p5{TAG}-{n}" for n in ("web", "db", "scaler", "job", "long", "hook"))
LABELS = {"pycmp5": TAG}
SMALL = {"reserved_cpu": 0.05, "reserved_memory": "32Mi"}

# The checks, in the order they run. Written before the first run; the script refuses to start when the functions
# below do not match it, and a check of PLAN that did not run counts as failed.
PLAN = [
    "E00 the imported package is the installed wheel",
    "E01 declarations are built, serialised and read back",
    "E02 Cluster.resources_from_dict, aws.infra and the aws credentials",
    "E03 webhook.verify and Event.from_env",
    "E10 connect: Cluster(), from_env(), endpoint, status(), context manager",
    "E11 resources() and metrics()",
    "E12 secrets: set, set again, get, list, remove",
    "E13 tokens: create, list, use, revoke, refused after revoke",
    "E14 machines: list, get, metrics, pods, label, invite, drain_status, drain and remove of an unknown id",
    "E19 two watches open before the deploy",
    "E20 deploy preview (dry_run) of two apps, a scaled app and two jobs",
    "E21 deploy the preview, wait_ready, status",
    "E22 apps: list, get, status, pods, metrics, history, sources",
    "E23 apps.logs: tail and follow",
    "E24 apps.metrics_push and metrics",
    "E25 apps.set_max_runtime",
    "E26 apps: stop, start, restart",
    "E27 redeploy, history, rollback, stale if_version",
    "E28 the watches yielded events, cursor, resume, close, async for",
    "E29 jobs: list, get, run, runs.wait/get/list/logs, cancel, pause, resume",
    "E30 webhooks: deploy, list, get, test, deliveries, remove",
    "E31 prices and usage: deploy sheet, get, query, costs, remove",
    "E32 machine_scale: deploy, get, remove",
    "E33 certificates: add, add again, list, get, remove, refused bad file",
    "E34 deploy-scoped token and a client closed twice",
    "E35 errors: not found, bad key, wrong secret",
    "E40 remove apps (referenced app, disconnect, stale if_version), volumes of the removed app",
    "E41 volumes.done and volumes.failed with an unknown request id",
    "E42 remove jobs, webhook, secrets and tokens; nothing of this run is left",
]

STATE: dict = {}
RESULTS: dict[str, tuple[bool, str]] = {}
STEPS: list = []
CALLS: dict[str, dict[str, int]] = {}
TOUCHED: set[str] = set()


def step(function):
    STEPS.append(function)
    return function


def fail(message: str) -> None:
    raise AssertionError(message)


def expect(condition, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def raises(cls, function, *args, **kwargs):
    """The error ``function`` raises, which must be an instance of ``cls``."""
    try:
        function(*args, **kwargs)
    except BaseException as error:  # noqa: BLE001
        if not isinstance(error, cls):
            raise AssertionError(f"raised {type(error).__name__}, wanted {cls.__name__}") from None
        return error
    raise AssertionError(f"nothing raised, wanted {cls.__name__}")


def outcome(function, *args, **kwargs) -> str:
    """The class name of what ``function`` raised (a ContainerAppsError), or "ok"."""
    try:
        function(*args, **kwargs)
    except ContainerAppsError as error:
        return type(error).__name__
    return "ok"


def until(function, seconds: float, what: str, every: float = 1.0):
    end = time.monotonic() + seconds
    last = None
    while True:
        try:
            last = function()
        except AssertionError as error:
            last = error
        else:
            if last:
                return last
        if time.monotonic() >= end:
            raise AssertionError(f"timed out after {seconds:g} s waiting for {what} (last: {last!r})"[:300])
        time.sleep(every)


def touch(name: str) -> None:
    TOUCHED.add(name)


def first_of(iterator, seconds: float = 90.0):
    """The next item of a Watch or LogStream, or an AssertionError after ``seconds`` (closes it)."""
    box: list = []

    def take() -> None:
        try:
            box.append(next(iter(iterator)))
        except BaseException as error:  # noqa: BLE001
            box.append(error)

    thread = threading.Thread(target=take, daemon=True)
    thread.start()
    thread.join(seconds)
    if not box:
        try:
            iterator.close()
        except Exception:  # noqa: BLE001
            pass
        fail(f"no item within {seconds:g} s")
    if isinstance(box[0], BaseException):
        raise box[0]
    return box[0]


def conn() -> Cluster:
    return Cluster(ENDPOINT, api_key=KEY, timeout="30s")


# ---- the public calls: wrap every method row of expected.txt so that each call is counted ------------------------

def instrument() -> list[str]:
    wanted: list[str] = []
    owners = {name: getattr(nca, name) for name in dir(nca) if isinstance(getattr(nca, name), type)}
    owners["IAM"] = IAM
    for line in EXPECTED.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(" | ")]
        owner, name, kind = parts[0], parts[1], parts[2]
        if kind not in ("method", "classmethod", "classcall"):
            continue
        cls = owners[owner]
        label = f"{owner}.{name}"
        raw = next(vars(base)[name] for base in cls.__mro__ if name in vars(base))
        CALLS[label] = {"calls": 0, "raised": 0}
        wanted.append(label)

        def wrap(function, label=label):
            def counted(*args, **kwargs):
                CALLS[label]["calls"] += 1
                try:
                    return function(*args, **kwargs)
                except BaseException:
                    CALLS[label]["raised"] += 1
                    raise
            counted.__name__ = getattr(function, "__name__", "counted")
            counted.__doc__ = getattr(function, "__doc__", None)
            return counted

        if isinstance(raw, classmethod):
            setattr(cls, name, classmethod(wrap(raw.__func__)))
        elif isinstance(raw, staticmethod):
            setattr(cls, name, staticmethod(wrap(raw.__func__)))
        else:
            setattr(cls, name, wrap(raw))
    return wanted


# ---- E00 - E03: no cluster needed --------------------------------------------------------------------------------

@step
def e00():
    where = os.path.realpath(nca.__file__)
    prefix = os.path.realpath(sys.prefix)
    expect(where.startswith(prefix + os.sep), f"imported from {where}, outside the venv {prefix}")
    expect("site-packages" in where, "not in site-packages")
    expect(nca.__version__ == "1.2.2", f"version {nca.__version__}")
    return "installed"


@step
def e01():
    app = App(f"p5{TAG}-decl", image=IMAGE, port=8080, command=["sh", "-c", "true"], env={"A": "1", "S": Secret("s")},
              files={"/etc/x": "text"}, labels=LABELS, connects_to=["other", "other2/udp"],
              routes=["decl.example.test", Route("decl2.example.test", path="/api", https="internal")],
              volumes={"/v": Volume("v", type="local", size="1Gi", retain=True)},
              scale=Autoscale(min=1, max=3, rules=[Metric.cpu(target=60), Metric.memory(target=70),
                                                  Metric.custom("q", target=10, source="external")]),
              health="/", max_runtime="2h", stop_timeout="10s", requires={"zone": "a"}, **SMALL)
    job = Job(f"p5{TAG}-decj", image=IMAGE, command=["true"], schedule="0 3 * * *", timezone="Europe/Madrid",
              overlap="allow", retries=2, timeout="10m", **SMALL)
    ev = Job(f"p5{TAG}-decv", image=IMAGE, on=["machine.idle", "app.*"], **SMALL)
    hook = Webhook(f"p5{TAG}-dech", url="https://hook.example.test/x", events=["app.degraded"], secret=Secret("s"))
    sheet = PriceSheet(rules=[Price(cpu_core_hour="0.04", memory_gib_hour="0.005", disk_gib_month="0.1", match={"zone": "a"}),
                              Price(cpu_core_hour="0.05", memory_gib_hour="0.006")], currency="EUR", basis="reserved")
    scale = MachineScale(min=1, max=5)
    private = PrivateImage("123456789012.dkr.ecr.eu-west-1.amazonaws.com/x:1", credentials=IAM(region="eu-west-1"))
    for item in (app, job, ev, hook, sheet, scale):
        again = type(item).from_dict(item.to_dict())
        expect(again.to_dict() == item.to_dict(), f"{type(item).__name__} did not read back equal")
    expect(App(f"p5{TAG}-pi", image=private).to_dict()["image"]["ref"].endswith("/x:1"), "private image ref lost")
    expect(json.dumps(app.to_dict()) and "S" in app.to_dict()["env"], "env lost")
    raises(E.ValidationError, App, "Bad_Id", image=IMAGE)
    return "roundtrip"


@step
def e02():
    docs = {"resources": [{"kind": "app", "spec": App(f"p5{TAG}-r1", image=IMAGE, **SMALL).to_dict()},
                          {"kind": "job", "spec": Job(f"p5{TAG}-r2", image=IMAGE, **SMALL).to_dict()},
                          {"kind": "machine_scale", "spec": MachineScale(min=0, max=2).to_dict()}]}
    parsed = Cluster.resources_from_dict(docs)
    expect([type(r).__name__ for r in parsed] == ["App", "Job", "MachineScale"], "wrong kinds")
    ecr = IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret"), region="eu-west-1")
    login = nca.Login(username="u", password=Secret("pw"))
    job = aws_infra(image=PrivateImage("123456789012.dkr.ecr.eu-west-1.amazonaws.com/h:1", credentials=ecr),
                    subnets={"eu-west-1a": "subnet-0abc"}, launch_template="lt-1", efs="fs-1")
    expect(isinstance(job, Job) and job.infrastructure is True, "aws.infra did not return an infrastructure Job")
    expect(PrivateImage("r.example/x:1", credentials=login).to_dict()["ref"] == "r.example/x:1", "private image with a login")
    return "parsed3"


@step
def e03():
    secret = "whsec-" + os.urandom(8).hex()
    cluster_id = "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10"
    body = json.dumps({"id": 7, "cursor": 7, "type": "app.ready", "timestamp": int(time.time() * 1000),
                       "cluster_id": cluster_id, "app_id": "web", "machine_id": None, "data": {"ready_pods": 1}}).encode()

    def header(sec: str, ts: int) -> dict[str, str]:
        mac = hmac.new(sec.encode(), str(ts).encode() + b"." + body, hashlib.sha256).hexdigest()
        return {"X-NCA-Signature": f"t={ts},v1={mac}"}

    now = int(time.time() * 1000)
    event = nca.webhook.verify(body, header(secret, now), secret=secret)
    expect(isinstance(event, nca.Event) and event.id == 7 and event.type == "app.ready", "verify gave the wrong event")
    raises(E.AuthenticationError, nca.webhook.verify, body, header("other-secret", now), secret=secret)
    raises(E.AuthenticationError, nca.webhook.verify, body, header(secret, now - 3_600_000), secret=secret)
    old = os.environ.get("NCA_EVENT")
    try:
        os.environ["NCA_EVENT"] = body.decode()
        from_env = nca.Event.from_env()
        expect(from_env.id == 7 and from_env.app_id == "web", "Event.from_env read the wrong event")
        os.environ.pop("NCA_EVENT")
        raises(E.ValidationError, nca.Event.from_env)
    finally:
        if old is None:
            os.environ.pop("NCA_EVENT", None)
        else:
            os.environ["NCA_EVENT"] = old
    return "verified"


# ---- E10 - E14: the cluster itself ----------------------------------------------------------------------------------

@step
def e10():
    with Cluster.from_env() as one:
        expect(one.endpoint.rstrip("/") == ENDPOINT.rstrip("/"), f"endpoint {one.endpoint}")
        touch("Cluster.endpoint")
        status = one.status()
    expect(isinstance(status, nca.ClusterStatus), "not a ClusterStatus")
    expect(status.quorum_available and len(status.voter_ids) == 3 and status.machine_count == 4,
           f"voters {len(status.voter_ids)}, machines {status.machine_count}, quorum {status.quorum_available}")
    c = conn()
    for name in ("apps", "machines", "secrets", "volumes", "tokens", "usage", "prices", "webhooks", "jobs", "certificates",
                 "machine_scale"):
        expect(getattr(c, name) is not None, f"no cluster.{name}")
        touch(f"Cluster.{name}")
    touch("JobCollection.runs")
    STATE["c"] = c
    STATE["cluster_id"] = status.id
    return "voters3-machines4"


@step
def e11():
    c = STATE["c"]
    resources = c.resources()
    expect(isinstance(resources, nca.ClusterResources) and resources.capacity.cpu > 0, "no capacity")
    expect(resources.available.cpu <= resources.capacity.cpu, "available above capacity")
    expect(isinstance(c.metrics(), nca.Metrics), "metrics is not Metrics")
    return "read"


@step
def e12():
    c = STATE["c"]
    name = f"p5{TAG}-s1"
    first = c.secrets.set(name, "value-one")
    expect(isinstance(first, nca.SecretInfo) and first.id == name, "set did not return the SecretInfo")
    same = c.secrets.set(name, "value-one")
    expect(same.version == first.version, "an equal value changed the version")
    changed = c.secrets.set(name, "value-two")
    expect(changed.version > first.version, "a new value kept the version")
    expect(c.secrets.get(name).version == changed.version, "get returned another version")
    expect(name in [s.id for s in c.secrets.list()], "list lacks the secret")
    c.secrets.remove(name)
    raises(E.NotFoundError, c.secrets.get, name)
    STATE["hook_secret"] = f"p5{TAG}-hooksecret"
    c.secrets.set(STATE["hook_secret"], "wh-" + os.urandom(8).hex())
    return "versions"


@step
def e13():
    c = STATE["c"]
    read = c.tokens.create(scope="read", expires_in="1h")
    expect(read.scope == "read" and read.value and read.id, "no read token")
    STATE["tokens"] = [read.id]
    expect(read.id in [t.id for t in c.tokens.list()], "the token is not listed")
    with Cluster(ENDPOINT, api_key=read.value, timeout="30s") as rc:
        expect(isinstance(rc.status(), nca.ClusterStatus), "read key cannot read")
        rc.apps.list()
        raises(E.ForbiddenError, rc.secrets.set, f"p5{TAG}-nope", "x")
    infra = c.tokens.create(scope="infrastructure", expires_in="2h")
    expect(infra.scope == "infrastructure" and infra.value, "no infrastructure token")
    STATE["tokens"].append(infra.id)
    STATE["infra_key"] = infra.value
    c.tokens.revoke(read.id)

    def refused() -> bool:
        try:
            with Cluster(ENDPOINT, api_key=read.value, timeout="30s") as rc:
                rc.status()
        except E.AuthenticationError:
            return True
        return False

    until(refused, 30, "the revoked key to be refused")
    STATE["tokens"].remove(read.id)
    return "read-revoked"


@step
def e14():
    c = STATE["c"]
    machines = c.machines.list()
    roles = sorted(m.role for m in machines)
    expect(roles == ["controller"] * 3 + ["worker"], f"roles {roles}")
    expect(all(m.state == "active" for m in machines), "a machine is not active")
    expect(len(c.machines.list(state="active")) == 4, "state filter")
    worker = next(m for m in machines if m.role == "worker")
    got = c.machines.get(worker.id)
    expect(got.id == worker.id and got.resources.capacity.cpu > 0, "machines.get")
    expect(isinstance(c.machines.metrics(worker.id), nca.Metrics), "machines.metrics")
    expect(isinstance(c.machines.pods(worker.id), list), "machines.pods")
    c.machines.label(worker.id, dict(LABELS))
    until(lambda: c.machines.get(worker.id).labels.get("pycmp5") == TAG, 30, "the label")
    expect([m.id for m in c.machines.list(labels=LABELS)] == [worker.id], "label filter")
    c.machines.label(worker.id, {"pycmp5": None})
    until(lambda: "pycmp5" not in c.machines.get(worker.id).labels, 30, "the label to go")
    drain = c.machines.drain_status(worker.id)
    expect(isinstance(drain, dict) and "worker_count" in drain, f"drain_status keys {sorted(drain)}")
    invite = c.machines.invite(role="worker", labels=LABELS, expires_in="5m", max_uses=1)
    expect(invite.scope == "join-as-worker" and isinstance(invite.bootstrap, str) and invite.bootstrap, "invite")
    c.tokens.revoke(invite.id)
    invite2 = c.machines.invite(role="controller", expires_in="5m")
    expect(invite2.scope == "join-as-controller", "controller invite")
    c.tokens.revoke(invite2.id)
    unknown = "00000000000000ff"
    drained = outcome(c.machines.drain, unknown, timeout="30s")
    removed = outcome(c.machines.remove, unknown)
    removed_force = outcome(c.machines.remove, unknown, force=True)
    expect(drained in ("NotFoundError", "ok") and removed in ("NotFoundError", "ok") and removed_force in ("NotFoundError", "ok"),
           f"drain {drained}, remove {removed}, force {removed_force}")
    expect(len(c.machines.list()) == 4, "a machine changed")
    return f"drain-{drained}-remove-{removed}-force-{removed_force}"


# ---- the workloads ---------------------------------------------------------------------------------------------------

def declarations():
    db = App(DB, image=IMAGE, port=6379, command=["httpd", "-f", "-p", "6379", "-h", "/tmp"], labels=LABELS, **SMALL)
    web = App(WEB, image=IMAGE, port=None, command=["sh", "-c", "while true; do echo hello-$$; sleep 1; done"],
              connects_to=[DB], labels=LABELS, volumes={"/data": Volume("data", type="local", size="1Gi", retain=True)}, **SMALL)
    scaler = App(SCALER, image=IMAGE, port=8080, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], labels=LABELS,
                 scale=Autoscale(min=1, max=2, rules=[Metric.custom("queue_depth", target=100, source="external")]), **SMALL)
    job = Job(JOB, image=IMAGE, command=["sh", "-c", "echo finished-ok"], labels=LABELS, **SMALL)
    long = Job(LONG, image=IMAGE, command=["sleep", "300"], labels=LABELS, **SMALL)
    return db, web, scaler, job, long


@step
def e19():
    c = STATE["c"]
    STATE["watch_all"] = c.watch()
    STATE["watch_app"] = c.watch(events=["app.*"])
    expect(isinstance(STATE["watch_all"], nca.Watch), "not a Watch")
    return "opened"


@step
def e20():
    c = STATE["c"]
    db, web, scaler, job, long = declarations()
    preview = c.deploy(db, web, scaler, job, long, dry_run=True)
    expect(isinstance(preview, nca.Preview), "no Preview")
    kinds = sorted(ch.kind for ch in preview.changes)
    expect(kinds == ["app", "app", "app", "job", "job", "volume"] and all(ch.action == "create" for ch in preview.changes),
           f"changes {[(ch.kind, ch.action) for ch in preview.changes]}")
    expect(len(preview.resolved_images) >= 1, "no resolved images")
    raises(E.NotFoundError, c.apps.get, WEB)
    STATE["preview"] = preview
    return "six-creates"


@step
def e21():
    c = STATE["c"]
    deployment = c.deploy(STATE["preview"])
    expect(isinstance(deployment, nca.Deployment) and len(deployment.changes) == 6 and deployment.action == "created",
           f"deployment {deployment.action}, {len(deployment.changes)} changes")
    status = deployment.wait_ready(timeout="5m")
    expect(isinstance(status, nca.DeploymentStatus) and status.state == "ready", f"state {status.state}")
    expect(deployment.status().state == "ready", "status() is not ready")
    return "ready"


@step
def e22():
    c = STATE["c"]
    listed = c.apps.list(labels=LABELS)
    expect(sorted(a.id for a in listed) == sorted([DB, WEB, SCALER]), f"list {[a.id for a in listed]}")
    expect(WEB in [a.id for a in c.apps.list()], "unfiltered list")
    app = c.apps.get(WEB)
    expect(isinstance(app, App) and app.id == WEB and app.version, "apps.get")
    status = c.apps.status(WEB)
    expect(status.state == "ready" and status.ready_pods == 1 and status.desired_pods == 1 and not status.stopped,
           f"status {status.state} ready {status.ready_pods}")
    pods = c.apps.pods(WEB)
    expect(len(pods) == 1 and pods[0].app_id == WEB and pods[0].state in ("running", "ready"), "pods")
    STATE["web_pod"] = pods[0].id
    expect(isinstance(c.apps.metrics(WEB), nca.Metrics), "metrics")
    history = c.apps.history(WEB)
    expect(len(history) >= 1 and history[0].resource_id == WEB, "history")
    expect(len(c.apps.history(WEB, limit=1)) == 1, "history limit")
    sources = c.apps.sources(DB)
    expect([(s.kind, s.id, s.protocol) for s in sources] == [("app", WEB, "tcp")], f"sources {sources}")
    return "read"


@step
def e23():
    c = STATE["c"]

    def tail():
        with c.apps.logs(WEB, tail=5) as stream:
            return list(stream)

    lines = until(tail, 60, "log lines of the web app", every=2)
    expect(all(line.app_id == WEB for line in lines) and any("hello-" in line.message for line in lines), "log lines")
    expect(all(line.stream == "stdout" for line in lines), "stream")
    with c.apps.logs(WEB, follow=True, pod_id=STATE["web_pod"], stream="stdout") as stream:
        line = first_of(stream, 60)
        expect(isinstance(line, nca.Log) and "hello-" in line.message, "follow")
    stderr = list(c.apps.logs(WEB, stream="stderr", tail=3))
    expect(stderr == [], "stderr lines of an app that writes none")
    return "tail-follow"


@step
def e24():
    c = STATE["c"]
    pods = until(lambda: c.apps.pods(SCALER), 60, "the scaler pod")
    c.apps.metrics_push(SCALER, "queue_depth", 3.5)
    until(lambda: c.apps.metrics(SCALER).custom.get("queue_depth") == 3.5, 30, "the pushed value")
    c.apps.metrics_push(SCALER, "queue_depth", 4.5, pod_id=pods[0].id, timestamp=dt.datetime.now(dt.timezone.utc))
    raises(E.ValidationError, c.apps.metrics_push, SCALER, "1bad name", 1)
    return "pushed"


@step
def e25():
    c = STATE["c"]
    c.apps.set_max_runtime(WEB, "3h")
    until(lambda: c.apps.status(WEB).max_runtime is not None, 30, "max_runtime")
    expect(c.apps.status(WEB).expires_at is not None, "no expires_at")
    c.apps.set_max_runtime(WEB, None)
    until(lambda: c.apps.status(WEB).max_runtime is None, 30, "max_runtime cleared")
    return "set-cleared"


@step
def e26():
    c = STATE["c"]
    c.apps.stop(DB)
    until(lambda: c.apps.status(DB).stopped and c.apps.status(DB).state == "stopped", 90, "db stopped")
    c.apps.start(DB)
    until(lambda: c.apps.status(DB).state == "ready" and c.apps.status(DB).ready_pods == 1, 180, "db ready again")
    STATE["restart_watch"] = c.watch(events=["app.*"])
    deployment = c.apps.restart(DB)
    expect(isinstance(deployment, nca.Deployment) and deployment.action == "restarted", f"restart {deployment.action}")
    expect(deployment.wait_ready(timeout="5m").state == "ready", "restart not ready")
    return "stop-start-restart"


@step
def e27():
    c = STATE["c"]
    before = c.apps.get(DB)
    db2 = App(DB, image=IMAGE, port=6379, command=["httpd", "-f", "-p", "6379", "-h", "/tmp"], labels=LABELS,
              env={"V": "2"}, **SMALL)
    dep = c.deploy(db2)
    expect(dep.action == "updated", f"redeploy {dep.action}")
    expect(dep.wait_ready(timeout="5m").state == "ready", "redeploy not ready")
    history = c.apps.history(DB)
    expect(len(history) >= 2, f"{len(history)} revisions")
    first = min(history, key=lambda r: r.id)
    current = c.apps.get(DB)
    expect(current.env.get("V") == "2" and current.version != before.version, "the redeploy is not visible")
    rolled = c.apps.rollback(DB, first.id, if_version=current.version)
    expect(isinstance(rolled, nca.Deployment), "rollback result")
    expect(rolled.wait_ready(timeout="5m").state == "ready", "rollback not ready")
    expect("V" not in c.apps.get(DB).env, "the rollback kept the new env")
    raises(E.ConflictError, c.apps.rollback, DB, first.id, if_version=current.version)
    return "rollback-stale-conflict"


@step
def e28():
    wa, ww = STATE["watch_all"], STATE["watch_app"]
    event = first_of(wa, 90)
    expect(isinstance(event, nca.Event) and event.cluster_id == STATE["cluster_id"], "event")
    touch("Watch.cursor")
    expect(wa.cursor == event.cursor, "cursor is not the cursor of the last event")
    second = first_of(wa, 90)
    expect(second.cursor > event.cursor, "cursors do not rise")
    wa.close()
    wa.close()
    expect(first_of(ww, 90).type.startswith("app."), "filter app.*")
    ww.close()
    c = STATE["c"]
    with c.watch(cursor=event.cursor) as resumed:
        again = first_of(resumed, 90)
        expect(again.cursor > event.cursor, "the resumed watch repeated an event")

    rw = STATE["restart_watch"]

    async def consume():
        got = []
        async for item in rw:
            got.append(item)
            break
        more = await rw.__anext__()
        return got, more

    got, more = asyncio.run(asyncio.wait_for(consume(), 120))
    expect(len(got) == 1 and got[0].type.startswith("app.") and more.cursor > got[0].cursor, "async for")
    rw.close()
    return "events-cursor-resume-async"


@step
def e29():
    c = STATE["c"]
    expect({JOB, LONG} <= {j.id for j in c.jobs.list()}, "jobs.list")
    job = c.jobs.get(JOB)
    expect(isinstance(job, Job) and job.id == JOB and job.version, "jobs.get")
    run = c.jobs.run(JOB)
    expect(isinstance(run, nca.JobRun) and run.job_id == JOB, "jobs.run")
    done = c.jobs.runs.wait(run.id, timeout="5m")
    expect(done.state == "succeeded" and done.exit_code == 0, f"run {done.state} exit {done.exit_code}")
    expect(c.jobs.runs.get(run.id).state == "succeeded", "runs.get")
    expect(run.id in [r.id for r in c.jobs.runs.list(JOB)], "runs.list by job")
    expect(run.id in [r.id for r in c.jobs.runs.list(JOB, state="succeeded", limit=10)], "runs.list by state")
    expect(isinstance(c.jobs.runs.list(), list), "runs.list without a job")
    lines = until(lambda: list(c.jobs.runs.logs(run.id)), 60, "run log lines", every=2)
    expect(any("finished-ok" in line.message and line.run_id == run.id for line in lines), "run logs")
    expect(any("finished-ok" in line.message for line in c.jobs.runs.logs(run.id, attempt=1, tail=5)), "logs attempt")
    long = c.jobs.run(LONG)
    until(lambda: c.jobs.runs.get(long.id).state == "running", 120, "the long run to start", every=2)
    c.jobs.runs.cancel(long.id)
    ended = c.jobs.runs.wait(long.id, timeout="2m")
    expect(ended.state == "cancelled", f"cancelled run is {ended.state}")
    c.jobs.pause(JOB)
    until(lambda: c.jobs.get(JOB).paused is True, 30, "paused")
    c.jobs.resume(JOB)
    until(lambda: c.jobs.get(JOB).paused is False, 30, "resumed")
    current = c.jobs.get(LONG).version
    raises(E.ConflictError, c.jobs.remove, LONG, if_version=current + 1000)
    c.jobs.remove(LONG, if_version=current)
    raises(E.NotFoundError, c.jobs.get, LONG)
    return "run-cancel-pause-remove"


@step
def e30():
    c = STATE["c"]
    hook = Webhook(HOOK, url="https://hook.example.com/nca", events=["app.degraded"], secret=Secret(STATE["hook_secret"]))
    expect(c.deploy(hook).wait_ready(timeout="2m").state == "ready", "webhook deploy")
    expect(HOOK in [w.id for w in c.webhooks.list()], "webhooks.list")
    got = c.webhooks.get(HOOK)
    expect(got.id == HOOK and got.url == "https://hook.example.com/nca", "webhooks.get")
    expect(isinstance(c.webhooks.test(HOOK), nca.CheckResult), "webhooks.test")
    expect(isinstance(c.webhooks.deliveries(HOOK, limit=10), list), "webhooks.deliveries")
    raises(E.ConflictError, c.webhooks.remove, HOOK, if_version=got.version + 1000)
    c.webhooks.remove(HOOK, if_version=got.version)
    raises(E.NotFoundError, c.webhooks.get, HOOK)
    return "webhook"


@step
def e31():
    c = STATE["c"]
    today = dt.date.today()
    other = PriceSheet(rules=[Price(cpu_core_hour="0.01", memory_gib_hour="0.001")], currency="EUR")
    none = outcome(c.usage.costs, today - dt.timedelta(days=1), today)
    expect(none == "NotFoundError", f"costs without a sheet: {none}")
    sheet = PriceSheet(rules=[Price(cpu_core_hour="0.04", memory_gib_hour="0.005")])
    expect(c.deploy(sheet).wait_ready(timeout="2m").state == "ready", "sheet deploy")
    got = c.prices.get()
    expect(isinstance(got, PriceSheet) and got.currency == "USD", "prices.get")
    one, two = today - dt.timedelta(days=1), today + dt.timedelta(days=1)
    rows = c.usage.query(one, two)
    expect(isinstance(rows, list) and all(isinstance(r, nca.UsageRow) for r in rows), "usage.query")
    expect(isinstance(c.usage.query(one, two, group_by=("app_id", "job_id"), labels=LABELS, daily=True), list), "query options")
    costs = c.usage.costs(one, two)
    expect(isinstance(costs, list) and all(isinstance(r, nca.CostRow) for r in costs), "usage.costs")
    priced = c.usage.costs(one, two, prices=other, daily=True, labels=LABELS)
    expect(all(r.currency == "EUR" for r in priced), "costs with a sheet")
    c.prices.remove(if_version=got.version)
    raises(E.NotFoundError, c.prices.get)
    return "prices-usage"


@step
def e32():
    c = STATE["c"]
    c.deploy(MachineScale(min=0, max=4))
    scale = c.machine_scale.get()
    expect(isinstance(scale, nca.MachineScaleStatus) and scale.min == 0 and scale.max == 4 and scale.workers == 1, f"{scale}")
    c.machine_scale.remove()
    raises(E.NotFoundError, c.machine_scale.get)
    return "scale"


def openssl(*args: str, cwd: Path) -> None:
    done = subprocess.run(["openssl", *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        fail(f"openssl {args[0]} failed: {done.stderr[-200:]}")


@step
def e33():
    c = STATE["c"]
    directory = WORK / f"cert-{TAG}"
    directory.mkdir(parents=True, exist_ok=True)
    domain = f"p5{TAG}.example.test"
    (directory / "ext").write_text(f"subjectAltName=DNS:{domain}\n")
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "ca.key",
            "-out", "ca.pem", "-subj", "/CN=pycmp5-ca", "-days", "30", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign", cwd=directory)
    openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "leaf.key",
            "-out", "leaf.csr", "-subj", f"/CN={domain}", cwd=directory)
    openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "leaf.pem",
            "-days", "30", "-extfile", "ext", cwd=directory)
    files = [directory / "leaf.pem", directory / "ca.pem", directory / "leaf.key"]
    cert = c.certificates.add(*files)
    expect(isinstance(cert, nca.Certificate) and cert.domains == (domain,), f"domains {cert.domains}")
    STATE["cert"] = cert.id
    again = c.certificates.add(*[f.read_bytes() for f in files])
    expect(again.id == cert.id, "the identical certificate got another id")
    expect(cert.id in [x.id for x in c.certificates.list()], "certificates.list")
    expect(c.certificates.get(cert.id).domains == (domain,), "certificates.get")
    raises(E.ValidationError, c.certificates.add, b"this is not a certificate")
    c.certificates.remove(cert.id)
    raises(E.NotFoundError, c.certificates.get, cert.id)
    c.certificates.remove(cert.id, force=True)
    for name in ("ca.key", "leaf.key", "ca.pem", "leaf.pem", "leaf.csr", "ext", "ca.srl"):
        (directory / name).unlink(missing_ok=True)
    directory.rmdir()
    return "certificate"


@step
def e34():
    c = STATE["c"]
    token = c.tokens.create(scope="deploy", workloads=[f"app/{WEB}"], expires_in="1h")
    expect(token.scope == "deploy" and token.value and token.id, f"deploy token {token.scope}")
    STATE["tokens"].append(token.id)
    # Observed, not asserted (no document says the answer carries it): the workloads the answer and the list name.
    listed = next(t for t in c.tokens.list() if t.id == token.id)
    observed = f"created-{len(token.workloads)}-listed-{len(listed.workloads)}"
    with Cluster(ENDPOINT, api_key=token.value, timeout="30s") as dc:
        expect(dc.apps.get(WEB).id == WEB, "the deploy key cannot read its app")
        raises(E.ForbiddenError, dc.secrets.set, f"p5{TAG}-nope", "x")
    c.tokens.revoke(token.id)
    STATE["tokens"].remove(token.id)
    second = conn()
    second.close()
    second.close()
    raises(E.TransportError, second.status)
    return f"deploy-token-workloads-{observed}"


@step
def e35():
    c = STATE["c"]
    raises(E.NotFoundError, c.apps.get, f"p5{TAG}-nothing")
    raises(E.ValidationError, Cluster, ENDPOINT, api_key="not-a-key")
    prefix, meta, secret = KEY.split(".")
    flipped = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()).decode().rstrip("=")
    with Cluster(ENDPOINT, api_key=f"{prefix}.{meta}.{flipped}", timeout="30s") as wrong:
        raises(E.AuthenticationError, wrong.status)
    return "errors"


@step
def e40():
    c = STATE["c"]
    raises(E.ConflictError, c.apps.remove, DB)
    changes = c.apps.remove(DB, disconnect=True)
    expect(isinstance(changes, list) and len(changes) >= 1 and all(isinstance(x, nca.Change) for x in changes), "disconnect")
    raises(E.NotFoundError, c.apps.get, DB)
    web = c.apps.get(WEB)
    raises(E.ConflictError, c.apps.remove, WEB, if_version=web.version + 1000)
    c.apps.remove(WEB, if_version=web.version)
    c.apps.remove(SCALER)
    expect(not {DB, WEB, SCALER} & {a.id for a in c.apps.list()}, "apps left")
    volumes = until(lambda: c.volumes.list(app_id=WEB), 90, "the volume of the removed app")
    volume = volumes[0]
    expect(isinstance(volume, nca.VolumeStatus) and volume.app_id == WEB and volume.name == "data", f"volume {volume.name}")
    until(lambda: c.volumes.get(volume.id).state == "retained", 90, "the volume to be retained")
    expect(volume.id in [v.id for v in c.volumes.list(state="retained")], "volumes.list(state=retained)")
    expect(c.volumes.get(volume.id).id == volume.id, "volumes.get")
    refused = [0]

    def dispose() -> bool:
        # The cluster refuses disposal (409) while the removed app's pod still holds its allocation.
        try:
            c.volumes.remove(volume.id)
        except E.ConflictError:
            refused[0] += 1
            return False
        return True

    until(dispose, 180, "the volume to be disposable", every=3)

    def gone() -> bool:
        return all(v.id != volume.id or v.state in ("deleting", "failed") for v in c.volumes.list(app_id=WEB))

    until(gone, 120, "the volume to go")
    return "removed"


@step
def e41():
    c = STATE["c"]
    with Cluster(ENDPOINT, api_key=STATE["infra_key"], timeout="30s") as inf:
        done = outcome(inf.volumes.done, f"p5{TAG}-no-such-request", external_id="vol-1")
        failed = outcome(inf.volumes.failed, f"p5{TAG}-no-such-request-2", "no space")
    expect(done in ("ok", "NotFoundError", "ConflictError") and failed in ("ok", "NotFoundError", "ConflictError"),
           f"done {done}, failed {failed}")
    raises(E.ValidationError, c.volumes.failed, "x", "   ")
    return f"done-{done}-failed-{failed}"


@step
def e42():
    c = STATE["c"]
    c.jobs.remove(JOB)
    for token in STATE.get("tokens", []):
        c.tokens.revoke(token)
    c.secrets.remove(STATE["hook_secret"])
    mine = (
        [a.id for a in c.apps.list(labels=LABELS)]
        + [j.id for j in c.jobs.list() if j.id.startswith(f"p5{TAG}")]
        + [w.id for w in c.webhooks.list() if w.id.startswith(f"p5{TAG}")]
        + [s.id for s in c.secrets.list() if s.id.startswith(f"p5{TAG}")]
        + [m.id for m in c.machines.list(labels=LABELS)]
    )
    expect(not mine, f"left over: {mine}")
    expect(not [t for t in c.tokens.list() if t.id in STATE.get("tokens", [])], "tokens left")
    raises(E.NotFoundError, c.machine_scale.get)
    expect(not [v for v in c.volumes.list(app_id=WEB) if v.state not in ("deleting", "failed")], "volumes left")
    c.close()
    return "clean"


# ---- the driver ---------------------------------------------------------------------------------------------------

def cleanup_after_failure() -> None:
    """Best effort after a failed run, so that the next version starts from the same cluster."""
    try:
        c = conn()
    except Exception:  # noqa: BLE001
        return
    with c:
        for action in (
            lambda: [c.apps.remove(a.id, disconnect=True) for a in c.apps.list(labels=LABELS)],
            lambda: [c.jobs.remove(j.id) for j in c.jobs.list() if j.id.startswith(f"p5{TAG}")],
            lambda: [c.webhooks.remove(w.id) for w in c.webhooks.list() if w.id.startswith(f"p5{TAG}")],
            lambda: [c.secrets.remove(s.id) for s in c.secrets.list() if s.id.startswith(f"p5{TAG}")],
            lambda: [c.tokens.revoke(t) for t in STATE.get("tokens", [])],
            lambda: [c.volumes.remove(v.id) for v in c.volumes.list(app_id=WEB)],
            lambda: c.machine_scale.remove(),
            lambda: c.prices.remove(),
            lambda: [c.certificates.remove(STATE["cert"], force=True)] if STATE.get("cert") else None,
        ):
            try:
                action()
            except Exception:  # noqa: BLE001
                pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    ids = [name.split(" ", 1)[0] for name in PLAN]
    functions = {f.__name__.upper(): f for f in STEPS}
    if list(functions) != ids:
        print(f"PLAN does not match the checks: {ids} against {list(functions)}")
        return 2
    wanted = instrument()
    print(f"python {sys.version.split()[0]}  package {os.path.realpath(nca.__file__)}  version {nca.__version__}  tag {TAG}")
    print(f"PLAN {len(PLAN)} checks, {len(wanted)} public calls to use")
    failed_any = False
    for name in PLAN:
        cid = name.split(" ", 1)[0]
        started = time.monotonic()
        try:
            token = functions[cid]()
            RESULTS[cid] = (True, token or "")
            print(f"CHECK {cid} PASS {token}  ({time.monotonic() - started:.1f} s)", flush=True)
        except BaseException as error:  # noqa: BLE001
            failed_any = True
            text = "".join(traceback.format_exception_only(type(error), error)).strip().replace(KEY, "<key>")
            line = [f for f in traceback.format_tb(error.__traceback__) if "e2e.py" in f][-1:]
            where = line[0].strip().splitlines()[0] if line else ""
            RESULTS[cid] = (False, text[:300])
            print(f"CHECK {cid} FAIL {text[:300]}  [{where}]", flush=True)
            if isinstance(error, KeyboardInterrupt):
                break
    if failed_any:
        cleanup_after_failure()
    missing = [w for w in wanted if CALLS[w]["calls"] == 0]
    only_errors = [w for w in wanted if CALLS[w]["calls"] and CALLS[w]["calls"] == CALLS[w]["raised"]]
    for label in wanted:
        print(f"CALL {label} calls={CALLS[label]['calls']} raised={CALLS[label]['raised']}")
    print(f"COVERAGE {len(wanted) - len(missing)}/{len(wanted)} public calls invoked; never invoked: {missing}; "
          f"only ever raised: {only_errors}")
    passed = sorted(c for c, (ok, _t) in RESULTS.items() if ok)
    summary = {
        "python": sys.version.split()[0], "plan": len(PLAN), "passed": len(passed), "ids_passed": passed,
        "tokens": {c: t for c, (ok, t) in RESULTS.items() if ok},
        "failed": {c: t for c, (ok, t) in RESULTS.items() if not ok},
        "not_run": [n.split(" ", 1)[0] for n in PLAN if n.split(" ", 1)[0] not in RESULTS],
        "calls_total": len(wanted), "calls_invoked": len(wanted) - len(missing), "calls_never": missing,
        "calls_only_raised": only_errors, "touched": sorted(TOUCHED),
        "ok_calls": sorted(w for w in wanted if CALLS[w]["calls"] > CALLS[w]["raised"]),
    }
    Path(args.out).write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print("SUMMARY " + json.dumps({k: summary[k] for k in ("python", "plan", "passed", "calls_total", "calls_invoked", "failed", "not_run")},
                                  sort_keys=True))
    return 0 if len(passed) == len(PLAN) and not missing else 1


if __name__ == "__main__":
    raise SystemExit(main())
