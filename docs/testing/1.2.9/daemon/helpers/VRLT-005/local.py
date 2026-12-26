#!/usr/bin/env python3
"""Runner-side read-only snapshots and actual AWS handler route validation.

The runner owns fixture mutations. All resource IDs and full AWS responses are
kept in its private scratch directory. The evidence contains aliases and hashes.
"""

import collections
import contextlib
import copy
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import traceback


PHASE = sys.argv[1]
META = json.load(sys.stdin)
ZONES = META["zones"]
VPC = META["vpc"]
OUT = Path(META["out"])
SCRATCH = Path(META["scratch"])
ROOT = Path(META["root"])
sys.path.insert(0, str(ROOT / "aws-handler"))
sys.path.insert(0, str(ROOT / "sdk/python/src"))

from nca_aws.aws import Aws
from nca_aws.launch import Launcher
from nca_aws.refusals import Refused
from nca_aws.settings import MachineSettings
from nabedra_container_apps import aws as sdk_aws
from botocore.exceptions import ClientError


class CheckFailed(AssertionError):
    pass


def require(condition, reason):
    if not condition:
        raise CheckFailed(reason)


def canonical(value):
    if isinstance(value, dict):
        return {key: canonical(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return sorted([canonical(item) for item in value], key=encode)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(canonical(value)).encode()).hexdigest()


def emit(event, **details):
    row = {"phase": PHASE, "event": event, **details}
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "customer-network.jsonl").open("a") as file:
        file.write(json.dumps(row, sort_keys=True) + "\n")


def read(ec2, operation, records, **kwargs):
    return [item for page in ec2.get_paginator(operation).paginate(**kwargs) for item in page[records]]


def verify_test_vpc(aws):
    cfn = aws.client("cloudformation")
    stack = cfn.describe_stacks(StackName="nca-test")["Stacks"][0]
    outputs = {row["OutputKey"]: row["OutputValue"] for row in stack["Outputs"]}
    public = outputs["Subnets"].split(",")
    require(stack["StackName"] == "nca-test" and set(public) == {row["public"] for row in ZONES} and
            outputs["SecurityGroup"] == META["group"], "public fixture resources did not match nca-test")
    owned_stack = cfn.describe_stacks(StackName=META["stack"])["Stacks"][0]
    require(owned_stack["StackName"].startswith("nca-test-vrlt-005-") and owned_stack["StackId"] == META["stack"],
            "private fixture stack was not the disposable VRLT-005 stack")
    resources = read(cfn, "list_stack_resources", "StackResourceSummaries", StackName=META["stack"])
    owned = {r["PhysicalResourceId"] for r in resources if r.get("PhysicalResourceId")}
    require(all(row[key] in owned for row in ZONES for key in ("private", "table", "gateway")),
            "private routes or gateways were outside the disposable fixture stack")
    stack_subnets = read(aws.ec2, "describe_subnets", "Subnets", SubnetIds=public)
    require(len(stack_subnets) == len(public) and {subnet["VpcId"] for subnet in stack_subnets} == {VPC},
            "fixture VPC did not match nca-test stack subnets")
    subnets = [row[key] for row in ZONES for key in ("public", "private")]
    found = {row["SubnetId"]: row for row in read(aws.ec2, "describe_subnets", "Subnets", SubnetIds=subnets)}
    require(set(found) == set(subnets) and all(row["VpcId"] == VPC for row in found.values()),
            "fixture subnet was outside the test VPC")
    require(all(found[row["public"]]["AvailabilityZone"] == row["zone"] and
                found[row["private"]]["AvailabilityZone"] == row["zone"] and
                not found[row["private"]]["MapPublicIpOnLaunch"] for row in ZONES),
            "fixture private/public subnet placement or IP assignment was wrong")
    emit("fixture-ownership", test_vpc_verified=True, private_subnet_count=3, distinct_zones=3)


def effective_table(all_tables, subnet):
    direct = [table for table in all_tables if any(link.get("SubnetId") == subnet for link in table["Associations"])]
    main = [table for table in all_tables if any(link.get("Main") for link in table["Associations"])]
    found = direct or main
    require(len(found) == 1, "subnet did not have a unique effective route table")
    return found[0]


