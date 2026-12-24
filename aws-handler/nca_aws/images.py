"""The system a machine starts with: the newest image that the maker of ``os`` publishes, or the
owner's own.

An image is found by the maker's AWS account and its name together. Anybody can publish an image
under the name of a known system, so the name alone proves nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from .aws import Aws
from .refusals import Refused, code_of, explain

# The public accounts of the makers: Canonical (documentation.ubuntu.com/aws, "Find Ubuntu images"),
# Debian (wiki.debian.org/Cloud/AmazonEC2Image) and Amazon. Canonical has others in China and GovCloud.
_CANONICAL = {"aws": "099720109477", "aws-cn": "837727238323", "aws-us-gov": "513442679011"}
_DEBIAN = {"aws": "136693071363"}
_AMAZON = {"aws": "amazon", "aws-cn": "amazon", "aws-us-gov": "amazon"}


@dataclass(frozen=True)
class System:
    owners: dict[str, str]
    # {arch} is how the maker writes the processor.
    name: str
    arch: dict[str, str]


def _ubuntu(version: str) -> System:
    return System(_CANONICAL, f"ubuntu/images/hvm-ssd*/ubuntu-*-{version}-{{arch}}-server-*",
                  {"x86_64": "amd64", "arm64": "arm64"})


def _debian(version: str) -> System:
    return System(_DEBIAN, f"debian-{version}-{{arch}}-*", {"x86_64": "amd64", "arm64": "arm64"})


# The last version of a system is the one its name alone means.
SYSTEMS = {
    "ubuntu:22.04": _ubuntu("22.04"),
    "ubuntu:24.04": _ubuntu("24.04"),
    "ubuntu:26.04": _ubuntu("26.04"),
    "debian:12": _debian("12"),
    "debian:13": _debian("13"),
    # The minimal edition is called al2023-ami-minimal-..., so this pattern leaves it out.
    "amazon-linux:2023": System(_AMAZON, "al2023-ami-2023.*-{arch}", {"x86_64": "x86_64", "arm64": "arm64"}),
}


@dataclass(frozen=True)
class Image:
    id: str
    architecture: str
    root_device: str
    root_gib: int

    @classmethod
    def of(cls, raw: dict[str, Any]) -> Image:
        root = raw.get("RootDeviceName") or "/dev/sda1"
        size = next((m["Ebs"].get("VolumeSize", 0) for m in raw.get("BlockDeviceMappings", [])
                     if m.get("DeviceName") == root and m.get("Ebs")), 0)
        return cls(raw["ImageId"], raw.get("Architecture", "x86_64"), root, size)


def _partition(region: str) -> str:
    return "aws-cn" if region.startswith("cn-") else "aws-us-gov" if region.startswith("us-gov-") else "aws"


def named(os_name: str) -> System:
    versions = [name for name in SYSTEMS if name == os_name or name.startswith(os_name + ":")]
    if not versions:
        raise Refused(f"os: {os_name} is not a system aws.Machines knows; use one of {', '.join(SYSTEMS)}, or give your "
                      f"own image with ami=")
    return SYSTEMS[versions[-1]]


def newest(aws: Aws, os_name: str, architecture: str, policy: str) -> Image:
    """The newest image of ``os_name`` for ``x86_64`` or ``arm64``."""
    system = named(os_name)
    owner = system.owners.get(_partition(aws.region))
    if owner is None:
        raise Refused(f"os: the maker of {os_name} publishes no images in {aws.region}; give your own image with ami=")
    try:
        answer = aws.ec2.describe_images(Owners=[owner], Filters=[
            {"Name": "name", "Values": [system.name.format(arch=system.arch[architecture])]},
            {"Name": "architecture", "Values": [architecture]},
            {"Name": "state", "Values": ["available"]},
            {"Name": "root-device-type", "Values": ["ebs"]},
            {"Name": "virtualization-type", "Values": ["hvm"]},
        ])
    except (ClientError, BotoCoreError) as error:
        raise explain(error, policy) from None
    found = max(answer["Images"], key=lambda i: (i.get("CreationDate", ""), i.get("Name", "")), default=None)
    if found is None:
        raise Refused(f"os: AWS shows no image of {os_name} for {architecture} in {aws.region}; choose another os=, or give "
                      f"your own image with ami=")
    return Image.of(found)


def given(aws: Aws, image_id: str, where: str, policy: str) -> Image:
    """The image the owner named in ``where``: ``ami=`` or the launch template."""
    gone = (f"AWS shows no image {image_id} in {aws.region} to this account; correct {where}, or share the image with "
            f"the account")
    try:
        images = aws.ec2.describe_images(ImageIds=[image_id])["Images"]
    except ClientError as error:
        if code_of(error).startswith("InvalidAMI"):
            raise Refused(gone) from None
        raise explain(error, policy) from None
    except BotoCoreError as error:
        raise explain(error, policy) from None
    if not images:
        raise Refused(gone)
    if images[0].get("State", "available") != "available":
        raise Refused(f"the image {image_id} is {images[0]['State']}, not available; correct {where}")
    return Image.of(images[0])
