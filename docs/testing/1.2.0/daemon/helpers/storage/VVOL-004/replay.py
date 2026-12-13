"""Replay the source or packaged AWS responder against loopback-only v3 and EC2/EFS fixtures."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from importlib import metadata
from pathlib import Path

from provider import ACCESS_KEY, FILE_SYSTEM, REGION, SECRET_KEY, SUBNET_A, SUBNET_B, ZONE_A, ZONE_B, Provider

REPO = next(path for path in Path(__file__).resolve().parents if (path / "aws-handler" / "aws_handler.py").is_file())
PACKAGED = os.environ.get("VVOL004_PACKAGED") == "1"
HANDLER = Path("/app/aws_handler.py") if PACKAGED else REPO / "aws-handler" / "aws_handler.py"
GUARD = REPO / "aws-handler" / "tests" / "guard"
SDK = REPO / "sdk" / "python" / "src"
HANDLER_PATH = [str(GUARD)] if PACKAGED else [str(GUARD), str(SDK)]
sys.path[:0] = [*HANDLER_PATH, str(REPO / "sdk" / "python" / "tests")]

import sitecustomize  # noqa: E402

assert getattr(socket, "_nca_test_guard", False), "the loopback network guard did not install"

import boto3  # noqa: E402
import botocore  # noqa: E402
from nabedra_container_apps import aws  # noqa: E402
from support import CLUSTER_ID, FakeCluster, Reply, Request  # noqa: E402

FIXTURE_IMAGE = os.environ.get("VVOL004_IMAGE_REF", "fixture.invalid/aws-responder@sha256:" + "1" * 64)
VOLUME = "vol-logical"
INSTANCE = "i-000000000000000e1"
MACHINE = "0000000000000001"
TYPES = ("t3.large", "m6i.xlarge", "m7g.xlarge")
SUBNETS = {ZONE_B: SUBNET_B, ZONE_A: SUBNET_A}
START_WITH_CLOCK = """
import os
import runpy
import sys
import time
from pathlib import Path

clock = Path(os.environ["VVOL004_ELAPSED"])
wall_monotonic = time.monotonic
def fixture_monotonic():
    return wall_monotonic() + int(clock.read_text())
