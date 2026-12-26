#!/usr/bin/env python3
"""Frozen PYRLT-001: compare installed wheels and their corresponding handler settings."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

import nabedra_container_apps as sdk
from nabedra_container_apps import App, Cluster, MachineScale, aws, errors

SUBNETS = ["subnet-a", "subnet-b", "subnet-c"]
ZONES = ["eu-west-1a", "eu-west-1b", "eu-west-1c"]
PIN = "example.test/orders@sha256:" + "1" * 64


class Capture:
    def __init__(self):
        self.requests = []

    def request(self, method, path, body, **kwargs):
        self.requests.append((method, path, body))
        return {"id": "fixture", "kind": "batch", "resource_id": "fixture",
                "revision": 1, "action": "created", "changes": []}


def sdk_capture(handler, output):
    sys.path.insert(0, str(handler))
    from nca_aws.settings import MachineSettings, NatSettings
    cluster = Cluster.__new__(Cluster)
    cluster._transport = capture = Capture()
    modern = sdk.__version__ == "1.2.9"
    assert modern or sdk.__version__ == "1.2.8"
    result = {"version": sdk.__version__}

    def batch(*resources):
        cluster.deploy(*resources)
        method, path, body = capture.requests[-1]
        assert (method, path) == ("POST", "/v3/deploy")
        return body

    def machine(job):
        parsed = asdict(MachineSettings.read(job.to_dict()["env"]))
        parsed.pop("private", None)  # legacy setting did not have this field
        return {"declaration": batch(MachineScale(min=1, max=20), job), "settings": parsed}

    result["defaults"] = machine(aws.Machines("m7i.large"))
    args = dict(subnets=SUBNETS, security_groups=["sg-a"], disk="80Gi", spot=True)
    result["configured"] = machine(aws.Machines(["m7i.large", "m7i.2xlarge"], **args))
    pool = aws.Nat(private_subnets=SUBNETS, public_subnet="subnet-d", min=1, max=3)
    worker = aws.Machines("m7i.large", nat=True)
    result["nat"] = {"body": batch(MachineScale(min=1, max=20), worker, pool),
                     "worker": machine(worker), "pool": asdict(NatSettings.read(pool.to_dict()["env"]))}
    app = App("orders", image=PIN, port=8080, env={"MODE": "orders"})
    original = app.to_dict()
    result["apps"] = {}
    for name, scale, route in [("small", 1, "dev.example.test"), ("resilient", 3, "prod.example.test")]:
        changed = app.replace(scale=scale, routes=[route])
        wire = batch(changed)["resources"][0]["spec"]
        assert wire["scale"] == scale and len(wire["routes"]) == 1
        assert wire["routes"] == changed.to_dict()["routes"] and route in json.dumps(wire["routes"])
        assert {k: v for k, v in wire.items() if k not in ("scale", "routes")} == {
            k: v for k, v in original.items() if k not in ("scale", "routes")}
        assert app.to_dict() == original
        result["apps"][name] = wire
    if modern:
        false_job = aws.Machines(["m7i.large", "m7i.2xlarge"], private=False, **args)
        result["explicit_false"] = machine(false_job)
        result["empty"] = batch(MachineScale(min=1, max=20, zones=[]), false_job)
        private = aws.Machines("m7i.large", subnets=SUBNETS, private=True)
        result["private"] = batch(MachineScale(min=3, max=20, zones=ZONES), private)
        assert result["private"]["resources"][0]["spec"]["zones"] == ZONES
        env = result["private"]["resources"][1]["spec"]["env"]
        assert env["NCA_AWS_PRIVATE"] == "true" and "NCA_AWS_NAT" not in env
        assert MachineSettings.read(env).private
        for label, fn in [("private+nat", lambda: cluster.deploy(aws.Machines("m7i.large", private=True, nat=True))),
                          ("duplicate zones", lambda: cluster.deploy(MachineScale(min=3, max=20, zones=[ZONES[0], ZONES[0], ZONES[1]])))]:
            previous = len(capture.requests)
            try:
                fn()
            except errors.ValidationError as e:
                assert len(capture.requests) == previous
                result[label] = {"message": e.message, "deploy_requests": 0}
            else:
                raise AssertionError(f"{label} accepted")
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")


def compare(old, new):
    old, new = (json.loads(path.read_text()) for path in (old, new))
    assert [old["version"], new["version"]] == ["1.2.8", "1.2.9"]
    for key in ("defaults", "configured", "nat", "apps"):
        assert old[key] == new[key], f"{key} changed across wheels"
        print(f"equal: {key}")
    assert new["explicit_false"] == old["configured"]
    assert new["empty"] == old["configured"]["declaration"]
    for key in ("defaults", "configured"):
        print(f"matching {key} handler fingerprint: {new[key]['settings']['fingerprint']}")
    print(f"matching NAT worker fingerprint: {new['nat']['worker']['settings']['fingerprint']}")
    print("empty zones and private=False preserve old deploy wire; three zones and private=True transmitted")
    print("private+nat and duplicate zone declarations rejected with zero deploys")


def unknown(endpoint, key_file):
    # Use a real daemon, not a mock status. Only metadata and EC2 are simulated.
    with Cluster(endpoint, api_key=key_file.read_text().strip()) as cluster:
        cluster.deploy(MachineScale(min=0, max=20))
        before = cluster.machine_scale.get()
        try:
            cluster.deploy(MachineScale(min=0, max=20, zones=[ZONES[0], ZONES[1], "eu-west-1z"]),
                           aws.Machines("m7i.large", subnets=SUBNETS, private=True))
        except errors.ValidationError as e:
            assert "match the requested zones" in e.message, e.message
            print(f"unknown zone rejected: {e.message}")
        else:
            raise AssertionError("unknown zone accepted")
        after = cluster.machine_scale.get()
        assert (after.min, after.max, after.version, after.zones, after.spread, after.capacity) == (
            before.min, before.max, before.version, before.zones, before.spread, before.capacity)
        assert not after.zones and after.spread != "covered" and after.capacity != "verified"
        print("unknown zone control: bounds and coverage unchanged")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    capture = sub.add_parser("capture")
    capture.add_argument("handler", type=Path)
    capture.add_argument("output", type=Path)
    cmp = sub.add_parser("compare")
    cmp.add_argument("old", type=Path)
    cmp.add_argument("new", type=Path)
    live = sub.add_parser("unknown")
    live.add_argument("endpoint")
    live.add_argument("key_file", type=Path)
    args = parser.parse_args()
    if args.mode == "capture":
        sdk_capture(args.handler, args.output)
    elif args.mode == "compare":
        compare(args.old, args.new)
    else:
        unknown(args.endpoint, args.key_file)
