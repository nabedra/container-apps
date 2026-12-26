"""Read-only preflight for an operator's existing IPv4 routes.

Only the selected subnet's effective table counts. Application reachability and
the expected source IP must be verified from inside the network.
"""

from __future__ import annotations

from collections import defaultdict
from functools import cached_property
from typing import Any

from .aws import tag_map
from .nat_network import DEFAULT, pages
from .refusals import Refused
from .settings import nat_tag


def check_template(template: dict[str, Any]) -> None:
    """Keep control of the primary interface, placement and instance identity."""
    interfaces = template.get("NetworkInterfaces") or []
    if any(i.get("AssociatePublicIpAddress") or i.get("AssociateCarrierIpAddress") for i in interfaces):
        raise Refused("launch_template: private=True forbids a public or carrier IP address")
    if (len(interfaces) > 1 or any(
            i.get("NetworkInterfaceId") or i.get("SubnetId") or i.get("DeviceIndex", 0) != 0
            or i.get("NetworkCardIndex", 0) != 0 or i.get("InterfaceType", "interface") != "interface"
            or i.get("PrivateIpAddress") or i.get("PrivateIpAddresses") or i.get("Ipv6Addresses")
            or i.get("Ipv4Prefixes") or i.get("Ipv6Prefixes") or i.get("DeleteOnTermination") is False
            for i in interfaces)):
        raise Refused("launch_template: private=True needs one new primary interface without a fixed subnet or address")
    if template.get("SecurityGroupIds") or template.get("SecurityGroups"):
        raise Refused("launch_template: set security groups on the primary interface or in aws.Machines instead")
    placement = template.get("Placement") or {}
    if placement.get("AvailabilityZone") or placement.get("AvailabilityZoneId"):
        raise Refused("launch_template: private=True chooses the zone from the worker subnets")
    if (template.get("MetadataOptions") or {}).get("HttpEndpoint") == "disabled":
        raise Refused("launch_template: enable instance metadata so private workers can identify their zone")
    if template.get("DisableApiTermination") or template.get("DisableApiStop"):
        raise Refused("launch_template: private workers must be able to shut down and terminate")


class PrivateRoutes:
    """One VPC snapshot per capacity request. Fetch gateways and endpoints only as needed."""

    def __init__(self, ec2: Any, vpc: str) -> None:
        self.ec2 = ec2
        self.vpc = vpc
        self.filters = [{"Name": "vpc-id", "Values": [vpc]}]
        self.tables: dict[str, list[dict[str, Any] | None]] = defaultdict(list)
        for table in pages(ec2.describe_route_tables, "RouteTables", Filters=self.filters):
            if table.get("VpcId") != vpc:
                continue
            for link in table.get("Associations", []):
                subnet = "" if link.get("Main") else link.get("SubnetId")
                if subnet is not None:
                    state = link.get("AssociationState", {}).get("State", "associated")
                    # A transitioning explicit association must never fall back to the main table.
                    self.tables[subnet].append(table if state == "associated" else None)

    @cached_property
    def gateways(self) -> set[str]:
        return {g["NatGatewayId"] for g in pages(self.ec2.describe_nat_gateways, "NatGateways", Filters=self.filters)
                if g.get("VpcId") == self.vpc and g.get("State") == "available"}

    @cached_property
    def endpoints(self) -> dict[str, dict[str, Any]]:
        return {e["VpcEndpointId"]: e for e in pages(self.ec2.describe_vpc_endpoints, "VpcEndpoints", Filters=self.filters)
                if e.get("VpcId") == self.vpc and e.get("State") == "available" and e.get("IpAddressType") != "ipv6"}

    def _active(self, route: dict[str, Any]) -> bool:
        if route.get("State") != "active":
            return False
        if gateway := route.get("NatGatewayId"):
            return gateway in self.gateways
        target = route.get("GatewayId", "")
        if target.startswith("vpce-"):
            return target in self.endpoints
        # A private address cannot use an internet gateway directly. Appliances,
        # central firewalls and private links may use a more specific route.
        return target.startswith("vgw-") or any(route.get(key) for key in (
            "TransitGatewayId", "NetworkInterfaceId", "InstanceId", "VpcPeeringConnectionId",
            "CoreNetworkArn", "LocalGatewayId",
        ))

    def check(self, subnet: str) -> None:
        tables = self.tables.get(subnet, self.tables.get("", []))
        if len(tables) != 1 or tables[0] is None:
            raise Refused("no unique associated route table")
        table = tables[0]
        if any(nat_tag(key) for key in tag_map(table)):
            raise Refused("the route table belongs to an EC2 NAT pool, use nat=True for pool workers")
        routes = [r for r in table.get("Routes", []) if r.get("DestinationCidrBlock") or r.get("DestinationPrefixListId")]
        defaults = [r for r in routes if r.get("DestinationCidrBlock") == DEFAULT]
        if defaults:
            if len(defaults) != 1 or not self._active(defaults[0]):
                raise Refused("the IPv4 default route has no available private egress target")
            return
        # Endpoint-only networks don't need an internet route. Gateway endpoints
        # appear as prefix-list routes, interface endpoints use local VPC routing.
        if any(self._active(r) for r in routes):
            return
        if (any(r.get("GatewayId") == "local" and r.get("State") == "active" for r in routes)
                and any(e.get("VpcEndpointType") == "Interface" and e.get("SubnetIds")
                        for e in self.endpoints.values())):
            return
        raise Refused("no active private IPv4 route or available VPC endpoint")
