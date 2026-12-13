"""AWS helpers: :class:`IAM` credentials for private ECR images, and the AWS infrastructure
responder built from a verified provider image."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Self

from ._common import check_text
from ._units import JSON, invalid
from .specs import (
    _CREDENTIALS_AT,
    Job,
    PrivateImage,
    Secret,
    _call,
    _check_plain_text,
    _Credentials,
    _Fields,
    _field,
    _key,
    _mapping,
    _now,
    _read_secret_reference,
    _secret_reference,
    _sequence,
    _string_keys,
)

__all__ = ["IAM", "infra"]

_REGION = re.compile(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+")


class IAM(_Credentials):
    """Amazon ECR credentials for a :class:`~nabedra_container_apps.PrivateImage` whose host is
    ``<account>.dkr.ecr.<region>.amazonaws.com``.

    ``IAM(access_key=..., secret_key=Secret("name"))``: a controller signs
    ``ecr:GetAuthorizationToken`` with the keys and hands the 12-hour pull password to the
    machine; the keys never leave the controllers. ``IAM()``: each machine signs the call with its
    own instance role and nothing is stored. ``region`` defaults to the one in the image host.
    Wire form: ``{"type": "aws_iam", "access_key": ..., "secret_key": {"secret": "<name>"} | null,
    "region": ...}``.
    """

    _ecr_only = True

    access_key: str | None
    secret_key: Secret | None
    region: str | None

    def __init__(
        self,
        *,
        access_key: str | None = None,
        secret_key: Secret | None = None,
        region: str | None = None,
    ) -> None:
        access_key = _now(access_key)
        if access_key is not None:
            _check_plain_text(
                access_key, f"{_CREDENTIALS_AT}.access_key",
                "must be an AWS access key ID: a non-empty string without spaces or control characters",
                max_length=128,
            )
        secret_key = _now(secret_key)
        if secret_key is not None:
            _secret_reference(secret_key, f"{_CREDENTIALS_AT}.secret_key")
        if access_key is not None and secret_key is None:
            raise invalid(f"{_CREDENTIALS_AT}.secret_key", "is required with access_key")
        if secret_key is not None and access_key is None:
            raise invalid(f"{_CREDENTIALS_AT}.access_key", "is required with secret_key")
        region = _now(region)
        if region is not None and (not isinstance(region, str) or _REGION.fullmatch(region) is None):
            raise invalid(f"{_CREDENTIALS_AT}.region", "must be an AWS region such as \"eu-west-1\"")
        self._set(access_key=access_key, secret_key=secret_key, region=region)

    def to_dict(self) -> JSON:
        return {
            "type": "aws_iam",
            "access_key": self.access_key,
            "secret_key": None if self.secret_key is None else self.secret_key.to_dict(),
            "region": self.region,
        }

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("type", "access_key", "secret_key", "region"))
        access_key = fields.get("access_key")
        secret_key = _read_secret_reference(fields.get("secret_key"), _field(path, "secret_key"))
        region = fields.get("region")
        return fields.build_absolute(path, lambda: cls(access_key=access_key, secret_key=secret_key, region=region))

    def __repr__(self) -> str:
        return _call(
            "IAM",
            [],
            [
                ("access_key", self.access_key, None),
                ("secret_key", self.secret_key, None),
                ("region", self.region, None),
            ],
        )


def infra(
    *,
    image: str | PrivateImage,
    subnets: Mapping[str, str],
    launch_template: str,
    id: str = "aws",
    instance_types: Sequence[str] = ("t3.large",),
    efs: str | None = None,
) -> Job:
    """Return a normal Job for provisioning, drains and volume operations.

    Supply the verified provider image explicitly. The provider checks each claimed availability
    zone against AWS before provisioning. The number of machines is bounded by the cluster's
    :class:`~nabedra_container_apps.MachineScale`, which a deploy of this job requires; the
    handler reads the bounds from each event and keeps none of its own.
    """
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
    env: dict[str, str] = {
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
