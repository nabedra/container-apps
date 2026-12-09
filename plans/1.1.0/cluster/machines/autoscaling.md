# Machine autoscaling

Part of [machines](../machines.md).

The daemon knows when pods don't fit and when a machine is no longer needed. It does not know how to get or give back a machine. It reports both situations as [webhook](../webhooks.md) events; your [handler](../app/handlers.md) decides what to do and calls the cloud.

| Piece | Runs where | Responsibility |
|---|---|---|
| Daemon (Raft leader) | Cluster | Tracks measured capacity, schedules pods, emits `capacity.needed` and `machine.idle`. Never creates, drains or terminates a host on its own. |
| Handler | A [handler](../app/handlers.md): a small pod you specify that the daemon starts on a controller for each event (or a webhook to any HTTPS URL) | Owns the policy: min/max machines, instance types, spot vs on-demand, zones. Gets cloud credentials from the controller's instance profile or from `Secret`s. Calls `machines.invite()` / `drain()` / `remove()` with the `infrastructure`-scoped key the daemon gives it. The same handler usually answers [volume events](../app/volumes.md#provisioning) too. |
| New host | The VM the handler booted | Runs `Token.bootstrap` from user-data, measures itself and joins. |

The handler should boot individual instances (EC2 `RunInstances`, GCE `instances.insert`, Hetzner `POST /servers`), never through a cloud autoscaling group: an ASG/VMSS/MIG runs its own scaler and would fight the handler over which machines exist.

## Events

Both events go through the normal delivery machinery: signed, at-least-once, retried, recorded in `apps.deliveries()`. Declare handlers for them on an app:

```python
infra = PodSpec(image="ghcr.io/acme/infra:1.0", cpu=0.1, memory="128Mi")

cluster.deploy(App(
    "infra",
    handlers=[
        Handler("capacity.needed", pod_spec=infra),
        Handler("machine.idle", pod_spec=infra),
        Handler("volume.*", pod_spec=infra),
    ],
))
```

