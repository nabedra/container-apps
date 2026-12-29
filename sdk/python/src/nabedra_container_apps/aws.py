"""Running a cluster on AWS.

:func:`Machines` starts and ends EC2 instances as the cluster needs them, :func:`Nat` shares
internet access among private workers, :func:`Volumes` makes the disks of its apps, and
:class:`IAM` pulls private images from Amazon ECR::

    from nabedra_container_apps import Cluster, MachineScale, aws

    with Cluster.from_env() as cluster:
        cluster.deploy(
            MachineScale(min=1, max=20),
            aws.Machines("m7i.large"),
            aws.Volumes(),
        )
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Literal, Self, get_args

from ._units import JSON, Size, invalid, parse_size
from .specs import (
    _BUILTIN_AWS,
    _CREDENTIALS_AT,
    Job,
    PrivateImage,
    Secret,
    _call,
    _check_bool,
    _check_choice,
    _check_int,
    _check_plain_text,
    _Credentials,
    _Fields,
    _Spec,
    _field,
    _hostname,
    _index,
    _is_control,
    _key,
    _mapping,
    _now,
    _read_secret_reference,
    _secret_reference,
    _sequence,
    _string_keys,
)

__all__ = ["Bucket", "IAM", "Machines", "Nat", "Volumes"]


class Bucket(_Spec):
    """An existing S3 bucket in the controllers' region for sandbox disks.

    Pass it as ``Sandboxes(store=aws.Bucket("acme-sandboxes"))``. Replace ``BUCKET``
    in ``aws-handler/policies/sandboxes.json`` with the bucket name and attach that
    policy to the controllers' role only. Workers need no bucket permissions.
    """

    name: str

    def __init__(self, name: str) -> None:
        name = _hostname(_now(name), "bucket")
        if not 3 <= len(name) <= 63:
            raise invalid("bucket", "supply an S3 bucket name of 3 to 63 characters")
        self._set(name=name)

    def to_dict(self) -> JSON:
        return {"bucket": self.name}

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("bucket",))
        return fields.build(path, lambda: cls(fields.need("bucket")))

    def __repr__(self) -> str:
        return f"aws.Bucket({self.name!r})"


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


# ── the helpers ────────────────────────────────────────────────────────────────────────────
#
# Each returns an ordinary Job whose settings are the environment variables of the helper's image
# (aws-handler/README.md). Machines and Volumes take unspecified defaults from that image.

_System = Literal[
    "ubuntu", "ubuntu:22.04", "ubuntu:24.04", "ubuntu:26.04",
    "debian", "debian:12", "debian:13",
    "amazon-linux", "amazon-linux:2023",
]  # fmt: skip
_DiskType = Literal["gp3", "gp3a", "gp2", "io2", "io2a", "io1", "st1", "sc1", "standard"]
# The fewest IOPS that can be chosen for each kind; the others take none. Their maximums grow, so
# those are left to AWS.
_LEAST_IOPS = {"gp3": 3000, "gp3a": 1000, "io2": 100, "io2a": 100, "io1": 100}

_INSTANCE_TYPE = re.compile(r"[a-z][a-z0-9-]*\.[a-z0-9][a-z0-9-]*")
_TEMPLATE = re.compile(r"[A-Za-z0-9()./_-]{3,128}")
_PROFILE = re.compile(r"[\w+=,.@-]{1,128}", re.ASCII)
_KMS_KEY = re.compile(
    r"(?:arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:(?:key/[A-Za-z0-9-]+|alias/[A-Za-z0-9/_-]+)"
    r"|alias/[A-Za-z0-9/_-]+|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|mrk-[0-9a-f]{32})"
)
_GIB = 2**30
_MAX_TAGS = 42  # AWS allows 50 on one resource, and up to 8 are the helper's
# The helper finds its machines and disks by these, so an owner can't set them.
_OWN_TAGS = frozenset({
    "nca-cluster",
    "nca-shortage", "nca-event", "nca-reason", "nca-settings", "nca-disk", "nca-measured", "nca-failed",
    "nca-volume", "nca-app", "nca-name", "nca-request",
})  # fmt: skip
# AWS takes 16 KiB of start-up data for a machine; 6 KiB of it are for joining the cluster.
_MAX_START_SCRIPT = 10 * 1024


def _aws_id(value: object, path: str, prefix: str, what: str) -> str:
    if not isinstance(value, str) or re.fullmatch(rf"{prefix}-[0-9a-z]+", value) is None:
        raise invalid(path, f'must be the ID of {what}, such as "{prefix}-0123456789abcdef0"')
    return value


def _aws_ids(value: object, field: str, prefix: str, what: str) -> list[str]:
    """Validate a list of IDs, preserving the caller's order."""
    if isinstance(value, str):
        raise invalid(field, f"must be a list: [{value!r}]")
    items = _sequence(value, field, f"{what} IDs")
    if not items:
        raise invalid(field, f"must name at least one {what}")
    seen: set[str] = set()
    for i, item in enumerate(items):
        _aws_id(item, _index(field, i), prefix, f"a {what}")
        if item in seen:
            raise invalid(_index(field, i), "listed twice")
        seen.add(item)
    return items


