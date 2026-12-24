"""Persistent volumes: EBS disks, always encrypted."""

from __future__ import annotations

import re
import secrets
import string
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from botocore.exceptions import ClientError

from nabedra_container_apps import Event

from .aws import Aws, log, once, tag_list, tag_map
from .refusals import Later, Refused, code_of, is_transient, text_of
from .settings import VolumeSettings
from .sizes import bytes_of, gib_up

# Longer than AWS takes for any step here, shorter than a run may last.
PATIENCE = 300.0


class DiskRefusal(Refused):
    """Only fixed provider codes may cross the callback boundary."""

    def __init__(self, code: str, hint: str) -> None:
        super().__init__(hint)
        self.code = code


def _key_refusal() -> DiskRefusal:
    return DiskRefusal("aws.kms_key", "check that the EBS key exists in this region, is enabled and allows the role")


def _device_names() -> Iterator[str]:
    """Every name AWS takes for a disk on Linux, the recommended ones first ("Device names for volumes
    on Amazon EC2 instances"). Eleven names, as AWS recommends, would cap a machine at eleven disks; with
    these the instance type's own limit is the only one. ``sdb`` to ``sde`` come last, because older
    types give those to their own disks."""
    letters = string.ascii_lowercase
    yield from (f"/dev/sd{x}" for x in letters[5:])
    yield from (f"/dev/xvd{a}{b}" for a in "bc" for b in letters)
    yield from (f"/dev/xvdd{b}" for b in letters[:24])
    yield from (f"/dev/xvda{b}" for b in letters)
    yield from (f"/dev/sd{x}" for x in "bcde")


def _slot(name: str) -> str:
    """``/dev/sdf``, ``/dev/xvdf`` and ``xvdf1`` are one place on the machine: ``f``."""
    base = name.rsplit("/", 1)[-1]
    for prefix in ("xvd", "sd"):
        if base.startswith(prefix):
            return base.removeprefix(prefix).rstrip(string.digits)
    return base


