"""What the owner set: the ``NCA_AWS_*`` variables, checked before anything is asked of AWS.

The defaults live here and in no other place. A name this image doesn't know is an error, because a
newer SDK can meet an older image and a setting must not be ignored in silence.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

from nabedra_container_apps import __version__

from .sizes import GIB, bytes_of, gib_up

PREFIX = "NCA_AWS_"
DEFAULT_OS = "ubuntu:24.04"
# Version of the ordinary and EC2 pool launch settings. A new private launch mode
# must not invalidate their retry history when the helper image is upgraded.
LEGACY_LAUNCH_REVISION = "1.2.8"
# The tags this helper writes itself. Whoever could set them could make a machine look like ours.
OWN_TAGS = frozenset({
    "nca-cluster", "nca-shortage", "nca-event", "nca-reason", "nca-settings", "nca-disk", "nca-measured",
    "nca-failed", "nca-volume", "nca-app", "nca-name", "nca-request",
})
# AWS allows 50 tags on a resource and 8 of them can be ours.
MAX_TAGS = 42


class SettingError(ValueError):
    """A setting that can't work, in a sentence for the owner."""


def _split(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))


def nat_tag(key: str) -> bool:
    return key == "nca-nat" or key.startswith("nca-nat-")


def _tags(value: str) -> dict[str, str]:
    if not value.strip():
        return {}
    try:
        found = json.loads(value)
    except ValueError:
        found = None
    if not isinstance(found, dict) or not all(isinstance(v, str) for v in found.values()):
        raise SettingError('tags: must be a JSON object of names and texts, such as {"team": "platform"}')
    if len(found) > MAX_TAGS:
        raise SettingError(f"tags: {len(found)} tags are too many; AWS leaves room for {MAX_TAGS} beside ours")
    for key, text in found.items():
        if key in OWN_TAGS or nat_tag(key):
            raise SettingError(f"tags: {key} is a tag NCA writes itself; choose another name")
        if key.lower().startswith("aws:"):
            raise SettingError(f"tags: {key} starts with aws:, which AWS keeps for itself; choose another name")
        if not 1 <= len(key) <= 128 or len(text) > 256:
            raise SettingError(f"tags: {key[:40]}: a name has 1 to 128 characters and a value at most 256")
    return found


def _whole(name: str, value: str) -> int | None:
    if not value:
        return None
    if not value.isdecimal() or int(value) < 1:
        raise SettingError(f"{name}: {value!r} is not a whole number above 0")
    return int(value)


def _boolean(name: str, value: str, default: bool = False) -> bool:
    if not value:
        return default
    if value.lower() not in ("true", "false"):
        raise SettingError(f"{name}: {value!r} is neither true nor false")
    return value.lower() == "true"


def _read(env: Mapping[str, str], known: tuple[str, ...]) -> dict[str, str]:
    """The known variables without their prefix, empty when they aren't set."""
    unknown = sorted(k for k in env if k.startswith(PREFIX) and k.removeprefix(PREFIX) not in known)
    if unknown:
        raise SettingError(
            f"this image doesn't know the setting {', '.join(unknown)}; remove it, or use the image of the version "
            f"that has it. It knows {', '.join(PREFIX + name for name in known)}")
    return {name: env.get(PREFIX + name, "").strip() for name in known}


@dataclass(frozen=True)
class MachineSettings:
    """``None`` or empty means "not given", so a launch template can answer before a default does."""

    types: tuple[str, ...]
    os: str | None
    ami: str | None
    disk_gib: int | None
    subnets: tuple[str, ...]
    security_groups: tuple[str, ...]
    role: str | None
    spot: bool
    start_script: str
    launch_template: str | None
    tags: dict[str, str]
    # Changes with the settings and their launch revision. After a machine failed to join, a new
    # fingerprint is what makes the next try worthwhile at once.
    fingerprint: str
    nat: bool = False
    private: bool = False

    NAMES = ("TYPES", "OS", "AMI", "DISK", "SUBNETS", "SECURITY_GROUPS", "ROLE", "SPOT", "START_SCRIPT",
             "LAUNCH_TEMPLATE", "TAGS", "NAT", "PRIVATE")

    @classmethod
    def read(cls, env: Mapping[str, str]) -> MachineSettings:
        given = _read(env, cls.NAMES)
        types = _split(given["TYPES"])
        if not types:
            raise SettingError('types: name at least one instance type, such as aws.Machines("m7i.large")')
        if given["OS"] and given["AMI"]:
            raise SettingError("os and ami: both say which system the machines get; give only one of them")
        disk = None
        if given["DISK"]:
            try:
                disk = gib_up(bytes_of(given["DISK"]))
            except ValueError:
                raise SettingError(f"disk: {given['DISK']!r} is not a size, such as 200Gi") from None
        spot = _boolean("spot", given["SPOT"])
        nat = _boolean("nat", given["NAT"])
        private = _boolean("private", given["PRIVATE"])
        if private:
            if nat:
                raise SettingError("private: choose existing routes (private=True) or the EC2 pool (nat=True)")
            subnets = [part.strip() for part in given["SUBNETS"].split(",")]
            if any(not re.fullmatch(r"subnet-[0-9a-z]+", subnet) for subnet in subnets):
                raise SettingError("subnets: supply subnet IDs with your existing routes for private=True")
            if len(set(subnets)) != len(subnets):
                raise SettingError("subnets: a private subnet was listed twice")
        else:
            del given["PRIVATE"]
        if nat and given["SUBNETS"]:
            raise SettingError("subnets: nat=True takes its private subnets from aws.Nat")
        if not nat:
            del given["NAT"]  # Keep the fingerprint of ordinary workers.
        # Not stripped: a script is what its author wrote.
        script = env.get(PREFIX + "START_SCRIPT", "")
        revision = __version__ if private else LEGACY_LAUNCH_REVISION
        fingerprint = hashlib.sha256(json.dumps([revision, given], sort_keys=True).encode()).hexdigest()[:16]
        return cls(
            types=types, os=given["OS"] or None, ami=given["AMI"] or None, disk_gib=disk,
            subnets=_split(given["SUBNETS"]), security_groups=_split(given["SECURITY_GROUPS"]),
            role=given["ROLE"] or None, spot=spot, nat=nat, private=private,
            start_script=script if script.strip() else "", launch_template=given["LAUNCH_TEMPLATE"] or None,
            tags=_tags(given["TAGS"]), fingerprint=fingerprint)