def _instance_types(value: object) -> str:
    items = [value] if isinstance(value, str) else _sequence(value, "types", "EC2 instance types")
    if not items:
        raise invalid("types", "must name at least one EC2 instance type")
    for i, item in enumerate(items):
        at = "types" if isinstance(value, str) else _index("types", i)
        if isinstance(item, str) and "," in item:
            raise invalid(at, 'pass several types as a list, such as ["m7i.large", "m7i.2xlarge"]')
        if not isinstance(item, str) or _INSTANCE_TYPE.fullmatch(item) is None:
            raise invalid(at, 'must be an EC2 instance type such as "m7i.large"')
        if item in items[:i]:
            raise invalid(at, "listed twice")
    return ",".join(items)


def _disk(value: object, own_image: bool) -> str:
    size = parse_size(value, path="disk")
    if size % _GIB:
        raise invalid("disk", 'AWS makes disks of whole GiB, such as "200Gi"')
    if size < 8 * _GIB and not own_image:
        raise invalid("disk", "must be at least 8Gi, the size of the system images")
    return f"{size // _GIB}Gi"


def _start_script(value: object) -> str:
    if not isinstance(value, str) or not value.startswith("#!"):
        raise invalid("start_script", 'must be the text of a script whose first line names its shell, such as "#!/bin/sh"')
    if "\x00" in value:
        raise invalid("start_script", "must not contain NUL")
    if "\r\n" in value:
        raise invalid(
            "start_script",
            "has Windows line ends (\\r\\n), with which Linux doesn't find the shell: end each line with \\n",
        )
    try:
        size = len(value.encode())
    except UnicodeError:
        raise invalid("start_script", "must be UTF-8") from None
    if size > _MAX_START_SCRIPT:
        raise invalid(
            "start_script",
            f"is {size} bytes long and may have {_MAX_START_SCRIPT}: AWS gives a machine 16 KiB in all; "
            "let the script download the rest",
        )
    return value


def _tags(value: object) -> str | None:
    """The tags as a JSON object; ``None`` for none."""
    given = _mapping(value, "tags", "tag names to values")
    if len(given) > _MAX_TAGS:
        raise invalid("tags", f"must have at most {_MAX_TAGS} entries")
    for name in _string_keys(given, "tags", "tag names must be strings"):
        at, item = _key("tags", name), given[name]
        if not 1 <= len(name) <= 128:
            raise invalid(at, "a tag name has 1 to 128 characters")
        if name.lower().startswith("aws:"):
            raise invalid(at, "names that start with aws: belong to AWS")
        if name in _OWN_TAGS or name == "nca-nat" or name.startswith("nca-nat-"):
            raise invalid(at, "nca sets this tag itself, to find what it made")
        if not isinstance(item, str):
            raise invalid(at, "must be a string")
        if len(item) > 256:
            raise invalid(at, "a tag value has at most 256 characters")
        if any(_is_control(char) or 0xD800 <= ord(char) <= 0xDFFF for char in name + item):
            raise invalid(at, "must not contain control characters")
    return json.dumps(given, sort_keys=True, separators=(",", ":"), ensure_ascii=False) if given else None


def _helper(
    command: str, on: Sequence[str], id: str, image: str | PrivateImage | None, settings: Mapping[str, str | None]
) -> Job:
    return Job(
        id,
        image=_BUILTIN_AWS if image is None else image,
        command=["nca-aws", command],
        env={f"NCA_AWS_{name}": value for name, value in settings.items() if value is not None},
        on=on,
        infrastructure=True,
        aws_role=True,
        # Little is held back on every controller, but a run may use a whole core: loading Amazon's
        # library takes 1.5 s of one, and pods wait for it.
        reserved_cpu=0.1,
        max_cpu=1,
        reserved_memory="128Mi",
        max_memory="256Mi",
        # A machine drain can take 10 minutes. A stalled pool run should release its owner sooner.
        timeout="2m" if command == "nat" else "15m",
    )


