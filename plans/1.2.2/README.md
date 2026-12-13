# Nabedra Container Apps 1.2.2: two levels of scaling, sleep and wake, private images

**Proposed plan, not yet accepted.** 1.2.0 scales pods per app but leaves the machine count to environment variables on a handler, cannot wake a web app from zero pods, and stores private registry logins apart from the image that needs them. 1.2.2 fixes those three and deletes the 1.0.0 machine-autoscaling code. [Implementation and release gates](implementation.md) holds the wire, state, proxy and test contract.

## What the user types

```python
from nabedra_container_apps import App, Autoscale, Cluster, Job, MachineScale, PrivateImage, Secret
from nabedra_container_apps.aws import IAM

ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com"
ecr = IAM(access_key="AKIA...", secret_key=Secret("aws-secret-key"))   # IAM() uses the machine's role

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=2, max=20),                                   # machines, cluster level
        Job("nca-machines", image=PrivateImage(f"{ECR}/nca-machines:1.0", credentials=ecr),
            on=["capacity.needed", "machine.idle"], infrastructure=True),
        App("web", image=PrivateImage(f"{ECR}/web:3", credentials=ecr), routes=["example.com"],
            scale=Autoscale(min=0, max=20)),                           # pods, app level
    )
```

Two machines stay warm with no pods on them. `web` sleeps at zero pods, and the first request to `example.com` starts one pod and is served by it.

---

## Scaling at two levels

| | App level | Cluster level |
|---|---|---|
| Declared as | `App(scale=int \| Autoscale(...))`, unchanged | `MachineScale(min=..., max=...)`, new, one per cluster |
| Counts | Pods of that app. Never looks at machines. | Workers. Controllers are never counted. Never looks at apps. |
| Decided by | The leader's autoscaler | The leader, which emits `capacity.needed` and `machine.idle` within the bounds |
| Acts | The cluster starts and stops pods | The infrastructure responder boots and terminates hosts |

The link between them is unchanged: a pod that fits nowhere stays pending, and pending pods produce `capacity.needed`.

## `MachineScale`

```python
MachineScale(*, min: int = 0, max: int)      # 0 <= min <= max, max >= 1
cluster.machine_scale.get() -> MachineScaleStatus   # min, max, workers, joining
cluster.machine_scale.remove() -> None
```

- **Ceiling.** At `workers + joining >= max` the cluster emits no `capacity.needed`. A pod pending for room then reports `... ; the cluster is at its maximum of 20 machines`.
- **Floor up.** At `workers + joining < min` the cluster emits `capacity.needed` with `reason: "min"` and `needed`, with no pending pod and no grace period.
- **Floor down.** `machine.idle` is never emitted for a machine the floor needs. An infrastructure key's `machines.drain()` raises `ConflictError` when it would leave fewer than `min` workers. An admin drain is still allowed.
- **Required with a provisioner.** A deploy that leaves a responder for `capacity.needed` without a `MachineScale` is rejected, and so is removing the `MachineScale` while that responder exists.
- **Handler.** `aws.infra()` loses `min_machines` and `max_machines`. The AWS handler reads `room` and `needed` from the event and no longer has `MIN_MACHINES` or `MAX_MACHINES`.

A fixed fleet is `min == max`.

## Sleep at zero pods, wake on a request

`Autoscale(min=0)` is accepted when the app has at least one route, or (as in 1.2.0) an external total metric.

| Moment | Behavior |
|---|---|
| Deploy of a new app or a changed pod template | Runs one pod, so the rollout is observed. The idle clock starts at the deploy. |
| No request on any of the app's route domains for `scale_down_cooldown` (default `5m`), and none in progress | The last pod stops. `apps.status` says `sleeping: no request since <time>`. |
| A request arrives while the app has zero pods | The ingress asks the cluster to start one pod, holds the request, and proxies it to the pod when it is ready. Method, headers and body are untouched. |
| The pod is not ready within 30 seconds | `503` with `Retry-After: 5`. The pod keeps starting, so a retry succeeds. |
| The app is stopped, expired by `max_runtime`, or has `scale=0` | `503`. A request never starts these. |

