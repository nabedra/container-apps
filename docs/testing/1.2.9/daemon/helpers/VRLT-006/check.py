#!/usr/bin/env python3
"""Offline portion of VRLT-006. No AWS calls or resources.

Run from the Linux checkout root with Python 3 and PyYAML.
"""
import hashlib
from pathlib import Path
import subprocess
import sys

import yaml


class CloudFormation(yaml.SafeLoader):
    pass


def intrinsic(loader, name, node):
    if isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_scalar(node)
    return {name: value}


CloudFormation.add_multi_constructor("!", intrinsic)


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


class Graph:
    def __init__(self, template, supplied):
        self.template = template
        self.params = {key: value.get("Default") for key, value in template["Parameters"].items()}
        self.params.update(supplied)
        self.conditions = {key: self.resolve(value) for key, value in template["Conditions"].items()}
        self.resources = {key: value for key, value in template["Resources"].items()
                          if self.conditions.get(value.get("Condition"), True)}
        for rule in template["Rules"].values():
            for assertion in rule["Assertions"]:
                require(self.resolve(assertion["Assert"]), assertion["AssertDescription"])

    def resolve(self, value):
        if isinstance(value, list):
            return [self.resolve(x) for x in value]
        if not isinstance(value, dict):
            return value
        if len(value) == 1:
            op, args = next(iter(value.items()))
            if op == "Ref":
                return self.params.get(args, args)
            if op == "GetAtt":
                resource, attr = args.split(".", 1)
                if attr == "AvailabilityZone":
                    return self.properties(resource)[attr]
                return args
            if op == "GetAZs":
                return ["fixture-a", "fixture-b", "fixture-c"]
            if op == "Select":
                return self.resolve(args[1])[self.resolve(args[0])]
            if op == "Split":
                return self.resolve(args[1]).split(args[0])
            if op == "Join":
                return args[0].join(self.resolve(args[1]))
            if op == "If":
                return self.resolve(args[1] if self.conditions[args[0]] else args[2])
            if op == "Equals":
                left, right = self.resolve(args)
                return left == right
            if op == "Not":
                return not self.resolve(args[0])
            if op == "And":
                return all(self.resolve(args))
            if op == "Or":
                return any(self.resolve(args))
        return {key: self.resolve(item) for key, item in value.items()}

    def properties(self, name):
        return self.resolve(self.resources[name].get("Properties", {}))

    def ids(self, resource_type):
        return {name for name, value in self.resources.items() if value["Type"] == resource_type}

    def references(self, value):
        if isinstance(value, list):
            return set().union(*(self.references(item) for item in value))
        if not isinstance(value, dict):
            return set()
        if "If" in value:
            condition, yes, no = value["If"]
            return self.references(yes if self.conditions[condition] else no)
        if "Ref" in value:
            return {value["Ref"]} & self.resources.keys()
        if "GetAtt" in value:
            return {value["GetAtt"].split(".", 1)[0]} & self.resources.keys()
        return set().union(*(self.references(item) for item in value.values()))

    def dependencies(self, name):
        record = self.resources[name]
        explicit = record.get("DependsOn", [])
        if isinstance(explicit, str):
            explicit = [explicit]
        return set(explicit) | self.references(record.get("Properties", {}))

    def ancestors(self, name):
        pending = list(self.dependencies(name))
        seen = set()
        while pending:
            item = pending.pop()
            if item not in seen:
                seen.add(item)
                pending.extend(self.dependencies(item))
        require(name not in seen, f"dependency cycle at {name}")
        return seen


def verify_network(graph):
    gateways = graph.ids("AWS::EC2::NatGateway")
    addresses = graph.ids("AWS::EC2::EIP")
    require(len(gateways) == 3, f"expected 3 gateways, found {len(gateways)}")
    require(len(addresses) == 3, f"expected 3 EIPs, found {len(addresses)}")
    default_routes = {name: graph.properties(name) for name in graph.ids("AWS::EC2::Route")
                      if graph.properties(name).get("DestinationCidrBlock") == "0.0.0.0/0"}
    associations = {name: graph.properties(name) for name in graph.ids("AWS::EC2::SubnetRouteTableAssociation")}
    zones = set()
    used_addresses = set()
    used_private = set()
    private_links = set()
    for gateway in sorted(gateways):
        props = graph.properties(gateway)
        require(props["AvailabilityMode"] == "zonal", gateway + " is not zonal")
        require(props.get("ConnectivityType", "public") == "public", gateway + " is not public")
        public = props["SubnetId"]
        az = graph.properties(public)["AvailabilityZone"]
        address = props["AllocationId"].removesuffix(".AllocationId")
        require(address in addresses and graph.properties(address)["Domain"] == "vpc", gateway + " has no stack EIP")
        require(az not in zones and address not in used_addresses, gateway + " reuses zone or address")
        zones.add(az)
        used_addresses.add(address)
        public_tables = [link["RouteTableId"] for link in associations.values() if link["SubnetId"] == public]
        require(len(public_tables) == 1, gateway + " has no unique public route table")
        require(any(route["RouteTableId"] == public_tables[0] and
                    route.get("GatewayId") in graph.ids("AWS::EC2::InternetGateway")
                    for route in default_routes.values()), gateway + " has no internet gateway route")
        local_routes = [(name, route) for name, route in default_routes.items() if route.get("NatGatewayId") == gateway]
        require(len(local_routes) == 1, gateway + " has no unique local default route")
        route_name, route = local_routes[0]
        links = [(name, link) for name, link in associations.items() if link["RouteTableId"] == route["RouteTableId"]]
        require(len(links) == 1, gateway + " has no unique private association")
        link_name, link = links[0]
        private = link["SubnetId"]
        require(private not in used_private and private != public, gateway + " reuses subnet")
        require(graph.properties(private)["AvailabilityZone"] == az, gateway + " crosses availability zones")
        used_private.add(private)
        private_links.add(link_name)
        require(address in graph.ancestors(gateway) and gateway in graph.ancestors(route_name)
                and route_name in graph.ancestors(link_name), gateway + " has unsafe dependency order")
        print(f"{az}: {private} -> {link_name} -> {route_name} -> {gateway} -> {address}; public subnet {public}")
    require(set(graph.properties("Cluster")["Subnets"].split(",")) == used_private, "cluster subnets differ from local NAT paths")
    require(private_links <= graph.ancestors("Cluster"), "cluster creation can precede private egress readiness")
    require(set(graph.resolve(graph.template["Outputs"]["EgressAddresses"]["Value"]).split(",")) == addresses,
            "published egress addresses differ from gateway allocations")
    return gateways | addresses


