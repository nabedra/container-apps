# Nabedra Container Apps — Python SDK

Status: proposed breaking API. These documents specify the target interface, not the current implementation.

## Modules

| Module | Covers |
|---|---|
| [app](cluster/app.md) | `App`, rollouts, scheduling, `cluster.apps`, pods |
| [app/pod_spec](cluster/app/pod_spec.md) | `PodSpec`, images |
| [app/scaling](cluster/app/scaling.md) | `scale`, `Autoscale`, `Metric` |
| [app/routes](cluster/app/routes.md) | `Route` |
| [app/handlers](cluster/app/handlers.md) | `Handler`: a small pod you specify, started for each matching event |
| [app/volumes](cluster/app/volumes.md) | `Volume`, volume events (EBS/EFS handler example), `cluster.volumes` |
| [machines](cluster/machines.md) | measured resources, failure domains, `cluster.machines` |
| [machines/autoscaling](cluster/machines/autoscaling.md) | `capacity.needed` / `machine.idle` events, handler example (EC2) |
| [connections](cluster/connections.md) | `Connection`, internal DNS |
| [crons](cluster/crons.md) | `Cron`, `crons.runs` |
| [webhooks](cluster/webhooks.md) | `Webhook`, `verify()`, events, `cluster.watch()` |
| [secrets](cluster/secrets.md) | `Secret`, `cluster.secrets` |
| [registries](cluster/registries.md) | private image pull logins, `cluster.registries` |
| [tokens](cluster/tokens.md) | `cluster.tokens` |
| [usage](cluster/usage.md) | usage metering, `PriceSheet`, `cluster.usage`, `cluster.prices` |
| [deployments](cluster/deployments.md) | `cluster.deploy(*apps)`, `Deployment`, revisions, no-op rules |
| [implementation](implementation.md) | phases, acceptance tests, deferred work |

## Design decisions

- Infrastructure is Python code. The SDK serializes declarations; the Rust daemon validates, persists, schedules and reconciles them. No Python code runs on cluster machines.
- `Cluster(endpoint, api_key=...)` requires one endpoint and one credential. No public `Credentials` object, certificate file or machine list.
- `App` is one independently scalable workload. `PodSpec` describes its replica template (`App(pod_spec=...)`). `Pod` is a runtime replica: one running instance of an app's `PodSpec` on one machine (read-only, never declared). The old declarable `Pod` spec, `PodHandle` and `AppHandle` are removed.
- An app has one identifier, `id`, chosen by you. It is unique within a cluster; deleting and recreating the same `id` creates a new internal incarnation.
- `deploy()` creates or updates desired state; identical effective state is a no-op. No separate `create()` or `update()` for declarative resources.
- `deploy()` is an upsert: it creates or updates exactly the resources passed and never deletes anything else. Deletion is always an explicit `remove()` call.
- Images are plain OCI reference strings; the daemon pins digests. `Snapshot` is reserved for persistent storage snapshots (deferred).
- Apps scale with one `scale` parameter that is either a fixed `int` or an `Autoscale(min, max)`. Machines are not declared: each host measures its own CPU, memory and disk on join, and the daemon tracks allocatable, allocated and available capacity. When pods don't fit, the daemon emits `capacity.needed`; when a machine could go, `machine.idle`. Your own code adds and removes machines: a handler pod you specify, declared as `App(handlers=[Handler("capacity.needed", pod_spec=...), ...])` and started by the daemon for each event. The daemon holds no cloud credentials and never creates or terminates hosts.
- All remote operations use the admin API. Returned specs are detached values, not remote handles. Runtime data is read-only.
- Events reach you three ways: [handlers](cluster/app/handlers.md) on an app (a pod you specify, started for each event), webhooks (push to an HTTPS URL) and `cluster.watch()` (pull). All deliver the same committed events with the same IDs. See [webhooks](cluster/webhooks.md).

### Signature conventions

