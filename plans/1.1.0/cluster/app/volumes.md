# Volumes

Part of [app](../app.md).

## `Volume`

Storage an app mounts. A volume is never deployed on its own: it is declared inside an `App`, keyed by the container path it mounts at, and comes into existence when that app is deployed. Every volume belongs to exactly one app; volumes are never shared between apps.

```python
Volume(
    name: str,                             # unique within the app
    *,
    type: Literal["ephemeral", "persistent", "shared"] = "ephemeral", # optional
    size: Size | None = None,              # required for persistent; optional otherwise
    retain: bool = True,                   # optional; persistent/shared: keep data when the volume is removed
)
```

```python
App(
    "postgres",
    pod_spec=PodSpec(image="postgres:16", port=5432),
    volumes={
        "/var/lib/postgresql/data": Volume("pgdata", type="persistent", size="50Gi"),
        "/tmp/scratch":             Volume("scratch"),
    },
)
```

The declaration says what the app needs, never where the data lives. Where it lives is decided by your volume handler (EBS, EFS, ...) or, without one, by the machine's local disk. See [provisioning](#provisioning).

## Types

The type decides who sees the data and how long it lives. There is no separate scope.

| Type | One per | Lives | Provided by |
|---|---|---|---|
| `ephemeral` | Pod | Until the pod stops | Local disk of the pod's machine, always |
| `persistent` | Pod (replica slot) | Across restarts, redeploys and rollouts, until the volume or app is removed | A block disk from your handler (e.g. EBS); without a handler, a directory on the local disk |
| `shared` | App (all its pods mount the same data) | Until the volume or app is removed | An NFS export from your handler (e.g. EFS); requires a handler |

**ephemeral.** Scratch space. Each pod gets an empty one at start; it's deleted when the pod stops. `retain` is ignored.

**persistent.** Each pod gets its own volume, tied to the pod's replica slot: with `scale=3`, slots 0, 1 and 2 each own one volume (`pgdata-0`, `pgdata-1`, `pgdata-2`).

- A replacement pod for a slot (restart, rollout, crash, drain) reuses that slot's volume. Two pods never mount the same persistent volume, so rollouts of an app with one are stop-then-start per slot.
- Scaling down stops the highest slots but keeps their volumes; scaling back up reuses them.
- A handler-provided disk can follow its pod to another machine in the same zone (detach, attach). A local volume can't: its pod only runs on that machine, and if the machine is gone the slot stays pending rather than starting with empty data.

**shared.** One volume for the whole app; every pod mounts it read-write, so concurrent access is the application's responsibility. It never pins pods to a machine and never forces stop-then-start rollouts.

## Size

| Type | Meaning of `size` |
|---|---|
| `ephemeral` | Optional. Reserved on the machine's disk and enforced as a cap. |
| `persistent` | Required. The size of the disk the handler creates. For local volumes, reserved on the machine's disk. |
| `shared` | Optional. Passed to the handler as a hint; NFS exports usually have no fixed size. |

Only local storage (ephemeral, and persistent without a handler) counts against a machine's measured disk ([machines](../machines.md)). Growing `size` is allowed and goes through `volume.resize`; shrinking is rejected.

## Provisioning

The daemon never calls a cloud API. Just like [machine autoscaling](../machines/autoscaling.md), it emits [webhook](../webhooks.md) events saying what storage it needs, and your handler makes the cloud calls and reports back through the API. Webhooks only go one way, so every event that asks for work is answered with a `cluster.volumes` call.

| Piece | Responsibility |
|---|---|
| Daemon (Raft leader) | Decides which machine each slot runs on, when a volume must be created, attached, detached, resized or deleted, and emits the event. Waits for the handler's answer before starting the pod. |
| Handler | Calls the cloud (EBS `CreateVolume`/`AttachVolume`/`DetachVolume`/`ModifyVolume`/`DeleteVolume`, EFS access points, ...) and reports with `volumes.ready()` / `detached()` / `resized()` / `deleted()` / `failed()`. |
| Daemon on the host | Finds the attached disk, creates a filesystem if it has none (never formats a disk that has one), mounts it; or mounts the NFS export. Grows the filesystem after a resize. |

The handler is opted into by declaring a [handler](handlers.md) for the volume events (or a webhook to an HTTPS URL). Each volume records its backing when it is created (`external` or `local`) and keeps it: subscribing later doesn't move existing local volumes, and unsubscribing doesn't break external ones (their pods just wait if they need an attach nobody performs).

