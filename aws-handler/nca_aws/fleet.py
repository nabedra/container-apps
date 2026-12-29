"""The machines this helper started, read from the tags of their EC2 instances.

Nothing else is remembered anywhere: a run that was killed at any line is started again and finds
here what the first one did. AWS can show an ended instance for a while, usually less than an hour. Its tags on
the instance are available only while AWS lists it.

==================  ==============================================================================
Tag                 Value
==================  ==============================================================================
``nca-cluster``     The cluster. With ``nca-shortage`` it makes an instance ours
``nca-shortage``    The shortage the machine was started for
``nca-event``       The event, so the same event starts nothing twice
``nca-reason``      ``min`` or ``pending``: why the cluster asked
``nca-settings``    The fingerprint of the settings it was started with
``nca-disk``        The size of its disk in GiB
``nca-measured``    What it had room for once it joined, and the need it could not serve (`Measured`)
``nca-failed``      Why it never joined, when this helper had to end it
==================  ==============================================================================
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from nabedra_container_apps.status import Machine

from .aws import Aws, aws_time, tag_list, tag_map
from .sizes import GIB

# A machine turns itself off 8 minutes after it started and its invite ends before that of the next
# request. Past this age one that isn't in the cluster isn't coming.
COMING = timedelta(minutes=12)
# Ends that somebody else chose. Every other end of a machine that never joined is a failure to tell.
_ENDED_BY_OTHERS = ("Client.UserInitiatedShutdown", "Client.UserInitiatedHibernate", "Server.SpotInstanceTermination",
                    "Server.SpotInstanceShutdown", "Server.ScheduledStop")


@dataclass(frozen=True)
class Measured:
    """What a joined machine really offers to pods, and for which need that was not enough."""

    cpu: float
    memory: int
    disk: int
    unfit_for: str = ""

    def tag(self) -> str:
        return f"{self.cpu:g} {self.memory} {self.disk} {self.unfit_for}".strip()

    @classmethod
    def from_tag(cls, value: str) -> Measured | None:
        parts = value.split(" ", 3)
        try:
            return cls(float(parts[0]), int(parts[1]), int(parts[2]), parts[3] if len(parts) > 3 else "")
        except (IndexError, ValueError):
            return None


class Instance:
    """One EC2 instance of ours, with the machine it became, if it joined."""

    def __init__(self, raw: dict[str, Any], machine: Machine | None) -> None:
        self.id: str = raw["InstanceId"]
        self.type: str = raw["InstanceType"]
        self.nested_virtualization = (raw.get("CpuOptions") or {}).get("NestedVirtualization") == "enabled"
        self.zone: str | None = (raw.get("Placement") or {}).get("AvailabilityZone")
        self.state: str = raw["State"]["Name"]
        self.launched: datetime = raw["LaunchTime"]
        self.tags = tag_map(raw)
        reason = raw.get("StateReason") or {}
        self.end_code: str = reason.get("Code", "")
        self.end_text: str = reason.get("Message", "")
        self.machine = machine

    @property
    def shortage(self) -> str:
        return self.tags["nca-shortage"]

    @property
    def for_floor(self) -> bool:
        return self.tags.get("nca-reason") == "min"

    @property
    def measured(self) -> Measured | None:
        if self.machine is not None:
            free = self.machine.resources.allocatable
            kept = Measured.from_tag(self.tags.get("nca-measured", ""))
            return Measured(free.cpu, free.memory, free.disk, kept.unfit_for if kept else "")
        return Measured.from_tag(self.tags.get("nca-measured", ""))

    @property
    def live(self) -> bool:
        return self.state in ("pending", "running", "stopping", "stopped")

    @property
    def empty(self) -> bool:
        """Joined, usable, and no pod on it."""
        if self.machine is None or self.machine.state != "active":
            return False
        used = self.machine.resources.allocated
        return self.machine.idle_since is not None or (used.cpu == 0 and used.memory == 0 and used.disk == 0)

    @property
    def died(self) -> bool:
        """Ended by itself or by AWS without ever having been seen in the cluster."""
        if self.live or self.machine is not None or "nca-measured" in self.tags:
            return False
        return "nca-failed" in self.tags or bool(self.end_code) and self.end_code not in _ENDED_BY_OTHERS


class Fleet:
    """Our instances beside the enrolled machines, at one moment."""

    def __init__(self, aws: Aws, cluster_id: str, machines: list[Machine]) -> None:
        self.aws = aws
        self.cluster_id = cluster_id
        self.workers = [m for m in machines if m.role == "worker"]
        # A controller is never worker capacity, even if it still carries
        # launch tags from an older enrollment. Never classify it as a stray.
        protected = {m.instance_id for m in machines if m.role != "worker" and m.instance_id}
        protected_addresses = {m.address.rsplit(":", 1)[0] for m in machines if m.role != "worker"}
        self.unknown_instance = any(m.instance_id is None for m in machines)
        by_instance = {m.instance_id: m for m in self.workers if m.instance_id}
        # A machine whose metadata service is off doesn't know its instance.
        by_address = {m.address.rsplit(":", 1)[0]: m for m in self.workers if not m.instance_id}
        self.instances: list[Instance] = []
        self.now = datetime.now().astimezone()
        pages = aws.ec2.get_paginator("describe_instances").paginate(Filters=[
            {"Name": "tag:nca-cluster", "Values": [cluster_id]}, {"Name": "tag-key", "Values": ["nca-shortage"]}])
        for page in pages:
            self.now = aws_time(page)
            for reservation in page["Reservations"]:
                for raw in reservation["Instances"]:
                    if (not is_ours(raw, cluster_id) or raw["InstanceId"] in protected
                            or raw.get("PrivateIpAddress") in protected_addresses):
                        continue
                    machine = by_instance.get(raw["InstanceId"]) or by_address.get(raw.get("PrivateIpAddress", "-"))
                    self.instances.append(Instance(raw, machine))

    def age(self, instance: Instance) -> timedelta:
        return self.now - instance.launched

    def _starting(self, instance: Instance) -> bool:
        return instance.state in ("pending", "running") and self.age(instance) < COMING

    @property
    def coming(self) -> list[Instance]:
        """Started, not in the cluster yet, and young enough to still get there."""
        return [i for i in self.instances if i.machine is None and self._starting(i)]

    @property
    def floor_workers(self) -> int:
        """Enrolled workers that meet the minimum or are finishing their join."""
        # A suspect worker is still reachable until the cluster commits its loss.
        staying = sum(m.state in ("active", "suspect") for m in self.workers)
        # Registration spends the invite before the worker is ready. Credit that gap only
        # while the instance can still join, so a failed registration cannot block a replacement.
        registering = {i.machine.id for i in self.instances
                       if i.machine is not None and i.machine.state == "joining" and self._starting(i)}
        return staying + len(registering)

    @property
    def strays(self) -> list[Instance]:
        """Machines that run, never joined and should have ended by themselves: their system never
        started our script. After a day they are left alone, because the console that tells whether
        one had joined may have lost that line by then."""
        if self.unknown_instance:
            return []  # one of them could be the machine that looks missing
        return [i for i in self.instances if i.live and i.machine is None and "nca-measured" not in i.tags
                and COMING <= self.age(i) < timedelta(days=1)]

    def measured(self, itype: str) -> Measured | None:
        """The least that a machine of ``itype`` offered in this cluster, whoever started it."""
        seen = [i.measured for i in self.instances if i.type == itype]
        found = [m for m in seen if m is not None]
        for worker in self.workers:
            if worker.instance_type == itype and worker.cloud in ("aws", None):
                free = worker.resources.allocatable
                found.append(Measured(free.cpu, free.memory, free.disk))
        if not found:
            return None
        return Measured(min(m.cpu for m in found), min(m.memory for m in found), min(m.disk for m in found))

    @property
    def disk_share(self) -> float:
        """The least part of a machine's disk that pods got in this cluster (1 when unknown)."""
        shares = [i.measured.disk / (int(i.tags["nca-disk"]) * GIB) for i in self.instances
                  if i.measured is not None and i.tags.get("nca-disk", "").isdecimal()]
        return min([s for s in shares if s > 0], default=1.0)

    def remember(self, unfit: Iterable[Instance], need: str) -> None:
        """Writes on joined machines what they offered, so it is still known when they are gone."""
        unfit = {i.id for i in unfit}
        for instance in self.instances:
            if instance.machine is None or not instance.live:
                continue
            seen = instance.measured
            assert seen is not None
            value = Measured(seen.cpu, seen.memory, seen.disk, need if instance.id in unfit else seen.unfit_for).tag()
            if instance.tags.get("nca-measured") != value:
                self.aws.ec2.create_tags(Resources=[instance.id], Tags=tag_list({"nca-measured": value}))
                instance.tags["nca-measured"] = value


def is_ours(raw: dict[str, Any], cluster_id: str) -> bool:
    tags = tag_map(raw)
    return "nca-stack" not in tags and tags.get("nca-cluster") == cluster_id and bool(tags.get("nca-shortage"))


__all__ = ["COMING", "Fleet", "Instance", "Measured", "is_ours"]
