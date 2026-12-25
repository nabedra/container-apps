"""An explicit, dedicated route table per private subnet and one security group per pool."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from ipaddress import IPv4Address, IPv4Network
from typing import Any

from .aws import tag_list, tag_map
from .refusals import Later, Refused
from .settings import NatSettings

DEFAULT = "0.0.0.0/0"
PORT = 9876


def pages(call: Any, key: str, **args: Any) -> Iterator[dict[str, Any]]:
    while True:
        reply = call(**args)
        yield from reply[key]
        if not reply.get("NextToken"):
            return
        args["NextToken"] = reply["NextToken"]


def default(table: dict[str, Any]) -> dict[str, Any]:
    return next((r for r in table["Routes"] if r.get("DestinationCidrBlock") == DEFAULT), {})


def write(ec2: Any, item: dict[str, Any], resource: str, **changes: str) -> None:
    tags = tag_map(item)
    delta = {key: value for key, value in changes.items() if tags.get(key) != value}
    if delta:
        ec2.create_tags(Resources=[item[resource]], Tags=tag_list(delta))
        item["Tags"] = tag_list({**tags, **delta})


class Network:
    def __init__(self, ec2: Any, settings: NatSettings, cluster: str, controller: str) -> None:
        if not controller:
            raise Refused("NAT needs an EC2 controller in the same VPC as the pool")
        self.ec2 = ec2
        found = ec2.describe_instances(InstanceIds=[controller])["Reservations"]
        if not found or not found[0]["Instances"]:
            raise Later("AWS did not show the controller instance")
        own = found[0]["Instances"][0]
        self.controller = str(IPv4Address(own["PrivateIpAddress"])) + "/32"
        self.private = settings.private_subnets
        self.vpc = own["VpcId"]
        self.owner = {"nca-cluster": cluster, "nca-nat": "pool"}
        self.tags = {**settings.tags, **self.owner}
        self.filters = [{"Name": "vpc-id", "Values": [self.vpc]}]
        self.owned_filters = self.filters + [{"Name": "tag:" + k, "Values": [v]} for k, v in self.owner.items()]
        groups = list(pages(ec2.describe_security_groups, "SecurityGroups", Filters=self.owned_filters))
        self.group = groups[0] if groups else {}
        self.public = settings.public_subnet or tag_map(self.group).get("nca-nat-public") or own["SubnetId"]
        if self.public in self.private or own["SubnetId"] in self.private:
            raise Refused("NAT needs separate worker subnets, outside the controller and public subnets")
        names = [self.public, *self.private]
        subnets = {s["SubnetId"]: s for s in pages(ec2.describe_subnets, "Subnets", SubnetIds=names)}
        if any(s not in subnets or subnets[s]["VpcId"] != self.vpc for s in names):
            raise Refused("all NAT subnets must belong to the controller VPC")
        self.cidrs = sorted(str(IPv4Network(subnets[s]["CidrBlock"])) for s in self.private)
        self.tables: dict[str, dict[str, Any]] = {}
        self.associations: dict[str, str] = {}
        self._inspect(settings.remove)

        signature = hashlib.sha256(" ".join([self.public, *sorted(self.private)]).encode()).hexdigest()[:20]
        self.tags["nca-nat-network"] = signature
        if len(groups) > 1 or any(not self.owner.items() <= tag_map(g).items()
                                  or tag_map(g).get("nca-nat-network") != signature for g in groups):
            raise Refused("the NAT network changed; remove the previous pool with its original subnets first")

    def _inspect(self, removing: bool) -> None:
        # Validate every table before any write, even on a retry after partial setup.
        main, explicit = {}, {}
        for table in pages(self.ec2.describe_route_tables, "RouteTables", Filters=self.filters):
            tags = tag_map(table)
            associations = table.get("Associations", [])
            for association in associations:
                if association.get("Main"):
                    main = table
                if subnet := association.get("SubnetId"):
                    explicit[subnet] = table
            if not self.owner.items() <= tags.items():
                continue
            subnet = tags.get("nca-nat-subnet")
            if subnet not in self.private or subnet in self.tables or len(associations) > 1:
                raise Refused("a NAT route table is shared or belongs to a different pool configuration")
            for association in associations:
                if association.get("SubnetId") != subnet:
                    raise Refused("a NAT route table is in use outside its private subnet")
                if association.get("AssociationState", {}).get("State", "associated") != "associated":
                    raise Later("waiting for the NAT subnet association")
                self.associations[subnet] = association["RouteTableAssociationId"]
            route = default(table)
            targets = (tags.get("nca-nat-target"), tags.get("nca-nat-next"))
            if route and (not route.get("NetworkInterfaceId") or route["NetworkInterfaceId"] not in targets):
                raise Refused(f"{subnet}: refusing to change an unrelated default route")
            if any(r != route and r.get("GatewayId") != "local" for r in table["Routes"]):
                raise Refused(f"{subnet}: refusing to change a route table with unrelated routes")
            self.tables[subnet] = table

        if removing:
            return
        if not main:
            raise Later("AWS did not show the main route table")
        gateway = default(explicit.get(self.public, main))
        if gateway.get("State") != "active" or not gateway.get("GatewayId", "").startswith("igw-"):
            raise Refused("the NAT public subnet needs an active IPv4 default route to an internet gateway")
        for subnet in self.private:
            if subnet in explicit:
                if subnet not in self.associations:
                    raise Refused(f"{subnet}: refusing to replace an unrelated route table")
            elif any(r.get("GatewayId") != "local" for r in main["Routes"]):
                raise Refused(f"{subnet}: the inherited main table must have only local routes")

    def prepare(self) -> None:
        if not self.group:
            name = hashlib.sha256(self.owner["nca-cluster"].encode()).hexdigest()[:24]
            group = self.ec2.create_security_group(
                GroupName="nca-nat-" + name, Description="NCA IPv4 forwarding and controller health",
                VpcId=self.vpc, TagSpecifications=[{"ResourceType": "security-group",
                                                  "Tags": tag_list({**self.tags, "nca-nat-public": self.public})}])
            self.group = {"GroupId": group["GroupId"], "IpPermissions": [], "Tags": tag_list(self.tags)}
        self._ingress()
        for subnet in self.private:
            if subnet not in self.tables:
                tags = {**self.tags, "nca-nat-subnet": subnet, "nca-nat-state": "pending"}
                table = self.ec2.create_route_table(
                    VpcId=self.vpc, TagSpecifications=[{"ResourceType": "route-table", "Tags": tag_list(tags)}]
                )["RouteTable"]
                self.tables[subnet] = table
            if subnet not in self.associations:
                self.ec2.associate_route_table(RouteTableId=self.tables[subnet]["RouteTableId"], SubnetId=subnet)

    def _ingress(self) -> None:
        # Workers may send transit traffic. Linux drops their packets to the router itself.
        # Move the probe exception with the controller that runs this reconciliation.
        group = self.group["GroupId"]
        wanted = {("-1", cidr) for cidr in self.cidrs} | {("tcp", self.controller)}
        existing = set()
        for rule in self.group["IpPermissions"]:
            protocol = rule["IpProtocol"]
            if (not rule.get("IpRanges") or rule.get("UserIdGroupPairs") or rule.get("Ipv6Ranges")
                    or rule.get("PrefixListIds") or protocol not in ("-1", "tcp")
                    or protocol == "tcp" and (rule["FromPort"], rule["ToPort"]) != (PORT, PORT)):
                raise Refused("unexpected access to the NAT security group")
            existing.update((protocol, r["CidrIp"]) for r in rule["IpRanges"])
        for protocol, cidr in existing - wanted:
            if protocol != "tcp" or not cidr.endswith("/32"):
                raise Refused("unexpected network in the NAT security group")
            self.ec2.revoke_security_group_ingress(GroupId=group, IpPermissions=[
                {"IpProtocol": "tcp", "FromPort": PORT, "ToPort": PORT, "IpRanges": [{"CidrIp": cidr}]}])
        for protocol in ("-1", "tcp"):
            ranges = [{"CidrIp": cidr} for p, cidr in sorted(wanted - existing) if p == protocol]
            if ranges:
                ports = {"FromPort": PORT, "ToPort": PORT} if protocol == "tcp" else {}
                self.ec2.authorize_security_group_ingress(GroupId=group, IpPermissions=[
                    {"IpProtocol": protocol, "IpRanges": ranges, **ports}])

    def occupied(self) -> set[str]:
        filters = [{"Name": "subnet-id", "Values": list(self.private)}]
        return {eni["SubnetId"] for eni in pages(
            self.ec2.describe_network_interfaces, "NetworkInterfaces", Filters=filters)}

    def publish(self, subnet: str, eni: str | None, state: str) -> None:
        table = self.tables[subnet]
        route = default(table)
        if eni and (route.get("NetworkInterfaceId") != eni or route.get("State") != "active"):
            # Record both targets across the AWS call. A restart can prove ownership
            # whichever side of the change it finds, including a blackholed ENI.
            write(self.ec2, table, "RouteTableId", **{"nca-nat-state": "pending", "nca-nat-next": eni})
            change = self.ec2.replace_route if route else self.ec2.create_route
            change(RouteTableId=table["RouteTableId"], DestinationCidrBlock=DEFAULT, NetworkInterfaceId=eni)
        tags = {"nca-nat-state": state}
        if eni:
            tags.update({"nca-nat-target": eni, "nca-nat-next": ""})
        write(self.ec2, table, "RouteTableId", **tags)

    def remove_tables(self) -> None:
        for subnet, table in self.tables.items():
            self.publish(subnet, None, "pending")
            if subnet in self.associations:
                self.ec2.disassociate_route_table(AssociationId=self.associations[subnet])
            # Deleting our dedicated table removes its route atomically.
            self.ec2.delete_route_table(RouteTableId=table["RouteTableId"])
