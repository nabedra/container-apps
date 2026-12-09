# Nabedra Container Apps Python SDK

`nabedra_container_apps` declares apps and administers a Nabedra Container Apps cluster from
Python 3.11 or later. It uses only the standard library. It talks to the cluster's admin API
(version 2) over HTTPS with one endpoint and one API key; it schedules nothing, runs no
containers and keeps no state file.

```sh
pip install nabedra-container-apps
```

## Connect

```python
import os
from nabedra_container_apps import Cluster

with Cluster("https://cluster.example.com", api_key=os.environ["NCA_API_KEY"]) as cluster:
    status = cluster.status()
    print(status.name, status.revision, status.machine_count)
```

- The endpoint is `https://host`, `https://host:port`, `host:port` or `host` (a bare host means
  port 7400; an `https://` URL without a port means 443). Plain HTTP is refused.
- The API key (`nca_v1....`, printed once by `nca init` or returned by `cluster.tokens.create()`)
  carries the cluster's CA certificate. The SDK trusts only that CA, verifies the host name or IP
  against the certificate and checks the cluster ID; there is no CA file and no unverified mode.
- The constructor does no I/O. The first call checks the API version and the cluster identity.
- `close()` (or the end of the `with` block) closes connections and streams. It never stops
  anything in the cluster, not even a rollout in progress. Calls after `close()` raise
  `TransportError`.
- Inside a handler pod, `Cluster.from_env()` reads `NCA_ENDPOINT` and `NCA_API_KEY`.

## Deploy an app

An `App` is one independently scalable workload. `PodSpec` is what runs in each of its pods.

```python
import os
from nabedra_container_apps import App, Autoscale, Cluster, Metric, PodSpec, Route

app = App(
    "weather-api",
    pod_spec=PodSpec(
        image="ghcr.io/acme/weather:1.0.0",
        cpu=0.5,
        memory="512Mi",
        health="/health",
    ),
    scale=Autoscale(min=1, max=100, rules=[Metric.cpu(target=70), Metric.memory(target=80)]),
    routes=[Route("weather.example.com")],
    labels={"team": "weather"},
)

with Cluster("https://cluster.example.com", api_key=os.environ["NCA_API_KEY"]) as cluster:
    deployment = cluster.apps.deploy(app)
    print(deployment.id, deployment.action, [change.resource_id for change in deployment.changes])
    deployment.wait_ready(timeout="5m")
```

- `deploy()` is an upsert: it creates or updates the app and never deletes anything else.
  Deploying an identical declaration is a no-op (`deployment.action == "unchanged"`, no new
  revision, no rollout).
- The daemon pins each image tag to a digest at the first deploy; redeploying the same string
  reuses it. `deploy(app, refresh_images=True)` re-resolves tags. `cluster.images.resolve(image)`
  shows the digest a tag resolves to.
- `deploy()` returns once the declaration is committed. `wait_ready()` polls the deployment
  once a second and returns its `DeploymentStatus` when every pod of the new generation is
  ready. It raises `DeploymentFailedError` (the rollout failed: pods not healthy within
  10 minutes or crash-looping; the old pods keep serving), `SupersededError` (a newer deploy
  replaced it, or the app was removed), `DeploymentStoppedError` (the app is stopped) or
  `TimeoutError`. `deployment.status()` reads the state once.
- `to_dict()` gives the JSON the API and `nca app deploy -f app.json` take, and
  `App.from_dict()` reads it back.

### Several apps, removal and compare-and-set

```python
api = App("api", pod_spec=PodSpec(image="ghcr.io/acme/api:1.4.2"), scale=3)
worker = App("worker", pod_spec=PodSpec(image="ghcr.io/acme/worker:1.4.2", cpu=1, memory="1Gi"))

revision = cluster.status().revision
deployment = cluster.deploy(api, worker, expected_revision=revision)  # one atomic commit
deployment.wait_ready()

cluster.apps.remove("old-worker")          # explicit; idempotent for a missing app
```

`cluster.deploy(*apps)` commits every app passed or none of them. Passing the same app ID twice
raises `ValidationError` at `apps[i].id`. With `expected_revision`, the call fails with
`ConflictError` if the cluster revision changed since you read it, and nothing is applied.
Connections, crons, webhooks and the price sheet are deployed through their own collections.

### Operate an app

