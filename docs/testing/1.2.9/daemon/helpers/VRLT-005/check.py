#!/usr/bin/env python3
"""Offline VRLT-005 route ownership and broken-zone observation."""
import collections
import json
from pathlib import Path
import sys

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT / "aws-handler"))
sys.path.insert(0, str(ROOT / "sdk/python/src"))
from tests.harness import HandlerCase, ok
from tests.test_capacity_and_idle import shortage
from nabedra_container_apps import aws as sdk_aws

ZONES = ["us-east-1a", "us-east-1b", "us-east-1c"]
AMI = "ami-00000000000000001"


def emit(event, **details):
    print(json.dumps({"event": event, **details}, sort_keys=True, default=str), flush=True)


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def snapshot(ec2, vpc, gateways):
    tables = ec2.describe_route_tables(Filters=[{"Name": "vpc-id", "Values": [vpc]}])["RouteTables"]
    records = ec2.describe_transit_gateways(TransitGatewayIds=sorted(gateways.values()))["TransitGateways"]
    return {
        "tables": sorted(tables, key=lambda table: table["RouteTableId"]),
        "gateways": sorted(records, key=lambda gateway: gateway["TransitGatewayId"]),
    }


def run():
    # The existing integration harness installs a loopback-only network guard
    # in both this process and each actual handler subprocess.
    fixture = HandlerCase()
    fixture.setUp()
    try:
        ec2 = fixture.ec2
        vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
        subnets, gateways, tables = {}, {}, {}
        for i, zone in enumerate(ZONES):
            subnets[zone] = ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{i}.0/24",
                                             AvailabilityZone=zone)["Subnet"]["SubnetId"]
            tables[zone] = ec2.create_route_table(VpcId=vpc)["RouteTable"]["RouteTableId"]
            ec2.associate_route_table(RouteTableId=tables[zone], SubnetId=subnets[zone])
            gateways[zone] = ec2.create_transit_gateway()["TransitGateway"]["TransitGatewayId"]
            ec2.create_route(RouteTableId=tables[zone], DestinationCidrBlock="0.0.0.0/0",
                             TransitGatewayId=gateways[zone])
        group = ec2.create_security_group(GroupName="fixture", Description="fixture", VpcId=vpc)["GroupId"]
        fixture.fake.on("GET", "/v3/machine-scale", ok({
            "min": 0, "max": 8, "workers": 0, "joining": 0, "zones": ZONES, "impaired_zones": []
        }))
        config = dict(sdk_aws.Machines("m5.xlarge", ami=AMI, subnets=list(subnets.values()),
                                      security_groups=[group], private=True).env)
        emit("customer-network", zone_subnets=subnets, zone_tables=tables, zone_gateways=gateways)
        original = snapshot(ec2, vpc, gateways)
        emit("snapshot", phase="before", **original)

        def launch(zone, event_id, expect):
            count = fixture.aws.count("RunInstances")
            invites = len(fixture.api.invites)
            data = shortage(shortage_id=f"sh-{event_id}",
                            requested={"cpu": 1, "memory": "1Gi", "disk": "1Gi"},
                            largest_pod={"cpu": 1, "memory": "1Gi", "disk": "1Gi"},
                            pending_pods=1, eligible_zones=ZONES, required_zone=zone,
                            preferred_zone=zone, joining=len(fixture.instances()), machines=0, room=8)
            result = fixture.run_handler(fixture.event("capacity.needed", data, event_id=event_id), **config)
            fixture.assertExit(result)
            fixture.assertNoSecrets(result)
            new = [i for i in fixture.instances() if fixture.tags_of(i).get("nca-event") == str(event_id)]
            require(len(new) == int(expect), f"{zone}: wrong number of workers: {fixture._scrub(result.output)}")
            require(fixture.aws.count("RunInstances") == count + int(expect),
                    f"{zone}: wrong launch request count")
            require(len(fixture.api.invites) == invites + int(expect), f"{zone}: wrong invitation count")
            if expect:
                require(new[0]["SubnetId"] == subnets[zone], f"{zone}: wrong subnet")
                require(new[0]["Placement"]["AvailabilityZone"] == zone, f"{zone}: wrong placement")
                emit("launch", zone=zone, phase=event_id, instance=new[0]["InstanceId"],
                     subnet=new[0]["SubnetId"])
            else:
                reason = f"private egress in {zone} ({subnets[zone]})"
                require(reason in result.output, f"{zone}: missing diagnostic: {fixture._scrub(result.output)}")
                emit("route-refused", zone=zone, reason=reason,
                     output=fixture._scrub(result.output), launches=0, invites=0)

        def teardown(first_event):
            active = list(fixture.instances())
            for index, instance in enumerate(active):
                machine = f"{first_event+index:016x}"
                data = {"machine_id": machine, "instance_id": instance["InstanceId"],
                        "instance_type": instance["InstanceType"],
                        "zone": instance["Placement"]["AvailabilityZone"],
                        "idle_since": 1765275000000, "pods": 0,
                        "labels": {"nca-launched-by": "aws-handler"}, "machines": len(active)}
                result = fixture.run_handler(fixture.event("machine.idle", data, event_id=first_event+index,
                                                           machine_id=machine), **config)
                fixture.assertExit(result)
                fixture.assertNoSecrets(result)
                emit("idle-result", output=fixture._scrub(result.output))
            require(not fixture.instances(), "worker teardown left simulated instances")
            emit("teardown", retired=len(active), active=0)

        for i, zone in enumerate(ZONES):
            launch(zone, 101+i, True)
        teardown(201)
        after = snapshot(ec2, vpc, gateways)
        emit("snapshot", phase="after-teardown", **after)
        require(original == after, "customer network changed after worker launch and teardown")

        # Fixture action only: remove the middle zone's default route.
        broken = ZONES[1]
        ec2.delete_route(RouteTableId=tables[broken], DestinationCidrBlock="0.0.0.0/0")
        damaged = snapshot(ec2, vpc, gateways)
        require(damaged != original, "fixture failed to remove route")
        emit("snapshot", phase="after-fixture-break", **damaged)
        launch(broken, 301, False)
        launch(ZONES[0], 302, True)
        launch(ZONES[2], 303, True)
        teardown(401)
        remaining = snapshot(ec2, vpc, gateways)
        emit("snapshot", phase="after-broken-zone-teardown", **remaining)
        require(damaged == remaining, "customer network changed after negative control")
        actions = dict(sorted(collections.Counter(fixture.aws.calls).items()))
        emit("handler-actions", actions=actions)
        unexpected = [action for action in actions
                      if not action.startswith("Describe") and action not in ("RunInstances", "TerminateInstances")]
        require(not unexpected, f"unexpected handler AWS writes: {unexpected}")
        emit("offline-summary", original_matches_teardown=True, damaged_matches_teardown=True,
             broken_zone=broken, healthy_launches_after_break=2, all_workers_terminated=True)
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    run()