time.monotonic = fixture_monotonic
runpy.run_path(sys.argv[1], run_name="__main__")
"""


def job(**overrides):
    args = {
        "image": FIXTURE_IMAGE, "subnets": SUBNETS, "launch_template": "lt-004",
        "max_machines": 4, "min_machines": 1, "instance_types": TYPES, "efs": FILE_SYSTEM,
    }
    return aws.infra(**(args | overrides)).to_dict()


def wire_machine(machine_id, instance_id, *, role="worker"):
    zero = {"cpu": 0.0, "memory": 0, "disk": 0}
    return {
        "id": machine_id, "instance_id": instance_id, "role": role, "address": "127.0.0.1:0",
        "state": "active", "architecture": "amd64", "daemon_version": "1.2.0", "ingress": False,
        "labels": {}, "resources": {name: zero for name in ("capacity", "allocated", "allocatable", "available")},
    }


class Fixture:
    def __init__(self):
        self.started = time.monotonic()
        self.records = []
        self.lock = threading.Lock()
        self.controllers = {}
        self.active = None
        self.machines = {}
        self.worker_counts = []
        self.drain_outcome = "completed"
        self.drain_state = "none"
        self.drain_posted = threading.Event()
        self.drain_polled = threading.Event()
        self.drain_release = threading.Event()
        self.terminals = {}
        self.invites = []
        self.errors = []
        self.secret_markers = [ACCESS_KEY, SECRET_KEY, "ncaj_replay_local", "bootstrap-replay-local"]
        self.procs = []
        self.directory = tempfile.TemporaryDirectory(prefix="vvol004-")
        self.provider = Provider(self.record, CLUSTER_ID)

    def __enter__(self):
        self.start_controller("relay-a")
        return self

    def __exit__(self, *_):
        self.drain_release.set()
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=10)
        for controller in self.controllers.values():
            controller.stop()
        self.provider.stop()
        self.directory.cleanup()

    def record(self, side, action, **data):
        with self.lock:
            self.records.append({
                "sequence": len(self.records) + 1, "seconds": round(time.monotonic() - self.started, 4),
                "side": side, "action": action, **data,
            })

    def start_controller(self, name):
        controller = FakeCluster()
        controller.fallback = lambda request: self.dispatch(name, request)
        self.controllers[name] = controller
        self.active = name
        self.secret_markers.extend(controller.api_key.leak_markers)
        self.record("fixture", "controller_started", controller=name)

    def failover(self):
        name = self.active
        self.controllers.pop(name).stop()
        self.record("fixture", "controller_stopped", controller=name)
        self.start_controller("relay-b" if name == "relay-a" else "relay-a")

    def dispatch(self, controller, request: Request):
        body = request.json() if request.body else None
        self.record(controller, f"{request.method} {request.path}", body=body)
        headers = {"X-NCA-API-Version": "3", "X-NCA-Cluster-Id": CLUSTER_ID}

        def ok(data):
            return Reply(200, data, headers=headers, daemon_headers=False)

        try:
            assert request.headers.get("x-nca-api-version") == "3"
            if request.method == "GET" and request.path == "/v3/info":
                return ok({"api_version": 3, "daemon_version": "1.2.0", "cluster_id": CLUSTER_ID})
            if request.method == "GET" and request.path == "/v3/machines":
                return ok({"items": list(self.machines.values()), "next_page_token": None})
            if request.method == "POST" and request.path == "/v3/machines:invite":
                assert request.key and body["role"] == "worker"
                assert body["labels"] == {"nca-launched-by": "aws-handler"}
                assert body["expires_in"] == 900_000 and body["max_uses"] > 0
                self.invites.append(body)
                invite_id = f"{len(self.invites):016x}"
                return ok({
                    "id": invite_id, "scope": "join-as-worker", "value": f"ncaj_replay_local_{invite_id}",
                    "bootstrap": f"#!/bin/sh\n# bootstrap-replay-local-{invite_id}\n",
                    "uses_left": body["max_uses"],
                })
            if request.method == "POST" and re.fullmatch(r"/v3/tokens/[a-f0-9]{16}:confirm", request.path):
                assert request.key and body == {}
                return ok({"active": True})
            if request.method == "GET" and request.path == f"/v3/machines/{MACHINE}/drain":
                state = self.drain_state
                if state == "running":
                    self.drain_polled.set()
                    if self.drain_release.is_set():
                        self.drain_state = state = "completed"
                count = self.worker_counts.pop(0) if self.worker_counts else len(self.machines)
                self.record(controller, "drain_status", state=state, worker_count=count)
                return ok({
                    "machine_id": MACHINE, "state": state, "worker_count": count,
                    "reason": None, "termination_remaining_ms": 600_000 if state == "running" else None,
                })
            if request.method == "POST" and request.path == f"/v3/machines/{MACHINE}:drain":
                assert request.key and body == {"timeout": 600_000}
                self.drain_posted.set()
                reason = self.drain_outcome if self.drain_outcome in {"timeout", "unsafe"} else None
                self.drain_state = "failed" if reason else self.drain_outcome
                return ok({"state": self.drain_state, "reason": reason, "message": None})
            if request.method == "DELETE" and request.path == f"/v3/machines/{MACHINE}":
                assert request.key and self.drain_state == "completed"
                assert self.provider.mutations[-1][0] == "TerminateInstances"
                del self.machines[MACHINE]
                return ok({"removed": True})
            callback = re.fullmatch(r"/v3/volumes/([^/]+):(done|failed)", request.path)
            if request.method == "POST" and callback:
                assert request.key
                request_id, result = callback.groups()
                previous = self.terminals.get(request_id)
                answer = {"result": result, "body": body}
                assert previous is None or previous == answer, "conflicting terminal callback"
                self.terminals[request_id] = answer
                self.record(controller, "terminal", request_id=request_id, accepted=previous is None, **answer)
                return ok({"applied": previous is None})
            raise AssertionError(f"unrecognized v3 request {request.method} {request.path}")
        except AssertionError as error:
            self.errors.append(str(error))
            return Reply(400, {"error": {"code": "invalid_request", "message": "fixture assertion"}}, headers=headers,
                         daemon_headers=False)

    def launch(self, notice, *, config=None, attempt_ms=900_000, handler=HANDLER, elapsed=None):
        name = self.active
        controller = self.controllers[name]
        path = HANDLER_PATH.copy()
        if not PACKAGED and os.environ.get("VVOL004_OFFLINE_PACKAGES"):
            path.append(os.environ["VVOL004_OFFLINE_PACKAGES"])
        env = {
            # Start from an allowlist so no AWS profile, proxy, SDK or credential settings leak in.
            "PATH": os.defpath, "HOME": self.directory.name, "PYTHONPATH": os.pathsep.join(path),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
            "AWS_ENDPOINT_URL": self.provider.url, "AWS_ACCESS_KEY_ID": ACCESS_KEY,
            "AWS_SECRET_ACCESS_KEY": SECRET_KEY, "AWS_DEFAULT_REGION": REGION,
            "AWS_EC2_METADATA_DISABLED": "true", "AWS_MAX_ATTEMPTS": "1", "AWS_RETRY_MODE": "standard",
            "AWS_CONFIG_FILE": "/dev/null", "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
            "NCA_EVENT": json.dumps(notice), "NCA_ENDPOINT": controller.endpoint, "NCA_API_KEY": controller.api_key.text,
            "NCA_ATTEMPT_TIMEOUT_MS": str(attempt_ms),
            **(job()["env"] if config is None else config),
        }
        argv = [sys.executable, str(handler)]
        if elapsed is not None:
            argv = [sys.executable, "-c", START_WITH_CLOCK, str(handler)]
            env["VVOL004_ELAPSED"] = str(elapsed)
        self.record("fixture", "attempt_started", event_id=notice["id"], kind=notice["type"],
                    controller=name, attempt_ms=attempt_ms)
        proc = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(proc)
        return proc

    def result(self, proc, *, error=None):
        out, err = proc.communicate(timeout=30)
        leaked = any(marker and marker in out + err for marker in self.secret_markers)
        assert not leaked, "responder printed a credential or bootstrap marker"
        self.record("fixture", "attempt_exited", exit_code=proc.returncode,
                    diagnosis=err.strip().split("\n")[-1] if err else None)
        if error is None:
            assert proc.returncode == 0, err
        else:
            assert proc.returncode != 0 and error in err, err
        assert not self.errors and not self.provider.errors, (self.errors, self.provider.errors)
        return err

    def run(self, notice, *, error=None, **options):
        return self.result(self.launch(notice, **options), error=error)

    def calls(self, action):
        return [args for name, args in self.provider.calls if name == action]

    def mutations(self, action):
        return [ids for name, ids in self.provider.mutations if name == action]

    def idle_worker(self):
        instance = self.provider.seed_instance()
        self.machines = {
            MACHINE: wire_machine(MACHINE, instance),
            "0000000000000002": wire_machine("0000000000000002", INSTANCE),
        }
        return event("machine.idle", 150, {"machine_id": MACHINE, "instance_id": instance, "machines": 2})

    def accepted(self, request_id):
        return sum(r["action"] == "terminal" and r["request_id"] == request_id and r["accepted"] for r in self.records)


def event(kind, event_id, data):
    return {
        "type": kind, "id": event_id, "cursor": event_id, "timestamp": 1_765_275_243_000,
        "cluster_id": CLUSTER_ID, "app_id": None, "machine_id": data.get("machine_id"), "data": data,
    }


def shortage(event_id=101, *, cpu=1, memory="1Gi", **data):
    return event("capacity.needed", event_id, {
        "shortage_id": "sh-004", "largest_pod": {"cpu": 1, "memory": "1Gi"},
        "requested": {"cpu": cpu, "memory": memory}, "machines": 0, "joining": 0,
        "architectures": ["amd64"], **data,
    })


def volume(verb, event_id=200, **extra):
    return event(f"volume.{verb}", event_id, {
        "type": "persistent", "volume_id": VOLUME, "app_id": "app-data", "name": "database",
        "instance_id": INSTANCE, "zone": ZONE_A, "size": "1025Mi", "request_id": f"op-{verb}", **extra,
    })


def token(identity, suffix=""):
    raw = json.dumps([CLUSTER_ID, identity, suffix], separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


CASES = {}


def case(function):
    CASES[function.__name__] = function
    return function


@case
def factory_contract(f):
    response = job()
    assert response["image"] == FIXTURE_IMAGE and response["infrastructure"] is True
    assert response["on"] == ["capacity.needed", "machine.idle", "volume.*"]
    assert response["reserved_cpu"] == 0.1 and response["reserved_memory"] == 128 * 1024**2
    assert response["timeout"] == 900_000
    assert response["env"] == {
        "MIN_MACHINES": "1", "MAX_MACHINES": "4", "INSTANCE_TYPES": ",".join(TYPES), "LAUNCH_TEMPLATE": "lt-004",
        "SUBNETS": f"{SUBNET_A},{SUBNET_B}",
        "SUBNET_ZONES": json.dumps({ZONE_A: SUBNET_A, ZONE_B: SUBNET_B}, separators=(",", ":")), "EFS": FILE_SYSTEM,
    }
    assert "EFS" not in job(efs=None)["env"]
    try:
        aws.infra(subnets=SUBNETS, launch_template="lt-004")
    except TypeError as error:
        assert "image" in str(error)
    else:
        raise AssertionError("an unverified default image was advertised")
    f.record("fixture", "factory_wire", job=response)


@case
def capacity_cpu(f):
    f.run(shortage(cpu=4.0))
    calls = f.calls("RunInstances")
    assert len(calls) == 1 and calls[0]["MaxCount"] == "3" and calls[0]["InstanceType"] == "t3.large"
    assert calls[0]["ClientToken"] == token("sh-004", "/0/3")
    assert calls[0]["LaunchTemplate.LaunchTemplateId"] == "lt-004"
    assert len(f.provider.instances) == 3 and f.invites[0]["max_uses"] == 3


@case
def capacity_memory(f):
    f.run(shortage(memory="14Gi"))
    assert len(f.calls("RunInstances")) == 1 and f.calls("RunInstances")[0]["MaxCount"] == "3"


@case
def capacity_largest_pod_and_architecture(f):
    f.run(shortage(cpu=2.1, largest_pod={"cpu": 2.1, "memory": "10Gi"}, architectures=["arm64"]))
    assert f.calls("RunInstances")[0]["InstanceType"] == "m7g.xlarge"
    f.run(shortage(102, largest_pod={"cpu": 16, "memory": "100Gi"}))
    assert len(f.calls("RunInstances")) == 1


@case
def capacity_pending_joins_and_maximum(f):
    f.run(shortage(cpu=30, machines=3, joining=1))
    assert f.calls("RunInstances") == [] and f.invites == []
    f.run(shortage(102, cpu=30, machines=2, joining=1))
    assert len(f.provider.instances) == 1 and f.calls("RunInstances")[0]["MaxCount"] == "1"
    assert f.calls("RunInstances")[0]["ClientToken"] == token("sh-004", "/1/1")


@case
def capacity_enrolled_and_tagged(f):
    registered = f.provider.seed_instance()
    pending = f.provider.seed_instance()
    f.provider.seed_instance(cluster="other-fixture-cluster")
    f.machines = {
        MACHINE: wire_machine(MACHINE, registered),
        "controller": wire_machine("controller", None, role="controller"),
    }
    f.run(shortage(cpu=3.0, machines=1, joining=1))
    assert len(f.calls("RunInstances")) == 1 and f.calls("RunInstances")[0]["ClientToken"] == token("sh-004", "/2/1")
    assert set(f.provider.instances).issuperset({registered, pending}) and f.invites[0]["max_uses"] == 1


@case
def capacity_replay_and_growth(f):
    f.run(shortage(cpu=3.0))
    original = set(f.provider.instances)
    assert len(original) == 2
    f.run(shortage(cpu=3.0))
    f.run(shortage(102, cpu=3.0))
    assert set(f.provider.instances) == original and len(f.calls("RunInstances")) == 1
    f.run(shortage(103, cpu=20.0))
    assert len(f.provider.instances) == 4 and len(original & set(f.provider.instances)) == 2
    assert [a["ClientToken"] for a in f.calls("RunInstances")] == [
        token("sh-004", "/0/2"), token("sh-004", "/2/2"),
    ]


@case
def capacity_required_subnet_and_launch_template_name(f):
    env = job(launch_template="worker-fixture")["env"]
    f.run(shortage(required_zone=ZONE_B, preferred_zone=ZONE_A), config=env)
    request = f.calls("RunInstances")[0]
    assert request["SubnetId"] == SUBNET_B and request["LaunchTemplate.LaunchTemplateName"] == "worker-fixture"
    f.run(shortage(102, cpu=5, required_zone="us-east-1c"), config=env)
    assert len(f.calls("RunInstances")) == 1 and len(f.invites) == 1


@case
def capacity_preferred_subnet_and_fallback(f):
    f.run(shortage(preferred_zone=ZONE_B))
    f.run(shortage(102, cpu=3, preferred_zone="us-east-1c"))
    assert [args["SubnetId"] for args in f.calls("RunInstances")] == [SUBNET_B, SUBNET_A]


@case
def capacity_actual_subnet_mismatch(f):
    f.provider.subnet_zones = {SUBNET_A: ZONE_B, SUBNET_B: ZONE_A}
    f.run(shortage(required_zone=ZONE_A), error="configured subnet zones do not match EC2")
    assert f.calls("DescribeSubnets") and not f.calls("RunInstances") and not f.invites


@case
def capacity_unsupported_labels(f):
    reason = f.run(shortage(requires={"gpu": "yes"}))
    assert "unsupported required machine labels" in reason and not f.provider.calls and not f.invites
    f.run(shortage(102, requires={"nca-launched-by": "aws-handler"}))
    assert len(f.provider.instances) == 1


@case
def capacity_lost_reply_controller_failover(f):
    f.provider.drop_after = "RunInstances"
    f.run(shortage(cpu=2), error="Connection was closed")
    original = set(f.provider.instances)
    assert len(original) == 2
    f.failover()
    f.run(shortage(102, cpu=2))
    assert set(f.provider.instances) == original and len(f.calls("RunInstances")) == 1 and len(f.invites) == 1


@case
def attempt_budget(f):
    f.run(shortage(), attempt_ms=59_000, error="attempt needs at least 60 seconds")
    f.run(f.idle_worker(), attempt_ms=659_000, error="attempt needs at least 660 seconds")
    f.run(volume("create"), attempt_ms=329_000, error="attempt needs at least 330 seconds")
    assert not f.invites and not f.drain_posted.is_set() and not f.terminals and not f.provider.mutations


@case
def idle_worker_floor(f):
    notice = f.idle_worker()
    event_at_floor = event("machine.idle", 149, {**notice["data"], "machines": 1})
    f.run(event_at_floor)
    assert not f.provider.calls
    f.worker_counts = [1]
    f.run(notice)
    assert not f.drain_posted.is_set() and not f.provider.mutations
    f.worker_counts = [2, 1]
    f.run(notice)
    assert f.drain_posted.is_set() and not f.provider.mutations
    statuses = [r["worker_count"] for r in f.records if r["action"] == "drain_status"]
    assert statuses == [1, 2, 1]


@case
def idle_unsafe_and_timed_out_drain(f):
    notice = f.idle_worker()
    for reason in ("unsafe", "timeout"):
        f.drain_outcome = reason
        f.run(notice)
    assert f.drain_posted.is_set() and f.drain_state == "failed"
    assert not f.provider.mutations and len(f.machines) == 2


@case
def idle_successful_drain(f):
    notice = f.idle_worker()
    f.run(notice)
    assert f.mutations("TerminateInstances") == [[notice["data"]["instance_id"]]] and len(f.machines) == 1
    timeline = [r["action"] for r in f.records]
    drain = timeline.index(f"POST /v3/machines/{MACHINE}:drain")
    terminate = timeline.index("TerminateInstances")
    remove = timeline.index(f"DELETE /v3/machines/{MACHINE}")
    assert drain < terminate < remove


@case
def idle_unmanaged_instance(f):
    notice = f.idle_worker()
    notice["data"]["instance_id"] = f.provider.seed_instance(cluster="other-fixture-cluster")
    f.run(notice)
    assert not f.drain_posted.is_set() and not f.provider.mutations


def replay_lost_volume_reply(f, action, notice):
    f.provider.drop_after = action
    f.run(notice, error="Connection was closed")
    assert not f.terminals
    mutations = f.mutations(action)
    assert len(mutations) == 1
    f.failover()
    f.run({**notice, "id": notice["id"] + 1, "cursor": notice["id"] + 1})
    assert f.mutations(action) == mutations
    request = notice["data"]["request_id"]
    assert f.accepted(request) == 1
    return f.terminals[request]["body"]


@case
def ebs_create_lost_reply(f):
    answer = replay_lost_volume_reply(f, "CreateVolume", volume("create"))
    created = f.mutations("CreateVolume")[0][0]
    assert list(f.provider.volumes) == [created] and f.provider.volumes[created]["size"] == 2
    assert answer == {"external_id": created} and f.mutations("AttachVolume") == [[created, INSTANCE]]
    request = f.calls("CreateVolume")[0]
    assert request["ClientToken"] == token("op-create") and request["Size"] == "2"
    f.run(volume("create", 202))
    assert f.accepted("op-create") == 1 and len(f.provider.volumes) == 1


@case
def ebs_create_lost_reply_with_stale_tag_lookup(f):
    f.provider.drop_after = "CreateVolume"
    f.run(volume("create"), error="Connection was closed")
    assert not f.terminals
    created = f.mutations("CreateVolume")[0][0]
    f.failover()
    f.provider.hide_volumes = 1
    f.run(volume("create", 201))
    args = f.calls("CreateVolume")
    assert len(args) == 2 and args[0] == args[1] and args[0]["ClientToken"] == token("op-create")
    assert f.mutations("CreateVolume") == [[created]] and list(f.provider.volumes) == [created]
    assert f.mutations("AttachVolume") == [[created, INSTANCE]]
    assert f.accepted("op-create") == 1 and f.terminals["op-create"]["body"] == {"external_id": created}


@case
def ebs_attach_lost_reply(f):
    disk = f.provider.seed_volume()
    answer = replay_lost_volume_reply(f, "AttachVolume", volume("attach", external_id=disk))
    assert answer == {"external_id": disk} and f.mutations("AttachVolume") == [[disk, INSTANCE]]
    assert f.provider.volumes[disk]["attachmentSet"][0]["instanceId"] == INSTANCE


@case
def ebs_detach_lost_reply(f):
    disk = f.provider.seed_volume(attached=INSTANCE)
    answer = replay_lost_volume_reply(f, "DetachVolume", volume("detach", external_id=disk, force=False))
    assert answer == {} and f.provider.volumes[disk]["status"] == "available"
    assert f.calls("DetachVolume") == [{"VolumeId": disk, "InstanceId": INSTANCE, "Force": "false"}]


@case
def ebs_resize_lost_reply(f):
    disk = f.provider.seed_volume(attached=INSTANCE)
    answer = replay_lost_volume_reply(f, "ModifyVolume", volume("resize", external_id=disk, size="3.1Gi"))
    assert answer == {} and f.provider.volumes[disk]["size"] == 4
    assert f.calls("ModifyVolume") == [{"VolumeId": disk, "Size": "4"}]


@case
def ebs_delete_lost_reply(f):
    disk = f.provider.seed_volume(attached=INSTANCE)
    answer = replay_lost_volume_reply(f, "DeleteVolume", volume("delete", external_id=disk))
    assert answer == {} and not f.provider.volumes
    assert f.calls("DetachVolume") == [{"VolumeId": disk, "InstanceId": INSTANCE, "Force": "true"}]
    assert f.calls("DeleteVolume") == [{"VolumeId": disk}, {"VolumeId": disk}]


@case
def efs_create_and_nfs_resolution(f):
    notice = volume("create", type="shared")
    f.provider.drop_after = "CreateAccessPoint"
    f.run(notice, error="Connection was closed")
    f.failover()
    # Force the second notice to exercise the provider token rather than succeeding via lookup.
    f.provider.hide_access_points = 1
    f.run(volume("create", 201, type="shared"))
    original = next(iter(f.provider.access_points))
    assert list(f.provider.access_points) == [original]
    args = f.calls("CreateAccessPoint")
    assert len(args) == 2 and args[0] == args[1] and args[0]["ClientToken"] == token("op-create")
    root = f"/nca/{CLUSTER_ID}/{VOLUME}"
    assert args[0]["RootDirectory"]["Path"] == root
    resolution = {"external_id": original, "nfs": f"{FILE_SYSTEM}.efs.{REGION}.amazonaws.com:{root}"}
    f.run(volume("attach", 202, type="shared", external_id=original))
    assert f.terminals["op-create"]["body"] == f.terminals["op-attach"]["body"] == resolution
    assert f.accepted("op-create") == f.accepted("op-attach") == 1
    assert not f.calls("AttachVolume") and not f.calls("CreateVolume")
    answer = replay_efs_delete(f, original)
    assert answer == {} and not f.provider.access_points


def replay_efs_delete(f, point):
    f.provider.drop_after = "DeleteAccessPoint"
    f.run(volume("delete", 203, type="shared", external_id=point), error="Connection was closed")
    assert "op-delete" not in f.terminals
    f.failover()
    f.run(volume("delete", 204, type="shared", external_id=point))
    assert f.mutations("DeleteAccessPoint") == [[point]] and f.accepted("op-delete") == 1
    return f.terminals["op-delete"]["body"]


@case
def efs_unconfigured(f):
    f.run(volume("create", type="shared"), config=job(efs=None)["env"])
    assert f.accepted("op-create") == 1 and f.terminals["op-create"]["result"] == "failed"
    assert not f.provider.calls


@case
def event_id_token_negative_control(f):
    source = HANDLER.read_text(encoding="utf-8")
    marker = 'ClientToken=token(self.event.cluster_id, d["request_id"]),'
    assert source.count(marker) == 2
    control = Path(f.directory.name) / "event_id_control.py"
    control.write_text(source.replace(marker, "ClientToken=token(self.event.cluster_id, self.event.id),"), encoding="utf-8")
    f.provider.drop_after = "CreateAccessPoint"
    f.run(volume("create", type="shared"), handler=control, error="Connection was closed")
    f.failover()
    f.provider.hide_access_points = 1
    f.run(volume("create", 201, type="shared"), handler=control)
    assert len(f.provider.access_points) == 2 and len(f.mutations("CreateAccessPoint")) == 2
    assert [args["ClientToken"] for args in f.calls("CreateAccessPoint")] == [token("200"), token("201")]
    f.record("fixture", "negative_control_detected_duplicate", resource_ids=list(f.provider.access_points))


@case
def attachment_during_ten_minute_drain(f):
    notice = f.idle_worker()
    f.drain_outcome = "running"
    clock = Path(f.directory.name) / "clock"
    clock.write_text("0", encoding="ascii")
    proc = f.launch(notice, elapsed=clock)
    assert f.drain_posted.wait(5), "the drain did not become active"
    eligible = time.monotonic()
    disk = f.provider.seed_volume()
    f.run(volume("attach", external_id=disk))
    assert f.drain_polled.wait(5), "the drain attempt did not poll while active"
    assert proc.poll() is None and f.drain_state == "running"
    assert f.accepted("op-attach") == 1 and f.mutations("AttachVolume") == [[disk, INSTANCE]]
    attach_at = next(r["seconds"] for r in f.records if r["action"] == "AttachVolume")
    attach_latency = attach_at - (eligible - f.started)
    assert 0 <= attach_latency <= 10
    estimate = time.monotonic() - f.started + 600
    f.record("fixture", "drain_virtual_clock_advanced", virtual_seconds=600,
             attachment_start_after_eligibility_s=round(attach_latency, 4))
    # Replace atomically so the responder can always parse the clock between reads.
    path = clock.with_suffix(".next")
    path.write_text("600", encoding="ascii")
    path.replace(clock)
    f.drain_release.set()
    f.result(proc)
    elapsed = time.monotonic() - f.started + 600
    assert estimate <= elapsed < 900 and f.mutations("TerminateInstances") == [[notice["data"]["instance_id"]]]
    assert len(f.machines) == 1
    f.record("fixture", "drain_cleanup", simulated_elapsed_s=round(elapsed, 4))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("cases", nargs="*", metavar="CASE")
    args = parser.parse_args()
    if unknown := set(args.cases) - CASES.keys():
        parser.error(f"unknown cases: {', '.join(sorted(unknown))}")
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("run in a network namespace with only loopback, e.g. Docker --network none")
    try:
        socket.getaddrinfo("192.0.2.1", 443)
    except OSError as error:
        assert "blocked by the test network guard" in str(error)
    else:
        raise RuntimeError("loopback guard allowed a non-loopback lookup")
    if PACKAGED:
        if not os.environ.get("VVOL004_IMAGE_REF") or not re.fullmatch(
            r"[a-z0-9./:-]+@sha256:[0-9a-f]{64}", FIXTURE_IMAGE
        ):
            parser.error("set VVOL004_IMAGE_REF to the verified digest reference")
        installed = metadata.distribution("nabedra-container-apps")
        expected = installed.locate_file("nabedra_container_apps/aws.py")
        if installed.version != "1.2.0" or Path(aws.__file__).resolve() != Path(expected).resolve():
            raise RuntimeError("packaged replay requires the installed candidate SDK")
    names = args.cases or list(CASES)
    failures = 0
    boto = {"boto3": boto3.__version__, "botocore": botocore.__version__}
    handler_sha256 = hashlib.sha256(HANDLER.read_bytes()).hexdigest()
    mode = "packaged" if PACKAGED else "source"
    print(f"{mode.capitalize()} responder replay, Python {sys.version.split()[0]}, {boto}", flush=True)
    with args.out.open("w", encoding="utf-8") as out:
        for name in names:
            with Fixture() as f:
                try:
                    CASES[name](f)
                    result = "pass"
                except Exception:
                    failures += 1
                    result = "fail"
                    traceback.print_exc()
                row = {
                    "case": name, "verdict": result, "dependencies": boto, "handler_sha256": handler_sha256,
                    "calls": f.records, "responder": mode, "image": FIXTURE_IMAGE,
                }
                out.write(json.dumps(row, sort_keys=True) + "\n")
                out.flush()
                print(f"{result.upper()} {name}", flush=True)
    print(f"{len(names) - failures}/{len(names)} cases passed", flush=True)
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