def Machines(
    types: str | Sequence[str],
    *,
    os: _System | None = None,
    ami: str | None = None,
    disk: Size | None = None,
    subnets: Sequence[str] | None = None,
    nat: bool = False,
    private: bool = False,
    security_groups: Sequence[str] | None = None,
    role: str | None = None,
    spot: bool = False,
    start_script: str | None = None,
    tags: Mapping[str, str] | None = None,
    launch_template: str | None = None,
    image: str | PrivateImage | None = None,
    id: str = "aws-machines",
) -> Job:
    """Workers on AWS: starts EC2 machines when pods don't fit, and ends them when they are idle or
    AWS has taken them back.

    Deploy it beside a :class:`~nabedra_container_apps.MachineScale`, which says how many there may
    be::

        cluster.deploy(MachineScale(min=1, max=20), aws.Machines("m7i.large"))

    **One step on AWS first:** give the IAM role of your controllers the policy
    ``aws-handler/policies/machines.json`` of the NCA repository, because NCA can't give itself
    rights. When AWS refuses a machine, ``cluster.machine_scale.get().problem`` says why.

    Only ``types`` is required. Every other setting that is left out comes from the launch template,
    if there is one, and else from the default named here.

    ``types``: one EC2 instance type or a list, ARM types too. Of several, the smallest one that
    fits the waiting pods is started: ``["m7i.large", "m7i.2xlarge"]``. The helper enables
    nested virtualization on x86_64 types where EC2 offers it. Only those types are
    considered for a waiting sandbox. Other types can still run apps.

    ``os``: the system of the machines, ``"ubuntu:24.04"`` by default. Also ``"ubuntu:22.04"``,
    ``"ubuntu:26.04"``, ``"debian:12"``, ``"debian:13"`` and ``"amazon-linux:2023"``; a name alone
    means its newest version. Each machine gets the newest image that the system's maker publishes.

    ``ami``: your own system image instead of ``os``: ``"ami-0123456789abcdef0"``.

    ``disk``: the size of the machine's own disk, for images, logs and local volumes, in whole GiB:
    ``"200Gi"``. By default 50 GiB, or more when a waiting pod needs it. It is always encrypted.

    ``subnets``: where the machines start, by default in the subnet of the controller. They also
    decide the VPC, and several of them can give several zones:
    ``["subnet-0a1b2c3d4e5f60718", "subnet-0b1c2d3e4f5061728"]``.

    ``nat=True``: wait for a private subnet routed by :func:`Nat` and start each worker without
    a public IPv4 address. Leave out ``subnets`` and use a launch template only if it lets the
    helper choose the subnet and create a single network interface.

    ``private=True``: use your supplied ``subnets`` and start workers without a public IPv4
    address. The helper checks the subnet and its routes before launch. Give it a
    template with no network settings or a new primary interface with public IP off.
    Cannot be combined with ``nat=True``.

    ``security_groups``: by default those of the controller. The machines must reach every machine
    of the cluster on port 7400 (TCP and UDP) and 51820 (UDP): ``["sg-0a1b2c3d4e5f60718"]``.

    ``role``: the name of the instance profile that each machine gets, none by default. Needed for
    private images with :class:`IAM`: ``"nca-workers"``. An instance profile is how AWS gives an IAM
    role to a machine; the console makes one of the same name with each role for EC2. The policy
    above allows only roles whose name starts with ``nca-``; another name needs one more line in it.

    ``spot``: ``True`` starts spot machines, which cost less. AWS can take a spot machine back at any
    time, with two minutes' notice; its pods then start again on other machines.

    ``start_script``: a script that runs as root before a machine joins; if it fails, the machine
    doesn't join: ``"#!/bin/sh\\napt-get install -y htop\\n"``. At most 10 KiB. Everybody who can read
    this job, or log in to the machine, can read the script: put no password in it.

    ``tags``: AWS tags for the machines and their disks: ``{"team": "platform"}``.

    ``launch_template``: the name or ID of an EC2 launch template, AWS's saved form for starting a
    machine, for everything else AWS lets you choose: ``"nca-worker"``. A setting given here wins
    over it.

    ``image``: your own copy of the helper's image, for a network without internet. You then update
    it yourself. By default it is the one that belongs to the cluster's version, and it is updated
    with the cluster.

    ``id``: the ID of the job.

    Returns an ordinary :class:`~nabedra_container_apps.Job`. For other rules than these, write a
    job of your own for ``capacity.needed``, ``machine.idle`` and ``machine.lost``, and keep
    :func:`Volumes`.
    """
    settings: dict[str, str | None] = {"TYPES": _instance_types(types)}
    if os is not None:
        settings["OS"] = _check_choice(os, "os", get_args(_System))
    if ami is not None:
        settings["AMI"] = _aws_id(ami, "ami", "ami", "a system image")
        if os is not None:
            raise invalid("ami", "replaces os: give one of the two, not both")
    if disk is not None:
        settings["DISK"] = _disk(disk, own_image=ami is not None or launch_template is not None)
    if subnets is not None:
        settings["SUBNETS"] = ",".join(_aws_ids(subnets, "subnets", "subnet", "subnet"))
    _check_bool(nat, "nat")
    if _check_bool(private, "private"):
        if nat:
            raise invalid("private", "choose existing routes (private=True) or the EC2 pool (nat=True)")
        if subnets is None:
            raise invalid("subnets", "supply the subnets with your existing routes for private=True")
        settings["PRIVATE"] = "true"
    if nat:
        if subnets is not None:
            raise invalid("subnets", "nat=True takes its private subnets from aws.Nat")
        settings["NAT"] = "true"
    if security_groups is not None:
        settings["SECURITY_GROUPS"] = ",".join(_aws_ids(security_groups, "security_groups", "sg", "security group"))
    if role is not None:
        if not isinstance(role, str) or _PROFILE.fullmatch(role) is None:
            raise invalid("role", 'must be the name of an instance profile, not its ARN, such as "nca-workers"')
        settings["ROLE"] = role
    if _check_bool(spot, "spot"):
        settings["SPOT"] = "true"
    if start_script is not None:
        settings["START_SCRIPT"] = _start_script(start_script)
    settings["TAGS"] = _tags(tags)
    if launch_template is not None:
        if not isinstance(launch_template, str) or _TEMPLATE.fullmatch(launch_template) is None:
            raise invalid("launch_template", 'must be the name or ID of a launch template, such as "nca-worker"')
        settings["LAUNCH_TEMPLATE"] = launch_template
    return _helper("machines", ["capacity.needed", "machine.idle", "machine.lost"], id, image, settings)