def snapshot(ec2, broken=False, after_handler=False):
    filters = [{"Name": "vpc-id", "Values": [VPC]}]
    all_tables = read(ec2, "describe_route_tables", "RouteTables", Filters=filters)
    gateway_ids = {row["gateway"] for row in ZONES}
    gateways = read(ec2, "describe_nat_gateways", "NatGateways", NatGatewayIds=sorted(gateway_ids))
    require({g["NatGatewayId"] for g in gateways} == gateway_ids, "AWS did not return every fixture NAT gateway")
    by_gateway = {g["NatGatewayId"]: g for g in gateways}

    tables = {}
    aliases = {}
    gateway_aliases = {}
    for position, row in enumerate(ZONES):
        letter = chr(65 + position)
        private = effective_table(all_tables, row["private"])
        public = effective_table(all_tables, row["public"])
        require(private["RouteTableId"] == row["table"], "fixture's private table was no longer associated")
        require(private["VpcId"] == VPC and public["VpcId"] == VPC, "route table VPC mismatch")
        require({link.get("SubnetId") for link in private["Associations"]} == {row["private"]},
                "private fixture table was shared with another subnet")
        require(private["RouteTableId"] != public["RouteTableId"], "fixture private table and public table were identical")
        gateway = by_gateway[row["gateway"]]
        require(gateway["SubnetId"] == row["public"] and gateway["VpcId"] == VPC and
                gateway["State"] == "available" and gateway["ConnectivityType"] == "public",
                "fixture NAT was unavailable or in the wrong network")
        addresses = gateway["NatGatewayAddresses"]
        require(len(addresses) == 1 and addresses[0].get("AllocationId") == row["allocation"] and
                addresses[0].get("PublicIp") == row["ip"], "NAT public address did not match the fixture EIP")
        default = [route for route in private["Routes"] if route.get("DestinationCidrBlock") == "0.0.0.0/0"]
        if broken and position == 1:
            require(not default, "broken zone still contained a default route")
        else:
            require(len(default) == 1 and default[0].get("NatGatewayId") == row["gateway"] and
                    default[0].get("State") == "active", "private default route did not lead to its expected available NAT")
        public_defaults = [route for route in public["Routes"] if route.get("DestinationCidrBlock") == "0.0.0.0/0"]
        require(len(public_defaults) == 1 and public_defaults[0].get("State") == "active" and
                public_defaults[0].get("GatewayId", "").startswith("igw-"),
                "public subnet had no active Internet gateway route")
        gateway_aliases[row["gateway"]] = f"NAT-{letter}"
        tables[private["RouteTableId"]] = private
        tables[public["RouteTableId"]] = public
        aliases[private["RouteTableId"]] = f"private-{letter}"
        aliases.setdefault(public["RouteTableId"], f"public-{letter}")
        gateway_aliases.setdefault(public_defaults[0]["GatewayId"], f"IGW-{letter}")
        emit("zone-routes", after_handler=after_handler, zone=row["zone"], private_table=f"private-{letter}", public_table=aliases[public["RouteTableId"]],
             private_default_target=None if not default else f"NAT-{letter}", nat=f"NAT-{letter}",
             public_default_target=gateway_aliases[public_defaults[0]["GatewayId"]],
             gateway_state=gateway["State"], nat_address=f"EIP-{letter}", eip_matches_fixture=True)

    internet_ids = sorted(key for key in gateway_aliases if key.startswith("igw-"))
    internet = read(ec2, "describe_internet_gateways", "InternetGateways", InternetGatewayIds=internet_ids)
    require({g["InternetGatewayId"] for g in internet} == set(internet_ids), "AWS did not return the public Internet gateways")
    require(all(any(a["VpcId"] == VPC and a["State"] == "available" for a in g["Attachments"]) for g in internet),
            "Internet gateway was no longer attached to the fixture VPC")

    state = canonical({"route_tables": list(tables.values()), "nat_gateways": gateways, "internet_gateways": internet})
    emit("snapshot", after_handler=after_handler, sha256=digest(state), tables=[{"alias": aliases[key], "sha256": digest(table)}
                                                  for key, table in sorted(tables.items(), key=lambda item: aliases[item[0]])],
         gateways=[{"alias": gateway_aliases[g["NatGatewayId"]], "sha256": digest(g)} for g in gateways] +
                  [{"alias": gateway_aliases[g["InternetGatewayId"]], "sha256": digest(g)} for g in internet])
    label = PHASE + ("-after-handler" if after_handler else "")
    path = SCRATCH / f"customer-{label}.json"
    path.touch(mode=0o600, exist_ok=False)
    path.write_text(encode(state) + "\n")
    return state


def saved(phase):
    return json.loads((SCRATCH / f"customer-{phase}.json").read_text())


def expected_damage(original):
    damaged = copy.deepcopy(original)
    table = next(t for t in damaged["route_tables"] if t["RouteTableId"] == ZONES[1]["table"])
    before = len(table["Routes"])
    table["Routes"] = [route for route in table["Routes"] if route.get("DestinationCidrBlock") != "0.0.0.0/0"]
    require(len(table["Routes"]) == before - 1, "could not identify the single fixture route")
    return canonical(damaged)


