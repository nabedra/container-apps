"""Starting machines: from the settings, the launch template and the defaults to ``RunInstances``.

A setting of ``aws.Machines`` wins over the launch template, the template wins over a default.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import time
from collections.abc import Callable
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from . import images
from .aws import Aws, log, tag_list, tag_map
from .capacity import MachineType
from .images import Image
from .nat_network import pages
from .private_network import PrivateRoutes, check_template
from .refusals import Later, Refused, code_of, explain, quoted, text_of
from .settings import DEFAULT_OS, MachineSettings, nat_tag

POLICY = "machines.json"
# AWS has no machine of this kind there now: another type or another place can still work.
_NEXT_TYPE = {
    "InsufficientInstanceCapacity": "no {spot}machine of type {type} is left in {zone}",
    "InsufficientHostCapacity": "no {spot}machine of type {type} is left in {zone}",
    "InsufficientCapacity": "no {spot}machine of type {type} is left in {zone}",
    "SpotMaxPriceTooLow": "no spot machine of type {type} is left in {zone}",
    "Unsupported": "{zone} has no machines of type {type}",
    "VcpuLimitExceeded": "the account's vCPU limit for machines like {type} is reached; ask AWS for more under Service "
                         "Quotas, EC2",
    "InstanceLimitExceeded": "the account's limit for machines of type {type} is reached; ask AWS for more under Service "
                             "Quotas, EC2",
    "MaxSpotInstanceCountExceeded": "the account's limit for spot machines is reached; ask AWS for more under Service "
                                    "Quotas, EC2, or leave out spot=True",
}
_NEXT_SUBNET = {
    "InsufficientFreeAddressesInSubnet": "the subnet {subnet} has no free addresses",
}


class Place:
    """A subnet and its zone."""

    def __init__(self, raw: dict[str, Any]) -> None:
        self.subnet: str = raw["SubnetId"]
        self.zone: str = raw["AvailabilityZone"]
        self.vpc: str = raw["VpcId"]


class Launcher:
    def __init__(self, aws: Aws, settings: MachineSettings, cluster_id: str) -> None:
        if settings.private and (settings.nat or not settings.subnets):
            raise Refused("private=True requires explicit worker subnets and cannot use nat=True")
        self.aws = aws
        self.settings = settings
        self.cluster_id = cluster_id
        self.template_version: dict[str, str] | None = None
        self.template: dict[str, Any] = self._read_template() if settings.launch_template else {}
        self._images: dict[str, Image] = {}
        self._controller: dict[str, Any] | None = None

    # ── what the launch template says ──────────────────────────────────────────────────────

    def _read_template(self) -> dict[str, Any]:
        name = self.settings.launch_template or ""
        key = "LaunchTemplateId" if name.startswith("lt-") else "LaunchTemplateName"
        try:
            found = self.aws.ec2.describe_launch_template_versions(**{key: name}, Versions=["$Default"])
            version = found["LaunchTemplateVersions"][0]
        except (ClientError, IndexError, BotoCoreError) as error:
            gone = f"launch_template: AWS has no launch template {name} in {self.aws.region}; correct the name"
            if isinstance(error, IndexError):
                raise Refused(gone) from None
            if isinstance(error, ClientError) and code_of(error).startswith("InvalidLaunchTemplate"):
                raise Refused(gone) from None
            raise explain(error, POLICY) from None
        # The version that was read is the one that is started, whoever changes the template meanwhile.
        self.template_version = {key: name, "Version": str(version["VersionNumber"])}
        template = version.get("LaunchTemplateData") or {}
        if any(nat_tag(tag["Key"]) for spec in template.get("TagSpecifications") or [] for tag in spec.get("Tags", [])):
            raise Refused("launch_template: remove the tags reserved for aws.Nat (nca-nat and nca-nat-*)")
        if self.settings.private:
            check_template(template)
            # A name can be reused after deletion. Launch only the exact template we inspected.
            if not version.get("LaunchTemplateId"):
                raise Refused("launch_template: AWS did not identify the inspected template")
            self.template_version = {"LaunchTemplateId": version["LaunchTemplateId"],
                                     "Version": str(version["VersionNumber"])}
        if self.settings.nat:
            interfaces = template.get("NetworkInterfaces") or []
            if len(interfaces) > 1 or any(i.get("NetworkInterfaceId") or i.get("SubnetId") or
                                          i.get("DeviceIndex", 0) != 0 or i.get("AssociateCarrierIpAddress")
                                          for i in interfaces):
                raise Refused("launch_template: nat=True needs one new network interface in a subnet chosen by aws.Nat")
            if template.get("SecurityGroupIds") or template.get("SecurityGroups"):
                raise Refused("launch_template: nat=True needs the security groups on the interface or in "
                              "aws.Machines(security_groups=...) instead of at the top of the template")
        return template

    def _interfaces(self) -> list[dict[str, Any]]:
        return self.template.get("NetworkInterfaces") or []

    # ── the system ─────────────────────────────────────────────────────────────────────────

    def _own_image(self) -> Image | None:
        own = self.settings.ami or (None if self.settings.os else self.template.get("ImageId"))
        if not own:
            return None
        where = "ami=" if self.settings.ami else "the launch template"
        if not own.startswith("ami-"):
            raise Refused(f"{where} names its image as {own}; aws.Machines needs its ID, so give ami= or os=")
        if own not in self._images:
            self._images[own] = images.given(self.aws, own, where, POLICY)
        return self._images[own]

    def runnable(self, types: list[MachineType]) -> list[MachineType]:
        """The types that the owner's image runs on; all of them when the image is ours to choose."""
        own = self._own_image()
        if own is None:
            return types
        found = [t for t in types if own.architecture in t.architectures]
        if not found:
            raise Refused(f"the image {own.id} is for {own.architecture} processors, and no type in "
                          f"{quoted(t.name for t in types)} has one; use an image and types that belong together")
        return found

    def image_for(self, itype: MachineType) -> Image:
        own = self._own_image()
        if own is not None:
            return own
        architecture = "arm64" if "x86_64" not in itype.architectures else "x86_64"
        if architecture not in self._images:
            self._images[architecture] = images.newest(self.aws, self.settings.os or DEFAULT_OS, architecture, POLICY)
        return self._images[architecture]

    def _root_mapping(self, image: Image) -> dict[str, Any]:
        for mapping in self.template.get("BlockDeviceMappings") or []:
            if mapping.get("DeviceName") == image.root_device and mapping.get("Ebs"):
                return mapping
        return {}

    def fixed_disk(self, image: Image) -> int | None:
        """The disk size that somebody chose, in GiB."""
        return self.settings.disk_gib or self._root_mapping(image).get("Ebs", {}).get("VolumeSize")

    def _disks(self, image: Image, disk_gib: int) -> list[dict[str, Any]]:
        mappings = [copy.deepcopy(m) for m in self.template.get("BlockDeviceMappings") or []
                    if m.get("DeviceName") != image.root_device]
        for mapping in mappings:
            if mapping.get("Ebs"):
                mapping["Ebs"]["Encrypted"] = True
        root = dict(self._root_mapping(image).get("Ebs", {}))
        root.setdefault("VolumeType", "gp3")
        root.setdefault("DeleteOnTermination", True)
        root.update(VolumeSize=disk_gib, Encrypted=True)
        return [{"DeviceName": image.root_device, "Ebs": root}, *mappings]

    # ── the place ──────────────────────────────────────────────────────────────────────────

    def controller(self) -> dict[str, Any]:
        """The controller's instance, whose network the machines get by default."""
        if self._controller is None:
            own = os.environ.get("NCA_INSTANCE_ID", "").strip()
            need = "set security_groups= in aws.Machines" if self.settings.nat else (
                "set subnets= and security_groups= in aws.Machines")
            if not own:
                raise Refused(f"the controllers don't run on EC2, so there is no network to take over; {need}")
            try:
                found = self.aws.ec2.describe_instances(InstanceIds=[own])["Reservations"]
            except ClientError as error:
                if code_of(error).startswith("InvalidInstanceID"):
                    raise Refused(f"AWS doesn't show the controller's instance {own} to this account; {need}") from None
                raise explain(error, POLICY) from None
            except BotoCoreError as error:
                raise explain(error, POLICY) from None
            if not found:
                raise Refused(f"AWS doesn't show the controller's instance {own} to this account; {need}")
            self._controller = found[0]["Instances"][0]
        return self._controller

    def _nat_route(self, table: dict[str, Any]) -> tuple[str, str] | None:
        """Check the live association and default route as well as the pool's readiness tags."""
        tags = tag_map(table)
        if tags.get("nca-cluster") != self.cluster_id or tags.get("nca-nat") != "pool":
            return None
        subnet = tags.get("nca-nat-subnet", "")
        target = tags.get("nca-nat-target", "")
        state = tags.get("nca-nat-state", "")
        if state not in ("preferred", "ready") or not subnet.startswith("subnet-") or not target.startswith("eni-"):
            return None
        if not any(a.get("SubnetId") == subnet and not a.get("Main")
                   and a.get("AssociationState", {}).get("State", "associated") == "associated"
                   for a in table.get("Associations", [])):
            return None
        if not any(r.get("DestinationCidrBlock") == "0.0.0.0/0" and r.get("State") == "active"
                   and r.get("NetworkInterfaceId") == target for r in table.get("Routes", [])):
            return None
        return subnet, state

    def _nat_subnets(self) -> list[str]:
        filters = [{"Name": "tag:nca-cluster", "Values": [self.cluster_id]},
                   {"Name": "tag:nca-nat", "Values": ["pool"]},
                   {"Name": "tag:nca-nat-state", "Values": ["preferred", "ready"]}]
        ready: dict[str, str] = {}
        try:
            pages = self.aws.ec2.get_paginator("describe_route_tables").paginate(Filters=filters)
            for page in pages:
                for table in page["RouteTables"]:
                    route = self._nat_route(table)
                    if route is not None:
                        subnet, state = route
                        ready[subnet] = state
        except (ClientError, BotoCoreError) as error:
            raise explain(error, "nat.json") from None
        if not ready:
            raise Later("waiting for aws.Nat to route a private subnet")
        return sorted(ready, key=lambda subnet: (ready[subnet] != "preferred", subnet))

    def places(self, required: str | None, preferred: str | None,
               eligible: set[str] | None = None) -> list[Place]:
        """The subnets in the order they are tried."""
        if eligible is not None:
            if not eligible or (required and required not in eligible):
                raise Refused(f"no eligible worker subnet in {required or 'the configured zones'}")
            if not self.settings.subnets:
                raise Refused("subnets: supply explicit worker subnets for zone placement")
        if self.settings.nat:
            names = self._nat_subnets()
        else:
            in_template = [i["SubnetId"] for i in self._interfaces()[:1] if i.get("SubnetId")]
            names = list(self.settings.subnets) or in_template or [self.controller()["SubnetId"]]
        try:
            if self.settings.private or eligible is not None:
                raw = list(pages(self.aws.ec2.describe_subnets, "Subnets", SubnetIds=names))
                if (len(raw) != len(names) or {s.get("SubnetId") for s in raw} != set(names)
                        or any(not s.get("AvailabilityZone") or not s.get("VpcId") for s in raw)):
                    raise Refused("subnets: AWS did not verify every requested subnet, zone and VPC")
            else:
                raw = self.aws.ec2.describe_subnets(SubnetIds=names)["Subnets"]
        except ClientError as error:
            if code_of(error).startswith("InvalidSubnet"):
                if self.settings.nat:
                    raise Later("waiting for aws.Nat to refresh its private subnets") from None
                gone = [n for n in names if n in text_of(error)] or names
                raise Refused(f"AWS has no subnet {', '.join(gone)} in {self.aws.region}; correct subnets= of "
                              f"aws.Machines") from None
            raise explain(error, POLICY) from None
        except BotoCoreError as error:
            raise explain(error, POLICY) from None
        found = {s["SubnetId"]: Place(s) for s in raw}
        places = [found[n] for n in names if n in found]
        if self.settings.nat and not any(not required or p.zone == required for p in places):
            where = f" in {required}" if required else ""
            raise Later(f"waiting for aws.Nat to route a private subnet{where}")
        if len({p.vpc for p in places}) > 1:
            raise Refused("subnets: they belong to more than one VPC; the machines of a cluster need one network")
        if eligible is not None:
            places = [p for p in places if p.zone in eligible]
            if not places:
                raise Refused("subnets: no worker subnet in the eligible zones " + ", ".join(sorted(eligible)))
        if required:
            inside = [p for p in places if p.zone == required]
            if not inside:
                zones = ", ".join(sorted({p.zone for p in places}))
                if self.settings.private or eligible is not None:
                    raise Refused(f"subnets: no worker subnet in required zone {required}, found {zones}")
                raise Refused(f"the waiting pods need a machine in {required}, where their disk is, and the subnets of "
                              f"aws.Machines are in {zones}; add a subnet of {required} to subnets=")
            places = inside
        if self.settings.private:
            places = self._private_places(places, {s["SubnetId"]: s for s in raw})
        return sorted(places, key=lambda p: p.zone != preferred)

    def _private_places(self, places: list[Place], subnets: dict[str, dict[str, Any]]) -> list[Place]:
        try:
            routes = PrivateRoutes(self.aws.ec2, places[0].vpc)
            usable: list[Place] = []
            failed: list[str] = []
            for place in places:
                subnet = subnets[place.subnet]
                try:
                    if subnet.get("State") != "available" or subnet.get("Ipv6Native"):
                        raise Refused("the subnet is unavailable or IPv6-only")
                    routes.check(place.subnet)
                except Refused as problem:
                    reason = f"private egress in {place.zone} ({place.subnet}): {problem}"
                    failed.append(reason)
                    log(reason)
                else:
                    usable.append(place)
        except (ClientError, BotoCoreError) as error:
            raise explain(error, POLICY) from None
        if not usable:
            raise Refused("; ".join(failed))
        return usable

    def _groups(self, place: Place) -> list[str]:
        """Security groups; empty when the template has its own."""
        if self.settings.security_groups:
            return list(self.settings.security_groups)
        if self.template.get("SecurityGroupIds") or self.template.get("SecurityGroups"):
            return []
        if any(i.get("Groups") for i in self._interfaces()[:1]):
            return []
        controller = self.controller()
        if controller.get("VpcId") != place.vpc:
            raise Refused(f"security_groups: the subnet {place.subnet} is in another VPC than the controllers, so the "
                          f"machines can't have their security groups; set security_groups= in aws.Machines")
        return [g["GroupId"] for g in controller.get("SecurityGroups", [])]

    # ── the request ────────────────────────────────────────────────────────────────────────

    def template_user_data(self) -> bytes:
        return base64.b64decode(self.template.get("UserData") or "")

    def _request(self, itype: MachineType, place: Place, disk_gib: int, tags: dict[str, str]) -> dict[str, Any]:
        image = self.image_for(itype)
        request: dict[str, Any] = {
            "InstanceType": itype.name, "ImageId": image.id, "BlockDeviceMappings": self._disks(image, disk_gib),
            # The machine deletes itself by turning itself off, without any right on AWS.
            "InstanceInitiatedShutdownBehavior": "terminate",
        }
        if self.template_version:
            request["LaunchTemplate"] = self.template_version
        # A worker launched for an app or the cluster minimum may host a sandbox later.
        if itype.nested_virtualization:
            request["CpuOptions"] = {**(self.template.get("CpuOptions") or {}), "NestedVirtualization": "enabled"}
        groups = self._groups(place)
        if self._interfaces() or self.settings.nat or self.settings.private:
            # With network interfaces in the template, AWS takes subnet and groups only inside them.
            interfaces = copy.deepcopy(self._interfaces()) or [{}]
            interfaces[0]["SubnetId"] = place.subnet
            if self.settings.nat or self.settings.private:
                interfaces[0].update(DeviceIndex=0, AssociatePublicIpAddress=False)
            if groups:
                interfaces[0]["Groups"] = groups
            request["NetworkInterfaces"] = interfaces
        else:
            request["SubnetId"] = place.subnet
            if groups:
                request["SecurityGroupIds"] = groups
        if self.settings.role:
            request["IamInstanceProfile"] = {"Arn" if self.settings.role.startswith("arn:") else "Name": self.settings.role}
        if self.settings.spot:
            request["InstanceMarketOptions"] = {"MarketType": "spot", "SpotOptions": {
                "SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"}}
        if self.settings.private:
            request["MetadataOptions"] = {**(self.template.get("MetadataOptions") or {}), "HttpTokens": "required"}
        elif not self.template.get("MetadataOptions"):
            request["MetadataOptions"] = {"HttpTokens": "required"}
        # Tags in a request replace the template's for the same kind of resource, so those come along.
        from_template = {s["ResourceType"]: {t["Key"]: t["Value"] for t in s.get("Tags", [])}
                         for s in self.template.get("TagSpecifications") or []}
        request["TagSpecifications"] = [
            {"ResourceType": kind, "Tags": tag_list({**from_template.get(kind, {}), **self.settings.tags, **tags})}
            for kind in ("instance", "volume", "network-interface")]
        return request

    def _sentences(self, itype: MachineType, error: ClientError) -> dict[str, str]:
        """Refusals that no other type or subnet can help with."""
        groups = ", ".join(self.settings.security_groups) or "of the launch template"
        role = self.settings.role or "of the launch template"
        profile = (f"role: AWS has no instance profile {role}; correct role= of aws.Machines (a role made outside the AWS "
                   f"console needs an instance profile of its own)")
        return {
            **({"InvalidParameterValue": profile} if "iaminstanceprofile" in text_of(error).lower() else {}),
            "InvalidGroup.NotFound": f"security_groups: AWS doesn't know a group of {groups} in the VPC of the subnet; "
                                     f"correct security_groups= of aws.Machines",
            "InvalidGroupId.Malformed": f"security_groups: {groups} is not the ID of a group, such as sg-0123456789abcdef0",
            "InvalidSecurityGroupID.NotFound": f"security_groups: AWS doesn't know a group of {groups} in the VPC of the "
                                               f"subnet; correct security_groups= of aws.Machines",
            "InvalidIamInstanceProfileName.NotFound": profile,
            "InvalidIamInstanceProfileArn.Malformed": profile,
            "InvalidInstanceType": f"AWS has no instance type {itype.name} in {self.aws.region}; correct the types of "
                                   f"aws.Machines",
            "AuthFailure.ServiceLinkedRoleCreationNotPermitted": "this account has never started a spot machine, and AWS wants a "
                                 "role of its own for it: run aws iam create-service-linked-role --aws-service-name "
                                 "spot.amazonaws.com once as an account administrator, or leave out spot=True",
            "PendingVerification": "AWS is still checking this account for EC2, which can take a few hours; it starts no "
                                   "machine until then",
        }

    def start(self, types: list[MachineType], places: list[Place], count: int, sizes: Callable[[int], int],
              event_id: str, tags: dict[str, str], user_data: Callable[[], bytes], *, slot: int | None = None) -> None:
        """Starts ``count`` machines: of the first type that AWS has, in the first subnet that has it. When
        no choice has all of them, it takes what each one has. ``sizes`` gives the disk of each of so many
        machines. ``user_data`` is asked for once, just before the first request, because it makes the
        invite. Refuses when none started."""
        left, script = count, None
        reasons: dict[str, None] = {}
        for all_or_nothing in (True, False) if count > 1 else (True,):
            for place in places:
                for itype in types:
                    disk = sizes(left)
                    request = self._request(itype, place, disk, {**tags, "nca-disk": str(disk)})
                    if script is None:
                        script = user_data()
                    code, ids = self._ask(itype, request, left if all_or_nothing else 1, left, event_id, place, script, slot)
                    if ids is None:
                        return
                    left -= len(ids)
                    if left <= 0:
                        return
                    if code:
                        words = {"type": itype.name, "zone": place.zone, "subnet": place.subnet,
                                 "spot": "spot " if self.settings.spot else ""}
                        reasons[(_NEXT_TYPE.get(code) or _NEXT_SUBNET[code]).format(**words)] = None
                    if code in _NEXT_SUBNET:
                        break
        why = "; ".join(reasons)
        if left < count:
            log(f"event {event_id}: {left} of {count} machines are missing: {why}")
            return
        hint = "" if "Service Quotas" in why else "; add other types, or subnets of other zones, to aws.Machines"
        raise Refused(f"AWS started no machine: {why}{hint}")

    def _ask(self, itype: MachineType, request: dict[str, Any], least: int, most: int, event_id: str, place: Place,
             script: bytes, slot: int | None) -> tuple[str, list[str] | None]:
        """One request to AWS: (why another choice is worth a try, the instances). ``None`` instead of
        instances when an earlier run of this event already started them."""
        what = json.dumps([self.cluster_id, itype.name, place.subnet] if slot is None
                          else [self.cluster_id, itype.name, place.subnet, slot])
        # The same event asks with the same token, whoever runs it: AWS starts its machines once.
        token = f"nca-{hashlib.sha256(what.encode()).hexdigest()[:32]}-{event_id}"
        try:
            answer = self.aws.ec2.run_instances(**request, MinCount=least, MaxCount=most, ClientToken=token,
                                                UserData=script)
        except ClientError as error:
            code = code_of(error)
            if code == "IdempotentParameterMismatch":
                log(f"event {event_id}: an earlier run of it already started machines")
                return "", None
            if code in _NEXT_TYPE or code in _NEXT_SUBNET:
                log(f"event {event_id}: {itype.name} in {place.zone}: {code}: {text_of(error)}")
                return code, []
            raise explain(error, POLICY, self._sentences(itype, error)) from None
        except BotoCoreError as error:
            raise explain(error, POLICY) from None
        ids = [i["InstanceId"] for i in answer["Instances"]]
        log(f"event {event_id}: started {len(ids)} x {itype.name} in {place.zone}: {', '.join(ids)}")
        self._wait_until_listed(ids)
        return "", ids

    def _wait_until_listed(self, ids: list[str]) -> None:
        """Lists of AWS lag behind its answers. The next run counts what is listed, so this one ends
        when its machines are."""
        for pause in (0, 0.5, 1, 1, 2, 2, 3, 5):
            time.sleep(pause)
            try:
                found = self.aws.ec2.describe_instances(InstanceIds=ids)["Reservations"]
            except (ClientError, BotoCoreError):
                continue
            if sum(len(r["Instances"]) for r in found) >= len(ids):
                return
