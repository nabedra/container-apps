#!/usr/bin/env python3
"""Frozen VRLT-004 offline observation. EC2 and cluster APIs are local substitutes."""

import argparse
import copy
import dataclasses
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace


ROOT = Path.cwd()
sys.path.insert(0, str(ROOT / "aws-handler"))
sys.path.insert(0, str(ROOT / "sdk/python/src"))
CLUSTER = "simulated-cluster"
AMI = "ami-00000000000000001"
GROUP = "sg-11111111111111111"
SUBNET = "subnet-11111111111111111"
ZONE = "us-east-1a"
VPC = "vpc-11111111111111111"
ENI = "eni-11111111111111111"


def emit(event, **details):
    print(json.dumps({"event": event, **details}, sort_keys=True), flush=True)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def guard():
    def audit(event, args):
        if event == "socket.connect":
            if not isinstance(args[1], tuple) or args[1][0] not in ("127.0.0.1", "::1"):
                raise RuntimeError("non-local network connection")
        elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
            if args[0] not in ("127.0.0.1", "localhost", "::1"):
                raise RuntimeError("non-local DNS query")
    sys.addaudithook(audit)


class LegacyEC2:
    """Fixed IDs and complete captured request allow comparing the two revisions."""
    def __init__(self):
        self.launches = []
        self.reads = []

    def get_paginator(self, operation):
        require(operation == "describe_route_tables", "unexpected paginator")
        return self

    def paginate(self, *, Filters):
        self.reads.append(Filters)
        require({f["Name"]: f["Values"] for f in Filters} == {
            "tag:nca-cluster": [CLUSTER], "tag:nca-nat": ["pool"],
            "tag:nca-nat-state": ["preferred", "ready"],
        }, "NAT discovery filters changed")
        tags = {"nca-cluster": CLUSTER, "nca-nat": "pool", "nca-nat-subnet": SUBNET,
                "nca-nat-target": ENI, "nca-nat-state": "preferred"}
        yield {"RouteTables": [{"Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
                                "Associations": [{"SubnetId": SUBNET, "Main": False}],
                                "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "State": "active",
                                            "NetworkInterfaceId": ENI}]}]}

    def describe_subnets(self, *, SubnetIds):
        require(SubnetIds == [SUBNET], "unexpected subnet")
        return {"Subnets": [{"SubnetId": SUBNET, "AvailabilityZone": ZONE, "VpcId": VPC}]}

    def describe_images(self, *, ImageIds):
        require(ImageIds == [AMI], "unexpected AMI")
        return {"Images": [{"ImageId": AMI, "Architecture": "x86_64", "State": "available",
                            "RootDeviceName": "/dev/sda1"}]}

    def run_instances(self, **request):
        self.launches.append(copy.deepcopy(request))
        return {"Instances": [{"InstanceId": "i-11111111111111111"}]}

    def describe_instances(self, *, InstanceIds):
        return {"Reservations": [{"Instances": [{"InstanceId": i} for i in InstanceIds]}]}


def legacy():
    from nabedra_container_apps import aws as sdk_aws
    from nca_aws.capacity import MachineType
    from nca_aws.launch import Launcher
    from nca_aws.settings import MachineSettings
    records = {}
    for mode in ("ordinary", "nat"):
        options = {"ami": AMI, "security_groups": [GROUP], "tags": {"team": "fixture"}}
        options.update({"nat": True} if mode == "nat" else {"subnets": [SUBNET]})
        job = sdk_aws.Machines("m7i.large", **options)
        env = dict(job.env)
        settings = MachineSettings.read(env)
        ec2 = LegacyEC2()
        launcher = Launcher(SimpleNamespace(ec2=ec2, region="us-east-1"), settings, CLUSTER)
        places = launcher.places(None, None)
        launcher.start([MachineType("m7i.large", frozenset({"x86_64"}), 2, 8 * 1024**3)],
                       places, 1, lambda _: 50, "101", {"nca-settings": settings.fingerprint},
                       lambda: b"#!/bin/sh\nexit 0\n")
        require(len(ec2.launches) == 1, f"{mode}: expected one worker")
        actual = ec2.launches[0]
        if mode == "nat":
            require(actual["NetworkInterfaces"] == [{"SubnetId": SUBNET, "DeviceIndex": 0,
                        "AssociatePublicIpAddress": False, "Groups": [GROUP]}], "NAT interface changed")
            require(len(ec2.reads) == 1, "NAT discovery changed")
        else:
            require(actual["SubnetId"] == SUBNET and "NetworkInterfaces" not in actual and not ec2.reads,
                    "ordinary interface changed")
        fields = dataclasses.asdict(settings)
        fields.pop("private", None)
        actual["UserData"] = hashlib.sha256(actual["UserData"]).hexdigest()
        records[mode] = {"env": env, "settings": fields, "request": actual, "route_reads": ec2.reads}
    return records


