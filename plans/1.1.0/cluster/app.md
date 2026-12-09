# App

Part of [cluster](../cluster.md).

Submodules: [pod_spec](app/pod_spec.md) · [scaling](app/scaling.md) · [routes](app/routes.md) · [volumes](app/volumes.md) · [handlers](app/handlers.md)

## `App`

One long-running, independently deployable and scalable workload, identified by `id`.

```python
App(
    id: str,                                # unique within the cluster; DNS-safe label: 1–63 chars, a-z 0-9 and inner "-"
    *,
    pod_spec: PodSpec | None = None,        # required unless the app has only handlers
    scale: int | Autoscale = 1,             # optional; fixed pod count or autoscaling (planned where unsupported)
    routes: Sequence[Route] | None = None,   # optional
    volumes: Mapping[str, Volume] | None = None, # optional; container path -> volume
    labels: Mapping[str, str] | None = None, # optional; filtering and cost grouping
    handlers: Sequence[Handler] | None = None, # optional; functions called on cluster events
)

app.id: str
```

- `scale=3` keeps exactly 3 identical pods running; `scale=0` is valid (declared, nothing running). With `scale=Autoscale(...)` the daemon owns the pod count within the bounds. See [scaling](app/scaling.md).
- Apps are full declarations, not patches. Omitted fields take their defaults. Runtime `stop`, `restart` and autoscaling overrides are separate from declarative data.
- `labels` group usage and costs ([usage](usage.md)). Changing them never restarts pods.
- `handlers` call your functions on cluster events (`capacity.needed`, `volume.create`, ...). Each `Handler` has its own small `pod_spec`; the daemon runs those pods on the controllers beside the app's pods and gives them the access they need. An app with only handlers has no `pod_spec` and takes no `scale`, `routes` or `volumes`. See [handlers](app/handlers.md).
- Independently scalable API, worker, database and cache are separate apps. Multi-container sidecars sharing a replica are deferred; do not reintroduce a public `Pod`.

## Rollouts

Not configurable. Every deploy that changes pods replaces them with the one safe strategy the daemon picks:

1. **Surge, then retire.** Start one new pod, wait until it passes its `ready` health check and has stayed healthy for 10 seconds, then send traffic to it and drain one old pod. Repeat until all pods are new. Capacity never drops below the current count, so a one-pod app has no downtime.
2. **Persistent volumes switch to stop-then-start.** A persistent volume belongs to one replica slot, and two pods must never mount it at once. For apps with one, the daemon stops each slot's old pod before starting its replacement on the same machine; brief per-slot downtime is unavoidable and expected. Shared and ephemeral volumes don't change the strategy.
3. **No room for a surge pod.** The extra pod is pending like any other pod: it produces a `capacity.needed` event ([machine autoscaling](machines/autoscaling.md)), and the rollout waits for room rather than taking capacity away.
4. **Failure stops the rollout.** If new pods don't become healthy within 10 minutes, or crash-loop, the rollout halts with the old pods still serving, and the deployment reports `failed`. It does not silently roll back; fix and redeploy, or call `apps.rollback()`.

## Scheduling (automatic)

There is no placement configuration. The daemon decides where every pod runs using these rules, in order:

1. **Fit.** A pod only goes on a machine with enough available CPU, memory and disk: its `PodSpec`'s `cpu`/`memory` plus the `size` of its local volumes. Availability comes from each machine's measured resources ([machines](machines.md)).
2. **Architecture.** A pod only goes on a machine whose CPU architecture the image supports (read from the image manifest; multi-arch images run anywhere).
3. **Data.** A pod whose replica slot has a local persistent volume runs on the machine that holds it. A pod whose slot has an external disk runs in the disk's zone; the disk is attached to whichever machine it lands on ([volumes](app/volumes.md#provisioning)).
4. **Spread within an app.** Pods of the same app go on different machines, and across different zones, whenever possible, so one failure never takes down every pod.
5. **Pack across apps.** Among the machines left, prefer the fullest one, so machines empty out and can be reported as `machine.idle`.

If no machine qualifies, the pod is pending. After 30 seconds the daemon emits `capacity.needed` with the shortfall and the largest pending pod, and your handler adds a machine big enough ([machine autoscaling](machines/autoscaling.md)).

## `AppCollection` — `cluster.apps`

```python
apps.list(
    *,
    labels: Mapping[str, str] | None = None, # optional
) -> list[App]

apps.get(app_id: str) -> App

apps.deploy(
    app: App,
    *,
    refresh_images: bool = False,           # optional
    expected_revision: int | None = None,   # optional; cluster CAS
) -> Deployment

apps.remove(
    app_id: str,
    *,
    expected_revision: int | None = None,   # optional
) -> None

apps.start(app_id: str) -> None             # resume explicitly stopped app
apps.stop(app_id: str) -> None              # stop all pods without deleting spec/data
apps.restart(app_id: str) -> Deployment     # explicit rolling restart; same spec revision
apps.status(app_id: str) -> AppStatus
apps.metrics(app_id: str) -> Metrics
apps.pods(app_id: str) -> list[Pod]
apps.deliveries(app_id: str, *, limit: int | None = None) -> list[Delivery] # handler deliveries; optional limit

apps.logs(
    app_id: str,
    *,
    follow: bool = False,                   # optional
    pod_id: str | None = None,             # optional; all pods
    tail: int | None = None,                # optional; default available retained logs
    stream: Literal["stdout", "stderr", "all"] = "all", # optional
) -> Iterator[Log]

apps.history(
    app_id: str,
    *,
    limit: int | None = None,               # optional
) -> list[Revision]

apps.rollback(
    app_id: str,
    revision: int,
    *,
    expected_revision: int | None = None,   # optional
) -> Deployment

apps.metrics_push(                         # planned; trusted producer
    app_id: str,
    name: str,
    value: float,
    *,
    pod_id: str | None = None,              # optional; global sample if omitted
    timestamp: datetime | None = None,     # optional; server receive time
) -> None
```

`remove` is idempotent for a missing app, preserves retained volumes, and refuses dangling references. Operational start/stop persists a separate suspension flag, not a spec mutation; deploying unchanged code does not resume a stopped app. A fixed pod count changes only by redeploying with a new `scale`; there is no second owner of the count. Rollback creates a new revision referencing historical spec/digests, not a mutation of history. Logs are streamed best effort; they are not a durable logging service.

## Result types

Read-only snapshots returned by the cluster.

```python
PodState = Literal["pending", "pulling", "starting", "running", "ready", "draining", "stopped", "failed", "unknown"]

class AppStatus:                            # application reconciliation state
    app_id: str
    revision: int
    generation: int
    desired_pods: int
    ready_pods: int
    running_pods: int
    pending_pods: int
    stopped: bool
    state: DeploymentState
    message: str | None

class Pod:                                  # actual runtime replica, not desired state
    id: str
    app_id: str
    kind: Literal["app", "handler"]      # handler pods run an app's handlers
    machine_id: str | None
    generation: int
    image: str                             # digest-pinned reference
    status: PodState
    ready: bool
    addresses: list[str]
    created_at: datetime
    message: str | None
    cpu_usage: float | None                # cores; latest observation
    memory_usage: int | None               # bytes; latest observation
```
