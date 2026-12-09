# Deployments

Part of [cluster](../cluster.md).

## Deploying several apps

`cluster.deploy(*apps)` upserts one or more apps in one atomic commit. It is the same operation as `cluster.apps.deploy()`, just batched. Only apps are deployed: everything an app needs to run (container, volumes, routes) is part of the `App` declaration and goes out with it. Volumes are never deployed on their own; they exist because an app mounts them. Machines are not deployed either: a host joins with an invite token, usually issued by your handler in response to a `capacity.needed` webhook event, and leaves through `cluster.machines.drain()` / `remove()` ([machine autoscaling](machines/autoscaling.md)).

```python
cluster.deploy(api, worker)
```

- Upsert only: an app not passed is left untouched. Removing an app from your Python code does **not** delete it from the cluster; call `cluster.apps.remove()` (e.g. `cluster.apps.remove("weather-worker")`).
- All apps commit together through Raft or none do. Apps never reference each other in their declarations (traffic between them is granted by separately deployed connections). The only references an app holds are secrets in `PodSpec.env` and the webhook handler a `shared` volume needs; they must already exist in the cluster at commit, and a missing one rejects the whole call.
- Order of arguments does not matter. Duplicate app IDs in one call are rejected.
- Connections, crons, webhooks and the price sheet are declared through their own collections' `deploy()`, not through `cluster.deploy()`. Registry logins are configuration set with `cluster.registries.set()` and never produce a `Deployment`. Secrets and access tokens are never declarable.
- External effects (container starts, DNS updates, machine provisioning) are asynchronous after commit, not a distributed transaction.

## `Change`

```python
change.action: Literal["create", "update", "remove"]
change.kind: str
change.resource_id: str
change.diff: JSON                          # redacted before/after fields
change.requires_rollout: bool
```

## `Deployment`

Receipt for a committed deployment, or a no-op against existing desired state. Holds a client reference only for explicit readiness queries. Closing the SDK does not interrupt reconciliation.

```python
DeploymentAction = Literal["created", "updated", "unchanged", "restarted"]
DeploymentState = Literal["pending", "rolling_out", "ready", "failed", "superseded", "stopped"]

deployment.id: str                         # stable operation/generation reference
deployment.kind: str                       # "app", "batch", "connection", "cron", "webhook" or "prices"
deployment.resource_id: str
deployment.app_id: str | None              # app ID for app deployments, otherwise None
deployment.revision: int                   # cluster revision after commit; unchanged on no-op
deployment.action: DeploymentAction
deployment.changes: list[Change]

deployment.status() -> DeploymentStatus

deployment.wait_ready(
    *,
    timeout: Timeout | None = "5m",         # optional
) -> DeploymentStatus
```

Readiness is scoped to the committed generation, not all apps in the cluster. `wait_ready` returns `ready` only when that generation has converged (or non-workload resource reconciliation is complete); raises `DeploymentFailedError`, `SupersededError`, `DeploymentStoppedError` or `TimeoutError` as appropriate. Stopped targets report `stopped` from `status()` and cause `wait_ready()` to raise `DeploymentStoppedError`, not falsely report readiness. An unchanged deployment can reference an in-progress generation. For batch deployments, readiness covers the passed workloads and necessary resources, not unrelated apps.

## `Revision`

Immutable committed history entry.

```python
revision.id: int                           # cluster revision number
revision.kind: str
revision.resource_id: str
revision.created_at: datetime
revision.spec: JSON                        # historical spec, secret references only
revision.resolved_images: dict[str, str]    # pinned image references for rollback
```

## Required deployment behavior

| Condition | Behavior |
|---|---|
| Resource absent | Create; commit new revision |
| Same normalized desired spec and same pinned image | No-op; no new desired-state revision or rollout |
| Image/env/command/cpu/memory/volumes changed | Reconcile affected replicas; replace when required |
| Routes/connections changed | Reconcile networking; no unnecessary restart |
| Labels changed | No restart; usage accumulates under the new labels from the commit onward ([usage](usage.md)) |
| Fixed `scale` changed | Reconcile pod count; pods that don't fit stay pending and produce `capacity.needed` |
| `Autoscale` policy changed | Update policy; preserve current count unless outside new bounds |
| Explicit restart | New rollout generation; same desired spec revision |
| Runtime health/status changed | Reconciler handles it; not a declaration change |
| `expected_revision` stale | Conflict; no partial apply |

- Normalize defaults, units, image references, and unordered collections. Preserve meaningful order (argv, ordered rules where applicable). Exclude runtime fields, resolved placement, timestamps, status, autoscaled desired counts and operational suspension flags from declaration equality.
- Distinguish declaration equality from effective state equality after explicit image refresh. Resolve external artifacts once and pin the accepted result; no implicit polling of mutable tags.
- Authoritative compare-and-commit executes inside the Raft state machine, not a client-side get-then-create race. Concurrent equivalent deploys converge to one desired revision. Idempotency receipts may be stored separately from desired revisions; retries must not create additional deployments.
- Lost responses are handled by the daemon, invisibly to the caller. The SDK attaches an internal `Idempotency-Key` to every write and, on a dropped connection, transparently retries the same request with the same key. The daemon deduplicates by key and returns the original result instead of applying the write twice. Keys and their results are retained server-side for a documented window that exceeds the SDK's retry budget. Callers never see keys or receipts. What a caller sees when the retry budget runs out depends on whether the write can be repeated:
  - **Repeatable writes** end in the same state however many times they apply: every `deploy()` and `remove()`, `secrets.set`, `registries.set`/`remove`, `apps.start`/`stop`, `crons.pause`/`resume`, `crons.runs.cancel`, `machines.label`/`drain`/`remove`, `tokens.revoke`, the `volumes.*` handler answers and `apps.metrics_push`. They raise `TransportError`; calling again is safe.
  - **Non-repeatable writes** create something new each time they apply: `crons.runs.trigger` (a run), `secrets.rotate` (a version), `tokens.create` and `machines.invite` (a credential), `apps.rollback` (a revision and rollout) and `apps.restart` (a rollout). If any attempt may have reached the cluster, they raise `UnknownOutcomeError`: the write may or may not have happened, and the caller checks before repeating it (`crons.runs.list()`, `secrets.get().version`, `tokens.list()`, `apps.history()`, `apps.status().generation`). If no attempt can have reached the cluster (connection refused, TLS failure), they raise `TransportError` and nothing happened. A credential created by a call that ended in `UnknownOutcomeError` was never shown to anyone; revoke it from `tokens.list()` (join tokens also expire on their own).
  - An `unavailable` answer on every attempt means the write was never proposed: `UnavailableError`, nothing happened.
- `deploy()` validates references, quotas and expected revision at commit. Use a digest-pinned image reference to guarantee exactly which content is deployed.
- No-op does not suppress reconciliation of an unhealthy app. Operational stop/start and restart are explicit, not inferred from redeploys.

## Result types

Read-only snapshots returned by the cluster.

```python
class DeploymentStatus:                     # rollout generation progress
    deployment_id: str
    revision: int
    state: DeploymentState
    apps: list[AppStatus]
    message: str | None
```