class Disks:
    def __init__(self, aws: Aws, settings: VolumeSettings, event: Event) -> None:
        self.ec2 = aws.ec2
        self.settings = settings
        self.event = event

    # ── the five requests ──────────────────────────────────────────────────────────────────

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        disk = self._find(data["volume_id"])
        proof = None
        if disk is None:
            # A stable ClientToken deduplicates creates but AWS can replay an old response.
            # Only this invocation can have put this random marker on a disk at creation.
            marker = None
            if (self.event.type == "volume.create" and data.get("type") == "persistent"
                    and data.get("can_initialize_ebs") is True and data.get("external_id") is None):
                marker = secrets.token_hex(16)
            disk = self._make(data, marker)
            if marker:
                if (not re.fullmatch(r"vol-[0-9a-f]{17}", disk["VolumeId"])
                        or disk.get("State") != "creating" or disk.get("Attachments", []) != []
                        or disk.get("ResponseMetadata", {}).get("RetryAttempts") != 0
                        or not isinstance(disk.get("CreateTime"), datetime)):
                    log("EBS initialization withheld: unconfirmed CreateVolume receipt")
                elif not self._matches(disk, data, marker, partial=True):
                    log("EBS initialization withheld: conflicting CreateVolume metadata")
                else:
                    if not self._matches(disk, data, marker):
                        log("waiting for full EBS creation metadata from DescribeVolumes")
                    proof = (data, marker, disk["CreateTime"])
            log("created an EBS disk for the requested volume")
        elif data.get("can_initialize_ebs") is True:
            log("EBS initialization withheld: existing disk")
        answer = {"external_id": disk["VolumeId"]}
        if self._attach(disk["VolumeId"], data["instance_id"], new=True, proof=proof):
            answer["initialize_ebs"] = str(data["request_id"])
            log("verified fresh EBS creation and first attachment")
        return answer

    def _matches(self, disk: dict[str, Any], data: dict[str, Any], marker: str, *, partial: bool = False) -> bool:
        # A create receipt or an early "creating" description can omit tags or snapshotId.
        # Reject contradictions immediately. Require the complete set on the available
        # disk before issuing AttachVolume and again on the attached disk.
        tags = tag_map(disk)
        required = {"nca-cluster": self.event.cluster_id, "nca-volume": data["volume_id"],
                    "nca-app": data["app_id"], "nca-name": data["name"],
                    "nca-request": str(data["request_id"]), "nca-event": marker}
        return (disk.get("Encrypted") is True
                and (disk.get("SnapshotId") == "" or (partial and "SnapshotId" not in disk))
                and disk.get("MultiAttachEnabled", False) is False and not disk.get("SourceVolumeId")
                and disk.get("AvailabilityZone") == data["zone"]
                and disk.get("VolumeType") == self.settings.volume_type
                and disk.get("Size") == gib_up(bytes_of(data.get("size")))
                and len(tags) == len(disk.get("Tags", []))
                and all(tags.get(k) == v or (partial and k not in tags) for k, v in required.items()))

    def attach(self, data: dict[str, Any]) -> dict[str, Any]:
        self._attach(data["external_id"], data["instance_id"])
        return {"external_id": data["external_id"]}

    def detach(self, data: dict[str, Any]) -> dict[str, Any]:
        self._detach(data["external_id"], data.get("instance_id"), bool(data.get("force")))
        return {}

    def resize(self, data: dict[str, Any]) -> dict[str, Any]:
        disk, gib = data["external_id"], gib_up(bytes_of(data.get("size")))
        now = self._show(disk)
        if now is None:
            raise Refused(f"the disk {disk} of this volume no longer exists in AWS")
        if now["Size"] < gib:
            try:
                self.ec2.modify_volume(VolumeId=disk, Size=gib)
            except ClientError as error:
                code = code_of(error)
                if code == "VolumeModificationRateExceeded":
                    raise Refused(f"AWS doesn't let the disk {disk} change again so soon after its last change; deploy the "
                                  f"larger size again in some hours") from None
                # An earlier run asked for the same and AWS is still at it.
                if code != "IncorrectModificationState":
                    raise
        for _ in self._patience(f"growing {disk}"):
            changes = self.ec2.describe_volumes_modifications(VolumeIds=[disk]).get("VolumesModifications", [])
            change = next((c for c in changes if c.get("TargetSize") == gib), None)
            # The machine sees the new size as soon as AWS optimizes, which can take hours itself.
            if change is None or change["ModificationState"] in ("optimizing", "completed"):
                break
            if change["ModificationState"] == "failed":
                raise Refused(f"AWS couldn't grow the disk {disk}: {change.get('StatusMessage') or 'it gives no reason'}")
        return {}

    def delete(self, data: dict[str, Any]) -> dict[str, Any]:
        disk = data.get("external_id")
        if disk:
            self._detach(disk, None, True)
            try:
                self.ec2.delete_volume(VolumeId=disk)
            except ClientError as error:
                if code_of(error) != "InvalidVolume.NotFound":
                    raise
        return {}

    # ── how ────────────────────────────────────────────────────────────────────────────────

    def _patience(self, what: str) -> Iterator[None]:
        """Looks quickly at first, because people wait for a disk, then every 5 seconds."""
        end = time.monotonic() + PATIENCE
        pause = 0.5
        while True:
            yield
            if time.monotonic() > end:
                raise Later(f"{what} is taking longer than {PATIENCE / 60:.0f} minutes")
            time.sleep(pause)
            pause = min(5.0, pause * 1.5)

    def _show(self, disk: str) -> dict[str, Any] | None:
        try:
            found = self.ec2.describe_volumes(VolumeIds=[disk])["Volumes"]
        except ClientError as error:
            if code_of(error) == "InvalidVolume.NotFound":
                return None
            raise
        return found[0] if found else None

    def _find(self, volume_id: str) -> dict[str, Any] | None:
        """The disk that an earlier run of this request, or of one that failed later, made."""
        found = self.ec2.describe_volumes(Filters=[
            {"Name": "tag:nca-cluster", "Values": [self.event.cluster_id]}, {"Name": "tag:nca-volume", "Values": [volume_id]},
        ])["Volumes"]
        live = [d for d in found if d["State"] not in ("deleting", "deleted", "error")]
        if len(live) > 1:
            ids = ", ".join(sorted(d["VolumeId"] for d in live))
            raise Refused(f"two disks carry the tags of this volume: {ids}; remove the tag nca-volume from the one that isn't "
                          f"it")
        return live[0] if live else None

    def _make(self, data: dict[str, Any], marker: str | None) -> dict[str, Any]:
        request: dict[str, Any] = {
            # The request's own ID, so a request that is run twice makes one disk.
            "ClientToken": once(self.event.cluster_id, str(data["request_id"])),
            "AvailabilityZone": data["zone"], "Size": gib_up(bytes_of(data.get("size"))),
            "VolumeType": self.settings.volume_type, "Encrypted": True,
            "TagSpecifications": [{"ResourceType": "volume", "Tags": tag_list({
                **self.settings.tags, "nca-cluster": self.event.cluster_id, "nca-volume": data["volume_id"],
                "nca-app": data["app_id"], "nca-name": data["name"], "nca-request": str(data["request_id"])})}],
        }
        if marker:
            request["TagSpecifications"][0]["Tags"].append({"Key": "nca-event", "Value": marker})
        for name, value in (("Iops", self.settings.iops), ("Throughput", self.settings.throughput),
                            ("KmsKeyId", self.settings.kms_key)):
            if value is not None:
                request[name] = value
        try:
            return self.ec2.create_volume(**request)
        except ClientError as error:
            code, text = code_of(error), text_of(error)
            if marker and code == "IdempotentParameterMismatch":
                # Another invocation won. Retry the tag lookup without adopting its proof.
                raise Later("waiting for an earlier create to become visible") from None
            if is_transient(error):
                raise Later("AWS temporarily refused CreateVolume") from None
            if "kms" in code.lower() or "kms" in text.lower():
                raise _key_refusal() from None
            if code in ("VolumeLimitExceeded", "MaxIOPSLimitExceeded"):
                raise DiskRefusal(code, "check the EBS storage and IOPS quotas in this region") from None
            if code in ("InvalidParameterValue", "InvalidParameterCombination", "InvalidParameterDependency",
                        "UnknownVolumeType", "UnsupportedOperation", "InvalidParameter",
                        "UnauthorizedOperation", "AccessDenied", "AccessDeniedException", "UnauthorizedAccess"):
                reason = "aws.volume_type" if data.get("can_initialize_ebs") is True else code
                raise DiskRefusal(reason, "check type=, size, iops=, throughput= and IAM permission for CreateVolume") from None
            raise Refused("AWS refused CreateVolume") from None

    def _attach(self, disk: str, instance: str, new: bool = False,
                proof: tuple[dict[str, Any], str, datetime] | None = None) -> bool:
        """Return true only for the first attachment witnessed from creation to completion."""
        created: datetime | None = None
        for _ in self._patience(f"waiting for the disk {disk}"):
            now = self._show(disk)
            if new and (now is None or now["State"] == "error"):
                # AWS answers a request with a key it can't use as if all was well, and drops the disk later.
                if now is None and not self.settings.kms_key:
                    continue  # not listed yet
                raise _key_refusal()
            if now is None:
                raise Refused(f"the disk {disk} of this volume no longer exists in AWS")
            if proof:
                data, marker, issued = proof
                observed = now.get("CreateTime")
                # CreateVolume can report whole seconds while DescribeVolumes gives
                # milliseconds. Only the receipt may be truncated. Pin the exact first
                # description through the last poll, even within that same second.
                if (not isinstance(observed, datetime)
                        or (created is not None and observed != created)
                        or (observed != issued and observed.replace(microsecond=0) != issued)):
                    log("EBS initialization withheld: inconsistent creation time")
                    proof = None
                elif (now.get("VolumeId") != disk or now.get("State") not in ("creating", "available")
                      or now.get("Attachments", []) != [] or not self._matches(now, data, marker, partial=True)):
                    log("EBS initialization withheld: conflicting disk metadata before attachment")
                    proof = None
                else:
                    if created is None and observed != issued:
                        log("pinned precise EBS creation time from a whole-second receipt")
                    created = observed
                    if now["State"] == "available" and (
                            now.get("Attachments") != [] or not self._matches(now, data, marker)):
                        # Give EC2 time to publish tags. Never attach under a partial proof.
                        continue
            holders = {a["InstanceId"]: a["State"] for a in now.get("Attachments", []) if a["State"] != "detached"}
            if holders.get(instance) == "attached":
                return False
            if holders.get(instance) == "attaching":
                continue
            if now["State"] == "available":
                break
        receipt = self._take_a_name(disk, instance)
        if proof and not receipt:
            log("EBS initialization withheld: unconfirmed AttachVolume receipt")
        seen_attachment = False
        for _ in self._patience(f"attaching {disk}"):
            now = self._show(disk) or {}
            if proof and receipt and seen_attachment and not now.get("Attachments"):
                log("EBS initialization withheld: attachment disappeared")
                proof = None
            if proof and receipt and now:
                data, marker, _issued = proof
                if (now.get("VolumeId") != disk or now.get("CreateTime") != created
                        or len(now.get("Attachments", [])) > 1 or not self._matches(now, data, marker)):
                    log("EBS initialization withheld: inconsistent disk metadata during attachment")
                    proof = None
                for current in now.get("Attachments", []):
                    seen_attachment = True
                    if (current.get("InstanceId") != instance or current.get("VolumeId") != disk
                            or current.get("State") not in ("attaching", "attached")
                            or current.get("Device") != receipt["Device"]
                            or current.get("AttachTime") != receipt["AttachTime"]):
                        log("EBS initialization withheld: attachment differs from receipt")
                        proof = None
                        break
            if any(a["InstanceId"] == instance and a["State"] == "attached" for a in now.get("Attachments", [])):
                if not proof or not receipt or created is None:
                    return False
                if now.get("State") != "in-use":
                    log("EBS initialization withheld: unconfirmed attached disk metadata")
                    return False
                attached = receipt["AttachTime"]
                # AttachTime can have whole-second precision, even on DescribeVolumes.
                # Its value must still match the attachment receipt exactly above.
                earliest = created if attached.microsecond else created.replace(microsecond=0)
                if attached < earliest or (attached - created).total_seconds() > PATIENCE:
                    log("EBS initialization withheld: attachment outside creation window")
                    return False
                return True
        return False

    def _take_a_name(self, disk: str, instance: str) -> dict[str, Any] | None:
        """Attaches under a free device name. The daemon finds a disk by its serial number, but AWS wants
        a name that nothing else on the machine has."""
        try:
            found = self.ec2.describe_instances(InstanceIds=[instance])["Reservations"]
        except ClientError as error:
            if code_of(error).startswith("InvalidInstanceID"):
                found = []
            else:
                raise
        if not found or found[0]["Instances"][0]["State"]["Name"] in ("shutting-down", "terminated"):
            raise Refused(f"the machine for this volume has ended in AWS ({instance})")
        machine = found[0]["Instances"][0]
        taken = {_slot(m["DeviceName"]) for m in machine.get("BlockDeviceMappings", []) if m.get("DeviceName")}
        for name in _device_names():
            if _slot(name) in taken:
                continue
            try:
                receipt = self.ec2.attach_volume(VolumeId=disk, InstanceId=instance, Device=name)
            except ClientError as error:
                code, text = code_of(error), text_of(error).lower()
                if code == "InvalidParameterValue" and ("in use" in text or "device" in text):
                    continue  # another disk took the name a moment ago
                if code == "VolumeInUse":
                    return None  # an earlier run attached it; the caller looks where
                if code == "AttachmentLimitExceeded":
                    raise Refused(self._limit(machine)) from None
                if code == "IncorrectInstanceState":
                    raise Later(f"{instance} can't take a disk right now: {text}") from None
                raise
            log("attaching the disk to the requested machine")
            if (machine.get("InstanceId") == instance and receipt.get("VolumeId") == disk
                    and receipt.get("InstanceId") == instance and receipt.get("Device") == name
                    and receipt.get("State") == "attaching" and isinstance(receipt.get("AttachTime"), datetime)
                    and receipt.get("ResponseMetadata", {}).get("RetryAttempts") == 0):
                return receipt
            return None
        raise Refused(self._limit(machine))

    def _limit(self, machine: dict[str, Any]) -> str:
        itype = machine["InstanceType"]
        most = ""
        try:
            info = self.ec2.describe_instance_types(InstanceTypes=[itype])["InstanceTypes"][0].get("EbsInfo", {})
            if info.get("MaximumEbsAttachments"):
                shared = " together with its network cards" if info.get("AttachmentLimitType") == "shared" else ""
                most = f": {info['MaximumEbsAttachments']}{shared}"
        except (ClientError, IndexError):
            pass  # the sentence is right without the number
        return (f"the machine already has as many disks as AWS allows for its type {itype}{most}; use a type that takes "
                f"more, or fewer volumes on one machine")

    def _detach(self, disk: str, instance: str | None, force: bool) -> None:
        asked = False
        for _ in self._patience(f"detaching {disk}"):
            now = self._show(disk)
            if now is None or now["State"] in ("available", "deleting", "deleted", "error"):
                return
            held = [a for a in now.get("Attachments", []) if a["State"] in ("attaching", "attached")
                    and instance in (None, a["InstanceId"])]
            if instance is not None and not any(a["InstanceId"] == instance and a["State"] != "detached"
                                                for a in now.get("Attachments", [])):
                return  # it is on another machine by now
            if held and not asked:
                for a in held:
                    try:
                        self.ec2.detach_volume(VolumeId=disk, InstanceId=a["InstanceId"], Force=force)
                    except ClientError as error:
                        # It came off by itself between the look and the call.
                        if code_of(error) not in ("IncorrectState", "InvalidAttachment.NotFound"):
                            raise
                asked = True