def handler_run():
    # Existing harness starts the unmodified handler in its own process with fake credentials,
    # loopback-only sockets, an HTTPS fixture cluster, and the moto EC2 API.
    from tests.harness import HandlerCase, ok
    from tests.test_capacity_and_idle import shortage
    from nabedra_container_apps import aws as sdk_aws
    fixture = HandlerCase()
    fixture.setUp()
    try:
        ec2 = fixture.ec2
        vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
        zones = ["us-east-1a", "us-east-1b", "us-east-1c"]
        subnet_ids = {}
        for index, zone in enumerate(zones):
            sid = ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{index}.0/24",
                                    AvailabilityZone=zone)["Subnet"]["SubnetId"]
            subnet_ids[zone] = sid
            # Deliberately enable the subnet default: the worker's request must override it.
            ec2.modify_subnet_attribute(SubnetId=sid, MapPublicIpOnLaunch={"Value": True})
            table = ec2.create_route_table(VpcId=vpc)["RouteTable"]["RouteTableId"]
            ec2.associate_route_table(RouteTableId=table, SubnetId=sid)
            # An available transit gateway is an accepted private route target; no NAT EC2 machine
            # or gateway is created, and no real network is accessed.
            gateway = ec2.create_transit_gateway()["TransitGateway"]["TransitGatewayId"]
            ec2.create_route(RouteTableId=table, DestinationCidrBlock="0.0.0.0/0",
                             TransitGatewayId=gateway)

        group = ec2.create_security_group(GroupName="fixture", Description="fixture", VpcId=vpc)["GroupId"]
        fixture.fake.on("GET", "/v3/machine-scale", ok({
            "min": 0, "max": 8, "workers": 0, "joining": 0, "zones": zones, "impaired_zones": []
        }))
        base = dict(sdk_aws.Machines("m5.xlarge", ami=AMI, subnets=list(subnet_ids.values()),
                                     security_groups=[group], private=True).env)
        for index, zone in enumerate(zones, 1):
            before = len(fixture.instances())
            before_invites = len(fixture.api.invites)
            # Different shortages, one fit pod each, a verified required zone.
            data = shortage(shortage_id=f"sh-{index}", requested={"cpu": 1, "memory": "1Gi", "disk": "1Gi"},
                            largest_pod={"cpu": 1, "memory": "1Gi", "disk": "1Gi"}, pending_pods=1,
                            required_zone=zone, preferred_zone=zone, eligible_zones=zones,
                            joining=before, machines=0, room=8)
            result = fixture.run_handler(fixture.event("capacity.needed", data, event_id=100+index), **base)
            fixture.assertExit(result)
            fixture.assertNoSecrets(result)
            new = [i for i in fixture.instances() if fixture.tags_of(i).get("nca-event") == str(100+index)]
            require(len(new) == 1 and len(fixture.instances()) == before+1,
                    f"{zone}: did not launch exactly one worker: {fixture._scrub(result.output)}")
            instance = new[0]
            require(instance["SubnetId"] == subnet_ids[zone] and instance["Placement"]["AvailabilityZone"] == zone,
                    f"{zone}: wrong subnet or zone")
            require(not instance.get("PublicIpAddress") and not any(
                n.get("Association", {}).get("PublicIp") for n in instance["NetworkInterfaces"]),
                f"{zone}: simulated instance has a public IPv4")
            require(len(fixture.api.invites) == before_invites+1, f"{zone}: missing invitation")
            invite = fixture.api.invites[-1]
            require(invite["uses_left"] == 1, f"{zone}: invitation is not one-use")
            fixture.assertBootstrap(fixture.user_data(instance["InstanceId"]), invite["bootstrap"])
            emit("private-worker", subnet=instance["SubnetId"], zone=zone, public_ipv4=None,
                 private_ipv4=bool(instance.get("PrivateIpAddress")), invites=1, bootstrap_present=True)
        require(len(fixture.instances()) == 3 and not any(
            any(k == "nca-nat" or k.startswith("nca-nat-") for k in fixture.tags_of(i))
            for i in fixture.instances()), "unexpected EC2 NAT pool instance")
        emit("private-summary", launches=fixture.aws.count("RunInstances"), nat_pool_instances=0)

        template = fixture.launch_template("public-template", ImageId=AMI,
                                           NetworkInterfaces=[{"DeviceIndex": 0, "AssociatePublicIpAddress": True}])
        for number, name, extra, phrase in (
            (201, "public-template", {"NCA_AWS_LAUNCH_TEMPLATE": template}, "public or carrier IP"),
            (202, "private-and-nat", {"NCA_AWS_NAT": "true"}, "choose existing routes"),
        ):
            before = fixture.aws.count("RunInstances")
            before_invites = len(fixture.api.invites)
            data = shortage(shortage_id=f"sh-{number}", required_zone=zones[0], eligible_zones=zones)
            result = fixture.run_handler(fixture.event("capacity.needed", data, event_id=number), **{**base, **extra})
            fixture.assertExit(result)
            fixture.assertNoSecrets(result)
            require(phrase in result.output, f"{name}: wrong refusal: {fixture._scrub(result.output)}")
            require(fixture.aws.count("RunInstances") == before and len(fixture.api.invites) == before_invites,
                    f"{name}: worker request or invite was issued")
            emit("refused", control=name, launch_calls=0, invites=0, reason=phrase)
    finally:
        fixture.doCleanups()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["legacy", "full"])
    parser.add_argument("--out", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    guard()
    if args.mode == "legacy":
        result = legacy()
        emit("legacy", **result)
        if args.out:
            args.out.write_text(json.dumps(result, sort_keys=True, indent=2))
        if args.compare:
            require(json.loads(json.dumps(result)) == json.loads(args.compare.read_text()), "legacy settings or launch request changed")
            emit("legacy-comparison", identical=True, compared=["ordinary", "nat"])
    else:
        handler_run()
        emit("offline-summary", observed=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())