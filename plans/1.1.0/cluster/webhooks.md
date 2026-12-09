# Webhooks and events

Part of [cluster](../cluster.md).

Events are committed cluster changes (app deployed, machine joined, ...). They reach you three ways, all carrying the same events with the same IDs: [handlers](app/handlers.md) start a pod you specify inside the cluster, webhooks push them to an HTTPS URL, and `cluster.watch()` pulls them as a stream with cursors.

## `Webhook` (planned where unsupported)

Posts committed events to an HTTPS URL outside the cluster (Slack, an existing service, a Lambda). To run your own pod inside the cluster instead, declare [handlers](app/handlers.md) on an app. Both receive the same events with the same IDs and retry rules; machine autoscaling and volume provisioning work with either.

```python
Webhook(
    name: str,
    *,
    url: str,                              # HTTPS
    events: Sequence[str],                 # event types; "volume.*" matches every type with that prefix
    secret: Secret,                        # signing key
)
```

At-least-once delivery with signed payloads, stable event/delivery identifiers, retries and durable outcomes. No Python code runs inside the daemon. Cluster-level subscriptions are public; daemon-local webhooks can remain an operator CLI facility. A webhook that answers machine or volume events calls back with a key from `tokens.create(scope="infrastructure")`.

### Verifying deliveries

The SDK ships a dependency-free helper for webhook receivers. It checks the signature and timestamp (rejecting anything more than `max_skew` off) and parses the body.

```python
nabedra_container_apps.webhook.verify(
    body: bytes,
    headers: Mapping[str, str],
    *,
    secret: str,
    max_skew: Duration = "5m",             # optional
) -> Event                                 # raises AuthenticationError if the signature doesn't verify
```

Deliveries are at-least-once: deduplicate by `Event.id` (or use it as a cloud idempotency token).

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

@classmethod
Event.from_env() -> Event                  # inside a handler pod: parses NCA_EVENT

class Delivery:                             # webhook delivery or handler run
    id: str
    event_id: int
    attempts: int
    state: Literal["pending", "delivered", "failed"]
    last_attempt_at: datetime | None
    pod_id: str | None                     # handler runs: the pod of the last attempt
    message: str | None
```
