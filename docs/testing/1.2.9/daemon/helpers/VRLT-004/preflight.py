#!/usr/bin/env python3
"""Read-only preflight on the real delegated helper controller. Emit no AWS identifiers."""

import json
import os
from pathlib import Path
import re
import sys

import botocore.session
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path.cwd() / "aws-handler"))
sys.path.insert(0, str(Path.cwd() / "sdk/python/src"))
DEFAULT = "0.0.0.0/0"


def emit(event, **details):
    print(json.dumps({"event": event, **details}, sort_keys=True), flush=True)


def error_code(error):
    if isinstance(error, ClientError):
        code = str(error.response.get("Error", {}).get("Code", "unknown"))
        return code if re.fullmatch(r"[A-Za-z][A-Za-z0-9.]{0,80}", code) else "unknown"
    return type(error).__name__


def read(client, operation, key, **kwargs):
    try:
        result = []
        while True:
            response = getattr(client, operation)(**kwargs)
            result.extend(response[key])
            if not response.get("NextToken"):
                break
            kwargs["NextToken"] = response["NextToken"]
    except Exception as error:
        emit("read", operation=operation, error=error_code(error))
        return None
    emit("read", operation=operation, count=len(result))
    return result


def target_type(table):
    routes = [route for route in table.get("Routes", []) if route.get("DestinationCidrBlock") == DEFAULT]
    if len(routes) != 1:
        return "none" if not routes else "multiple"
    route = routes[0]
    gateway = route.get("GatewayId", "")
    for prefix, label in (("igw-", "internet-gateway"), ("vgw-", "virtual-private-gateway"),
                          ("vpce-", "vpc-endpoint")):
        if gateway.startswith(prefix):
            return label
    for key in ("NatGatewayId", "TransitGatewayId", "NetworkInterfaceId", "InstanceId",
                "VpcPeeringConnectionId", "CoreNetworkArn", "LocalGatewayId"):
        if route.get(key):
            return key
    return "local" if gateway == "local" else "unknown"


def pool_count(ec2, filters, phase):
    rows = read(ec2, "describe_instances", "Reservations", Filters=filters + [
        {"Name": "tag:nca-nat", "Values": ["pool"]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
    ])
    if rows is not None:
        emit("nat_pool_inventory", phase=phase, count=sum(len(r["Instances"]) for r in rows))


def main():
    session = botocore.session.get_session()
    credentials = session.get_credentials()
    delegated = credentials is not None and credentials.method == "iam-role"
    emit("instance_role_credentials", observed=delegated)
    if not delegated:
        return
    ec2 = session.create_client("ec2", region_name=os.environ["AWS_REGION"])
    chosen = os.environ["NCA_TEST_SUBNETS"].split(",")
    subnets = read(ec2, "describe_subnets", "Subnets", SubnetIds=chosen)
    if subnets is None:
        return
    if len(chosen) != 3 or len(subnets) != 3 or len({s["VpcId"] for s in subnets}) != 1:
        emit("fixture", valid=False)
        return
    emit("fixture", valid=True, delegated_subnets=3, distinct_zones=len({s["AvailabilityZone"] for s in subnets}))
    vpc = subnets[0]["VpcId"]
    filters = [{"Name": "vpc-id", "Values": [vpc]}]
    pool_count(ec2, filters, "before")
    read(ec2, "describe_route_tables", "RouteTables", Filters=filters)
    read(ec2, "describe_nat_gateways", "NatGateways", Filters=filters)
    read(ec2, "describe_vpc_endpoints", "VpcEndpoints", Filters=filters)
    all_subnets = read(ec2, "describe_subnets", "Subnets", Filters=filters)
    try:
        from nca_aws.private_network import PrivateRoutes
        from nca_aws.refusals import Refused
        validator = PrivateRoutes(ec2, vpc)
    except Exception as error:
        emit("validator_initialization", error=error_code(error))
        for subnet in sorted(subnets, key=lambda s: s["AvailabilityZone"]):
            emit("delegated_subnet", zone=subnet["AvailabilityZone"], default_target="unavailable",
                 result="unavailable", error=error_code(error))
    else:
        def observe(subnet):
            subnet_id = subnet["SubnetId"]
            tables = validator.tables.get(subnet_id, validator.tables.get("", []))
            target = target_type(tables[0]) if len(tables) == 1 and tables[0] else "unavailable"
            details = {"zone": subnet["AvailabilityZone"], "default_target": target}
            try:
                validator.check(subnet_id)
            except Refused as error:
                return dict(details, result="refused", reason=str(error))
            except Exception as error:
                return dict(details, result="unavailable", error=error_code(error))
            return dict(details, result="pass")

        for subnet in sorted(subnets, key=lambda s: s["AvailabilityZone"]):
            emit("delegated_subnet", **observe(subnet))
        if all_subnets is not None:
            other = [observe(s) for s in all_subnets if s["SubnetId"] not in chosen]
            eligible = [s for s in other if s["result"] == "pass"]
            emit("other_vpc_subnets", count=len(other), private_pass_count=len(eligible),
                 private_pass_zones=sorted({s["zone"] for s in eligible}),
                 unavailable_count=sum(s["result"] == "unavailable" for s in other))
    pool_count(ec2, filters, "after")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        emit("preflight_error", error=error_code(error))
        sys.exit(1)
