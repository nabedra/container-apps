"""Replay the captured capacity event through the AWS handler without AWS access."""
import contextlib
import dataclasses
import io
import json
from pathlib import Path
import sys
import traceback
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[6]
sys.path[:0] = [str(ROOT / "aws-handler"), str(ROOT / "sdk/python/src")]
from nabedra_container_apps import Event
from nca_aws import machines

AMD, ARM = "m7a.large", "m7g.large"


class EC2:
    def __init__(self):
        self.launches = []

    def get_paginator(self, operation):
        assert operation == "describe_instances"
        return SimpleNamespace(paginate=lambda **kw: [{"Reservations": []}])

    def describe_instance_types(self, InstanceTypes):
        def row(name):
            capable = name not in (AMD, ARM)
            return dict(InstanceType=name, MemoryInfo=dict(SizeInMiB=16384 if capable else 8192),
                        VCpuInfo=dict(DefaultVCpus=4 if capable else 2),
                        ProcessorInfo=dict(SupportedArchitectures=["arm64" if name == ARM else "x86_64"],
                                           SupportedFeatures=["nested-virtualization"] if capable else []))
        return {"InstanceTypes": list(map(row, InstanceTypes))}

    def describe_images(self, Filters, **kw):
        arch = next(f["Values"][0] for f in Filters if f["Name"] == "architecture")
        return {"Images": [dict(ImageId="ami-01", Architecture=arch)]}

    def describe_subnets(self, SubnetIds):
        return {"Subnets": [dict(SubnetId=SubnetIds[0], AvailabilityZone="us-east-1a", VpcId="vpc-01")]}

    def run_instances(self, **kw):
        assert kw["MinCount"] == kw["MaxCount"] == 1
        self.launches.append((kw["InstanceType"], kw.get("CpuOptions", {}).get("NestedVirtualization")))
        return {"Instances": [dict(InstanceId="i-01")]}

    def describe_instances(self, InstanceIds):
        return {"Reservations": [{"Instances": [dict(InstanceId="i-01")]}]}


def launch(event, supported):
    ec2 = EC2()
    scale = SimpleNamespace(zones=[], max=10)
    cluster = SimpleNamespace(machine_scale=SimpleNamespace(get=lambda: scale), machines=SimpleNamespace(
        list=list, invite=lambda **kw: SimpleNamespace(bootstrap="true")))
    env = dict(NCA_AWS_TYPES=",".join([AMD, ARM, supported]),
               NCA_AWS_SECURITY_GROUPS="sg-01", NCA_AWS_SUBNETS="subnet-01")
    with patch.object(machines, "Aws", return_value=SimpleNamespace(ec2=ec2, region="us-east-1")), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        machines.run(event, cluster, env)
    (request,) = ec2.launches
    return request


def main():
    event = Event._from_wire(json.load(sys.stdin))
    assert event.type == "capacity.needed" and event.data["sandbox"] is True
    assert event.data["architectures"] == ["amd64"]
    for family in "c7i m7i r7i c8i m8i r8i x8i i7i".split():
        name = family + ".xlarge"
        sandbox = launch(event, name)
        ordinary = []
        for arch in ("amd64", "arm64"):
            data = dict(event.data, architectures=[arch])
            del data["sandbox"]
            ordinary.append(launch(dataclasses.replace(event, data=data), name))
        print("sandbox", *sandbox, "ordinary", *ordinary)
        assert sandbox == (name, "enabled") and ordinary == [(AMD, None), (ARM, None)]


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("provider", type(error).__name__,
              [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(error.__traceback__)[-6:]])
        sys.exit(1)