def reverse_cleanup(graph, created):
    # Model reverse dependency ordering for declarative CFN resources only.
    remaining = set(created)
    order = []
    while remaining:
        prerequisites = set().union(*(graph.dependencies(name) & remaining for name in remaining))
        leaves = sorted(remaining - prerequisites)
        require(leaves, "dependency cycle in created resources")
        for name in leaves:
            require(graph.resources[name].get("DeletionPolicy", "Delete") == "Delete", name + " is retained")
        order.extend(leaves)
        remaining.difference_update(leaves)
    return order


def network_resources(graph):
    types = {"AWS::EC2::VPC", "AWS::EC2::InternetGateway", "AWS::EC2::VPCGatewayAttachment", "AWS::EC2::RouteTable",
             "AWS::EC2::Route", "AWS::EC2::Subnet", "AWS::EC2::SubnetRouteTableAssociation", "AWS::EC2::EIP", "AWS::EC2::NatGateway"}
    return set().union(*(graph.ids(t) for t in types))


def main():
    paths = [Path("aws-handler/stacks") / (layout + ".yaml") for layout in ("small", "resilient")]
    originals = [path.read_bytes() for path in paths]
    subprocess.run([sys.executable, "aws-handler/stacks/render.py"], check=True)
    for path, original in zip(paths, originals):
        require(path.read_bytes() == original, f"{path} differs from generated output")
        print(f"{path}: sha256 {hashlib.sha256(original).hexdigest()}; reproducible")
    template = yaml.load(originals[1], Loader=CloudFormation)
    graph = Graph(template, {})
    owned = verify_network(graph)
    network = network_resources(graph)
    require(all(graph.resources[name].get("Condition") == "New" for name in network), "network owned outside New condition")
    require(all(graph.resources[name].get("UpdateReplacePolicy", "Delete") == "Delete" for name in network), "network retained on replacement")
    deletion = reverse_cleanup(graph, network | {"Cluster"})
    require(owned <= set(deletion), "NAT or EIP missing in modeled delete plan")
    require(deletion.index("Cluster") < min(deletion.index(name) for name in owned), "cluster teardown follows NAT deletion")
    print(f"model: complete network deletion covers {len(network)} owned network resources; all 3 NATs and 3 EIPs removed")
    # A permission failure at a GatewayB creation, after addresses have been allocated.
    # Represent one permissible partial graph with its full prerequisites, plus a completed GatewayA.
    denied = "GatewayB"
    partial = graph.ancestors(denied) | graph.ancestors("GatewayA") | {"GatewayA", "AddressC"}
    require(all(graph.dependencies(name) <= partial for name in partial), "invalid partial creation set")
    rollback = reverse_cleanup(graph, partial)
    require(set(rollback) == partial, "modeled rollback left partial resources")
    print(f"model: denial of CreateNatGateway at {denied}; created {len(partial)} resources, including {len(partial & owned)} NATs/EIPs; reverse cleanup covers all")
    print("model rollback order:", ", ".join(rollback))
    supplied = {"VpcId": "vpc-a", "PrivateSubnets": "subnet-a,subnet-b,subnet-c", "WorkerGroups": "sg-a",
                "IngressTargetGroup": "arn:aws:elasticloadbalancing:fixture:000000000000:targetgroup/fixture/abc"}
    existing = Graph(template, supplied)
    require(not network_resources(existing), "customer network would have installer-owned routes/NATs/EIPs")
    print("existing inputs: zero installer EC2 network topology resources")
    print("AWS calls: 0. No live egress, cleanup, permission-denial rollback or billing observation.")


if __name__ == "__main__":
    main()
