"""``nca-aws volumes``: the disks of ``Volume`` on AWS. A persistent volume is an EBS disk
(``ebs.py``), a shared one a folder of an EFS file system (``efs.py``).

Each request has an ID and gets one answer: ``done``, or ``failed`` with the reason when it can't work
until somebody changes something. The same request can come twice, and the second one finds what the
first did.
"""

from __future__ import annotations

from botocore.exceptions import BotoCoreError, ClientError

from nabedra_container_apps import Cluster, Event
from nabedra_container_apps import errors as nca

from .aws import Aws, log
from .ebs import DiskRefusal, Disks
from .efs import Folders, MissingEfs
from .refusals import Later, Refused, explain
from .settings import SettingError, VolumeSettings

EVENTS = ("volume.create", "volume.attach", "volume.detach", "volume.resize", "volume.delete")
POLICY = "volumes.json"


def run(event: Event, cluster: Cluster, environment: dict[str, str]) -> None:
    data = event.data
    verb = event.type.removeprefix("volume.")
    request = str(data["request_id"])
    shared = data.get("type") == "shared"
    try:
        aws = Aws()
        # Only these two look at the settings. A mistake in one must not keep a disk on a machine.
        looks = verb == "create" or shared and verb == "attach"
        settings = VolumeSettings.read(environment if looks else {})
        store = Folders if shared else Disks
        try:
            answer = getattr(store(aws, settings, event), verb)(data)
        except (ClientError, BotoCoreError) as error:
            raise explain(error, POLICY) from None
    except Later:
        raise Later(f"retry volume {verb} after a temporary AWS failure") from None
    except (Refused, SettingError) as refusal:
        # AWS messages, resource IDs and invalid settings can contain private text.
        if isinstance(refusal, DiskRefusal):
            code, hint = refusal.code, str(refusal)
        elif isinstance(refusal, MissingEfs):
            code, hint = "aws.EFS_missing", "set efs= for shared storage"
        elif shared:
            code, hint = "aws.efs_refused", "check efs=, file system state and EFS permissions in volumes.json"
        else:
            code, hint = "aws.volume_refused", "check the disk settings, attachment limits and volumes.json permissions"
        log(f"volume {verb} ({code}): {hint}")
        _answer(event, lambda: cluster.volumes.failed(request, code))
        return
    _answer(event, lambda: cluster.volumes.done(request, **answer))
    log(f"volume {verb} is done")


def _answer(event: Event, send) -> None:  # type: ignore[no-untyped-def]
    try:
        send()
    except nca.NotFoundError:
        log(f"event {event.id}: the cluster no longer waits for this answer")
