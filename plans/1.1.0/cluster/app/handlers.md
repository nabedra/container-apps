# Handlers

Part of [app](../app.md).

An app can handle cluster events with plain Python functions. You list them in the `App` declaration; the daemon runs the app's pods for you and calls each function when its event happens. This is how machine autoscaling ([machine autoscaling](../machines/autoscaling.md)) and volume provisioning ([volumes](volumes.md#provisioning)) are wired up: no public endpoint, no Lambda, no keys or signing secrets to manage.

```python
# infra.py, inside the image ghcr.io/acme/infra:1.0
def add_capacity(event, cluster): ...
def remove_machine(event, cluster): ...
def handle_volume(event, cluster): ...
```

```python
# deploy.py
from nabedra_container_apps import App, Handler, PodSpec
from infra import add_capacity, remove_machine, handle_volume

cluster.deploy(App(
    "infra",
    pod_spec=PodSpec(image="ghcr.io/acme/infra:1.0", cpu=0.1, memory="128Mi"),
    handlers=[
        Handler("capacity.needed", add_capacity),
        Handler("machine.idle", remove_machine),
        Handler("volume.*", handle_volume),
    ],
))
```

## `Handler`

```python
Handler(
    event: str,                              # event type, or "prefix.*" for every type with that prefix
    function: Callable[[Event, Cluster], None] | str, # module-level function, or its import path "module:function"
    *,
    timeout: Duration = "5m",                # optional; a call running longer counts as failed and is redelivered
)
```

- **The function** takes the `Event` and a `Cluster` that is already connected, and returns nothing. It never builds a `Cluster` and never sees an endpoint or key.
- **How it gets to the pod.** No code is sent to the cluster. A function is declared by its import path: `Handler("machine.idle", remove_machine)` serializes as `{"event": "machine.idle", "function": "infra:remove_machine"}`. The app's image must contain that module, Python 3.11+ and this SDK; it is built like any other image. Pass the string form to refer to a function that isn't importable where you deploy from (e.g. `"nca_aws:add_capacity"` from a ready-made image).
- **Which functions work.** Module-level functions in an importable module. Lambdas, nested functions, methods and functions defined in a script run as `__main__` raise `ValidationError` at declaration, with a message saying to move the function into a module.
- **Matching.** An exact event type wins over a `prefix.*` pattern. Two handlers for the same type or pattern in one app are rejected. Events with no matching handler are not delivered to the app.
- **Outcome.** A function that returns marks the delivery done. One that raises, or runs past `timeout`, fails the delivery and the daemon redelivers the same event (same `Event.id`). Deliveries are at-least-once: deduplicate by `Event.id` or use it as a cloud idempotency token.

No decorator is needed: `Handler` is the only declaration.

## Handler apps

An app with `handlers` is a handler app. The daemon runs it differently from other apps:

| Concern | Rule |
|---|---|
| Process | The daemon starts the SDK's handler runtime in the image (`python -m nabedra_container_apps.handlers`) instead of the image's command. It imports every function at start; a missing module or function fails the pod's health check and the rollout reports `failed` with the import error. It listens on `$PORT`, verifies each delivery and answers health checks. `PodSpec.command` and `health` are not allowed. |
| Room to run | Handler pods run only on controllers. Their `cpu` and `memory` are reserved on **every** controller, like the system reservation, so other pods can never take that room. A handler pod can always start, even when the cluster is full, and can restart on any surviving controller. A handler app that doesn't fit in the room every controller has left is rejected at deploy. |
| Never on a machine it removes | Controllers are never reported as `machine.idle` and never drained or removed through autoscaling, so a handler never removes the host it runs on. |
| Availability | One pod per controller, up to 2, on different controllers. `scale` is not allowed. Each delivery goes to one ready pod. |
| No waiting on itself | `volumes` and `routes` are not allowed, so a handler never needs the volume events it handles and is never reachable from outside. |
| Cluster access | The daemon injects the endpoint, a signing key and a short-lived API key that it rotates itself. The key is `infrastructure`-scoped when the app handles `capacity.*`, `machine.*` or `volume.*` events and `read`-scoped otherwise; never `admin`. |
| Cloud credentials | The daemon holds none. Handler pods, and only handler pods, can reach the cloud metadata address (`169.254.169.254`), so handlers can use the controllers' instance profile (on EC2, set the IMDSv2 hop limit to 2). Other pods are blocked from it. Static keys can be passed as `Secret`s in `env` instead. |
| Updates | Deployed, pinned, rolled out (surge, then retire), stopped and removed like any app. Changing `handlers` rolls the pods out. |
| Quorum loss | No events are emitted without a quorum, so there is nothing for a handler to miss. |

`apps.deliveries(app_id)` lists the app's delivery attempts, with the same `Delivery` records as `webhooks.deliveries()`.

## Handlers and webhooks

Handlers and [webhooks](../webhooks.md) are two ways to receive the same events: the same types, payloads, `Event.id`s and retry rules. A handler runs your function inside the cluster; a webhook posts to an HTTPS URL outside it (Slack, an existing service, a Lambda). `cluster.watch()` pulls the same events as a stream.

## Ready-made AWS handlers

The image `ghcr.io/nabedra/nca-aws-handler` contains the module `nca_aws`, which implements the EC2, EBS and EFS handling from the [machine autoscaling](../machines/autoscaling.md#example-aws-ec2-handler) and [volumes](volumes.md#example-ebs-and-efs-handler) examples, configured through `env` (`MIN_MACHINES`, `MAX_MACHINES`, `INSTANCE_TYPES`, `SUBNETS`, `LAUNCH_TEMPLATE`, `EFS`):

```python
App(
    "infra",
    pod_spec=PodSpec(image="ghcr.io/nabedra/nca-aws-handler:1.1.0", env={"MAX_MACHINES": "20"}),
    handlers=[
        Handler("capacity.needed", "nca_aws:add_capacity"),
        Handler("machine.idle", "nca_aws:remove_machine"),
        Handler("volume.*", "nca_aws:handle_volume"),
    ],
)
```
