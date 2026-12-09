# Machines (planned)

Part of [cluster](../cluster.md).

Submodules: [autoscaling](machines/autoscaling.md)

Machines are not declared. A host joins with a token, measures its own CPU, memory and disk, and from then on the daemon tracks how much of it is allocatable, allocated and available. There is no machine template, no declared capacity and no infrastructure integration inside the daemon: it never creates or terminates hosts and holds no cloud credentials.

Adding and removing machines is your code's job. The daemon tells you when it needs more room and when a machine is no longer needed, through two webhook events: `capacity.needed` and `machine.idle`. Your [handler](app/handlers.md) functions turn them into cloud calls; the daemon runs them on the controllers. A webhook to an HTTPS URL works too. See [autoscaling](machines/autoscaling.md).

## Detected resources

Each worker measures itself when it joins and every time its daemon starts. Nobody types in a size.

| Quantity | Measured from |
|---|---|
| CPU | Online cores, capped by the daemon's own cgroup CPU limit if it has one |
| Memory | `MemTotal`, capped by the daemon's own cgroup memory limit if it has one |
| Disk | Size of the filesystem that holds the daemon's data directory |
| Architecture | The host's CPU architecture (`amd64`, `arm64`) |

From that the daemon derives, per machine:

- **capacity**: the measured totals.
- **allocatable**: capacity minus a system reservation for the OS and the daemon. Defaults: 0.25 cores; 512Mi plus 5% of memory; 10% of disk. Overridable per host at join time (`nca join --reserve-cpu 0.5 --reserve-memory 1Gi --reserve-disk 20Gi`). On controllers, the `cpu` and `memory` of every [handler](app/handlers.md#how-it-works) pod spec are reserved as well, whether or not one runs there, so handlers always have room.
- **allocated**: the sum of what is reserved on it: `PodSpec.cpu`/`memory` of every pod placed there, and the declared `size` of every local volume stored there (ephemeral, and persistent without a volume handler). Handler-provided disks and NFS exports don't use the machine's disk. Local volumes without a `size` reserve nothing (their measured bytes are still reported and metered).
- **available**: allocatable minus allocated. This is what the scheduler checks.

`cluster.resources()` returns the same four quantities summed over all workers. Controllers that also run workloads are counted like workers.

If a host comes back smaller than before (for example a resized VM) and its existing pods no longer fit, nothing is evicted: the machine simply reports negative availability until pods leave.

## Cloud metadata

When the host is a cloud VM, the daemon reads its instance metadata (AWS IMDSv2, GCP, Azure, Hetzner) and records `cloud`, `zone`, `instance_id` and `instance_type`. These are reported on `Machine` and in machine events, so a handler can terminate the right instance without keeping its own mapping. On other hosts they are `None`.

## Failure domains (automatic)

There is no `Cell` type. The daemon groups machines into failure domains (zones) on its own and spreads each app's pods across them, so losing one zone doesn't take an app down. The programmer never names or configures them.

- The zone comes from cloud metadata. Machines with the same zone are one failure domain. A machine without a zone is its own domain.
- `capacity.needed` carries a `preferred_zone`: the zone with the fewest pods of the pending apps, so the handler can boot the new machine there.
- Zones are placement hints only. They are not separate Raft groups, and the control plane's quorum is unaffected.

## Labels

Machines carry labels for filtering and price matching ([usage](usage.md)), e.g. `{"capacity_type": "spot"}`. A host gets them from the token it joins with (`machines.invite(labels=...)`) and they can be changed later with `machines.label()`. Labels never affect scheduling.

## `MachineCollection` — `cluster.machines`

```python
machines.list(
    *,
    labels: Mapping[str, str] | None = None, # optional
    status: MachineState | None = None,     # optional
) -> list[Machine]

machines.get(machine_id: str) -> Machine
machines.status(machine_id: str) -> Machine
machines.resources(machine_id: str) -> ClusterResources
machines.metrics(machine_id: str) -> Metrics
machines.pods(machine_id: str) -> list[Pod]

machines.invite(
    *,
    role: Literal["worker", "controller"] = "worker", # optional
    labels: Mapping[str, str] | None = None, # optional; applied to every host that joins with this token
    expires_in: Duration = "15m",           # optional
    max_uses: int = 1,                      # optional
) -> Token                                 # Token.bootstrap is a ready-to-run join script

machines.label(
    machine_id: str,
    labels: Mapping[str, str | None],       # None deletes label
) -> None

machines.drain(
    machine_id: str,
    *,
    timeout: Timeout | None = "10m",        # optional
) -> None                                  # stop new placements, evacuate safely, wait

machines.remove(
    machine_id: str,
    *,
    force: bool = False,                    # optional; explicit fencing/recovery
) -> None
```

- `invite()` issues a join credential; it never provisions a host. The returned `Token.bootstrap` is a shell script (install `nca`, join with this token) meant to be passed as cloud-init/user-data. Worker join tokens can only enroll a worker and never contain admin credentials. Controller tokens are highly privileged and are never used for autoscaled hosts.
- Unused, unexpired worker invites are counted as `joining` in `capacity.needed`, so a handler can tell that machines are already on their way.
- While draining, the machine is `draining` and accepts no new pods. A drain either completes or is undone: if evacuation is unsafe or times out, the drain raises and the machine goes back to `active`, accepting pods again.
- Drain fails if evacuation is unsafe; draining a machine detaches its external persistent disks so their pods restart elsewhere in the same zone, and is refused for a machine holding local persistent volumes; remove cannot bypass Raft quorum. Force removal is for explicitly fenced failed machines, not a normal scale-in mechanism.
- `remove()` only forgets the machine; it does not terminate a cloud VM. Terminating the VM is the handler's job.
- Control-plane voters are never reported as idle and never removed by this mechanism.

## Result types

Read-only snapshots returned by the cluster.

```python
MachineState = Literal["joining", "active", "suspect", "unreachable", "draining", "left"]

class Machine:                              # enrolled host; identity and observed state
    id: str
    address: str
    role: Literal["worker", "controller"]
    raft_role: Literal["leader", "follower", "learner"] | None
    ingress: bool
    zone: str | None                       # from cloud metadata; automatic failure domain
    cloud: str | None                      # "aws", "gcp", "azure", "hetzner"; None if not detected
    instance_id: str | None                # from cloud metadata, e.g. "i-0abc123"
    instance_type: str | None              # from cloud metadata, e.g. "t3.large"
    labels: dict[str, str]
    architecture: str
    daemon_version: str
    status: MachineState
    idle_since: datetime | None            # set while the machine qualifies for machine.idle
    last_seen: datetime | None
    resources: ClusterResources            # capacity / allocatable / allocated / available
```
