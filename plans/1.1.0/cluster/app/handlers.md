# Handlers

Part of [app](../app.md).

An app can handle cluster events with plain Python functions. Each `Handler` names an event, the function to call, and the small pod that runs it. The daemon runs those pods for you and calls the function when its event happens. This is how machine autoscaling ([machine autoscaling](../machines/autoscaling.md)) and volume provisioning ([volumes](volumes.md#provisioning)) are wired up: no public endpoint, no Lambda, no keys or signing secrets to manage.

```python
# infra.py, inside the image ghcr.io/acme/infra:1.0
def add_capacity(event, cluster): ...
def remove_machine(event, cluster): ...
def handle_volume(event, cluster): ...
```

```dockerfile
FROM python:3.12-slim
RUN pip install nabedra-container-apps boto3
COPY infra.py /app/
WORKDIR /app
```

```python
# deploy.py
from nabedra_container_apps import App, Handler, PodSpec
from infra import add_capacity, remove_machine, handle_volume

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

## `Handler`

```python
Handler(
    event: str,                              # event type, or "prefix.*" for every type with that prefix
    function: Callable[[Event, Cluster], None] | str, # module-level function, or its import path "module:function"
    *,
    pod_spec: PodSpec,                       # the small pod that runs the function: your image, cpu, memory, env
    timeout: Duration = "5m",                # optional; a call running longer counts as failed and is redelivered
)
```

- **The function** takes the `Event` and a `Cluster` that is already connected, and returns nothing. It never builds a `Cluster` and never sees an endpoint or key.
- **The pod** is yours to specify. `pod_spec.image` must contain the function's module, Python 3.11+ and this SDK; `cpu`, `memory` and `env` (including `Secret`s) apply as for any pod. `command` and `health` are not allowed: the daemon runs the SDK's handler runtime in the image instead (see [how it works](#how-it-works)).
- **Nothing large is sent.** The function is declared by its import path: `Handler("machine.idle", remove_machine, pod_spec=infra)` serializes as `{"event": "machine.idle", "function": "infra:remove_machine", "pod_spec": {...}}`. Code and dependencies travel in the image, pulled from your registry and cached by layer like any image. Pass the string form to refer to a function that isn't importable where you deploy from (e.g. `"nca_aws:add_capacity"` in a ready-made image).
- **Which functions work.** Module-level functions in an importable module. Lambdas, nested functions, methods and functions defined in a script run as `__main__` raise `ValidationError` at declaration, with a message saying to move the function into a module.
- **Sharing pods.** Handlers of one app whose `pod_spec`s are equal run in the same pods, so declaring three handlers with one `PodSpec` starts one set of pods, not three. Different `pod_spec`s get separate pods.
- **Matching.** An exact event type wins over a `prefix.*` pattern. Two handlers for the same type or pattern in one app are rejected. Events with no matching handler are not delivered to the app.
- **Outcome.** A function that returns marks the delivery done. One that raises, or runs past `timeout`, fails the delivery and the daemon redelivers the same event (same `Event.id`). Deliveries are at-least-once: deduplicate by `Event.id` or use it as a cloud idempotency token.

No decorator is needed: `Handler` is the only declaration.

## Handlers on an app

`handlers` can go on any app. Its handler pods run beside the app's own pods, belong to the app (removed, stopped, labelled and charged with it) and are rolled out on their own: changing a handler restarts only its handler pods, never the app's pods.

An app can also consist of handlers only: `App("infra", handlers=[...])` with no `pod_spec` runs no app pods. Such an app takes no `scale`, `routes` or `volumes`.

`apps.pods(app_id)` lists handler pods too, with `Pod.kind == "handler"`. `apps.deliveries(app_id)` lists the app's delivery attempts, with the same `Delivery` records as `webhooks.deliveries()`.

## How it works

1. The daemon starts handler pods from `pod_spec.image`, but runs `python -m nabedra_container_apps.handlers` instead of the image's command. It passes the pod its handler table (event → `module:function`), the cluster endpoint, a signing key and an API key in a file that it rewrites when it rotates the key.
2. The runtime imports every function in the table. A missing module or function fails the pod's health check, and the rollout reports `failed` with the import error. It then builds one `Cluster` from the endpoint and key file and listens on `$PORT`.
3. When a matching event is committed, the daemon's delivery machinery (the one webhooks use) sends the signed event to one ready handler pod over the internal network.
4. The runtime checks the signature, picks the function and calls `function(event, cluster)`. It answers success when the function returns and failure when it raises.
5. The daemon records the attempt in `apps.deliveries()` and, on failure, delivers the same event again later.

| Concern | Rule |
|---|---|
| Room to run | Handler pods run only on controllers. Their `cpu` and `memory` are reserved on **every** controller, like the system reservation, so other pods can never take that room. A handler pod can always start, even when the cluster is full, and can restart on any surviving controller. A handler that doesn't fit in the room every controller has left is rejected at deploy. |
| Never on a machine it removes | Controllers are never reported as `machine.idle` and never drained or removed through autoscaling, so a handler never removes the host it runs on. |
| Availability | Each distinct `pod_spec` runs one pod per controller, up to 2, on different controllers. Each delivery goes to one ready pod. |
| No waiting on itself | A `PodSpec` has no volumes, so a handler never needs the volume events it handles. Handler pods receive no traffic except deliveries and are not part of `<app>.internal`. |
| Cluster access | The daemon gives each handler pod a short-lived API key that it rotates without restarting the pod. The key is `infrastructure`-scoped when the pod's handlers cover `capacity.*`, `machine.*` or `volume.*` events and `read`-scoped otherwise; never `admin`. |
| Cloud credentials | The daemon holds none. Handler pods, and only handler pods, can reach the cloud metadata address (`169.254.169.254`), so handlers can use the controllers' instance profile (on EC2, set the IMDSv2 hop limit to 2). Other pods are blocked from it. Static keys can be passed as `Secret`s in `pod_spec.env` instead. |
| Updates | Images are pinned like any app's; a changed handler rolls its pods out with surge, then retire. |
| Quorum loss | No events are emitted without a quorum, so there is nothing for a handler to miss. |

## Handlers and webhooks

Handlers and [webhooks](../webhooks.md) are two ways to receive the same events: the same types, payloads, `Event.id`s and retry rules. A handler runs your function inside the cluster; a webhook posts to an HTTPS URL outside it (Slack, an existing service, a Lambda). `cluster.watch()` pulls the same events as a stream.

## Ready-made AWS handlers

The image `ghcr.io/nabedra/nca-aws-handler` contains the module `nca_aws`, which implements the EC2, EBS and EFS handling from the [machine autoscaling](../machines/autoscaling.md#example-aws-ec2-handler) and [volumes](volumes.md#example-ebs-and-efs-handler) examples, configured through `env` (`MIN_MACHINES`, `MAX_MACHINES`, `INSTANCE_TYPES`, `SUBNETS`, `LAUNCH_TEMPLATE`, `EFS`):

```python
aws = PodSpec(image="ghcr.io/nabedra/nca-aws-handler:1.1.0", env={"MAX_MACHINES": "20"})

App(
    "infra",
    handlers=[
        Handler("capacity.needed", "nca_aws:add_capacity", pod_spec=aws),
        Handler("machine.idle", "nca_aws:remove_machine", pod_spec=aws),
        Handler("volume.*", "nca_aws:handle_volume", pod_spec=aws),
    ],
)
```