Without a volume handler (a handler or webhook for `volume.create`), persistent volumes are local directories pinned to their machine, and apps with shared volumes are rejected at deploy (`ValidationError`).

```python
infra = PodSpec(image="ghcr.io/acme/infra:1.0", cpu=0.1, memory="128Mi")

cluster.deploy(App(
    "infra",
    handlers=[
        Handler("capacity.needed", add_capacity, pod_spec=infra),
        Handler("machine.idle", remove_machine, pod_spec=infra),
        Handler("volume.*", handle_volume, pod_spec=infra),
    ],
))
```

One handler handles both machine and volume events.

### Events

Every event carries `volume_id` (the daemon's ID for one volume: one per persistent slot, one per shared volume), `app_id`, `name`, `slot` (`null` for shared), `type` and `labels` (the app's).

**`volume.create`**: a new volume is needed.

```json
{"volume_id": "v-9c1e", "app_id": "postgres", "name": "pgdata", "slot": 0, "type": "persistent",
 "size": "50Gi", "zone": "eu-west-1a", "machine_id": "m-7f3a", "instance_id": "i-0abc123", "labels": {}}
```

- Persistent: create a disk of `size` in `zone`, attach it to `instance_id`, then `volumes.ready(volume_id, external_id="vol-0def456")`.
- Shared (`zone`, `machine_id`, `instance_id` are `null`): create or pick an NFS export, then `volumes.ready(volume_id, external_id="fsap-0123", nfs="fs-0123.efs.eu-west-1.amazonaws.com:/")`. The daemon mounts it on every host that runs a pod of the app.

**`volume.attach`**: an existing persistent disk must be attached to a machine, because its slot is starting again (scale-up, app started, moved after a drain or failure). Payload adds `external_id`, `zone`, `machine_id`, `instance_id`. Attach it, then `volumes.ready(volume_id, external_id=...)`. The daemon only picks a machine in the disk's zone; if none has room, it emits `capacity.needed` with `required_zone` set.

**`volume.detach`**: a persistent disk must be detached. Payload adds `external_id`, `machine_id`, `instance_id`, `force`. Detach it (keep it), then `volumes.detached(volume_id)`. Sent:

- after the slot's pod has stopped and the daemon has unmounted the disk, when the pod is moving (drain) or the slot has had no pod for 5 minutes (scale-down, app stopped, volume retained after removal). Detached disks don't hold a machine, so it can become `machine.idle`;
- with `force: true` when the machine holding it has been `unreachable` for 5 minutes. A forced detach is the fence: the old host can no longer write to the disk, so the slot can safely start elsewhere.

**`volume.resize`**: `size` was increased. Payload adds `external_id`, `size`. Grow the disk (EBS `ModifyVolume`), then `volumes.resized(volume_id)`; the daemon grows the filesystem online.

**`volume.delete`**: the volume was removed with `retain=False`. Payload adds `external_id`. Delete it, then `volumes.deleted(volume_id)`. Volumes removed with `retain=True` are only detached, never deleted; they stay `retained` and cleaning them up is your call.

All events are at-least-once. Use the event ID as the cloud idempotency token (`ClientToken` on `CreateVolume`) and treat "already attached/detached/deleted" as success. If the handler can't do something permanently (quota, unknown zone), it calls `volumes.failed(volume_id, message)`: the volume goes `failed`, its pod stays pending with that message, and a redeploy retries. With no answer, the daemon re-emits the event every 10 minutes.

### Finding the disk on the host

The daemon finds the attached disk by `external_id`: it looks for the block device whose serial or `/dev/disk/by-id` name contains it. On Nitro EC2 instances the EBS volume ID is the NVMe serial, so `vol-0def456` is found with no extra input. Elsewhere, the handler can pass `device="/dev/sdf"` to `ready()`.

### Example: EBS and EFS handler

