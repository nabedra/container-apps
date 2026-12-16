# 1.2.2: machine bounds, sleep and wake, private images

1.2.2 builds on [1.2.1](release-1.2.1.md) and keeps admin API v3, with incompatible changes: `image` may be an object, `/v3/registries` is gone and `capacity.needed` gains fields. It reads no state written by an earlier version: [start a new cluster](#a-new-cluster-is-required).

```python
from nabedra_container_apps import App, Autoscale, Cluster, Job, MachineScale, PrivateImage, Secret
from nabedra_container_apps.aws import IAM

ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com"
ecr = IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"))   # IAM() uses the machine's role

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=2, max=20),                                       # machines, cluster level
        Job("nca-machines", image=PrivateImage(f"{ECR}/nca-machines:1.0", credentials=ecr),
            on=["capacity.needed", "machine.idle"], infrastructure=True),
        App("web", image=PrivateImage(f"{ECR}/web:3", credentials=ecr), routes=["example.com"],
            scale=Autoscale(min=0, max=20)),                               # pods, app level
    )
```

Two machines stay warm with no pods on them. `web` sleeps at zero pods, and the first request to `example.com` starts one pod and is served by it.

## What is new

### Scaling at two levels

| | App level | Cluster level |
|---|---|---|
| Declared as | `App(scale=3)` or `App(scale=Autoscale(...))`, unchanged | `MachineScale(min=..., max=...)`, one per cluster |
| Counts | Pods of that app | Workers. Controllers are never counted. |
| Acts | The cluster starts and stops pods | Your infrastructure responder boots and terminates hosts, on `capacity.needed` and `machine.idle` |

A pod that fits nowhere stays pending, and pending pods produce `capacity.needed`, as before.

### `MachineScale`

- **Ceiling.** With `workers + joining >= max` the cluster emits no `capacity.needed`, not even a floor event. A pod pending for room reports `... ; the cluster is at its maximum of 20 machines`.
- **Floor.** While fewer than `min` workers stay (joined, reachable and active), counting machines that are booting, the cluster emits `capacity.needed` with `reason: "min"` and `needed`, at once and with no pending pod. `machine.idle` is never emitted for a machine the floor needs. An infrastructure key's `machines.drain()` raises `ConflictError` when it would leave fewer than `min` workers; an admin drain is still allowed.
- **Events.** `capacity.needed` gains `reason` (`"pending"` or `"min"`), `room` (machines that may still be added, `null` without a `MachineScale`) and `needed` (the missing count for `"min"`).
- **Required with a provisioner.** A deploy that leaves a responder for `capacity.needed` without a `MachineScale` is refused, and so is removing the `MachineScale` while that responder exists.
- `cluster.machine_scale.get()` and `nca machine-scale get` return `min`, `max`, `workers`, `joining` and `version`. `cluster.machine_scale.remove(if_version=None)` and `nca machine-scale remove [--if-version N]` remove it. The admin API is `GET` and `DELETE /v3/machine-scale`.
- The AWS handler reads `room` and `needed` from the event and keeps no bounds of its own.

A fixed fleet is `min == max`.

### Sleep at zero pods, wake on a request

`Autoscale(min=0)` is now accepted for an app with at least one route, as well as for an app with an external total rule.

- After `scale_down_cooldown` (default `5m`) with no request on any of the app's route domains, and none in progress, the last pod stops. `apps.status` says `sleeping: no request since <time>`.
- A request to an app at zero pods starts one pod and is held until the pod is ready, then served by it with its method, headers and body unchanged. Requests that arrive meanwhile wait for the same pod.
- If the pod is not ready within 30 seconds, the answer is `503` with `Retry-After: 5`. The pod keeps starting, so a retry succeeds.
- A stopped app, an app expired by `max_runtime` and an app with `scale=0` answer `503` and are never started by a request.
- How long a wake takes depends on the image and the machine. In testing on small machines with the image already present, a request from zero pods was answered after about 6 to 10 seconds, and an app with a 30 second cooldown reached zero pods 60 to 80 seconds after its last request.
- With a pod ready, requests take the 1.2.0 proxy path.
- CPU, memory and per-pod rules still scale between 1 and `max`, but no longer decide whether the last pod stops.
- Another app cannot `connects_to` a request-woken app: private traffic does not pass the ingress and cannot wake it.

### Private images

`image` on an `App` or a `Job` is a string or a `PrivateImage` that carries its own credentials.

```python
from nabedra_container_apps import App, Login, PrivateImage, Secret
from nabedra_container_apps.aws import IAM

App("api", image=PrivateImage("registry.example.com/acme/api:2",
                              credentials=Login(username="acme-bot", password=Secret("registry-password"))))
App("web", image=PrivateImage("123456789012.dkr.ecr.eu-west-1.amazonaws.com/web:3",
                              credentials=IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"),
                                              region="eu-west-1")))
App("jobs", image=PrivateImage("123456789012.dkr.ecr.eu-west-1.amazonaws.com/jobs:3", credentials=IAM()))
```

- `Login` works with any registry. `IAM` works with Amazon ECR: with keys, a controller obtains the 12-hour pull password and hands only that to the machine; `IAM()` has each machine use its own instance role, and the controller that takes a deploy uses its own role to resolve the tag.
- `password` and `secret_key` must be `Secret("name")`. A literal value is refused.
- Pulls use the secret's current value. Rotating a key is one `cluster.secrets.set()`, with no deploy and no pod restart.
- A deploy token may change the image reference but not its credentials.

See [admin API v3](api/v3.md#private-images) for the wire form and every error.

## Removed

| Removed | Use instead |
|---|---|
| `cluster.registries`, `RegistryInfo`, `nca registry`, `/v3/registries` | `PrivateImage(..., credentials=Login(...))` |
| `aws.infra(min_machines=, max_machines=)`, the AWS handler's `MIN_MACHINES` and `MAX_MACHINES` | `MachineScale` |
| 1.0.0 machine autoscaling: `MachineAutoscaling`, capacity requests, `on_expand` and `on_shrink`, the `/v1/autoscaling` routes, the events `capacity.required`, `capacity.requested`, `capacity.available` and `capacity.failed` | `MachineScale` with `capacity.needed` and `machine.idle` |

## Limits

- Nothing queues requests. A request is held only while its app wakes from zero pods, for at most 30 seconds. With pods running, every request goes to a pod at once: there is no per-pod request limit. A woken pod that fits on no machine stays pending, and the request gets the `503`. Keep `MachineScale(min=...)` above zero so a woken pod fits at once.
- The wait for a waking pod is fixed at 30 seconds.
- While the ingress daemon of a machine is stopped, requests through that machine still reach running pods but cannot wake an app at zero pods.
- Activity is counted per domain, not per path: two apps that share a domain keep each other awake.
- `MachineScale` bounds one pool of workers. It keeps no spare CPU or memory free (headroom) and has no separate pools with their own bounds.
- Pulls from ECR were verified against a stand-in ECR endpoint and metadata service, including an independent check of the request signature, not against AWS.
- Short-lived tokens of other registries (Azure, Google) are not refreshed for you: use `Login` with a long-lived token.

## A new cluster is required

1.2.2 reads no state written by an earlier version. There is no upgrade path from 1.2.1 or earlier, and none is planned: NCA has no users yet.

1. Back up anything you need from the old cluster's volumes with your own tooling.
2. Remove the old cluster: `sudo nca uninstall --purge` on every machine.
3. Install 1.2.2 on every machine, and the 1.2.2 CLI and Python package on your computers.
4. Create a new cluster with `nca init`, join the machines, set the secrets again and deploy your declarations.