```python
print(cluster.apps.status("api"))               # AppStatus: generation, ready/desired pods, state
for pod in cluster.apps.pods("api"):
    print(pod.id, pod.machine_id, pod.status, pod.image)

with cluster.apps.logs("api", tail=100) as logs:  # follow=True keeps the stream open
    for line in logs:
        print(line.timestamp, line.pod_id, line.message)

cluster.apps.stop("api")                         # pods stop; declaration and data stay
cluster.apps.start("api")
cluster.apps.restart("api").wait_ready()         # new generation, same revision

history = cluster.apps.history("api", limit=5)   # newest first
cluster.apps.rollback("api", history[1].id).wait_ready()
```

`stop()` is operational state: deploying the same declaration again does not start a stopped
app. A fixed pod count changes only by deploying a new `scale`.

## Secrets and private registries

```python
from nabedra_container_apps import Secret

cluster.secrets.set("db-password", os.environ["DB_PASSWORD"])   # returns SecretInfo, never the value
api = App(
    "api",
    pod_spec=PodSpec(image="ghcr.io/acme/api:1.4.2", env={"DB_PASSWORD": Secret("db-password")}),
)
cluster.apps.deploy(api)

cluster.registries.set("ghcr.io", username="acme-bot", password=os.environ["GHCR_TOKEN"])
print(cluster.registries.test("ghcr.io").ok)
```

Secret values and registry passwords are write-only: no call returns them, and they never appear
in an error message, a deployment diff or a `repr`. Setting the same value again is a no-op;
`secrets.rotate()` always writes a new version.

## Connections

Traffic between apps is denied unless a connection allows it. `<app-id>.internal` resolves to
an app's ready pods.

```python
from nabedra_container_apps import Connection

cluster.connections.deploy(Connection("web", "api"))     # id "web->api/tcp"
cluster.connections.deploy(Connection("api", "db"))      # api may reach db.internal on db's port
print([connection.id for connection in cluster.connections.list(app_id="db")])
cluster.connections.remove("web->api/tcp")
```

## Crons and runs

A `Cron` runs a pod on a schedule (`"5m"` or `"0 3 * * *"`) or, with `schedule=None`, only when
triggered.

```python
from nabedra_container_apps import Cron

cluster.crons.deploy(Cron(
    "nightly-report",
    pod_spec=PodSpec(image="ghcr.io/acme/report:2.1", command=["python", "report.py"]),
    schedule="0 3 * * *",
    timezone="Europe/Madrid",
    retries=2,
))
cluster.crons.deploy(Cron("migrate", pod_spec=PodSpec(image="ghcr.io/acme/api:1.4.2", command=["/app/migrate"])))

run = cluster.crons.runs.trigger("migrate")
run = cluster.crons.runs.wait(run.id, timeout="10m")
print(run.state, run.exit_code)
with cluster.crons.runs.logs(run.id) as logs:
    for line in logs:
        print(line.message)
```

`crons.pause()` / `resume()` stop and restart scheduling; occurrences missed while the scheduler
was down are skipped, not replayed. `crons.runs.list(state="running")` lists active runs.

## Machines, tokens and handlers

Machines are not declared. A host joins with an invite token and measures its own resources.

```python
token = cluster.machines.invite(labels={"capacity_type": "spot"}, max_uses=2)
user_data = token.bootstrap        # shell script that installs nca and joins; pass it as user-data

for machine in cluster.machines.list(status="active"):
    print(machine.id, machine.zone, machine.instance_type, machine.resources.available.cpu)

cluster.machines.drain("00000000000000a2", timeout="10m")   # completes, or raises and is undone
cluster.machines.remove("00000000000000a2")

read_key = cluster.tokens.create(scope="read", expires_in="24h")
print(read_key.value)              # shown once; repr(read_key) hides it
```

`tokens.create()` and `machines.invite()` create the token inactive, receive its value and then
confirm it in a second request, so calling them again after a `TransportError` is safe and a
token whose value never reached you is never usable.

A handler is a small pod the daemon starts for each matching cluster event, for example to add
machines on `capacity.needed`:

```python
from nabedra_container_apps import Handler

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

```python
# infra.py, the handler image's command
from nabedra_container_apps import Cluster, Event

event = Event.from_env()          # NCA_EVENT
cluster = Cluster.from_env()      # NCA_ENDPOINT and NCA_API_KEY, a key valid for this run only

if event.type == "capacity.needed" and event.data["joining"] == 0:
    token = cluster.machines.invite(max_uses=1)
    ...                           # boot an instance with token.bootstrap as user-data
elif event.type == "machine.idle":
    cluster.machines.drain(event.data["machine_id"])
    ...                           # terminate the instance
    cluster.machines.remove(event.data["machine_id"])