def validate_routes(aws, broken=False):
    """Use the production launcher's private path with real EC2 read calls."""
    env = sdk_aws.Machines("m7i.large", private=True, subnets=[z["private"] for z in ZONES],
                           security_groups=[META["group"]]).env
    settings = MachineSettings.read(dict(env))
    actions = collections.Counter()

    def observe_call(model, **kwargs):
        actions[model.name] += 1
        require(model.name.startswith("Describe"), "handler attempted a non-read-only EC2 operation")

    def observe_response(model, parsed, **kwargs):
        if "Error" in parsed:
            code = parsed["Error"].get("Code", "")
            emit("handler-ec2-error", operation=model.name, code=code if re.fullmatch(r"[A-Za-z0-9._-]+", code) else None)

    ec2 = aws.ec2
    ec2.meta.events.register("before-call.ec2", observe_call)
    ec2.meta.events.register("after-call.ec2", observe_response)
    launcher = Launcher(aws, settings, "vrlt005-record")
    allowed = {z["zone"] for z in ZONES}
    try:
        for i, row in enumerate(ZONES):
            zone = row["zone"]
            expected_broken = broken and i == 1
            captured = io.StringIO()
            refused = None
            with contextlib.redirect_stderr(captured):
                try:
                    places = launcher.places(zone, zone, allowed)
                except Refused as failure:
                    places = []
                    refused = str(failure)
            if expected_broken:
                lead = f"private egress in {zone} ({row['private']}): "
                reason = "no active private IPv4 route or available VPC endpoint"
                require(refused == lead + reason and lead + reason in captured.getvalue() and not places,
                        "handler did not report the broken zone and refuse its place")
                emit("handler-zone-validation", zone=zone, result="refused", diagnostic=f"private egress in {zone} (subnet-B): {reason}")
            else:
                require(refused is None and len(places) == 1 and places[0].zone == zone and
                        places[0].subnet == row["private"], "handler did not accept the healthy zone's subnet")
                emit("handler-zone-validation", zone=zone, result="accepted", subnet=f"subnet-{chr(65 + i)}")
    finally:
        ec2.meta.events.unregister("before-call.ec2", observe_call)
        ec2.meta.events.unregister("after-call.ec2", observe_response)
        # All attempts are captured, including a forbidden attempt before it reached AWS.
        emit("handler-ec2-actions", calls=dict(actions), read_only=all(a.startswith("Describe") for a in actions))
    require(actions["DescribeSubnets"] >= 3 and actions["DescribeRouteTables"] >= 3 and
            actions["DescribeNatGateways"] >= 2, "handler did not perform the expected real EC2 network reads")
    if broken:
        require(actions["DescribeVpcEndpoints"] >= 1, "handler did not check the broken zone's alternative egress")


def main():
    require(len(ZONES) == 3 and len({z["zone"] for z in ZONES}) == 3, "fixture did not supply three zones")
    if PHASE == "deleted":
        # Resource deletion and verification belong to the runner; the customer snapshot
        # must have completed while all resources still existed in the restored fixture.
        emit("fixture-deleted-hook", restored_snapshot_recorded=(SCRATCH / "customer-restored.json").exists())
        return
    aws = Aws()
    require(aws.region == "us-east-1", "unexpected AWS region")
    if PHASE == "ready":
        verify_test_vpc(aws)
        original = snapshot(aws.ec2)
        emit("source-hashes", **{name: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for name, path in {
            "handler_private_network": "aws-handler/nca_aws/private_network.py",
            "handler_launcher": "aws-handler/nca_aws/launch.py",
            "sdk_aws": "sdk/python/src/nabedra_container_apps/aws.py",
        }.items()})
        validate_routes(aws)
        state = snapshot(aws.ec2, after_handler=True)
        emit("comparison", against="ready-before-handler", equal=state == original)
        require(state == original, "customer network changed during the initial validation")
    elif PHASE == "before_break":
        state = snapshot(aws.ec2)
        same = state == saved("ready")
        emit("comparison", against="ready", equal=same)
        require(same, "network changed during cluster installation")
    elif PHASE == "broken":
        state = snapshot(aws.ec2, broken=True)
        same = state == expected_damage(saved("before_break"))
        emit("fixture-fault-comparison", only_default_route_B_removed=same)
        require(same, "fixture fault changed more than the one private default route")
        validate_routes(aws, broken=True)
        after = snapshot(aws.ec2, broken=True, after_handler=True)
        emit("comparison", against="broken-before-handler", equal=after == state)
        require(after == state, "network changed during broken-zone handler validation")
    elif PHASE == "finished":
        state = snapshot(aws.ec2, broken=True)
        same = state == saved("broken")
        emit("comparison", against="broken", equal=same)
        require(same, "network changed while workers ran with broken egress or during teardown")
    elif PHASE == "restored":
        state = snapshot(aws.ec2)
        same = state == saved("ready")
        emit("comparison", against="ready", equal=same)
        require(same, "original customer network did not match restored post-teardown network")
    else:
        raise CheckFailed("unknown runner phase")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # AWS exceptions and handler error text can carry customer identifiers.
        own_frames = [frame for frame in traceback.extract_tb(error.__traceback__) if Path(frame.filename).name == "local.py"]
        details = {"error": type(error).__name__, "line": own_frames[-1].lineno if own_frames else None,
                   "detail": str(error) if isinstance(error, CheckFailed) else None}
        if isinstance(error, ClientError):
            code = error.response["Error"].get("Code", "")
            details.update(operation=error.operation_name, code=code if re.fullmatch(r"[A-Za-z0-9._-]+", code) else None)
        emit("stopped", **details)
        print(f"local.py\", line {details['line']}\n{type(error).__name__}:", file=sys.stderr)
        sys.exit(1)