def Nat(
    private_subnets: Sequence[str],
    *,
    public_subnet: str | None = None,
    instance: str = "t3a.micro",
    min: int = 1,
    max: int | None = None,
    autoscale: bool = True,
    target_mbps: int = 100,
    remove: bool = False,
    tags: Mapping[str, str] | None = None,
    image: str | PrivateImage | None = None,
    id: str = "aws-nat",
) -> Job:
    """Share outbound IPv4 access through a pool of EC2 instances. Deploy one pool per cluster::

        cluster.deploy(
            MachineScale(min=1, max=20),
            aws.Nat(private_subnets=["subnet-0123456789abcdef0"]),
            aws.Machines("m7i.large", nat=True),
        )

    Give controllers the policy in ``aws-handler/policies/nat.json``. The pool runs in
    ``public_subnet`` (the controller's subnet by default). Each private subnet can route to
    one pool instance. The pool starts at ``min`` and can grow to ``max``, by default the number
    of private subnets. ``target_mbps`` is the traffic target per instance in megabits per second.
    Set ``autoscale=False`` for a fixed pool. To tear it down, deploy it with ``remove=True``.
    """
    private = _aws_ids(private_subnets, "private_subnets", "subnet", "subnet")
    if public_subnet is not None:
        _aws_id(public_subnet, "public_subnet", "subnet", "a subnet")
        if public_subnet in private:
            raise invalid("public_subnet", "must be separate from the private subnets")
    if not isinstance(instance, str) or _INSTANCE_TYPE.fullmatch(instance) is None:
        raise invalid("instance", 'must be an EC2 instance type such as "t3a.micro"')
    minimum = _check_int(min, "min", minimum=1, maximum=len(private))
    maximum = len(private) if max is None else _check_int(max, "max", minimum=minimum, maximum=len(private))
    return _helper("nat", ["nat.reconcile"], id, image, {
        "PRIVATE_SUBNETS": ",".join(private),
        "PUBLIC_SUBNET": public_subnet,
        "INSTANCE": instance,
        "MIN": str(minimum),
        "MAX": str(maximum),
        "AUTOSCALE": str(_check_bool(autoscale, "autoscale")).lower(),
        "TARGET_MBPS": str(_check_int(target_mbps, "target_mbps", minimum=1)),
        "REMOVE": str(_check_bool(remove, "remove")).lower(),
        "TAGS": _tags(tags),
    })