```python
import boto3

ec2 = boto3.client("ec2")                        # credentials from the controller's instance profile
EFS = "fs-0123.efs.eu-west-1.amazonaws.com"

def handle_volume(event, cluster):               # declared as Handler("volume.*", handle_volume, pod_spec=infra)
    d = event.data
    v = d["volume_id"]
    match event.type:
        case "volume.create" if d["type"] == "shared":
            cluster.volumes.ready(v, external_id=f"{d['app_id']}/{d['name']}",
                                  nfs=f"{EFS}:/{d['app_id']}/{d['name']}")
        case "volume.create":
            vol = ec2.create_volume(
                ClientToken=f"nca-{event.id}", AvailabilityZone=d["zone"],
                Size=gib(d["size"]), VolumeType="gp3",
                TagSpecifications=[{"ResourceType": "volume", "Tags": [
                    {"Key": "nca-volume", "Value": v}, {"Key": "nca-app", "Value": d["app_id"]}]}])
            ec2.get_waiter("volume_available").wait(VolumeIds=[vol["VolumeId"]])
            attach(vol["VolumeId"], d["instance_id"])
            cluster.volumes.ready(v, external_id=vol["VolumeId"])
        case "volume.attach":
            attach(d["external_id"], d["instance_id"])
            cluster.volumes.ready(v, external_id=d["external_id"])
        case "volume.detach":
            ec2.detach_volume(VolumeId=d["external_id"], InstanceId=d["instance_id"], Force=d["force"])
            ec2.get_waiter("volume_available").wait(VolumeIds=[d["external_id"]])
            cluster.volumes.detached(v)
        case "volume.resize":
            ec2.modify_volume(VolumeId=d["external_id"], Size=gib(d["size"]))
            cluster.volumes.resized(v)
        case "volume.delete":
            ec2.delete_volume(VolumeId=d["external_id"])
            cluster.volumes.deleted(v)

def attach(volume_id, instance_id):
    ec2.attach_volume(VolumeId=volume_id, InstanceId=instance_id, Device="/dev/sdf")  # device name is ignored on Nitro
    ec2.get_waiter("volume_in_use").wait(VolumeIds=[volume_id])
```

`gib()` converts a size string to whole GiB, rounding up. Error handling for "already attached/detached/gone" is omitted. The controllers' instance profile needs `ec2:CreateVolume`, `AttachVolume`, `DetachVolume`, `ModifyVolume`, `DeleteVolume`, `DescribeVolumes` and `CreateTags`. EFS must be reachable from the hosts (security group on port 2049); the EFS root directories per app can be created once by the handler or an access point.

## Removal and `retain`

- Removing a volume from the app's declaration, or removing the app, removes the volume. With `retain=True` (the default), persistent and shared data is kept: external disks are detached and left in your account, local directories stay on disk, and the volume is reported `retained`. The daemon never erases retained data. With `retain=False`, external volumes get `volume.delete` and local ones are deleted.
- Ephemeral volumes are always deleted with their pod.
- A machine holding a local persistent volume (including a retained one) is never reported as `machine.idle` and cannot be drained. External volumes never block a machine: drain detaches them and they reattach elsewhere in the zone.

## `VolumeCollection` — `cluster.volumes`

```python
volumes.list(
    *,
    app_id: str | None = None,              # optional; None lists all apps' volumes
) -> list[Volume]

volumes.get(app_id: str, name: str) -> Volume
volumes.status(app_id: str, name: str) -> list[VolumeStatus] # one per replica slot; one entry for shared

# Handler answers (infrastructure-scoped key). Idempotent; an answer for a superseded request is ignored.
volumes.ready(
    volume_id: str,
    *,
    external_id: str,                       # cloud ID of the disk or export, e.g. "vol-0def456"
    nfs: str | None = None,                 # shared only: "host:/path" to mount
    device: str | None = None,              # persistent only: device path, when it can't be found by external_id
) -> None
volumes.detached(volume_id: str) -> None
volumes.resized(volume_id: str) -> None
volumes.deleted(volume_id: str) -> None
volumes.failed(volume_id: str, message: str) -> None
```

Declarations are read-only here: they change only through `apps.deploy()` / `cluster.deploy()` and go away with `apps.remove()` (subject to `retain`). No automatic snapshots; snapshot external disks from your own tooling (e.g. AWS Data Lifecycle Manager on the `nca-volume` tag).

## Result types

Read-only snapshots returned by the cluster.

```python
class VolumeStatus:                         # durable volume placement/health
    volume_id: str
    app_id: str
    name: str
    slot: int | None                       # replica slot for persistent volumes; None for shared
    backing: Literal["local", "external"]
    external_id: str | None                # handler-reported cloud ID
    zone: str | None                       # zone of an external persistent disk
    machine_id: str | None                 # where it is mounted/attached now; None if detached or shared
    size_bytes: int | None                 # measured usage
    state: Literal["pending", "creating", "attaching", "available", "detaching", "detached", "resizing", "retained", "deleting", "failed", "unknown"]
    message: str | None                    # handler failure text, if any
```
