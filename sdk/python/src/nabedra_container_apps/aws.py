"""Build the AWS infrastructure responder using a verified provider image."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from ._common import check_text
from ._units import invalid
from .specs import Job, _check_int, _key, _mapping, _sequence, _string_keys

__all__ = ["infra"]


def infra(
    *,
    image: str,
    subnets: Mapping[str, str],
    launch_template: str,
    id: str = "aws",
    min_machines: int = 0,
    max_machines: int = 10,
    instance_types: Sequence[str] = ("t3.large",),
    efs: str | None = None,
) -> Job:
    """Return a normal Job for provisioning, drains and volume operations.

    Supply the verified provider image explicitly. The provider checks each
    claimed availability zone against AWS before provisioning.
    """
    _check_int(min_machines, "min_machines", minimum=0)
    _check_int(max_machines, "max_machines", minimum=max(1, min_machines))
    mapping = _mapping(subnets, "subnets", "availability zones to subnet IDs")
    if not mapping:
        raise invalid("subnets", "must name at least one subnet")
    ordered: dict[str, str] = {}
    for zone in _string_keys(mapping, "subnets", "must have availability zone keys"):
        subnet = mapping[zone]
        at = _key("subnets", zone)
        if not re.fullmatch(r"[a-z0-9-]+", zone):
            raise invalid(at, "invalid availability zone")
        if not isinstance(subnet, str) or not re.fullmatch(r"subnet-[a-zA-Z0-9]+", subnet):
            raise invalid(at, "must be a subnet ID")
        if subnet in ordered.values():
            raise invalid(at, "subnet assigned to multiple zones")
        ordered[zone] = subnet
    types = _sequence(instance_types, "instance_types", "EC2 instance types")
    if not types:
        raise invalid("instance_types", "must provide at least one instance type")
    for i, instance in enumerate(types):
        if not isinstance(instance, str) or not re.fullmatch(r"[A-Za-z0-9.-]+", instance):
            raise invalid(f"instance_types[{i}]", "invalid instance type")
    env = {
        "MIN_MACHINES": str(min_machines),
        "MAX_MACHINES": str(max_machines),
        "INSTANCE_TYPES": ",".join(types),
        "LAUNCH_TEMPLATE": check_text(launch_template, "launch_template"),
        "SUBNETS": ",".join(ordered.values()),
        "SUBNET_ZONES": json.dumps(ordered, sort_keys=True, separators=(",", ":")),
    }
    if efs is not None:
        env["EFS"] = check_text(efs, "efs")
    return Job(
        id, image=image, env=env, on=["capacity.needed", "machine.idle", "volume.*"],
        infrastructure=True, reserved_cpu=0.1, reserved_memory="128Mi", timeout="15m",
    )
