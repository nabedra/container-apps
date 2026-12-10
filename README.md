# Nabedra Container Apps

Nabedra Container Apps runs containers on your own Linux machines. You declare apps (an image,
how many pods, a domain, volumes, secrets) and the machines decide where each pod runs, start
it, keep it healthy and route traffic to it. It is for teams that want one program per machine
instead of a separate control plane, and want to describe their infrastructure in Python.

It comes in two parts:

- **`nca`**: one binary, installed on every machine. It is the daemon (membership, replicated
  state, scheduling, Docker containers, a WireGuard network between machines, routes through
  Caddy, events) and the command line.
- **`nabedra_container_apps`**: a Python SDK (Python 3.11 or later, standard library only) that
  declares apps and administers a cluster from any computer. It runs nothing itself and keeps no
  state file.

Both are clients of the same admin API (version 2): JSON over HTTPS, with one endpoint and one
API key.

## Quickstart

This takes two Linux machines, `10.0.1.10` and `10.0.1.11` (replace them with yours), and a
computer with Python 3.11. Check [Requirements](#requirements-and-limits) first.

### 1. Install `nca` on both machines

Download the binary for the machine's architecture (`nca-linux-amd64` or `nca-linux-arm64`)
from the GitHub release, check it and install it:

```sh
curl -fLO https://github.com/nabedra/container-apps/releases/download/v1.1.0/nca-linux-amd64
curl -fLO https://github.com/nabedra/container-apps/releases/download/v1.1.0/SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS
sudo install -m 0755 nca-linux-amd64 /usr/local/bin/nca
sudo nca install
```

`nca install` writes the systemd unit and starts the daemon, not yet part of any cluster.
With Rust 1.94.1 or later you can build it instead: `cargo install nabedra-container-apps --locked`.

### 2. Create the cluster on the first machine

```sh
sudo nca init --name demo --advertise 10.0.1.10:7400
```

```text
initialised cluster 3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10
machine         00000000000000a1
ca fingerprint  ...
api key         nca_v1.eyJ2ZXJzaW9uIjox...
```

The API key is printed once: store it now. It carries the cluster's CA certificate, so it is
the only thing a client needs besides the address. `nca init` also saves it as the current CLI
context of `root` on this machine, so the `sudo nca ...` commands below work there. The first
machine is a controller and serves the cluster's routes (ingress).

### 3. Join the second machine

On the first machine, issue a join token (one use, valid 15 minutes):

```sh
sudo nca machine invite > join-token
```

Copy `join-token` to the second machine and join:

```sh
sudo nca join --peer 10.0.1.10:7400 --token-stdin < join-token
rm join-token
```

Back on the first machine, `sudo nca machines` lists both machines as `active`. Each one
measured its own CPU, memory and disk when it joined.

### 4. Deploy an app from Python

On your computer:

```sh
pip install nabedra-container-apps
export NCA_API_KEY='nca_v1....'          # the key from step 2
```

```python
import os
from nabedra_container_apps import App, Cluster, PodSpec, Route

web = App(
    "web",
    pod_spec=PodSpec(image="nginx:stable-alpine", port=80, health="/"),
    scale=2,
    routes=[Route("web.example.test", https=False)],
)

with Cluster("10.0.1.10:7400", api_key=os.environ["NCA_API_KEY"]) as cluster:
    deployment = cluster.apps.deploy(web)
    print(deployment.action, deployment.revision)   # created 1
    deployment.wait_ready(timeout="5m")
```

`deploy()` returns once the cluster has committed the declaration; `wait_ready()` waits until
both pods pass their health check. Your computer must reach `10.0.1.10` on TCP 7400.

### 5. Or deploy the same app from a JSON file

A `-f` file holds the JSON that `App.to_dict()` writes; fields you leave out take their
defaults. Save this as `web.json` on the first machine:

```json
{
  "id": "web",
  "pod_spec": {"image": "nginx:stable-alpine", "port": 80, "health": "/"},
  "scale": 2,
  "routes": [{"domain": "web.example.test", "path": "/", "https": false}]
}
```

```sh
sudo nca app deploy -f web.json --wait 5m
```

The declaration is the same as the Python one, so if you already ran step 4 the deploy reports
`unchanged`: nothing new is committed and nothing restarts.

### 6. See it running and reach the route

```sh
sudo nca app status web     # desired, ready and pending pods, state
sudo nca app pods web       # each pod, its machine and status
curl -H 'Host: web.example.test' http://10.0.1.10/
```

`curl` returns the nginx welcome page through the first machine's ingress. For a real domain,
point its DNS at an ingress machine and leave `https` at its default (`True`) to get a
certificate automatically.

### 7. Scale it

The pod count is part of the declaration: deploy again with a new `scale`.

```python
web = App(
    "web",
    pod_spec=PodSpec(image="nginx:stable-alpine", port=80, health="/"),
    scale=3,
    routes=[Route("web.example.test", https=False)],
)
cluster.apps.deploy(web).wait_ready()
```

With the CLI, change `"scale": 2` to `3` in `web.json` and run `sudo nca app deploy -f web.json`.
Scaling starts or stops pods; it does not restart the others.

### 8. Give it a secret

Secret values are read from stdin and never returned by any command:

```sh
printf '%s' 'hello from a secret' | sudo nca secret set greeting --value-stdin
```

Reference the secret by name in the pod's environment:

```python
from nabedra_container_apps import Secret

web = App(
    "web",
    pod_spec=PodSpec(
        image="nginx:stable-alpine",
        port=80,
        health="/",
        env={"GREETING": Secret("greeting")},
    ),
    scale=3,
    routes=[Route("web.example.test", https=False)],
)
cluster.apps.deploy(web).wait_ready()
```

In JSON the reference is `"env": {"GREETING": {"secret": "greeting"}}`. Changing the
environment rolls the pods out one at a time: a new pod starts and becomes ready before an old
one is retired.

### 9. Read the logs

```sh
sudo nca app logs web --tail 20
sudo nca app logs web --follow
```

From Python: `for line in cluster.apps.logs("web", tail=20): print(line.pod_id, line.message)`.

To remove the app: `sudo nca app remove web`.

## Concepts

### Machines and roles

Machines are not declared. A host joins with a token, measures its CPU, memory, disk and
architecture, and the cluster tracks what is allocatable, allocated and available on it.
**Controllers** hold the replicated cluster state and vote on changes; join three so the
cluster keeps accepting changes when one fails. **Workers** only run pods. A worker token can
never make a controller.

```sh
sudo nca machine invite --role controller            # token for a controller
sudo nca machine invite --label capacity_type=spot   # worker token; the host gets this label
sudo nca join --peer 10.0.1.10:7400 --token-stdin --reserve-memory 1Gi < join-token
```

Each machine keeps a system reservation (by default 0.25 cores, 512Mi plus 5% of memory and
10% of disk); `--reserve-cpu`, `--reserve-memory` and `--reserve-disk` on `nca init` and
`nca join` change it. Labels never affect scheduling: they are for filtering and prices.

### Apps and pod specs

An `App` is one independently scalable workload, identified by an `id` you choose. Its
`PodSpec` is what runs in each pod: the image, the port it listens on (also injected as
`$PORT`), the CPU and memory it reserves, the environment, the command and the health check
path.

```python
App(
    "api",
    pod_spec=PodSpec(
        image="ghcr.io/acme/api:1.4.2",
        port=8080,
        cpu=0.5,
        memory="512Mi",
        max_memory="1Gi",          # may burst above the reservation
        command=["/app/server", "--log-json"],
        health="/health",          # GET /health?probe=ready and ?probe=live
    ),
    scale=3,
    labels={"team": "core"},
)
```

`deploy()` is an upsert: it never deletes an app you did not pass; `apps.remove()` does.
Deploying an identical declaration is a no-op. Image tags are pinned to a digest at the first
deploy; `deploy(app, refresh_images=True)` resolves them again. `cluster.deploy(api, worker)`
commits several apps atomically, and `expected_revision=` makes it fail with `ConflictError` if
someone else changed the cluster since you read its revision. There is no placement
configuration: the scheduler places each pod where it fits, on an architecture its image
supports, near its data, spread across machines and zones.

### Rollouts

Every deploy that changes the pods (image, environment, command, resources, volumes) is a
rolling update with fixed rules: start one new pod, wait until it is ready and has stayed
healthy for 10 seconds, send it traffic, retire one old pod, repeat. If the new pods are not
healthy within 10 minutes, or crash-loop, the rollout stops with the old pods still serving and
the deployment reports `failed`. Apps with a persistent volume roll out stop-then-start, one
slot at a time.

```python
history = cluster.apps.history("api", limit=5)          # newest first
cluster.apps.rollback("api", history[1].id).wait_ready()
cluster.apps.restart("api")                             # new pods, same declaration
cluster.apps.stop("api")                                # pods stop; declaration and data stay
cluster.apps.start("api")
```

### Scaling and autoscaling

`scale` is a fixed pod count or an `Autoscale` policy that the cluster runs. Without rules it
targets 70% CPU of the reservation.

```python
from nabedra_container_apps import Autoscale, Metric

App(
    "api",
    pod_spec=PodSpec(image="ghcr.io/acme/api:1.4.2", cpu=0.5, memory="512Mi"),
    scale=Autoscale(min=2, max=20, rules=[Metric.cpu(target=70), Metric.memory(target=80)]),
)
```

`Metric.custom(name, target=...)` scales on your own metric, scraped from the pod's
`metrics_port` or pushed with `cluster.apps.metrics_push()`. Pods that do not fit anywhere stay
pending; the cluster never waits for machines when it scales an app.

### Routes and connections

A `Route` serves an app on a domain through Caddy on the ingress machines, with a certificate
issued automatically (`https=True`), a certificate from Caddy's own CA (`"internal"`) or plain
HTTP (`False`). Only ready pods receive traffic.

Inside the cluster, `<app-id>.internal` resolves to an app's ready pods. Traffic between apps is
denied until a `Connection` allows it:

```python
from nabedra_container_apps import Connection

cluster.connections.deploy(Connection("web", "api"))   # web may reach api.internal
cluster.connections.deploy(Connection("api", "db"))    # id "api->db/tcp"
```

```sh
sudo nca connection deploy web api
sudo nca connection list --app api
```

### Volumes

Volumes are declared inside an app, keyed by the path they mount at. `ephemeral` volumes live
as long as their pod; `persistent` volumes belong to one replica slot and survive restarts,
rollouts and redeploys; `shared` volumes are one NFS export mounted by every pod of the app.

```python
from nabedra_container_apps import Volume

App(
    "db",
    pod_spec=PodSpec(image="postgres:16", port=5432, memory="2Gi"),
    volumes={"/var/lib/postgresql/data": Volume("pgdata", type="persistent", size="50Gi")},
)
```

Without a volume handler, a persistent volume is a directory on the machine's local disk and
its pod always runs on that machine; shared volumes need a handler. With a handler for
`volume.*` events, your code creates and attaches cloud disks (EBS, EFS) and answers with
`cluster.volumes.ready()`. Removing a volume keeps its data unless it was declared with
`retain=False`. `sudo nca volume status db pgdata` shows each slot.

### Secrets and registries

Secrets are stored encrypted and referenced by name; no call returns a value. Changing a
secret's value rolls out the apps that use it. Private images pull with the registry login
whose host matches the image.

```python
cluster.secrets.set("db-password", os.environ["DB_PASSWORD"])
cluster.registries.set("ghcr.io", username="acme-bot", password=os.environ["GHCR_TOKEN"])
print(cluster.registries.test("ghcr.io").ok)
```

```sh
sudo nca registry set ghcr.io --username acme-bot --password-stdin < ghcr-token
```

### Crons

A `Cron` runs a pod on a schedule (an interval such as `"5m"` or a five-field expression) or,
with no schedule, only when you trigger it. A run succeeds when its process exits 0.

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
print(cluster.crons.runs.wait(run.id, timeout="10m").state)
```

```sh
sudo nca cron trigger migrate
sudo nca cron runs migrate
```

Occurrences missed while the cluster had no scheduler are skipped, not replayed. Every
occurrence and every trigger is a run of its own, also while earlier runs are still going.

### Handlers and machine autoscaling

A `Handler` starts a small pod you specify for each matching cluster event, with the event in
`NCA_EVENT` and a short-lived API key in `NCA_API_KEY`. Handler runs go on controllers, one at
a time per app. This is how machines are added and removed: the cluster emits
`capacity.needed` when pods have been pending for lack of room for 30 seconds and
`machine.idle` when a worker could be removed, and your handler calls the cloud.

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
# infra.py, the command of the handler image
from nabedra_container_apps import Cluster, Event

event = Event.from_env()
cluster = Cluster.from_env()
if event.type == "capacity.needed" and event.data["joining"] == 0:
    token = cluster.machines.invite(max_uses=1)
    ...  # boot an instance with token.bootstrap as its user data
elif event.type == "machine.idle":
    cluster.machines.drain(event.data["machine_id"])
    ...  # terminate the instance
    cluster.machines.remove(event.data["machine_id"])
```

`token.bootstrap` is a shell script that installs `nca` and joins the host. The daemon holds no
cloud credentials and never creates or terminates hosts. A reference handler for EC2, EBS and
EFS is in [`aws-handler/`](aws-handler/README.md).

### Events and webhooks

Every committed change is an event (`app.ready`, `pod.failed`, `machine.joined`, `run.failed`,
...). Read them as a stream, or push them to an HTTPS URL with a signed webhook:

```python
from nabedra_container_apps import Secret, Webhook

with cluster.watch(events=["app.*", "pod.failed"]) as watch:
    for event in watch:
        print(event.id, event.type, event.data)
        break

cluster.secrets.set("ops-webhook-key", os.environ["WEBHOOK_KEY"])
cluster.webhooks.deploy(Webhook(
    "ops", url="https://hooks.example.com/nca", events=["app.*"], secret=Secret("ops-webhook-key"),
))
```

```sh
sudo nca events --follow --types 'app.*,pod.failed'
```

A receiver checks each delivery with `nabedra_container_apps.webhook.verify(body, headers,
secret=...)`. Deliveries are at least once: deduplicate by `event.id`. Events are kept 7 days.

### Usage and costs

Every machine measures the CPU, memory and disk that each app, cron and volume reserves and
uses, per day. Declare prices and read costs grouped by any label:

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

```sh
sudo nca usage --start 2026-12-01 --end 2026-12-09 --group-by app_id
sudo nca costs --start 2026-12-01 --end 2026-12-09 --group-by label:team
```

Costs are computed when you read them, so a new price sheet re-prices past usage. Usage rows are
kept 400 days.

### Backup and restore

A backup holds the cluster state: declarations and their history, secrets, registry logins,
usage, events and run history. It does not hold the data in volumes.

```sh
sudo nca cluster backup --out cluster.db
sudo nca cluster restore-authority --out authority.json     # prints its SHA-256
```

Keep `authority.json` and its SHA-256 apart from the backup. To restore, start a new cluster on
a fresh machine:

```sh
sudo nca init --name demo --advertise 10.0.1.20:7400 --restore cluster.db \
  --restore-authority authority.json --restore-authority-sha256 "$AUTHORITY_SHA256"
```

The restored cluster has a new CA and prints a new API key; every key and token issued before
the backup is refused, and every other machine joins again with a new token. A backup that was
changed or damaged is refused before anything is written.

## CLI at a glance

Admin commands use the current context (`nca context add NAME --endpoint HOST:7400
--api-key-stdin`, `nca context use NAME`), or the local socket on a controller. `--json`
prints the API's response body. Secrets, passwords and keys are read only from stdin.

| Area | Commands |
|---|---|
| This machine | `nca install`, `uninstall [--purge]`, `status`, `start`, `stop`, `restart`, `logs`, `version` |
| Cluster | `nca init`, `join`, `cluster status`, `cluster resources`, `cluster backup`, `cluster restore-authority`, `events` |
| Contexts | `nca context add`, `use`, `list` |
| Machines | `nca machines [--label k=v] [--status S]`, `machine get`, `label ID k=v k-`, `drain ID [--timeout D]`, `remove ID [--force]`, `invite [--role R] [--label k=v] [--expires-in D] [--max-uses N]`, `leave` |
| Apps | `nca apps`, `app get`, `status`, `pods`, `logs`, `history`, `deploy -f FILE [--wait D]`, `start`, `stop`, `restart`, `rollback ID REV`, `remove` |
| Crons | `nca crons`, `cron get`, `deploy -f FILE`, `remove`, `pause`, `resume`, `trigger`, `runs`, `run get`, `run cancel`, `run logs` |
| Access | `nca token create --scope S`, `token list`, `token revoke`; `secret set`, `rotate`, `list`, `get`, `remove`; `registry set`, `list`, `get`, `remove`, `test` |
| Network | `nca connection list`, `get`, `deploy`, `remove` |
| Storage | `nca volumes [--app A]`, `volume status APP NAME` |
| Usage | `nca usage`, `costs`, `prices get`, `prices deploy -f FILE`, `prices remove` |

Cluster webhooks, handlers and app autoscaling policies are declared from Python, or with the
JSON they write (`nca app deploy -f`).

## Requirements and limits

- **Machines**: Linux with systemd, Docker Engine, nftables, kernel WireGuard support and `wg`
  from `wireguard-tools`; x86_64 or arm64. The release binaries need glibc 2.35 or later. Every
  machine runs the same `nca` version: a daemon refuses peers of another minor version, so
  there are no rolling upgrades across versions.
- **Network**: between machines, TCP and UDP 7400 (API, calls between machines, membership)
  and UDP 51820 (WireGuard). Ingress machines take TCP 80 and 443. Clients reach a controller
  on TCP 7400; the admin certificate covers the advertised IP and the names given with
  `--admin-san` at `nca init`.
- **Clients**: the CLI runs on Linux. The SDK runs anywhere with Python 3.11 or later.
- **Data**: a local persistent volume stays on its machine: if the machine is lost, its slot
  waits rather than starting with empty data. Volume snapshots are not taken; snapshot cloud
  disks with your own tooling.
- **Not supported**: interactive `exec` into a container, GPU scheduling, several containers in
  one pod, waking an app from zero pods on a request, custom roles (scopes are `admin`, `read`,
  `infrastructure`, `join-as-worker`, `join-as-controller`), automatic registry logins for ECR,
  ACR or GAR, changing the admin certificate names after `nca init`, and managing external DNS
  or load balancers.

## More

- [Python SDK](sdk/python/README.md): every collection and method.
- [Admin API v2](docs/api/v2.md): the wire contract, every endpoint, event payloads and the CLI.
- [Documentation](https://github.com/nabedra/docs/tree/main/container-apps): guides,
  troubleshooting and references (the Container Apps pages of the Nabedra docs site).
- [AWS handler](aws-handler/README.md): EC2 machine autoscaling and EBS/EFS volumes.

## Repository layout

```text
daemon/        Rust daemon and CLI (crate nabedra-container-apps, binary nca)
sdk/python/    Python SDK (nabedra-container-apps on PyPI)
aws-handler/   Reference handler for EC2, EBS and EFS
docs/api/      Admin API v2 contract
plans/1.1.0/   Interface specification
```

## License

[MIT](LICENSE)
