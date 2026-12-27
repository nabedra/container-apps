#!/usr/bin/env python3
"""VCTL-007. Run from a Linux clone with NCA_BIN and PY_HOME set, without credentials."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from cloud import BASE, HERE, PY, ZONES, Stack, boot, cli, docker, on, record

ROOT = HERE.parents[5]
STACKS = ROOT / "aws-handler/stacks"
sys.path[:0] = [str(ROOT / "aws-handler"), str(ROOT / "sdk/python/src")]
# Reuse the CloudFormation parser and process-wide network guard, not the previous record's checks.
parser = runpy.run_path(str(ROOT / "docs/testing/1.2.9/daemon/helpers/VRLT-010/check.py"))
from nca_aws import machines
from nabedra_container_apps import _machines


def templates():
    sources = {}
    with tempfile.TemporaryDirectory() as work:
        out = Path(work) / "aws-handler/stacks"
        shutil.copytree(STACKS, out)
        shutil.copytree(ROOT / "daemon/release-keys", Path(work) / "daemon/release-keys")
        subprocess.run([sys.executable, str(out / "render.py")], check=True, capture_output=True)
        for layout in ("small", "resilient"):
            path = layout + ".yaml"
            data = (out / path).read_bytes()
            assert data == (STACKS / path).read_bytes()
            t = parser["load_template"](layout)
            sources[layout] = parser["provider_source"](t)
            props = {k: v.get("Properties", {}) for k, v in t["Resources"].items()}
            assert props["Cluster"]["Controller"] == {"Ref": "ControllerProfile"}
            assert props["ControllerProfile"]["Roles"] == [{"Ref": "ControllerRole"}]
            if layout == "resilient":
                assert props["Cluster"]["Worker"] == {"Ref": "WorkerProfile"}
                assert props["WorkerProfile"]["Roles"] == [{"Ref": "WorkerRole"}]
                for role in ("ControllerRole", "WorkerRole"):
                    statements = props[role]["Policies"][0]["PolicyDocument"]["Statement"]
                    read, = [s for s in statements if s["Action"] == "secretsmanager:GetSecretValue"]
                    assert read["Condition"]["StringEquals"] == {"aws:ResourceTag/For": "$"+"{ec2:SourceInstanceARN}"}
                    for action in ("secretsmanager:PutSecretValue", "ec2:RunInstances"):
                        assert any(action in s["Action"] for s in statements) == (role == "ControllerRole")
                rules = props["AppGroup"]["SecurityGroupIngress"]
                assert {r["FromPort"] for r in rules} == {80, 443, 7401}
                assert all(r["SourceSecurityGroupId"] == {"Ref": "PublicClients"} for r in rules)
                assert props["Api"]["Scheme"] == "internal" and props["ApiTargets"]["Port"] == 7400
                for target in ("HttpTargets", "HttpsTargets"):
                    assert (props[target]["HealthCheckPort"], props[target]["HealthCheckPath"]) == ("7401", "/ready")
            else:
                rules = props["ClusterGroup"]["SecurityGroupIngress"]
                assert {r["FromPort"] for r in rules if r.get("CidrIp") == "0.0.0.0/0"} == {80, 443}
                assert [r["SourceSecurityGroupId"] for r in rules if r["FromPort"] == 7400] == [{"Ref": "AdminClients"}]
            record(layout + "-template", bytes=len(data), identical=True, sha256=hashlib.sha256(data).hexdigest())
    return sources


def workers():
    """Follow a forged controller request through the real handler, SDK role selection and launcher."""
    ec2 = Mock()
    ec2.get_paginator.return_value.paginate.return_value = [{"Reservations": []}]
    ec2.describe_images.return_value = {"Images": [{"ImageId": "ami-01"}]}
    ec2.describe_instance_types.return_value = {"InstanceTypes": [
        dict(InstanceType="m7i.large", MemoryInfo={"SizeInMiB": 8192}, VCpuInfo={"DefaultVCpus": 2},
             ProcessorInfo={"SupportedArchitectures": ["x86_64"]})]}
    ec2.describe_subnets.return_value = {"Subnets": [
        dict(SubnetId="subnet-01", AvailabilityZone=ZONES[0], VpcId="vpc-01", State="available")]}
    ec2.describe_route_tables.return_value = {"RouteTables": [dict(
        VpcId="vpc-01", Associations=[{"Main": True}],
        Routes=[dict(DestinationCidrBlock="0.0.0.0/0", TransitGatewayId="local", State="active")])]}
    instance = "i-00000000000000001"
    ec2.run_instances.return_value = {"Instances": [dict(InstanceId=instance)]}
    ec2.describe_instances.return_value = {"Reservations": [ec2.run_instances.return_value]}
    cluster = Mock()
    cluster.machines.list.return_value = []
    cluster.machines.invite = _machines.MachineCollection(NS(endpoint="local")).invite
    cluster.machine_scale.get.return_value = NS(min=1, max=3, workers=0, joining=0, zones=ZONES, impaired_zones=[])
    event = NS(id=1, type="capacity.needed", cluster_id="local",
               data=dict(reason="min", needed=1, shortage_id="one", role="controller", profile="controller"))
    env = dict(NCA_AWS_TYPES="m7i.large", NCA_AWS_PRIVATE="true", NCA_AWS_AMI="ami-01",
               NCA_AWS_SUBNETS="subnet-01", NCA_AWS_SECURITY_GROUPS="sg-01")
    with patch.object(machines, "Aws", return_value=NS(ec2=ec2, region="us-east-1")), \
            patch.object(_machines, "issue", return_value=NS(bootstrap="#!/bin/sh\nexit 0")) as issue, \
            redirect_stderr(io.StringIO()):
        machines.run(event, cluster, env)
        issue.assert_called_once()
        _, route, body = issue.call_args.args
        assert route == "/v3/machines:invite" and body["role"] == "worker" and body["max_uses"] == 1
        ec2.run_instances.assert_called_once()
        request = ec2.run_instances.call_args.kwargs
        assert "IamInstanceProfile" not in request and request["MaxCount"] == 1
        raw = dict(InstanceId=instance, Tags=request["TagSpecifications"][0]["Tags"], State={"Name": "running"})
        ec2.describe_instances.return_value = {"Reservations": [{"Instances": [raw]}]}
        event.data = dict(machine_id="m", labels=machines.LABELS, instance_id=instance)
        worker = dict(id="m", role="worker", instance_id=instance, cloud="aws", constraint="worker",
                      voter=False, raft_role=None, ingress=False, labels=machines.LABELS, state="unreachable")
        trusted = NS(**{**worker, "role": "controller", "constraint": "controller", "voter": True})
        for kind in ("machine.idle", "machine.lost"):
            event.type = kind
            cluster.machines.get.return_value = trusted
            machines.run(event, cluster, env)
            cluster.machines.drain.assert_not_called()
            # Authority changes while waiting for drain completion or provider confirmation.
            if kind == "machine.lost":
                raw["State"]["Name"] = "terminated"
            cluster.machines.get.side_effect = [NS(**worker), trusted]
            machines.run(event, cluster, env)
            assert cluster.machines.get.call_count == 3
            cluster.machines.get.reset_mock(side_effect=True)
            if kind == "machine.idle":
                cluster.machines.drain.assert_called_once()
                cluster.machines.drain.reset_mock()
        ec2.run_instances.assert_called_once()
        ec2.terminate_instances.assert_not_called()
        cluster.machines.remove.assert_not_called()
        record("handler", invitations=[body["role"]], worker_runs=1, trusted_runs=0, protected_events=4,
               delayed_rechecks=2, terminations=0, removals=0)


def scale(host, ip, repeat_zero=True):
    key = cli(host, "token", "create", "--scope", "infrastructure")["value"]
    cli(host, "context", "add", "helper", "--endpoint", ip + ":7400", "--api-key-stdin", stdin=key)
    assert cli(host, "cluster", "status", context="helper")["machine_count"] == 1

    def census(mode="count"):
        return json.loads(on(host, PY, "/machine.py", mode).stdout)

    assert census("insert") == [501, 1, 0, 0]
    plan = ["machine", "plan", "--layout", "external", "--zones", ",".join(ZONES), "--budget"]
    def rejection(case, op, body, status, code, expiry=None, **extra):
        data = json.dumps(dict(op=op, body=body, **extra))
        observed = json.loads(on(host, PY, "/machine.py", "probe", stdin=data).stdout)
        now = observed.pop("now")
        if expiry:
            observed["past_expiry_ms"] = now - expiry
        record(case, **observed)
        assert observed["status"] == status and observed["code"] == code and observed["placements"] == 0
        assert expiry is None or now > expiry

    for authority, budget in (("local", "0"), ("helper", "2")):
        if authority == "local":
            if not repeat_zero:
                continue
            assert cli(host, *plan, budget)["placements"] == []
        else:
            rejection("infrastructure", "plan", dict(layout="external", zones=ZONES, budget=2,
                      predecessor=None, expires_in=3600000), 403, "forbidden", bearer=key)
        status = cli(host, "cluster", "status")
        assert status["machine_count"] == 501 and status["voters_current"] == 1
        assert status["voters_target"] == 3 and status["voter_blocker"] == "need 2 trusted machines"
        assert census() == [501, 1, 0, 0]
        record("external", role=authority, budget=int(budget), workers=500, voters=1, target=3,
               shortage=status["voter_blocker"], reservations=0, launches=0)
    rows = cli(host, *plan, "2", "--expires-in", "5s")["placements"]
    assert len(rows) == 2 and {p["zone"] for p in rows} == set(ZONES[1:])
    assert all(p["profile"] == "controller" and p["predecessor"] is None for p in rows)
    assert census() == [501, 1, 0, 2]
    record("external", role="local", budget=2, workers=500, requested=len(rows), zones=sorted(p["zone"] for p in rows))
    claim = ["machine", "claim", "--reservation", rows[0]["reservation"], "--instance-id"]
    valid = cli(host, *claim, "i-00000000000000081")
    assert valid["scope"] == "join-as-controller" and valid["uses_left"] == 1
    rejection("wrong-instance", "claim", dict(reservation=rows[0]["reservation"],
              instance_id="i-00000000000000082"), 409, "conflict")
    time.sleep(max(0, rows[1]["expires_at"] / 1000 - time.time() + .2))
    rejection("expired", "claim", dict(reservation=rows[1]["reservation"],
              instance_id="i-00000000000000083"), 409, "conflict", expiry=rows[1]["expires_at"])
    record("claims", correct="single-use", wrong_instance="conflict", expired="conflict")


def race(stack, installer):
    """Two provisioners submit the same replacement to different live controllers."""
    old = installer.nodes["cB"]
    barrier = threading.Barrier(2)
    args = ["machine", "plan", "--layout", "resilient", "--zones", ",".join(ZONES),
            "--budget", "1", "--predecessor", old["machine"]]

    def submit(slot):
        host = stack.hosts[installer.nodes[slot]["id"]]
        barrier.wait(timeout=10)
        return cli(host, *args)["placements"]

    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(submit, ("cA", "cC")))
    assert a == b and len(a) == 1
    placement, = a
    assert (placement["zone"], placement["profile"], placement["predecessor"]) == (
        old["zone"], "controller", old["machine"])
    # Another administrator must not collect or duplicate the first owner's reservation.
    first = installer.nodes["cA"]
    host = stack.hosts[first["id"]]
    cli(host, "context", "add", "second", "--endpoint", first["ip"] + ":7400",
        "--api-key-stdin", stdin=stack.values[0])
    assert cli(host, *args, context="second")["placements"] == []
    installer.state["lease"] = time.time() + 100
    installer.replacement(old, "cB-2")
    candidate = installer.launch("next")
    assert candidate["token"] == placement["reservation"] and candidate["id"] != old["id"]
    assert len(stack.instances) == 7 and len(stack.requests) == 8
    record("replacement", submissions=2, reservations=1, other_admin_reservations=0, instances=1,
           predecessor="cB", profile=candidate["profile"], zone=candidate["zone"])


def install(stack):
    installer = stack.installer()
    result = installer.execute()
    if result["Status"] != "SUCCESS":
        record("installer-error", reason=result["Reason"])
        raise AssertionError()
    first = installer.nodes["cA"]
    if not stack.resilient:
        assert len(stack.instances) == len(stack.requests) == 1 and not stack.plans
        record("small", instances=1, placements=0)
        scale(stack.hosts[first["id"]], first["ip"])
        assert len(stack.requests) == 1
        return
    assert len(stack.instances) == 6 and len(stack.plans) == 5
    assert sorted(Counter(r["ClientToken"] for r in stack.requests).values()) == [1, 1, 1, 1, 1, 2]
    controllers = [n for n in installer.nodes.values() if n["profile"] == "controller"]
    ingress = [n for n in installer.nodes.values() if n["profile"] == "ingress"]
    assert len(controllers) == len(ingress) == 3
    assert {n["zone"] for n in controllers} == {n["zone"] for n in ingress} == set(ZONES)
    assert sum(r["profile"] == "controller" for r in stack.plans.values()) == 2
    assert all(p["predecessor"] is None for p in stack.plans.values())
    assert stack.registrations == ({("api", n["id"]) for n in controllers} |
                                   {(g, n["id"]) for g in ("http", "https") for n in ingress})
    assert stack.ready == {n["id"] for n in ingress}
    assert len(set(stack.deliveries)) == 5 and not stack.store and len(set(stack.values)) == 6
    assert not any(value in msg for value in stack.values for msg in stack.messages)
    status = cli(stack.hosts[first["id"]], "cluster", "status")
    assert status["voter_zones"] == status["voters_current"] == status["voters_ready"] == 3
    assert set(status["voter_ids"]) == {n["machine"] for n in controllers}
    assert status["machine_count"] == 6
    record("resilient", hosts=6, voters=3, voter_zones=status["voter_zones"], missing_after_setup=2,
           ingress=3, ready_before_registration=len(stack.ready), registrations=len(stack.registrations),
           private_joins=5, secret_leaks=0, replayed_launch=1, duplicate_instances=0)
    stack.event.update(RequestId="update", RequestType="Update")
    second = stack.installer()
    assert second.execute() == result and len(stack.requests) == 7 and len(stack.instances) == 6
    record("resilient-again", additional_launches=0, same_outputs=True)
    race(stack, second)


def main():
    assert __debug__ and not str(ROOT).startswith("/mnt/")
    binary = Path(os.environ["NCA_BIN"])
    record("environment", commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
           binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(), kernel=os.uname().release,
           python=sys.version.split()[0], docker=docker("version", "--format", "{{.Server.Version}}").stdout.strip())
    diagnostic = sys.argv[1:] == ["--diagnose"]
    sources = {} if diagnostic else templates()
    failures = []
    network = "vctl007-" + str(os.getpid())
    docker("network", "create", "--internal", "--subnet", "172.31.207.0/24", network)
    try:
        for case in (("workers", "external") if diagnostic else ("workers", "small", "resilient")):
            stack = None
            try:
                if case == "workers":
                    workers()
                elif case == "external":
                    host, ip = network + "-external", BASE + "10"
                    try:
                        boot(host, network, ip, "i-0000000000000000a", ZONES[0])
                        cli(host, "setup", "--name", "local", "--advertise", ip + ":7400", "--api-name", ip)
                        scale(host, ip, repeat_zero=False)
                    finally:
                        docker("rm", "-fv", host, check=False)
                else:
                    stack = Stack(sources[case], case, network)
                    install(stack)
            except Exception as error:
                failures.append(case)
                record(case + "-error", error=type(error).__name__,
                       frames=[Path(f.filename).name + " " + str(f.lineno) for f in traceback.extract_tb(error.__traceback__)])
            finally:
                if stack:
                    stack.clean()
    finally:
        docker("network", "rm", network)
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
