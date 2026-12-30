"""How much a machine offers to pods, and how many machines a request needs.

A type is judged by what a machine of it measured in this cluster. Before the first one joined it is
judged by an estimate: the numbers of AWS less what the kernel, the firmware and ``nca`` keep. The
estimate is a little low on purpose. One that is too high would start machines that can't help.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from .aws import Aws
from .fleet import Fleet
from .refusals import Refused, code_of, explain, quoted, text_of
from .sizes import GIB, MIB, bytes_of, readable

DEFAULT_DISK_GIB = 50
ARCHITECTURES = {"amd64": "x86_64", "arm64": "arm64"}


@dataclass(frozen=True)
class Need:
    """CPU in cores, memory and disk in bytes."""

    cpu: float
    memory: int
    disk: int

    @classmethod
    def of(cls, data: dict[str, Any] | None) -> Need:
        data = data or {}
        return cls(float(data.get("cpu") or 0), bytes_of(data.get("memory")), bytes_of(data.get("disk")))

    def key(self) -> str:
        return f"{self.cpu:g}/{self.memory}/{self.disk}"


@dataclass(frozen=True)
class MachineType:
    name: str
    architectures: frozenset[str]
    cpu: float
    memory: int
    nested_virtualization: bool = False

    def holds(self, pod: Need) -> bool:
        return self.cpu >= pod.cpu and self.memory >= pod.memory


def _estimate(raw: dict[str, Any]) -> tuple[float, int]:
    """(cores, bytes) for pods. ``nca`` keeps 0.25 core, and 512 MiB with 5 % of the memory that Linux
    counts. Linux counts less than AWS sells: the firmware and the kernel's own tables come first."""
    sold = raw["MemoryInfo"]["SizeInMiB"]
    counted = sold - min(360, 0.12 * sold) - 0.032 * sold
    return raw["VCpuInfo"]["DefaultVCpus"] - 0.25, int((counted * 0.95 - 512) * MIB)


def describe_types(aws: Aws, names: tuple[str, ...], fleet: Fleet, policy: str, *,
                   sandbox: bool = False) -> list[MachineType]:
    """The eligible types, in the owner's order. EC2 advertises features per type and region."""
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(names), 100):  # AWS takes 100 in one call
        try:
            answer = aws.ec2.describe_instance_types(InstanceTypes=list(names[start:start + 100]))
        except ClientError as error:
            if code_of(error) in ("InvalidInstanceType", "InvalidParameterValue"):
                named = [n for n in names if n in text_of(error)]
                raise Refused(f"AWS has no instance type {', '.join(named or names)} in {aws.region}; correct the types of "
                              f"aws.Machines") from None
            raise explain(error, policy) from None
        except BotoCoreError as error:
            raise explain(error, policy) from None
        found.update({raw["InstanceType"]: raw for raw in answer["InstanceTypes"]})
    out = []
    for name in names:
        raw = found.get(name)
        if raw is None:
            raise Refused(f"AWS has no instance type {name} in {aws.region}; correct the types of aws.Machines")
        processor = raw.get("ProcessorInfo") or {}
        architectures = frozenset(processor.get("SupportedArchitectures") or [])
        nested = "x86_64" in architectures and "nested-virtualization" in (processor.get("SupportedFeatures") or [])
        if sandbox and not nested:
            continue
        cpu, memory = _estimate(raw)
        seen = fleet.measured(name)
        if seen is not None:
            cpu, memory = seen.cpu, seen.memory
        if cpu <= 0 or memory <= 0:
            raise Refused(f"a machine of type {name} is too small for any pod; use a larger type in aws.Machines")
        out.append(MachineType(name, architectures, cpu, memory, nested))
    if sandbox and not out:
        raise Refused(f"no type in {quoted(names)} supports sandboxes in {aws.region}; add an x86_64 type with "
                      "nested virtualization such as m8i.large to aws.Machines")
    return out


class Disk:
    """The disk of the new machines: of a fixed size when somebody chose one, else as large as the
    pods need."""

    def __init__(self, fixed_gib: int | None, least_gib: int, share: float) -> None:
        self.fixed_gib = fixed_gib
        self.least_gib = max(DEFAULT_DISK_GIB, least_gib)
        self.share = share

    def offers(self, gib: int) -> int:
        """What pods get of a disk of ``gib``: the file system and the system itself take a part, ``nca``
        keeps a tenth."""
        return int(max(0, min(0.9 * (0.97 * gib - 1.5), self.share * gib)) * GIB)

    def holds(self, pod: Need) -> bool:
        return self.fixed_gib is None or self.offers(self.fixed_gib) >= pod.disk

    def size(self, pod: Need, requested: Need, count: int) -> int:
        """GiB for each of ``count`` machines that together take ``requested``."""
        if self.fixed_gib is not None:
            return self.fixed_gib
        wanted = max(pod.disk, requested.disk / max(1, count)) / GIB
        by_estimate = (wanted / 0.9 + 1.5) / 0.97
        return max(self.least_gib, math.ceil(max(by_estimate, wanted / self.share)))


def machines_for(requested: Need, itype: MachineType, disk: Disk) -> int:
    count = max(1, math.ceil(requested.cpu / itype.cpu), math.ceil(requested.memory / itype.memory))
    if disk.fixed_gib is not None and disk.offers(disk.fixed_gib) > 0:
        count = max(count, math.ceil(requested.disk / disk.offers(disk.fixed_gib)))
    return count


def choose(types: list[MachineType], pod: Need, architectures: list[str], disk: Disk,
           unfit: set[str]) -> list[MachineType]:
    """The types that can hold ``pod``, the smallest first. Refuses with the reason when none can."""
    names = quoted(t.name for t in types)
    wanted = {ARCHITECTURES.get(a, a) for a in architectures}
    runs = [t for t in types if not wanted or wanted & t.architectures]
    if not runs:
        raise Refused(f"the waiting pods need {' or '.join(sorted(architectures))}, and no type in {names} has such a "
                      f"processor; add one to aws.Machines")
    if not disk.holds(pod):
        raise Refused(f"a pod needs {readable(pod.disk)} of disk, and a machine with a disk of {disk.fixed_gib} GiB has "
                      f"{readable(disk.offers(disk.fixed_gib or 0))} for pods; set a larger disk= in aws.Machines")
    fits = [t for t in runs if t.holds(pod)]
    if not fits:
        what = []
        if not any(t.cpu >= pod.cpu for t in runs):
            what.append(f"{pod.cpu:g} CPU")
        if not any(t.memory >= pod.memory for t in runs):
            what.append(f"{readable(pod.memory)} of memory")
        what = what or [f"{pod.cpu:g} CPU and {readable(pod.memory)} of memory together"]
        raise Refused(f"no type in {names} has {' and '.join(what)} for a pod; add a larger type to aws.Machines")
    left = [t for t in fits if t.name not in unfit]
    if not left:
        tried = " and one of type ".join(t.name for t in fits)
        raise Refused(f"a machine of type {tried} joined for the waiting pod and stayed empty, because the pod doesn't fit "
                      f"on it; lower what the pod asks for, or add a larger type to aws.Machines")
    return sorted(left, key=lambda t: (t.cpu, t.memory))