@dataclass(frozen=True)
class NatSettings:
    private_subnets: tuple[str, ...]
    public_subnet: str | None
    instance: str
    min: int
    max: int
    autoscale: bool
    target_mbps: int
    remove: bool
    tags: dict[str, str]

    NAMES = ("PRIVATE_SUBNETS", "PUBLIC_SUBNET", "INSTANCE", "MIN", "MAX", "AUTOSCALE", "TARGET_MBPS",
             "REMOVE", "TAGS")

    @classmethod
    def read(cls, env: Mapping[str, str]) -> NatSettings:
        given = _read(env, cls.NAMES)
        private = tuple(part.strip() for part in given["PRIVATE_SUBNETS"].split(","))
        public = given["PUBLIC_SUBNET"] or None
        if any(not re.fullmatch(r"subnet-[0-9a-z]+", subnet) for subnet in private):
            raise SettingError("private_subnets: name one or more subnet IDs separated by commas")
        if len(set(private)) != len(private):
            raise SettingError("private_subnets: a subnet was listed twice")
        if public is not None and not re.fullmatch(r"subnet-[0-9a-z]+", public):
            raise SettingError("public_subnet: name a subnet ID")
        if public in private:
            raise SettingError("public_subnet: must be separate from the private subnets")
        instance = given["INSTANCE"] or "t3a.micro"
        if not re.fullmatch(r"[a-z][a-z0-9-]*\.[a-z0-9][a-z0-9-]*", instance):
            raise SettingError("instance: name one EC2 instance type, such as t3a.micro")
        minimum = _whole("min", given["MIN"]) or 1
        maximum = _whole("max", given["MAX"]) or len(private)
        if not minimum <= maximum <= len(private):
            raise SettingError("min and max: require 1 <= min <= max <= number of private subnets")
        return cls(
            private_subnets=private, public_subnet=public, instance=instance, min=minimum, max=maximum,
            autoscale=_boolean("autoscale", given["AUTOSCALE"], default=True),
            target_mbps=_whole("target_mbps", given["TARGET_MBPS"]) or 100,
            remove=_boolean("remove", given["REMOVE"]), tags=_tags(given["TAGS"]))


@dataclass(frozen=True)
class VolumeSettings:
    efs: str | None
    volume_type: str
    iops: int | None
    throughput: int | None
    kms_key: str | None
    tags: dict[str, str]

    NAMES = ("EFS", "VOLUME_TYPE", "IOPS", "THROUGHPUT", "KMS_KEY", "TAGS")

    @classmethod
    def read(cls, env: Mapping[str, str]) -> VolumeSettings:
        given = _read(env, cls.NAMES)
        if given["EFS"] and not re.fullmatch(r"fs-[0-9a-f]+", given["EFS"]):
            raise SettingError(f"efs: {given['EFS']!r} is not the ID of an EFS file system, such as fs-0123456789abcdef0")
        return cls(
            efs=given["EFS"] or None, volume_type=given["VOLUME_TYPE"] or "gp3", iops=_whole("iops", given["IOPS"]),
            throughput=_whole("throughput", given["THROUGHPUT"]), kms_key=given["KMS_KEY"] or None,
            tags=_tags(given["TAGS"]))


__all__ = ["DEFAULT_OS", "GIB", "MachineSettings", "NatSettings", "OWN_TAGS", "SettingError", "VolumeSettings", "nat_tag"]
