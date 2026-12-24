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
from .ebs import Disks
from .efs import Folders
from .refusals import Refused, explain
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
    except (Refused, SettingError) as refusal:
        log(f"event {event.id}: {verb} of volume {data['volume_id']}: {refusal}")
        _answer(event, lambda: cluster.volumes.failed(request, str(refusal)[:1000]))
        return
    _answer(event, lambda: cluster.volumes.done(request, **answer))
    log(f"event {event.id}: {verb} of volume {data['volume_id']} is done")


def _answer(event: Event, send) -> None:  # type: ignore[no-untyped-def]
    try:
        send()
    except nca.NotFoundError:
        log(f"event {event.id}: the cluster no longer waits for this answer")