Or use the [ready-made AWS handlers](../app/handlers.md#ready-made-aws-handlers), which implement the example below.

### `capacity.needed`

Emitted when pods have been pending for lack of room for 30 seconds.

```json
{
  "shortage_id": "sh-41",
  "pending_since": "2026-12-09T10:14:03Z",
  "pending_pods": 3,
  "requested":   {"cpu": 1.5, "memory": "3Gi", "disk": "20Gi"},
  "largest_pod": {"cpu": 1.0, "memory": "2Gi", "disk": "20Gi"},
  "architectures": ["amd64"],
  "preferred_zone": "eu-west-1b",
  "required_zone": null,
  "joining": 0,
  "machines": 4
}
```

- `requested` is the total reservation of the pending pods: roughly how much new allocatable capacity is needed.
- `largest_pod` is the per-dimension maximum over the pending pods: a new machine must offer at least this to fit any one of them. Use it to pick the smallest instance type that works.
- `architectures` lists the architectures the pending pods can run on (from their image manifests).
- `preferred_zone` is the zone with the fewest pods of the pending apps; `null` when no machine reports a zone.
- `required_zone` is set when the pending pods must run in one zone because their persistent disks live there ([volumes](../app/volumes.md)). The new machine must be booted in that zone. Pods with different zone requirements are reported in separate events, each with its own `shortage_id`.
- `joining` is the number of unused, unexpired worker invites: machines that are probably booting already.
- `machines` is the current number of workers, for min/max decisions.

Only pods that a new machine could fix are counted. Pods pending for other reasons (image pull failures, a stopped app, a local persistent volume on an unreachable machine, a volume waiting for the handler) are not.

`shortage_id` stays the same for one shortage episode: it starts when pods first go pending for lack of room and ends when none are left. Within an episode the event is emitted again when:

1. the shortage grows (more pods, larger `requested`, a new architecture);
2. a machine joins and pods still don't fit;
3. 10 minutes pass with the shortage unresolved (a boot failed, the handler was down).

So a handler may add one machine at a time and rely on (2) to be asked again, or compute several at once.

### `machine.idle`

Emitted when a worker could be removed without leaving any pod unplaced, and has stayed that way for 5 minutes.

```json
{
  "machine_id": "m-51c0",
  "instance_id": "i-0abc123",
  "instance_type": "t3.large",
  "zone": "eu-west-1a",
  "idle_since": "2026-12-09T10:20:00Z",
  "pods": 2,
  "labels": {"capacity_type": "spot"},
  "machines": 5
}
```

A worker is idle when every pod on it fits in the available capacity of the other machines (fit, architecture, spread and zone rules; a pod with an external persistent disk can only move within the disk's zone) and the machine holds no local persistent volume. Empty machines are idle. Control-plane voters are never idle.

- Idleness is evaluated as a set: the daemon only marks machines idle if all of them can be removed together, so two half-empty machines never both report idle on the strength of each other's spare room.
- Emitted once per idle episode. If the machine gets busy again the episode ends; `Machine.idle_since` goes back to `None`.
- The daemon does not drain an idle machine. If the handler keeps it (to stay at a minimum, say), nothing changes.

To remove it, the handler calls `machines.drain(id)`, terminates the instance, then calls `machines.remove(id)`. `drain()` raises if the evacuation is no longer safe (load came back since the event); the handler then just leaves the machine alone.

### Timing

| Setting | Default | Meaning |
|---|---|---|
| `capacity_grace` | `30s` | How long pods must be pending for lack of room before `capacity.needed` |
| `capacity_repeat` | `10m` | Re-emit interval for an unresolved shortage |
| `idle_after` | `5m` | How long a machine must stay removable before `machine.idle` |

These are daemon configuration, persisted in Raft so they survive leader changes.

## Access for the handler

A handler needs no setup: each run gets an `infrastructure`-scoped key valid until it ends ([how runs are scheduled](../app/handlers.md#how-runs-are-scheduled)), read by `Cluster.from_env()`. That key can read machines and volumes, invite workers, drain and remove workers, and answer volume events (`volumes.ready()`, `detached()`, ...). It cannot deploy apps, read secrets, invite controllers or remove control-plane voters. A webhook to a URL outside the cluster uses a key with the same scope from `cluster.tokens.create(scope="infrastructure")`. The webhook payload never carries a join token: the handler asks for one with `invite()`, so no credential travels inside a redeliverable, stored event.

## Example: AWS EC2 handler

```python
# infra.py, the handler image's command
import math
import boto3
from nabedra_container_apps import Cluster, Event
from volumes import handle_volume              # see volumes.md

ec2 = boto3.client("ec2")                        # credentials from the controller's instance profile

MIN_MACHINES, MAX_MACHINES = 2, 20
# Smallest first: (instance type, approx. allocatable cores, approx. allocatable GiB).
# Approximate is fine: the real numbers are measured on join, and the daemon asks again if it's still short.
TYPES = [("t3.large", 1.75, 7.0), ("m6i.xlarge", 3.75, 14.5), ("m6i.2xlarge", 7.75, 29.5)]
SUBNETS = {"eu-west-1a": "subnet-aaa", "eu-west-1b": "subnet-bbb", "eu-west-1c": "subnet-ccc"}

def gib_of(size: str) -> float:                  # "512Mi" -> 0.5, "3Gi" -> 3.0
    units = {"Ki": 1 / 1024**2, "Mi": 1 / 1024, "Gi": 1, "Ti": 1024}
    return float(size[:-2]) * units[size[-2:]]

def add_capacity(event, cluster):
    d = event.data
    if d["joining"] > 0:
        return                                   # machines already booting; we'll be asked again when they join
    room = MAX_MACHINES - d["machines"]
    if room <= 0:
        return
    big = d["largest_pod"]
    zone = d["required_zone"] or d["preferred_zone"]
    itype, cpu, gib = next(t for t in TYPES if t[1] >= big["cpu"] and t[2] >= gib_of(big["memory"]))
    want = d["requested"]
    count = min(room, max(math.ceil(want["cpu"] / cpu), math.ceil(gib_of(want["memory"]) / gib), 1))
    token = cluster.machines.invite(max_uses=count, labels={"capacity_type": "on-demand"})
    ec2.run_instances(
        ClientToken=f"nca-{event.id}",           # EC2 idempotency: a redelivered event boots nothing new
        LaunchTemplate={"LaunchTemplateName": "nca-worker"},   # AMI, security group, IAM profile
        InstanceType=itype,
        SubnetId=SUBNETS.get(zone, SUBNETS["eu-west-1a"]),
        MinCount=count, MaxCount=count,
        UserData=token.bootstrap,
    )

def remove_machine(event, cluster):
    d = event.data
    if d["machines"] <= MIN_MACHINES:
        return
    try:
        cluster.machines.drain(d["machine_id"], timeout="10m")
    except Exception:
        return                                   # no longer safe to remove; keep it
    ec2.terminate_instances(InstanceIds=[d["instance_id"]])
    cluster.machines.remove(d["machine_id"])

event, cluster = Event.from_env(), Cluster.from_env()
if event.type == "capacity.needed":
    add_capacity(event, cluster)
elif event.type == "machine.idle":
    remove_machine(event, cluster)
elif event.type.startswith("volume."):
    handle_volume(event, cluster)
```

`infra.py` is the command of the handlers' image (`ghcr.io/acme/infra:1.0`), declared with the `App` above; each event starts it once and it exits when done. The controllers' instance profile needs `ec2:RunInstances`, `TerminateInstances`, `CreateTags` and `iam:PassRole` for the workers' profile. The launch template holds the AMI (any Linux with `curl`), the security group (the host must reach the cluster on `:7400`) and the workers' instance profile. A host that boots but never joins is the handler's to clean up: its token expires after 15 minutes, `joining` drops, and the next `capacity.needed` re-emit asks for capacity again.

Failed machines need no special handling: when a machine becomes unreachable its pods go pending, which produces `capacity.needed` like any other shortage.