- With pods ready, the request path is the 1.2.0 path. The ingress daemon is not involved.
- A woken pod that fits nowhere is an ordinary pending pod. Keep `MachineScale(min=...)` above zero so it fits at once.
- CPU, memory and per-pod rules still scale between 1 and `max`. They no longer decide whether the last pod stops: only rules that can be observed at zero pods do (requests, external totals).
- Another app cannot `connects_to` a request-woken app: private traffic does not pass the ingress and cannot wake it. The deploy is rejected with that reason.
- Activity is counted per route domain. Two apps sharing a domain on different paths keep each other awake.

## Private images

```python
image: str | PrivateImage                                    # on App and Job

PrivateImage(ref: str, *, credentials: Login | IAM)
Login(*, username: str, password: Secret)                    # any registry
IAM(*, access_key: str | None = None, secret_key: Secret | None = None, region: str | None = None)
```

| Credentials | How a pull is authorized |
|---|---|
| none (`image="nginx:1.27"`) | Anonymous. |
| `Login` | Username and the secret's current value. |
| `IAM(access_key=..., secret_key=Secret(...))` | A controller signs `ecr:GetAuthorizationToken` with the keys and hands the 12-hour pull password to the machine. The keys never leave the controllers. |
| `IAM()` | Each machine signs the same call with its own instance role. Nothing is stored. |

- `secret_key` and `password` must be `Secret("name")`. A literal is rejected: declarations are kept in history and shown in previews.
- `IAM` is accepted only for a host of the form `<account>.dkr.ecr.<region>.amazonaws.com`. `region` defaults to the one in the host.
- A change of credentials never restarts pods. Rotating a key is one `secrets.set`: pulls always use the secret's current value.
- A deploy token may change `ref`. It may not change `credentials`.
- A bad credential fails at preview, which already contacts the registry.

## Removed

| Removed | Use instead |
|---|---|
| `cluster.registries`, `nca registry`, `/v3/registries` | `PrivateImage(..., credentials=Login(...))` |
| `aws.infra(min_machines=, max_machines=)`, handler `MIN_MACHINES` / `MAX_MACHINES` | `MachineScale` |
| 1.0.0 machine autoscaling: `MachineAutoscaling`, capacity requests, `on_expand` / `on_shrink`, events `capacity.required\|requested\|available\|failed` | `MachineScale` with `capacity.needed` and `machine.idle` |

1.2.2 reads no state written by an earlier version. Start a new cluster and deploy again.

## Decisions taken in this plan

| Question | Decision |
|---|---|
| Keep the per-host registry logins beside `PrivateImage`? | No. One way to authorize a pull. **Not yet confirmed by the user.** |
| Timings on `MachineScale`? | No. `capacity_grace`, `capacity_repeat` and `idle_after` stay cluster settings; moving them would rewrite a dozen test supports for no behavior. |
| How long a request waits for a waking pod | 30 seconds, fixed. No new option. |
| Request counting | Caddy's per-host counters, read by the ingress daemon. Per-path counting needs proxy access logs. |
| Wider 1.0.0 surface (the `/v1` API behind `legacy-v1`, blueprint commands, cells, roles) | Not in this plan. Only its machine-autoscaling parts go. |

## Scope beyond 1.2.2

| Next capability | Decision required before shipping |
|---|---|
| `MachineScale(headroom=...)`: spare CPU and memory kept free | How headroom is expressed, and what the floor event tells the provider to boot. |
| Several machine pools with their own bounds | A keyed declaration in place of the singleton, and how a shortage picks a pool. |
| Per-pod request limit with a bounded wait | Where the limit is declared and what an overloaded app answers. |
| A token scope that only pushes metrics for named apps | Whether pods get it injected. |
| The `nca-machines` handler in `nabedra-infra` | Same change as the AWS handler here; that repository is separate and uncommitted. |