```

A volume handler answers volume events with `cluster.volumes.ready()`, `detached()`,
`resized()`, `deleted()` or `failed()`; `cluster.volumes.status(app_id, name)` shows each slot.

## Events

```python
with cluster.watch(events=["app.*", "capacity.needed"]) as watch:
    for event in watch:            # also `async for`
        print(event.id, event.type, event.data)
```

A watch resumes from the last event it delivered after a connection break; deliveries are at
least once, so deduplicate by `event.id`. A cursor older than the retained log raises
`CursorExpiredError`. Webhooks push the same events to an HTTPS URL; a receiver checks them with
`nabedra_container_apps.webhook.verify(body, headers, secret=...)`, which returns the `Event` or
raises `AuthenticationError`.

## Usage and costs

```python
from datetime import date
from nabedra_container_apps import Price, PriceSheet

cluster.prices.deploy(PriceSheet(rules=[
    Price(match={"capacity_type": "spot"}, cpu_core_hour="0.012", memory_gib_hour="0.0016"),
    Price(cpu_core_hour="0.040", memory_gib_hour="0.0050", disk_gib_month="0.10"),
]))
for row in cluster.usage.costs(date(2026, 12, 1), date(2026, 12, 9), group_by=["label:team"]):
    print(row.group, row.total, row.currency)
```

## Errors and retries

Every error is a `ContainerAppsError` with `code`, `message`, `path` (the field of an invalid
declaration, such as `pod_spec.memory`) and `request_id`.

| Exception | When |
|---|---|
| `ValidationError` | Invalid arguments or declaration, checked locally or by the daemon |
| `AuthenticationError` | Invalid, revoked or expired key, or an endpoint of another cluster |
| `ForbiddenError` | The key's scope does not allow the call |
| `NotFoundError` | The resource does not exist |
| `ConflictError` | Stale `expected_revision`, a reference that prevents removal, an unsafe drain |
| `UnavailableError` | No quorum, a feature this cluster does not ship, or an incompatible API version; nothing was applied |
| `TransportError` | Network or TLS failure, or a closed client; a repeatable write may have applied and is safe to call again |
| `UnknownOutcomeError` | A non-repeatable write may or may not have applied; check before repeating it |
| `TimeoutError` | `wait_ready()`, `crons.runs.wait()` or `machines.drain()` ran out of time (not the builtin) |
| `DeploymentFailedError`, `SupersededError`, `DeploymentStoppedError` | `wait_ready()` outcomes |
| `CursorExpiredError` | A watch cursor older than the retained events |

Every write carries an idempotency key. When an answer is lost the SDK retries the same request
with the same key (at most 5 attempts) and the daemon returns the original result instead of
applying it twice. Most writes end in the same state however often they apply, so they raise
`TransportError` when the retries run out. Four create something new each time:
`crons.runs.trigger()`, `secrets.rotate()`, `apps.rollback()` and `apps.restart()`. They raise
`UnknownOutcomeError` instead; check `crons.runs.list()`, `secrets.get().version`,
`apps.history()` or `apps.status().generation` before calling again.

## Reference

| Attribute | Methods |
|---|---|
| `cluster` | `status()`, `resources()`, `metrics()`, `deploy(*apps)`, `watch()`, `close()`, `Cluster.from_env()` |
| `cluster.apps` | `list`, `get`, `deploy`, `remove`, `start`, `stop`, `restart`, `status`, `metrics`, `pods`, `deliveries`, `logs`, `history`, `rollback`, `metrics_push` |
| `cluster.machines` | `list`, `get`, `status`, `resources`, `metrics`, `pods`, `invite`, `label`, `drain`, `remove` |
| `cluster.secrets` | `list`, `get`, `set`, `rotate`, `remove` |
| `cluster.registries` | `set`, `list`, `get`, `remove`, `test` |
| `cluster.images` | `resolve` |
| `cluster.connections` | `list`, `get`, `deploy`, `remove` |
| `cluster.volumes` | `list`, `get`, `status`, `ready`, `detached`, `resized`, `deleted`, `failed` |
| `cluster.crons` | `list`, `get`, `deploy`, `remove`, `pause`, `resume` |
| `cluster.crons.runs` | `trigger`, `list`, `get`, `cancel`, `wait`, `logs` |
| `cluster.tokens` | `create`, `list`, `revoke` |
| `cluster.usage` | `query`, `costs` |
| `cluster.prices` | `get`, `deploy`, `remove` |
| `cluster.webhooks` | `list`, `get`, `deploy`, `remove`, `test`, `deliveries` |

The full interface is specified in [`plans/1.1.0/cluster.md`](../../plans/1.1.0/cluster.md) and
the wire contract in [`docs/api/v2.md`](../../docs/api/v2.md).
