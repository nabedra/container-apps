# Handlers

Part of [app](../app.md).

A handler runs a small pod you specify whenever an event happens. It works like a [cron](../crons.md) triggered by an event instead of a schedule: the daemon starts the pod with the event in its environment, the pod does its work and exits. This is how machine autoscaling ([machine autoscaling](../machines/autoscaling.md)) and volume provisioning ([volumes](volumes.md#provisioning)) are wired up: no public endpoint, no Lambda, no keys or signing secrets to manage.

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

The image's program reads the event and gets a ready client:

```python
# infra.py, the image's command
from nabedra_container_apps import Cluster, Event

event = Event.from_env()
cluster = Cluster.from_env()

if event.type == "capacity.needed":
    ...  # boot instances, cluster.machines.invite(...)
elif event.type == "machine.idle":
    ...  # cluster.machines.drain(...), terminate, cluster.machines.remove(...)
elif event.type.startswith("volume."):
    ...  # create/attach/detach the disk, cluster.volumes.ready(...)
```

```dockerfile
FROM python:3.12-slim
RUN pip install nabedra-container-apps boto3
COPY infra.py /app/
CMD ["python", "/app/infra.py"]
```

## `Handler`

```python
Handler(
    event: str,                              # event type, or "prefix.*" for every type with that prefix
    *,
    pod_spec: PodSpec,                       # the pod started for each event: your image and command, cpu, memory, env
    timeout: Duration = "5m",                # optional; a run still going after this is killed and counts as failed
)
```

- **The pod** is entirely yours: any image, any language, its own command. It succeeds by exiting 0. `port`, `health` and `metrics_port` are ignored, as for crons: a handler run serves no traffic.
- **What the pod gets.** `NCA_EVENT` holds the event as JSON (the same body a webhook receives), and `NCA_ENDPOINT` and `NCA_API_KEY` give it access to the cluster. In Python, `Event.from_env()` and `Cluster.from_env()` read them; other languages read the variables directly.
- **Nothing large is sent.** The declaration is the event and the `PodSpec`. Code and dependencies travel in the image, pulled from your registry. The daemon pulls a handler's image onto every controller when the app is deployed, so the first event doesn't wait for a pull.
- **Matching.** An exact event type wins over a `prefix.*` pattern. Two handlers for the same type or pattern in one app are rejected. Events with no matching handler start nothing.
- **Outcome.** Exit 0 marks the event handled. A non-zero exit, a crash or passing `timeout` fails it, and the daemon starts a new run with the same event (same `Event.id`) after a backoff. Runs are at-least-once: deduplicate by `Event.id` or use it as a cloud idempotency token.

## Handlers on an app

`handlers` can go on any app. Handler runs belong to the app: they are stopped with it, removed with it, carry its labels and are charged to it. Changing a handler never restarts the app's own pods.

An app can also consist of handlers only: `App("infra", handlers=[...])` with no `pod_spec`. Such an app takes no `scale`, `routes` or `volumes`.

While a run is going, `apps.pods(app_id)` lists its pod with `Pod.kind == "handler"`. `apps.deliveries(app_id)` lists every run with its event, outcome and `pod_id`, so `apps.logs(app_id, pod_id=...)` shows a run's output.

## How runs are scheduled

| Concern | Rule |
|---|---|
| Order | An app's handler runs go one at a time, in commit order: the next event starts only after the previous run finished or gave up. Two `capacity.needed` events never race. |
| Room to run | Runs go only on controllers. The largest `cpu` and `memory` among an app's handlers are reserved on **every** controller, like the system reservation, so other pods can never take that room. A run can always start, even when the cluster is full, on any surviving controller. A handler that doesn't fit in the room every controller has left is rejected at deploy. |
| Never on a machine it removes | Controllers are never reported as `machine.idle` and never drained or removed through autoscaling, so a handler never removes the host it runs on. |
| No waiting on itself | A `PodSpec` has no volumes, so a handler never needs the volume events it handles. Handler pods receive no traffic and are not part of `<app>.internal`. |
| Cluster access | Each run gets its own API key, valid only until the run ends. It is `infrastructure`-scoped when the handler's event is `capacity.*`, `machine.*` or `volume.*`, and `read`-scoped otherwise; never `admin`. The app's own pods get no key. |
| Cloud credentials | The daemon holds none. Handler pods, and only handler pods, can reach the cloud metadata address (`169.254.169.254`), so handlers can use the controllers' instance profile (on EC2, set the IMDSv2 hop limit to 2). Other pods are blocked from it. Static keys can be passed as `Secret`s in `pod_spec.env` instead. |
| Retries | A failed event is retried with exponential backoff from 1 s up to 5 minutes, for as long as it still applies: until its shortage episode ends for `capacity.needed`, the machine is busy again for `machine.idle`, and the volume is answered or removed for `volume.*`. |
| Startup cost | One container start per event (about a second with the image already on the controller). Infrastructure events are rare, so nothing stays running between them. |
| Quorum loss | No events are emitted without a quorum, so there is nothing for a handler to miss. |

## Handlers and webhooks

Handlers and [webhooks](../webhooks.md) are two ways to receive the same events: the same types, payloads and `Event.id`s. A handler runs your pod inside the cluster; a webhook posts to an HTTPS URL outside it (Slack, an existing service, a Lambda). `cluster.watch()` pulls the same events as a stream.

## Ready-made AWS handler

The image `ghcr.io/nabedra/nca-aws-handler` implements the EC2, EBS and EFS handling from the [machine autoscaling](../machines/autoscaling.md#example-aws-ec2-handler) and [volumes](volumes.md#example-ebs-and-efs-handler) examples, configured through `env` (`MIN_MACHINES`, `MAX_MACHINES`, `INSTANCE_TYPES`, `SUBNETS`, `LAUNCH_TEMPLATE`, `EFS`):

```python
aws = PodSpec(image="ghcr.io/nabedra/nca-aws-handler:1.1.0", env={"MAX_MACHINES": "20"})

App(
    "infra",
    handlers=[
        Handler("capacity.needed", pod_spec=aws),
        Handler("machine.idle", pod_spec=aws),
        Handler("volume.*", pod_spec=aws),
    ],
)
```