def Volumes(
    *,
    efs: str | None = None,
    type: _DiskType | None = None,
    iops: int | None = None,
    throughput: int | None = None,
    kms_key: str | None = None,
    tags: Mapping[str, str] | None = None,
    image: str | PrivateImage | None = None,
    id: str = "aws-volumes",
) -> Job:
    """Disks on AWS: makes the disk that an app's persistent volume asks for, attaches it where the
    app runs, moves it with the app, grows it and deletes it::

        cluster.deploy(
            aws.Volumes(),
            App("db", image="postgres:18", port=5432,
                volumes={"/var/lib/postgresql": Volume("data", type="persistent", size="50Gi")}),
        )

    **One step on AWS first:** give the IAM role of your controllers the policy
    ``aws-handler/policies/volumes.json`` of the NCA repository, because NCA can't give itself
    rights. When AWS refuses a disk, the volume and the pod that waits for it say why.

    Nothing is required. The settings are for new disks; those that exist stay as they are.

    ``efs``: the ID of an EFS file system, AWS's network disk, for volumes that several pods share:
    ``"fs-0123456789abcdef0"``. Without it a shared volume is refused with that reason.

    ``type``: the kind of EBS disk, ``"gp3"`` by default. ``"io2"``, ``"io2a"`` and ``"io1"`` need
    ``iops``.

    ``iops``: reads and writes in a second, for ``gp3``, ``gp3a``, ``io2``, ``io2a`` and ``io1``. By
    default what AWS includes, 3000 for ``gp3`` and ``gp3a``: ``iops=6000``.

    ``throughput``: MiB in a second, for ``gp3`` and ``gp3a``. By default the 125 that AWS includes:
    ``throughput=250``.

    ``kms_key``: the key that encrypts the disks: its ID, its ARN or ``"alias/my-key"``. By default the
    account's own key for disks. Disks are always encrypted.

    ``tags``: AWS tags for the disks: ``{"team": "platform"}``.

    ``image``: your own copy of the helper's image, for a network without internet. You then update
    it yourself. By default it is the one that belongs to the cluster's version, and it is updated
    with the cluster.

    ``id``: the ID of the job.

    Returns an ordinary :class:`~nabedra_container_apps.Job`. It works without :func:`Machines`.
    """
    settings: dict[str, str | None] = {}
    if efs is not None:
        settings["EFS"] = _aws_id(efs, "efs", "fs", "an EFS file system")
    if type is not None:
        settings["VOLUME_TYPE"] = _check_choice(type, "type", get_args(_DiskType))
    kind = "gp3" if type is None else type
    # Only the lower bounds: AWS raises the upper ones from time to time, and says so on the volume.
    if iops is not None:
        if kind not in _LEAST_IOPS:
            raise invalid("iops", f'can\'t be chosen for "{kind}" disks, only for {", ".join(_LEAST_IOPS)}')
        settings["IOPS"] = str(_check_int(iops, "iops", minimum=_LEAST_IOPS[kind]))
    elif kind in ("io2", "io2a", "io1"):
        raise invalid("iops", f'is required for "{kind}" disks')
    if throughput is not None:
        if kind not in ("gp3", "gp3a"):
            raise invalid("throughput", f'can\'t be chosen for "{kind}" disks, only for gp3 and gp3a')
        settings["THROUGHPUT"] = str(_check_int(throughput, "throughput", minimum=125))
    if kms_key is not None:
        if not isinstance(kms_key, str) or _KMS_KEY.fullmatch(kms_key) is None:
            raise invalid("kms_key", 'must be the ID or ARN of a KMS key, or its alias such as "alias/my-key"')
        settings["KMS_KEY"] = kms_key
    settings["TAGS"] = _tags(tags)
    return _helper("volumes", ["volume.*"], id, image, settings)
