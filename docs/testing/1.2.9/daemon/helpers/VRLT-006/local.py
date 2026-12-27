"""Runner-local live inventory. AWS resource IDs remain in private scratch space."""

import json
from pathlib import Path
import subprocess
import sys


def aws(service, action, *options):
    result = subprocess.run(["aws", service, action, *options, "--region", "us-east-1", "--output", "json"],
                            capture_output=True, text=True, timeout=30)
    result.check_returncode()
    return json.loads(result.stdout)


def ec2(action, key, *filters):
    option = "--filter" if action == "nat-gateways" else "--filters"
    return aws("ec2", "describe-" + action, option, *filters)[key]


def inventory(data):
    vpc = f"Name=vpc-id,Values={data['vpc']}"
    allocations = ",".join(zone["allocation"] for zone in data["zones"])
    return {
        "gateways": ec2("nat-gateways", "NatGateways", vpc),
        "addresses": ec2("addresses", "Addresses", f"Name=allocation-id,Values={allocations}"),
        "subnets": ec2("subnets", "Subnets", vpc),
        "tables": ec2("route-tables", "RouteTables", vpc),
        "interfaces": ec2("network-interfaces", "NetworkInterfaces", vpc),
        "instances": [instance for reservation in ec2("instances", "Reservations", vpc)
                      for instance in reservation["Instances"] if instance["State"]["Name"] != "terminated"],
    }


def ready(data):
    current = inventory(data)
    resources = aws("cloudformation", "list-stack-resources", "--stack-name", data["stack"])["StackResourceSummaries"]
    logical = {resource["LogicalResourceId"]: resource for resource in resources}
    gateways = {gateway["NatGatewayId"]: gateway for gateway in current["gateways"] if gateway["State"] == "available"}
    addresses = {address["AllocationId"]: address for address in current["addresses"]}
    subnets = {subnet["SubnetId"]: subnet for subnet in current["subnets"]}
    tables = {table["RouteTableId"]: table for table in current["tables"]}
    rows = []
    for zone, letter in zip(data["zones"], "ABC", strict=True):
        gateway = gateways[zone["gateway"]]
        address = addresses[zone["allocation"]]
        public = subnets[zone["public"]]
        private = subnets[zone["private"]]
        table = tables[zone["table"]]
        route = next(route for route in table["Routes"] if route.get("DestinationCidrBlock") == "0.0.0.0/0")
        rows.append({
            "zone": letter,
            "gateway_available": gateway["State"] == "available",
            "same_zone": public["AvailabilityZone"] == private["AvailabilityZone"] == zone["zone"],
            "gateway_in_public_subnet": gateway.get("SubnetId") == public["SubnetId"],
            "public_reserved_address_matches": address["Domain"] == "vpc" and address["PublicIp"] == zone["ip"] and
                any(link.get("AllocationId") == address["AllocationId"] and link.get("PublicIp") == address["PublicIp"]
                    for link in gateway["NatGatewayAddresses"]),
            "private_subnet_has_no_automatic_public_ip": not private["MapPublicIpOnLaunch"],
            "private_route_matches_local_gateway": route.get("NatGatewayId") == gateway["NatGatewayId"] and
                route["State"] == "active" and any(association.get("SubnetId") == private["SubnetId"]
                                                   for association in table["Associations"]),
            "stack_owns_gateway_and_allocation": logical["Gateway" + letter]["PhysicalResourceId"] == gateway["NatGatewayId"] and
                logical["Address" + letter]["PhysicalResourceId"] in (address["AllocationId"], address["PublicIp"]),
        })
    result = {
        "gateway_count": len(gateways),
        "stack_nat_count": sum(resource["ResourceType"] == "AWS::EC2::NatGateway" for resource in resources),
        "stack_eip_count": sum(resource["ResourceType"] == "AWS::EC2::EIP" for resource in resources),
        "distinct_zones": len({zone["zone"] for zone in data["zones"]}),
        "distinct_allocations": len({zone["allocation"] for zone in data["zones"]}),
        "zones": rows,
        "stack_resource_types": dict(sorted((kind, sum(resource["ResourceType"] == kind for resource in resources))
            for kind in {resource["ResourceType"] for resource in resources})),
    }
    result["all_conditions_met"] = all(result[key] == 3 for key in (
        "gateway_count", "stack_nat_count", "stack_eip_count", "distinct_zones", "distinct_allocations")) and all(
        all(value for key, value in row.items() if key != "zone") for row in rows)
    return result


def gone(data):
    current = inventory(data)
    allocations = {zone["allocation"] for zone in data["zones"]}
    machines = set(data["machines"])
    volumes = set(data["volumes"])
    all_volumes = ec2("volumes", "Volumes", "Name=volume-id,Values=" + ",".join(volumes)) if volumes else []
    reservations = ec2("instances", "Reservations", "Name=instance-id,Values=" + ",".join(machines)) if machines else []
    all_machines = [instance for reservation in reservations
                    for instance in reservation["Instances"]]
    stack = aws("cloudformation", "describe-stacks", "--stack-name", data["stack"])["Stacks"][0]
    return {
        "stack_not_deleted": int(stack["StackStatus"] != "DELETE_COMPLETE"),
        "live_gateways": sum(gateway["State"] != "deleted" for gateway in current["gateways"]),
        "owned_reserved_addresses": sum(address["AllocationId"] in allocations for address in current["addresses"]),
        "remaining_vpc": len(ec2("vpcs", "Vpcs", f"Name=vpc-id,Values={data['vpc']}")),
        "remaining_subnets": len(current["subnets"]),
        "remaining_route_tables": len(current["tables"]),
        "remaining_interfaces": len(current["interfaces"]),
        "remaining_vpc_instances": len(current["instances"]),
        "remaining_runner_instances": sum(instance["InstanceId"] in machines and instance["State"]["Name"] != "terminated"
                                          for instance in all_machines),
        "remaining_runner_volumes": sum(volume["VolumeId"] in volumes for volume in all_volumes),
    }


def main():
    phase = sys.argv[1]
    data = json.load(sys.stdin)
    out = Path(data["out"])
    out.mkdir(parents=True, exist_ok=True)
    if phase == "ready":
        evidence = ready(data)
    elif phase == "finished":
        evidence = {"runner_instance_ids_captured": len(data["machines"]), "runner_volume_ids_captured": len(data["volumes"])}
    elif phase == "deleted":
        # A deleted NAT can remain visible temporarily. Only deleted state is exempt.
        evidence = gone(data)
        evidence["all_conditions_met"] = all(value == 0 for value in evidence.values())
    else:
        raise ValueError("Unknown local inventory phase")
    (out / f"{phase}.json").write_text(json.dumps(evidence, indent=2) + "\n")


if __name__ == "__main__":
    main()