- Python 3.11+. Standard library only in the core SDK.
- Every signature below is normative. A parameter with `# optional` can be omitted; its default is shown. `| None` means nullable, not necessarily optional.
- Parameters before `*` accept positional or keyword arguments; parameters after `*` are keyword-only. There are no positional-only arguments unless `/` appears. `self` and `cls` are omitted from interface signatures. Qualified signatures such as `apps.get(...) -> App` are interface notation, not executable Python definitions. `Sequence`, `Mapping`, `Literal`, `Self`, `Iterator`, `AsyncIterator`, `PathLike`, `TracebackType` and `datetime` use their standard Python meanings.
- Lists/maps default to `None` and are normalized to fresh empty collections, never shared mutable defaults.
- Types: `Duration = str` (e.g. `"30s"`, `"5m"`, `"2h"`); `Timeout = Duration | int | float` (numeric seconds); `Size = str` (e.g. `"512Mi"`, `"2Gi"`); `JSONValue` = JSON-compatible value; `JSON = dict[str, JSONValue]`.
- `str` IDs are nonempty, normalized only by documented validation (not case-folded silently). App IDs and resource names use lowercase DNS-safe labels (1–63 chars, letters, digits, internal hyphens). Machine and pod IDs are server-issued opaque strings. Metric names, derived connection IDs, routes and domains have their own validation; metric names allow underscores (e.g. `queue_depth`).
- Sizes are positive; durations and timeouts are positive unless explicitly stated; ports are integers 1–65535; CPU is measured in cores; percentages use 0–100; counts are nonnegative integers. Booleans are not accepted as numeric inputs.
- All public spec classes below support `to_dict() -> JSON` and `@classmethod from_dict(data: JSON) -> Self` (round-trip the declaration; no network calls). Public status/result classes are server-produced, not user-constructed. Factories are marked `@classmethod`; collection objects are obtained from `Cluster`, not manually instantiated.
- The complete proposed surface includes features that are not shipped yet. Sections marked **planned** require implementation and must raise `UnavailableError` when unsupported. Do not silently ignore unsupported fields.

## Quick start

```python
import os
from nabedra_container_apps import (
    App, Autoscale, Cluster, Metric, PodSpec, Route,
)

app = App(
    "weather-api",
    pod_spec=PodSpec(
        image="ghcr.io/acme/weather:1.0.0",
        cpu=0.5,
        memory="512Mi",
        health="/health",
    ),
    scale=Autoscale(
        min=1,
        max=100,
        rules=[
            Metric.cpu(target=70),
            Metric.memory(target=80),
            Metric.custom("queue_depth", target=100),
        ],
    ),
    routes=[Route("weather.example.com")],
)

with Cluster(
    "https://cluster.example.com",
    api_key=os.environ["NCA_ADMIN_TOKEN"],
) as cluster:
    deployment = cluster.apps.deploy(app)
    deployment.wait_ready(timeout="5m")
```

The custom metric requires a metric producer; omit that rule until one is configured. The domain, registry image and endpoint are illustrative.

## `Cluster`

Authenticated client for one logical cluster. No scheduler, topology state or workload runtime in the SDK.

```python
Cluster(
    endpoint: str,                         # HTTPS URL or host:port
    *,
    api_key: str,                          # required; self-contained credential
    timeout: Timeout = "30s",              # optional; per-request deadline
)
```

```python
cluster.endpoint: str                      # normalized HTTPS origin; read-only
cluster.apps: AppCollection
cluster.machines: MachineCollection
cluster.secrets: SecretCollection
cluster.registries: RegistryCollection
cluster.images: ImageCollection
cluster.connections: ConnectionCollection
cluster.volumes: VolumeCollection
cluster.crons: CronCollection
cluster.tokens: TokenCollection
cluster.usage: UsageCollection             # planned; metered usage and computed costs
cluster.prices: PriceCollection            # planned; the cluster's PriceSheet
cluster.webhooks: WebhookCollection        # planned where unsupported; push delivery of events
```

```python
cluster.status() -> ClusterStatus           # authoritative cluster status
cluster.resources() -> ClusterResources    # capacity / allocation totals
cluster.metrics() -> Metrics               # aggregate cluster metrics

cluster.deploy(
    *apps: App,                             # one or more apps; upserted atomically
    refresh_images: bool = False,           # optional
    expected_revision: int | None = None,   # optional; cluster CAS
) -> Deployment                            # commit, then return

cluster.watch(
    *,
    events: Sequence[str] | None = None,    # optional; all event types
    cursor: int | None = None,              # optional; from now
) -> Watch                                 # committed cluster event stream

cluster.close() -> None                    # idempotent; closes connections and streams

@classmethod
Cluster.from_env() -> Cluster              # inside a handler pod: uses NCA_ENDPOINT and NCA_API_KEY
cluster.__enter__() -> Cluster
cluster.__exit__(
    exc_type: type[BaseException] | None,
    exc_value: BaseException | None,
    traceback: TracebackType | None,
) -> None
```

- Constructor validates local arguments and opens the network connection lazily. First authenticated call checks cluster identity and API compatibility. Closing the client never stops cluster workloads.
- Accept `https://cluster.example.com`, `https://cluster.example.com:7400` or `192.168.1.10:7400`. Bare host/IP implies HTTPS (port 7400 if omitted). Reject plain HTTP, userinfo, query strings, fragments and non-root paths. A full HTTPS URL without explicit port uses 443.
- One reachable controller is sufficient. The contacted trusted controller forwards writes to the current leader internally. The SDK never needs to discover or contact every member. A stable HA DNS/load-balancer endpoint is recommended; an individual IP is not HA.
- Never forward credentials through an untrusted redirect. If no eligible controller/quorum is reachable, return a typed error rather than reporting success.
- Context manager closes transport on exit, including on exceptions. Operations after close raise `TransportError`.

