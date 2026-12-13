"""Reference AWS handler for Nabedra Container Apps (admin API v3).

One run handles one event, read from ``NCA_EVENT``, with the per-run key in ``NCA_API_KEY``:

- ``capacity.needed``: launches EC2 instances that join as workers (``machines.invite``
  bootstrap as user data): ``needed`` instances of the first configured type for a floor event
  (``reason: "min"``), or the count the pending request needs (``reason: "pending"``); never more
  than the event's ``room`` less this handler's launches that have not joined yet.
- ``machine.idle``: drains the machine, terminates its instance and removes it; a refused drain
  keeps it.
- ``volume.*``: creates, attaches, detaches, resizes and deletes EBS volumes (persistent) and
  EFS access points (shared), and answers with ``volumes.done(request_id)`` or ``volumes.failed(request_id)``.

Exit 0 means the event is handled (also when there was deliberately nothing to do); any other
exit asks the cluster to retry. Check provider tags before provisioning. EC2 launch
tokens include the shortage, fleet size and count. Storage tokens use the stable
request id. Both are scoped to this cluster.

The handler keeps no machine bounds of its own: the cluster's ``MachineScale`` decides them and
each event carries what is left of them (``room``, ``needed``).

Configuration (environment):

- ``INSTANCE_TYPES``: comma-separated EC2 types, tried smallest first for pending pods; floor
  events launch the first one (default ``t3.large``).
- ``SUBNETS``: comma-separated subnet ids; their zones are looked up.
- ``LAUNCH_TEMPLATE``: launch template name or id (``lt-...``): AMI, security group, profile.
- ``EFS``: EFS file system id (``fs-...``) for shared volumes; unset refuses them.

AWS credentials come from the controller's instance profile (IMDS, reachable from handler
pods only) or the usual boto3 environment.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
from typing import Any

import boto3
from botocore.exceptions import ClientError

from nabedra_container_apps import Cluster, Event
from nabedra_container_apps import errors as nca_errors

# Requests AWS refuses for good: the volume is reported failed instead of retried forever.
PERMANENT = {
    "InvalidParameterValue",
    "InvalidParameterCombination",
    "InvalidZone.NotFound",
    "VolumeLimitExceeded",
    "MaxIOPSLimitExceeded",
    "UnsupportedOperation",
    "FileSystemNotFound",
    "AccessPointLimitExceeded",
    "BadRequest",
}
WAIT = {"Delay": 5, "MaxAttempts": 60}
SIZE_UNITS = {"": 1, "K": 1000, "M": 1000**2, "G": 1000**3, "T": 1000**4,
              "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4}
ARCH = {"amd64": "x86_64", "arm64": "arm64"}


def log(message: str) -> None:
    print(f"aws-handler: {message}", file=sys.stderr, flush=True)


def bytes_of(size: str | None) -> int:
    """A canonical size string ("512Mi", "10Gi", "0") as bytes."""
    if not size:
        return 0
    digits = size.rstrip("KMGTi")
    return int(float(digits) * SIZE_UNITS[size[len(digits):]])


def gib_up(size: str | None) -> int:
    """Whole GiB, rounded up, at least 1 (EBS sizes)."""
    return max(1, math.ceil(bytes_of(size) / 1024**3))


def tags(**items: str) -> list[dict[str, str]]:
    return [{"Key": key.replace("_", "-"), "Value": value} for key, value in items.items()]


def token(cluster_id: str, event_id: int | str, what: str = "") -> str:
    """An idempotency token (EC2 allows 64 ASCII characters)."""
    raw = json.dumps([cluster_id, str(event_id), what], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class Config:
    def __init__(self) -> None:
        env = os.environ
        self.instance_types = [t.strip() for t in env.get("INSTANCE_TYPES", "t3.large").split(",") if t.strip()]
        if not self.instance_types:
            raise ValueError("INSTANCE_TYPES must name at least one instance type")
        self.subnets = [s.strip() for s in env.get("SUBNETS", "").split(",") if s.strip()]
        self.subnet_zones = json.loads(env.get("SUBNET_ZONES", "{}"))
        if self.subnet_zones and sorted(self.subnet_zones.values()) != sorted(self.subnets):
            raise ValueError("SUBNET_ZONES must identify every configured subnet exactly once")
        self.launch_template = env.get("LAUNCH_TEMPLATE", "").strip()
        self.efs = env.get("EFS", "").strip()


class Handler:
    def __init__(self, event: Event, cluster: Cluster, config: Config, session: Any = None) -> None:
        session = session or boto3.session.Session()
        self.deadline = time.monotonic() + int(os.environ.get("NCA_ATTEMPT_TIMEOUT_MS", "900000")) / 1000
        self.event = event
        self.cluster = cluster
        self.config = config
        self.ec2 = session.client("ec2")
        self.efs_client = session.client("efs") if config.efs else None
        self.region = session.region_name or "us-east-1"

    def require_time(self, seconds: int) -> None:
        if self.deadline - time.monotonic() < seconds:
            raise RuntimeError(f"attempt needs at least {seconds} seconds for this operation")

    def run(self) -> None:
        kind = self.event.type
        if kind == "capacity.needed":
            self.capacity_needed()
        elif kind == "machine.idle":
            self.machine_idle()
        elif kind.startswith("volume."):
            self.volume()
        else:
            log(f"event {self.event.id}: nothing to do for {kind}")

    # ── capacity ───────────────────────────────────────────────────────────────────────────

    def fleet(self) -> tuple[int, int, bool]:
        """(enrolled workers, this handler's launches that have not joined, whether this event
        already launched). A launch has joined once its machine is enrolled and past
        ``joining``; one still joining counts here and in the event's ``joining``."""
        workers = [m for m in self.cluster.machines.list() if m.role == "worker"]
        joined = {m.instance_id for m in workers if m.instance_id and m.state != "joining"}
        outstanding = 0
        repeated = False
        pages = self.ec2.get_paginator("describe_instances").paginate(Filters=[
            {"Name": "tag:nca-cluster", "Values": [self.event.cluster_id]},
            {"Name": "tag-key", "Values": ["nca-shortage"]},
            {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
        ])
        for page in pages:
            for reservation in page["Reservations"]:
                for instance in reservation["Instances"]:
                    labels = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
                    if labels.get("nca-event") == str(self.event.id):
                        repeated = True
                    if instance["InstanceId"] not in joined:
                        outstanding += 1
        return len(workers), outstanding, repeated

    def instance_types(self, architectures: list[str]) -> list[tuple[str, float, float]]:
        """(type, approx. allocatable cores, approx. allocatable bytes), smallest first, of the
        configured types that run one of ``architectures`` (any when empty)."""
        wanted = {ARCH.get(a, a) for a in architectures}
        out = []
        answer = self.ec2.describe_instance_types(InstanceTypes=self.config.instance_types)
        for t in answer["InstanceTypes"]:
            archs = set(t.get("ProcessorInfo", {}).get("SupportedArchitectures", []))
            if wanted and not wanted & archs:
                continue
            cores = t["VCpuInfo"]["DefaultVCpus"] - 0.25
            memory = t["MemoryInfo"]["SizeInMiB"] * 1024**2 * 0.9 - 512 * 1024**2
            out.append((t["InstanceType"], cores, memory))
        return sorted(out, key=lambda x: (x[1], x[2]))

    def subnet_for(self, zone: str | None, required: bool) -> str | None:
        if not self.config.subnets:
            return None
        answer = self.ec2.describe_subnets(SubnetIds=self.config.subnets)
        by_zone = {s["AvailabilityZone"]: s["SubnetId"] for s in answer["Subnets"]}
        if self.config.subnet_zones and self.config.subnet_zones != by_zone:
            raise ValueError("configured subnet zones do not match EC2")
        if zone and zone in by_zone:
            return by_zone[zone]
        if required:
            return None
        return self.config.subnets[0]

    def capacity_needed(self) -> None:
        d = self.event.data
        # A launch template does not by itself guarantee labels or devices.
        labels = {"nca-launched-by": "aws-handler"}
        if any(labels.get(k) != v for k, v in (d.get("requires") or {}).items()):
            log(f"event {self.event.id}: unsupported required machine labels")
            return
        workers, outstanding, repeated = self.fleet()
        if repeated:
            log(f"event {self.event.id}: launch already recorded")
            return
        joining = int(d.get("joining") or 0)
        # This handler's launches the cluster does not count yet, not even as joining.
        unjoined = max(0, outstanding - joining)
        # The cluster's room under its MachineScale maximum (null: no maximum is declared).
        room = None if d.get("room") is None else int(d["room"]) - unjoined
        if room is not None and room <= 0:
            log(f"event {self.event.id}: no room under the cluster's maximum, counting {unjoined} launches not joined yet")
            return
        if d.get("reason") == "min":
            # The floor: the missing workers, of the first configured type. ``needed`` already
            # counts the machines the cluster sees joining.
            itype = self.config.instance_types[0]
            count = int(d.get("needed") or 0) - unjoined
        else:
            largest, requested = d.get("largest_pod") or {}, d.get("requested") or {}
            fits = [t for t in self.instance_types(d.get("architectures") or [])
                    if t[1] >= float(largest.get("cpu", 0)) and t[2] >= bytes_of(largest.get("memory"))]
            if not fits:
                log(f"event {self.event.id}: no configured instance type fits the largest pending pod")
                return
            itype, cores, memory = fits[0]
            count = max(1, math.ceil(float(requested.get("cpu", 0)) / cores),
                        math.ceil(bytes_of(requested.get("memory")) / memory))
            # Machines on their way, and workers the event did not count yet, take part of it.
            observed = int(d.get("machines", workers))
            count -= max(outstanding, joining) + max(0, workers - observed)
        if room is not None:
            count = min(room, count)
        if count <= 0:
            log(f"event {self.event.id}: outstanding launches cover this request")
            return
        shortage = str(d.get("shortage_id") or f"event-{self.event.id}")
        zone = d.get("required_zone") or d.get("preferred_zone")
        subnet = self.subnet_for(zone, required=bool(d.get("required_zone")))
        if d.get("required_zone") and self.config.subnets and subnet is None:
            log(f"event {self.event.id}: no configured subnet in required zone {zone}")
            return
        self.require_time(60)
        invite = self.cluster.machines.invite(max_uses=count, labels=labels)
        request: dict[str, Any] = {
            "ClientToken": token(self.event.cluster_id, shortage,
                                 f"/{workers + max(outstanding, joining)}/{count}"),
            "InstanceType": itype,
            "MinCount": count,
            "MaxCount": count,
            "UserData": invite.bootstrap or "",
            "TagSpecifications": [{"ResourceType": "instance", "Tags": tags(
                nca_cluster=self.event.cluster_id, nca_event=str(self.event.id),
                nca_shortage=shortage)}],
        }
        if self.config.launch_template:
            key = "LaunchTemplateId" if self.config.launch_template.startswith("lt-") else "LaunchTemplateName"
            request["LaunchTemplate"] = {key: self.config.launch_template}
        if subnet:
            request["SubnetId"] = subnet
        try:
            answer = self.ec2.run_instances(**request)
        except ClientError as e:
            # The same ClientToken with other parameters (a new invite): the first run launched.
            if e.response["Error"]["Code"] == "IdempotentParameterMismatch":
                log(f"event {self.event.id}: instances were already launched for it")
                return
            raise
        ids = [i["InstanceId"] for i in answer["Instances"]]
        log(f"event {self.event.id}: launched {count} x {itype}: {', '.join(ids)}")

    def machine_idle(self) -> None:
        d = self.event.data
        machine, instance = d["machine_id"], d.get("instance_id")
        if not instance or not self.ours(instance):
            log(f"event {self.event.id}: keeping {machine}: its instance was not launched by this handler")
            return
        try:
            # The cluster keeps its floor: it refuses (conflict) a drain that would leave fewer
            # workers than its MachineScale minimum, and the machine then stays.
            self.require_time(660)
            self.cluster.machines.drain(machine, timeout="10m")
        except nca_errors.NotFoundError:
            return  # the worker no longer belongs to this cluster
        except (nca_errors.ConflictError, nca_errors.WaitTimeoutError) as e:
            log(f"event {self.event.id}: keeping {machine}: {e}")
            return
        self.require_time(30)
        self.ec2.terminate_instances(InstanceIds=[instance])
        self.cluster.machines.remove(machine)
        log(f"event {self.event.id}: drained {machine}, terminated {instance} and removed it")

    def ours(self, instance: str) -> bool:
        try:
            answer = self.ec2.describe_instances(InstanceIds=[instance])
        except ClientError as e:
            if e.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
                return False
            raise
        for r in answer["Reservations"]:
            for i in r["Instances"]:
                labels = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
                if labels.get("nca-cluster") == self.event.cluster_id and labels.get("nca-shortage"):
                    return True
        return False

    # ── volumes ────────────────────────────────────────────────────────────────────────────

    def volume(self) -> None:
        d = self.event.data
        volume_id = d["volume_id"]
        verb = self.event.type.removeprefix("volume.")
        if not d.get("request_id"):
            raise ValueError("volume operation requires a request_id")
        self.require_time(330)
        shared = d.get("type") == "shared"
        try:
            if shared:
                self.shared(verb, d)
            else:
                self.persistent(verb, d)
        except ClientError as e:
            code = e.response["Error"]["Code"]
            if code not in PERMANENT:
                raise
            message = f"{verb} failed: {code}: {e.response['Error'].get('Message', '')}".strip()
            log(f"event {self.event.id}: volume {volume_id}: {message}")
            self.cluster.volumes.failed(d["request_id"], message[:1000])

    def find_volume(self, volume_id: str) -> dict[str, Any] | None:
        answer = self.ec2.describe_volumes(Filters=[
            {"Name": "tag:nca-cluster", "Values": [self.event.cluster_id]},
            {"Name": "tag:nca-volume", "Values": [volume_id]},
        ])
        live = [v for v in answer["Volumes"] if v["State"] not in ("deleting", "deleted", "error")]
        if len(live) > 1:
            raise RuntimeError("ambiguous disk ownership")
        return live[0] if live else None

    def describe(self, ebs_id: str) -> dict[str, Any] | None:
        try:
            return self.ec2.describe_volumes(VolumeIds=[ebs_id])["Volumes"][0]
        except ClientError as e:
            if e.response["Error"]["Code"] == "InvalidVolume.NotFound":
                return None
            raise

    def attach(self, ebs_id: str, instance: str) -> None:
        vol = self.describe(ebs_id)
        if vol is None:
            raise RuntimeError(f"EBS volume {ebs_id} does not exist")
        attached = [a for a in vol.get("Attachments", []) if a["State"] in ("attaching", "attached")]
        if any(a["InstanceId"] == instance for a in attached):
            self.ec2.get_waiter("volume_in_use").wait(VolumeIds=[ebs_id], WaiterConfig=WAIT)
            return
        if vol["State"] != "available":
            self.ec2.get_waiter("volume_available").wait(VolumeIds=[ebs_id], WaiterConfig=WAIT)
        # The device name is ignored on Nitro instances; the host finds the disk by its serial.
        self.ec2.attach_volume(VolumeId=ebs_id, InstanceId=instance, Device="/dev/sdf")
        self.ec2.get_waiter("volume_in_use").wait(VolumeIds=[ebs_id], WaiterConfig=WAIT)

    def detach(self, ebs_id: str, instance: str | None, force: bool) -> None:
        vol = self.describe(ebs_id)
        if vol is None:
            return
        for a in vol.get("Attachments", []):
            if a["State"] in ("attaching", "attached") and (instance is None or a["InstanceId"] == instance):
                self.ec2.detach_volume(VolumeId=ebs_id, InstanceId=a["InstanceId"], Force=force)
        if vol["State"] != "available":
            self.ec2.get_waiter("volume_available").wait(VolumeIds=[ebs_id], WaiterConfig=WAIT)

    def persistent(self, verb: str, d: dict[str, Any]) -> None:
        volume_id = d["volume_id"]
        if verb == "create":
            vol = self.find_volume(volume_id)
            if vol is None:
                vol = self.ec2.create_volume(
                    ClientToken=token(self.event.cluster_id, d["request_id"]),
                    AvailabilityZone=d["zone"],
                    Size=gib_up(d.get("size")),
                    VolumeType="gp3",
                    TagSpecifications=[{"ResourceType": "volume", "Tags": tags(
                        nca_cluster=self.event.cluster_id, nca_volume=volume_id,
                        nca_app=d["app_id"], nca_name=d["name"], nca_request=d["request_id"])}],
                )
                log(f"event {self.event.id}: created {vol['VolumeId']} for volume {volume_id}")
                self.ec2.get_waiter("volume_available").wait(VolumeIds=[vol["VolumeId"]], WaiterConfig=WAIT)
            self.attach(vol["VolumeId"], d["instance_id"])
            self.cluster.volumes.done(d["request_id"], external_id=vol["VolumeId"])
        elif verb == "attach":
            self.attach(d["external_id"], d["instance_id"])
            self.cluster.volumes.done(d["request_id"], external_id=d["external_id"])
        elif verb == "detach":
            self.detach(d["external_id"], d.get("instance_id"), bool(d.get("force")))
            self.cluster.volumes.done(d["request_id"])
        elif verb == "resize":
            self.resize(d["external_id"], gib_up(d.get("size")))
            self.cluster.volumes.done(d["request_id"])
        elif verb == "delete":
            if d.get("external_id"):
                self.detach(d["external_id"], None, True)
                try:
                    self.ec2.delete_volume(VolumeId=d["external_id"])
                except ClientError as e:
                    if e.response["Error"]["Code"] != "InvalidVolume.NotFound":
                        raise
            self.cluster.volumes.done(d["request_id"])
        else:
            log(f"event {self.event.id}: unknown volume request {verb}")

    def resize(self, ebs_id: str, gib: int) -> None:
        vol = self.describe(ebs_id)
        if vol is None:
            raise RuntimeError(f"EBS volume {ebs_id} does not exist")
        if vol["Size"] < gib:
            try:
                self.ec2.modify_volume(VolumeId=ebs_id, Size=gib)
            except ClientError as e:
                if e.response["Error"]["Code"] != "IncorrectModificationState":
                    raise
        # The host grows the filesystem once AWS reports the new size (state optimizing).
        for _ in range(WAIT["MaxAttempts"]):
            mods = self.ec2.describe_volumes_modifications(VolumeIds=[ebs_id]).get("VolumesModifications", [])
            current = [m for m in mods if m.get("TargetSize") == gib]
            if not current or current[0]["ModificationState"] in ("optimizing", "completed"):
                return
            if current[0]["ModificationState"] == "failed":
                raise RuntimeError(f"resizing {ebs_id} failed: {current[0].get('StatusMessage', '')}")
            time.sleep(WAIT["Delay"])
        raise RuntimeError(f"resizing {ebs_id} did not finish in time")

    def shared(self, verb: str, d: dict[str, Any]) -> None:
        """A shared volume is a directory of the EFS file system, behind an access point that
        owns it (``external_id``)."""
        volume_id = d["volume_id"]
        if verb in ("attach", "detach", "resize"):
            # Shared volumes are not attached to machines and have no size to grow.
            {"attach": lambda: self.cluster.volumes.done(d["request_id"], external_id=d["external_id"],
                                                          nfs=self.nfs(d)),
             "detach": lambda: self.cluster.volumes.done(d["request_id"]),
             "resize": lambda: self.cluster.volumes.done(d["request_id"])}[verb]()
            return
        if self.efs_client is None:
            self.cluster.volumes.failed(d["request_id"], "the AWS handler has no EFS file system configured")
            return
        if verb == "create":
            point = self.find_access_point(volume_id)
            if point is None:
                point = self.efs_client.create_access_point(
                    ClientToken=token(self.event.cluster_id, d["request_id"]),
                    FileSystemId=self.config.efs,
                    RootDirectory={"Path": self.path(d), "CreationInfo": {
                        "OwnerUid": 0, "OwnerGid": 0, "Permissions": "0777"}},
                    Tags=tags(nca_cluster=self.event.cluster_id, nca_volume=volume_id,
                              nca_app=d["app_id"], nca_name=d["name"]),
                )
                log(f"event {self.event.id}: created {point['AccessPointId']} for volume {volume_id}")
            self.cluster.volumes.done(d["request_id"], external_id=point["AccessPointId"], nfs=self.nfs(d))
        elif verb == "delete":
            if d.get("external_id"):
                try:
                    self.efs_client.delete_access_point(AccessPointId=d["external_id"])
                except ClientError as e:
                    if e.response["Error"]["Code"] != "AccessPointNotFound":
                        raise
            self.cluster.volumes.done(d["request_id"])

    def find_access_point(self, volume_id: str) -> dict[str, Any] | None:
        pages = self.efs_client.get_paginator("describe_access_points").paginate(FileSystemId=self.config.efs)
        for page in pages:
            for point in page["AccessPoints"]:
                if {"Key": "nca-cluster", "Value": self.event.cluster_id} in point.get("Tags", []) and \
                        {"Key": "nca-volume", "Value": volume_id} in point.get("Tags", []) and \
                        point.get("LifeCycleState") not in ("deleting", "deleted"):
                    return point
        return None

    def path(self, d: dict[str, Any]) -> str:
        return f"/nca/{self.event.cluster_id}/{d['volume_id']}"

    def nfs(self, d: dict[str, Any]) -> str:
        return f"{self.config.efs}.efs.{self.region}.amazonaws.com:{self.path(d)}"


def main() -> int:
    event = Event.from_env()
    config = Config()
    with Cluster.from_env() as cluster:
        Handler(event, cluster, config).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
