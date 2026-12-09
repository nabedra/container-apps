# Webhooks and events

Part of [cluster](../cluster.md).

Events are committed cluster changes (app deployed, machine joined, ...). There are two ways to receive them, and only these two: webhooks push them to an HTTPS endpoint, and `cluster.watch()` pulls them as a stream. Both carry the same events with the same IDs and cursors.

## `Webhook` (planned where unsupported)

Subscribes a handler to committed events. The handler is either a pod the daemon runs for you (recommended) or an HTTPS URL outside the cluster. Both get exactly the same deliveries: signed, at-least-once, retried, with the same event IDs and recorded in `webhooks.deliveries()`. Only where the code runs differs. Machine autoscaling is built on this: the daemon emits `capacity.needed` and `machine.idle`, and your handler adds or removes machines ([machine autoscaling](machines/autoscaling.md)). Storage works the same way: `volume.create`, `volume.attach`, `volume.detach`, `volume.resize` and `volume.delete` ask your handler for disks and exports ([volumes](app/volumes.md#provisioning)).

```python
Webhook(
    name: str,
    *,
    events: Sequence[str],                 # event types; "volume.*" matches every type with that prefix
    handler: PodSpec | str,                # a pod the daemon runs, or an HTTPS URL outside the cluster
    secret: Secret | None = None,          # URL handlers only, required there; pod handlers get a key from the daemon
)
```

No Python callbacks run inside the daemon: handler code always runs in your container or behind your URL. Cluster-level subscriptions are public; daemon-local webhooks can remain an operator CLI facility.

### Handler pods

Declare the handler as a `PodSpec` and the daemon runs it. Nothing is exposed to the internet, and there is no endpoint, key or signing secret to manage.

```python
cluster.webhooks.deploy(Webhook(
    "infra",
    events=["capacity.needed", "machine.idle", "volume.*"],
    handler=PodSpec(image="ghcr.io/acme/nca-infra-handler:1.0", cpu=0.1, memory="128Mi"),
))
```

The image's code is a dict of plain functions passed to `serve()`:

```python
from nabedra_container_apps.webhook import serve

def add_capacity(event, cluster): ...
def remove_machine(event, cluster): ...
def handle_volume(event, cluster): ...

serve({
    "capacity.needed": add_capacity,
    "machine.idle": remove_machine,
    "volume.*": handle_volume,
})
```

`serve()` listens on `$PORT`, verifies every delivery, answers health checks, and calls the function registered for the event's type with the `Event` and a ready `Cluster`. It answers 2xx when the function returns and 5xx when it raises, so the daemon redelivers. The handler never builds a `Cluster` and never sees an endpoint or key.

What the daemon guarantees for handler pods:

| Concern | Rule |
|---|---|
| Room to run | Handler pods run only on controllers. Their `cpu` and `memory` are reserved on **every** controller, like the system reservation, so app pods can never take that room. A handler pod can always start, even when the cluster is full, and it can restart on any surviving controller. A handler that doesn't fit in the room every controller has left is rejected at deploy. |
| Never on a machine it removes | Controllers are never reported as `machine.idle` and never drained or removed through autoscaling, so a handler never removes the host it runs on. |
| Availability | One pod per controller, up to 2, on different controllers. Each delivery goes to one ready pod. |
| No waiting on itself | A `PodSpec` has no volumes, so a handler never needs the volume events it handles. |
| Cluster access | The daemon injects `NCA_ENDPOINT`, a signing key and a short-lived API key that it rotates itself. The key is `infrastructure`-scoped when the webhook handles `capacity.*`, `machine.*` or `volume.*` events and `read`-scoped otherwise; never `admin`. `serve()` uses them. |
| Cloud credentials | The daemon holds none. Handler pods, and only handler pods, can reach the cloud metadata address (`169.254.169.254`), so a handler can use the controller's instance profile (on EC2, set the IMDSv2 hop limit to 2). App pods are blocked from it. Static keys can be passed as `Secret`s in `env` instead. |
| Updates | Images are pinned and rolled out like apps; a changed `handler` rolls out with surge-then-retire. Quorum loss stops events altogether, so there is nothing for a handler to miss. |

A ready-made image, `ghcr.io/nabedra/nca-aws-handler`, implements the EC2, EBS and EFS handling from [machine autoscaling](machines/autoscaling.md#example-aws-ec2-handler) and [volumes](app/volumes.md#example-ebs-and-efs-handler), configured through `env` (`MIN_MACHINES`, `MAX_MACHINES`, `INSTANCE_TYPES`, `SUBNETS`, `LAUNCH_TEMPLATE`, `EFS`). It needs no code.

### URL handlers

For endpoints outside the cluster (Lambda, Slack, an existing service), pass an HTTPS URL and a `Secret`. You hold the same secret value where the handler runs and verify each delivery with `verify()`; a URL handler that answers machine or volume events also needs a key from `tokens.create(scope="infrastructure")`.

```python
nabedra_container_apps.webhook.verify(
    body: bytes,
    headers: Mapping[str, str],
    *,
    secret: str,
    max_skew: Duration = "5m",             # optional
) -> Event                                 # raises AuthenticationError if the signature doesn't verify
```

`verify()` checks the signature and timestamp (rejecting anything more than `max_skew` off) and parses the body. `serve()` uses the same check.

Deliveries are at-least-once for both kinds of handler: deduplicate by `Event.id` (or use it as a cloud idempotency token).

## `WebhookCollection` — `cluster.webhooks` (planned where unsupported)

```python
webhooks.list() -> list[Webhook]
webhooks.get(name: str) -> Webhook
webhooks.deploy(webhook: Webhook, *, expected_revision: int | None = None) -> Deployment # optional CAS
webhooks.remove(name: str, *, expected_revision: int | None = None) -> None # optional CAS
webhooks.test(name: str) -> CheckResult
webhooks.deliveries(name: str, *, limit: int | None = None) -> list[Delivery] # optional limit
```

## `Watch`

Closeable event stream returned by `watch()`. Resumes using last delivered cursor after a transport interruption. At-least-once semantics; consumers deduplicate by event ID. Expired cursor raises `CursorExpiredError`; no silent gaps.

```python
watch.close() -> None
watch.__iter__() -> Iterator[Event]
watch.__next__() -> Event
watch.__aiter__() -> AsyncIterator[Event]
async watch.__anext__() -> Event
watch.__enter__() -> Watch
watch.__exit__(
    exc_type: type[BaseException] | None,
    exc_value: BaseException | None,
    traceback: TracebackType | None,
) -> None
```

## Result types

Read-only snapshots returned by the cluster.

```python
class Event:                                # committed cluster event
    id: int
    cursor: int
    type: str
    timestamp: datetime
    cluster_id: str
    app_id: str | None
    machine_id: str | None
    data: JSON

class Delivery:                             # webhook delivery state
    id: str
    event_id: int
    attempts: int
    state: Literal["pending", "delivered", "failed"]
    last_attempt_at: datetime | None
    message: str | None
```