## API key format

```text
nca_v1.<base64url(metadata_json)>.<base64url(random_secret)>
```

```python
# Conceptual metadata (not a public Python class).
{
    "version": 1,
    "cluster_id": "...",
    "token_id": "...",
    "ca_certificate": "...",   # public CA certificate only; PEM or DER encoding
}
```

- `nca init` and admin/read token issuance return the complete credential once. The server stores a hash of the random bearer secret and token metadata, not the complete credential.
- SDK extracts the trusted CA locally, establishes TLS, verifies certificate chain and hostname/IP SAN, then authenticates with the bearer secret and verifies cluster ID. Never fetch the trust root over unauthenticated HTTP. Never disable verification.
- Credential is delivered through an authenticated channel; CA metadata in a trusted credential bootstraps trust. Metadata is not an authorization claim: token scope and identity are checked server-side.
- TLS pass-through to trusted controllers is the default for an HA endpoint. Controller certificates must cover the advertised admin hostname/IP. A terminating proxy requires an explicit trusted TLS design; no silent trust fallback.
- Leaf certificate rotation under the same CA is transparent. CA rotation/recovery requires securely distributing replacement credentials. Redact keys in repr, errors, traces and logs.
- Worker join credentials are distinct from admin/read API keys and cannot administer the cluster.

## Collections

Collection methods are remote calls unless stated otherwise. `list()` returns actual typed lists (SDK handles server pagination), with explicit limits only for unbounded history/events. `get(id)` raises `NotFoundError` when missing. Resource IDs are mandatory; passing them as keyword arguments is optional. No public remote handle classes.

## Shared result types

All fields below are read-only snapshots, except `Deployment`/`Watch` explicit remote methods. Types with `| None` are nullable fields. Timestamps are timezone-aware UTC `datetime`; wire timestamps may be integer Unix milliseconds. Collections are detached from server state. No hidden network calls when reading fields.

```python
class Quantity:                             # measured capacity; byte units
    cpu: float
    memory: int
    disk: int

class ClusterResources:                     # capacity accounting, from measured machine resources
    capacity: Quantity
    allocatable: Quantity
    allocated: Quantity
    available: Quantity

class ClusterStatus:                        # logical cluster health
    id: str
    name: str
    revision: int                           # goes up on every deploy/remove. Pass it as expected_revision so your deploy fails instead of overwriting someone else's change made since you read it
    leader_id: str | None
    voter_ids: list[str]
    quorum_available: bool
    machine_count: int
    app_count: int
    pod_count: int

class Metrics:                              # observed usage at a point in time
    timestamp: datetime
    cpu_usage: float | None                 # cores
    memory_usage: int | None                # bytes
    custom: dict[str, float]                # named metrics

class Log:                                  # one best-effort log record
    timestamp: datetime | None
    app_id: str | None
    pod_id: str | None
    stream: Literal["stdout", "stderr", "unknown"]
    message: str

class CheckResult:                          # connectivity/authentication check
    ok: bool
    message: str | None
```

## Errors

All remote errors inherit `ContainerAppsError`. Error messages are sanitized; no credentials or secret payloads. Local validation errors use the same SDK error hierarchy.

```python
class ContainerAppsError(Exception):
    code: str
    message: str

class ValidationError(ContainerAppsError): ...       # invalid declaration / arguments
class AuthenticationError(ContainerAppsError): ...   # invalid or expired credential
class ForbiddenError(ContainerAppsError): ...        # insufficient permissions
class NotFoundError(ContainerAppsError): ...         # resource absent
class ConflictError(ContainerAppsError): ...         # CAS / ownership / incompatible state
class UnavailableError(ContainerAppsError): ...      # feature or required cluster service unavailable
class TransportError(ContainerAppsError): ...        # TLS / networking / closed transport; nothing happened, or a repeatable write may have
class UnknownOutcomeError(ContainerAppsError): ...   # non-repeatable write may or may not have happened; check before repeating
class TimeoutError(ContainerAppsError): ...          # bounded operation expired
class DeploymentFailedError(ContainerAppsError): ... # rollout generation failed
class SupersededError(ContainerAppsError): ...       # target generation replaced
class DeploymentStoppedError(ContainerAppsError): ... # target explicitly suspended
class CursorExpiredError(ContainerAppsError): ...    # event cursor outside retention
```

Retain existing read/write error distinctions and request IDs. The SDK's internal retries always reuse the original idempotency key; never replay a write with a new key. Which error a write raises when retries run out is defined in [deployments](cluster/deployments.md#required-deployment-behavior). One-time issued credentials returned by a deduplicated retry must be protected the same as the original response.
