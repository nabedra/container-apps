# Nabedra Container Apps Python SDK

The SDK requires Python 3.11 or newer and uses the standard library. Install from the repository root with `python -m pip install ./sdk/python`.

## Connect and deploy

Use `Cluster.from_env()` to read `NCA_ENDPOINT` and `NCA_API_KEY`. To supply credentials directly use `Cluster("https://controller.example.com:7400", api_key=key)`. `nca setup` prints the first API key once. The key carries the cluster CA. Keep it private.

```python
from nabedra_container_apps import App, Cluster, Job

web = App("web", image="nginx", port=80, routes=["web.example.com"])
report = Job("report", image="busybox", command=["echo", "finished"])

with Cluster.from_env() as cluster:
    preview = cluster.deploy(web, report, dry_run=True)
    print(preview.changes, preview.resolved_images)
    deployment = cluster.deploy(preview)
    deployment.wait_ready(timeout="5m")
    run = cluster.jobs.run("report")
    result = cluster.jobs.runs.wait(run.id)
    print(result.state)
    for line in cluster.jobs.runs.logs(run.id):
        print(line.message)
```

The submitted declarations commit together. Readiness follows the submitted app generations. A job becomes ready when registered. Review the changes before committing a preview. A relevant change in ownership or dependencies makes a preview stale. For direct application use `cluster.deploy(web, report)`. Include `refresh_images=True` to resolve tags again.

## Choose a budget for each replica

```python
worker = App(
    "worker", image="ghcr.io/acme/worker:2", port=None, scale=3,
    reserved_cpu=0.5, max_cpu=2,
    reserved_memory="512Mi", max_memory="1Gi",
    requires={"pool": "batch"},
    max_runtime="2h", stop_timeout="5m",
)
```

The scheduler needs a matching machine with 0.5 core and 512 MiB available for each replica. Each can use up to 2 cores and 1 GiB. If you omit either maximum, that resource is capped at its reservation, and `worker.max_cpu` is that number. Leave `max_runtime` unset for a service that should run indefinitely. Set `port=None` for process readiness without a listener.

```python
with Cluster.from_env() as cluster:
    cluster.deploy(worker)
    cluster.apps.set_max_runtime("worker", "3h")
    status = cluster.apps.status("worker")
    print(status.started_at, status.expires_at, status.max_runtime)
    cluster.apps.set_max_runtime("worker", None)
```

`max_cpu=None` or `max_memory=None` is no maximum: the pod may use all that is free on its machine, and beside other busy pods it gets a share of the CPU in proportion to what it reserves. Without a memory maximum, a program that leaks memory takes what its machine has free before it is stopped. `None` needs a cluster that has finished updating to 1.3.1. Update every client of this cluster to 1.3.1 before you use it: an older SDK fails when it reads or lists such an app or job.

The limit measures total elapsed time since the first replica started in this activation. A live override survives redeploys. Clearing it removes the current deadline. An explicit start after a stop restores the declared default. The separate shutdown grace starts at SIGTERM. SDK duration arguments accept positive strings, numeric seconds or `datetime.timedelta`. Serialized durations are milliseconds.

## Find apps by label and copy a declaration

`apps.list(labels=...)` returns apps that match every supplied pair. Omit `labels` or pass `{}` to list all apps.

```python
from nabedra_container_apps import Cluster, Secret

with Cluster.from_env() as cluster:
    for app in cluster.apps.list(labels={"team": "search", "env": "prod"}):
        print(app.id)

    worker = cluster.apps.get("worker")
    preview = worker.replace(
        id="worker-preview", scale=1, max_runtime=None,
        labels={"team": "search", "env": "preview"},
        env={"API_TOKEN": Secret("preview-token")},
    )
    cluster.deploy(preview)
```

`replace()` validates a new app locally and leaves the original unchanged. It works on an app you built or fetched. The copy has no server version. Omit `id` to update the same app on deploy, or choose an unused ID to create another app.

Omitted fields keep their values, including secret references. Supplied maps and lists replace the whole field. Here `API_TOKEN` is the only declared environment variable and the secret `preview-token` must exist before deploy. As in `App(...)`, `max_runtime=None` clears the runtime limit and `routes=[]` clears all routes.

## Files, grants and data

```python
from nabedra_container_apps import Secret, Volume

api = App(
    "api", image="ghcr.io/acme/api:2",
    connects_to=["db", "statsd/udp"],
    files={"/app/config.ini": "mode=production\n", "/run/keys/key.pem": Secret("tls-key")},
    volumes={"/cache": Volume("cache")},
)
```

Create secrets with `cluster.secrets.set(name, value)`. An equal value leaves the version unchanged. The target apps and secret must exist when the batch commits. The target's primary port is reachable at `db.internal`. `0.db.internal` names its first serving slot. Inspect incoming grants with `cluster.apps.sources("db")` before removal. `disconnect=True` rewrites referring declarations as part of removal.

Use `Volume("data", type="local", size="50Gi")` for host-pinned storage. A new version of an app with a `local` or `persistent` volume takes the place of one pod at a time, and the version before starts again when it fails, with the data as the new one left it. Persistent and shared storage require configured infrastructure responders. Inspect `cluster.volumes.list(state="retained")` and use `cluster.deploy(app, adopt=[volume_id])` to claim a compatible retained disk. `cluster.volumes.remove(volume_id)` requests irreversible disposal.

## Release to a few visitors first

```python
from nabedra_container_apps import App, Cluster, Rollout

web = App("web", image="nginx:latest", port=80, routes=["web.example.com"], scale=4,
          rollout=Rollout([5, 20, 50], wait="10m"))

with Cluster.from_env() as cluster:
    cluster.deploy(web).wait_ready()
    status = cluster.apps.status("web")
    print(status.message)                      # 5% of visitors have the new version, 20% at 14:20 UTC
    if status.rollout:                         # None on the first deploy: there is no version before it
        print(status.rollout.share, status.rollout.next_at, status.rollout.new.errors)
        print(status.rollout.preview)          # opens the new version, whatever the share is
```

Each new version goes to 5% of the visitors, ten minutes later to 20%, then to 50%, then to everybody. The cluster runs the steps by itself. A visitor who has the new version keeps it. If it breaks clearly more requests than the version before, everybody goes back within a second and the deployment fails with the reason.

| I want | I write |
|---|---|
| 5%, 20%, 50%, then everybody, ten minutes each | `Rollout([5, 20, 50], wait="10m")` |
| 10% for ten minutes, then everybody | `Rollout.canary(10, wait="10m")` |
| Nobody until I say so, then everybody at once | `Rollout.blue_green()` |
| 5%, and from there only when I say so | `Rollout([5, 20, 50], wait=None)` |

The version before stays ready for `keep` after everybody has the new one: 10 minutes, or an hour with `blue_green()`. Visitors are told apart by a cookie. For clients without cookies, name the request header that says who the user is, such as `user_header="X-User-Id"`. The app needs a route, and no `local` or `persistent` volume. Without a `Rollout` everybody gets a new version within seconds, as before.

You can also move a running app by hand:

```python
with Cluster.from_env() as cluster:
    cluster.apps.promote("web")                # the next step now
    cluster.apps.promote("web", to=100)        # everybody. Any other share stays until the next promote
    cluster.apps.rollback("web")               # back to the version before
    cluster.apps.redeploy("web")               # the newest image behind the tag, through the steps
```

A deploy pins a tag to the image behind it, so deploying the same declaration again changes nothing. `redeploy` looks the tag up again. `redeploy("web", image="ghcr.io/acme/web:a1b2c3")` changes only the image.

`wait_ready()` returns when the first step has gone well for 10 seconds, which is what a pipeline waits for. `wait_ready(timeout="2h", share=100)` waits until everybody has the new version. Both raise `DeploymentError` with the reason when it fails before that. `promote` raises `ConflictError` when no rollout is in progress, and `rollback` when there is no version to go back to.

Steps, `promote` and `redeploy` need a cluster that has finished updating to 1.2.12.

## Scale pods with CPU, memory and requests

```python
from nabedra_container_apps import App, Autoscale, Metric

web = App(
    "web", image="nginx", port=80, routes=["web.example.com"],
    reserved_cpu=0.25, max_cpu=2, max_memory="1Gi",
    scale=Autoscale(min=0, rules=[
        Metric.cpu(target=70),
        Metric.memory(target=80),
        Metric.requests(concurrent=50),
    ]),
)
```

The rule asking for the most pods wins. Here is what each rule asks for on its own.

| Rule | When it asks for a second pod |
|---|---|
| CPU | At 1.40 cores in use, 70% of the 2-core maximum. |
| Memory | At 80% of 1 GiB in use. |
| Requests | At 51 simultaneous HTTP requests across the app's public routes, including requests waiting for a pod. Exactly 50 fit on one pod. |

CPU and memory use the reservation when you omit the corresponding maximum. With a maximum of `None` they use 2 cores and 1 GiB, or the reservation if that is more. The requests rule needs a public route and a positive whole number. It guides scaling without limiting how many requests a pod can receive.

`Autoscale()` keeps at least one pod and uses `Metric.cpu(target=70)`. Set `min=0` to let the app sleep. Add `max=20` to cap the app at 20 pods. Omitting `max` leaves the pod count uncapped. The cluster's machine limits still apply. Request scaling and an omitted `max` require the cluster to finish updating to 1.2.11.

## Bound the machines, sleep at zero pods, pull private images

```python
from nabedra_container_apps import App, Autoscale, Cluster, MachineScale, PrivateImage, Secret, aws

ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com"
ecr = aws.IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"))   # IAM() uses the machine's role

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=2, max=20),                                       # machines, cluster level
        aws.Machines("m7i.large"),                                         # starts and ends them on AWS
        App("web", image=PrivateImage(f"{ECR}/web:3", credentials=ecr), routes=["example.com"],
            scale=Autoscale(min=0, max=20)),                               # pods, app level
    )
    scale = cluster.machine_scale.get()
    print(scale.min, scale.max, scale.workers, scale.joining, scale.problem)
```

`MachineScale(min=..., max=...)` is one declaration per cluster, with `0 <= min <= max` and `max >= 1`; `min` defaults to 0. `cluster.machine_scale.get()` raises `NotFoundError` when none is deployed. Its `problem` says why machines the cluster asked for don't come, or is `None`. Below `min` workers the cluster emits `capacity.needed` with `reason="min"` and `needed`; at `max` it emits none, and a pod pending for room says the cluster is at its maximum. `machine.idle` is never emitted for a machine the floor needs, and `cluster.machines.drain()` with an infrastructure key raises `ConflictError` when it would go below `min`. A deploy with a responder for `capacity.needed` and no `MachineScale` raises `ValidationError`; `cluster.machine_scale.remove()` raises `ConflictError` while that responder exists.

After `scale_down_cooldown` with no request, the last pod stops and `cluster.apps.status("web")` reports `sleeping: no request since <time>`. The next request to `example.com` starts one pod. If the pod is not ready within 30 seconds the public route returns `503` with `Retry-After: 5`.

`image` is a string or a `PrivateImage(ref, credentials=...)`. `Login(username=..., password=Secret("name"))` works with any registry; `aws.IAM` works with ECR hosts only, with keys or, as `IAM()`, with each machine's instance role (the controller that takes the deploy resolves the tag with its own role). `password` and `secret_key` must be `Secret("name")`: a literal raises `ValidationError` at `image.credentials.password` or `image.credentials.secret_key`. Pulls use the secret's current value, so `cluster.secrets.set()` rotates a key with no deploy and no restart. `cluster.registries` is gone.

## Wake a private app

```python
from nabedra_container_apps import App, Autoscale, Cluster

with Cluster.from_env() as cluster:
    cluster.deploy(App(
        "reports", image="ghcr.io/acme/reports:3", port=8080,
        scale=Autoscale(min=0, max=3, scale_down_cooldown="30s"),
    ))
    cluster.deploy(App("api", image="ghcr.io/acme/api:2", connects_to=["reports"]))
```

`reports` starts one pod on deploy and can sleep after 30 seconds of inactivity. It needs only its primary port (default 8080). You can deploy the caller later, without adding a public route or a metric to `reports`.

From `api`, call `http://reports.internal:8080` as usual. Looking up the name leaves the app asleep. The first TCP connection waits for a ready pod, so the caller can send its request once. Concurrent calls share the start and an open connection keeps the app awake. The same private call works if `reports` also has a public route.

With `port=None` and `min=0`, supply a custom rule with `source="external"` and `aggregation="total"`. Otherwise `App()` raises `ValidationError` at `scale.min`.

An app with that external rule and no public route still starts at zero. An allowed TCP connection can wake it if it has a primary port. UDP datagrams cannot wake it.

## Machines and disks on AWS

```python
from nabedra_container_apps import Cluster, MachineScale, aws

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=1, max=20),
        aws.Machines("m7i.large"),
        aws.Volumes(),
    )
```

`aws.Machines` starts EC2 machines when pods don't fit and ends them when they are idle, within the `MachineScale`. `aws.Volumes` makes the disks that apps ask for, attaches them where the app runs, grows and deletes them. Each works without the other. Both return an ordinary `Job`, and the image they run comes with `nca` and is updated with the cluster (`cluster.jobs.get("aws-machines").resolved_image` names the one that runs now).

One step on AWS comes first, because NCA can't give itself rights. Give the IAM role of your controllers (the role says what AWS lets a machine do) the policy of each helper you use. Both files are in this repository:

```sh
aws iam put-role-policy --role-name YOUR-CONTROLLERS-ROLE --policy-name nca-machines \
  --policy-document file://aws-handler/policies/machines.json
aws iam put-role-policy --role-name YOUR-CONTROLLERS-ROLE --policy-name nca-volumes \
  --policy-document file://aws-handler/policies/volumes.json
```

For [private workers on existing routes](../../aws-handler/README.md#use-existing-routes),
give `aws.Machines` your subnet IDs and set `private=True`. This disables public IPv4
and checks existing routes without modifying them. To spread replicated apps over
at least three verified zones, supply their names once all machines support the policy.

```python
with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=3, max=20, zones=["eu-west-1a", "eu-west-1b", "eu-west-1c"]),
        aws.Machines("m7i.large", private=True, security_groups=["sg-0123456789abcdef0"],
                     subnets=["subnet-0123456789abcdef0", "subnet-0123456789abcdef1", "subnet-0123456789abcdef2"]),
    )
    status = cluster.machine_scale.get()
    print(status.zones, status.impaired_zones, status.spread, status.capacity)
```

Omitting `zones` or passing an empty list leaves the current policy in place.
`status.apps` gives ready counts and spread by app and workload. Even with coverage,
the capacity to handle peak traffic during an outage can remain unverified.

For [the NCA EC2 NAT pool](../../aws-handler/README.md#use-an-nca-ec2-nat-pool), add the
[NAT policy](../../aws-handler/policies/nat.json) and supply dedicated subnet IDs.
The controller manages the pool independently of `MachineScale`.

```python
with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=1, max=20),
        aws.Machines("m7i.large", nat=True),
        aws.Nat(
            private_subnets=["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"],
            public_subnet="subnet-0123456789abcdef2",
            instance="t3a.micro", min=1, max=2, autoscale=True, target_mbps=100,
        ),
    )
```

| `aws.Machines(types, ...)` | Default | What it does |
|---|---|---|
| `types` | Required | One EC2 instance type or a list, ARM types too. Of several, the smallest that fits the waiting pods is started |
| `os` | `"ubuntu:24.04"` | Also `"ubuntu:22.04"`, `"ubuntu:26.04"`, `"debian:12"`, `"debian:13"`, `"amazon-linux:2023"`. A name alone means its newest version |
| `ami` | None | Your own system image, instead of `os` |
| `disk` | 50 GiB, or more when a waiting pod needs it | The machine's own disk, such as `"200Gi"`. Always encrypted |
| `subnets` | The controller's | A list of subnet IDs. They also decide the VPC. Several can give several zones |
| `private` | `False` | Disable public IPv4 on existing routes. Supply `subnets` and leave `nat` off. |
| `nat` | `False` | Choose a private subnet with a ready route from `aws.Nat`. Omit `subnets` when enabled. |
| `security_groups` | The controller's | A list of security group IDs |
| `role` | None | The instance profile (an IAM role for a machine) that each machine gets, for private images with `aws.IAM()`. The policy allows roles whose name starts with `nca-`; another name needs one more line in it |
| `spot` | `False` | Cheaper machines that AWS can take back at any time. Their pods start again elsewhere |
| `start_script` | None | A script of at most 10 KiB that runs as root before the machine joins. If it fails, the machine doesn't join. Whoever can read the job can read it, so put no password in it |
| `tags` | None | AWS tags for the machines and their disks |
| `launch_template` | None | Name or ID of an EC2 launch template, AWS's saved form for starting a machine, for everything else. A setting given here wins over it, and it wins over a default |
| `image`, `id` | Ours, `"aws-machines"` | Your own copy of the helper's image, for a network without internet. You then update it |

| `aws.Volumes(...)` | Default | What it does |
|---|---|---|
| `efs` | None | The EFS file system, AWS's network disk, for volumes that several pods share. Without it they are refused with that reason |
| `type`, `iops`, `throughput` | `"gp3"` and what AWS includes | The kind and speed of new disks |
| `kms_key` | The account's own key | The key that encrypts new disks. They are always encrypted |
| `tags`, `image`, `id` | None, ours, `"aws-volumes"` | As above |

When AWS refuses a machine, the reason is on the pods that wait, in `cluster.machine_scale.get().problem` and in a `capacity.failed` event. A `Webhook` can listen for it.

For your own rules, replace one helper with a job that answers the same events, and keep the other. `aws_role=True` gives its runs the region and the short-lived AWS keys of their controller. `cluster.machines.failed()` reports why no machine comes:

```python
machines = Job("my-machines", image="ghcr.io/acme/machines:1", infrastructure=True, aws_role=True,
               on=["capacity.needed", "machine.idle", "machine.lost"])

def refused(cluster, event):                               # inside that job
    cluster.machines.failed(event.data["shortage_id"], "ask the platform team for a larger limit")
```

## Report usage, bound accounts

The cluster measures usage and posts it to one HTTPS URL. It keeps no prices and no usage history: the receiver prices what it gets.

```python
from nabedra_container_apps import App, Cluster, Secret, UsageWebhook

with Cluster.from_env() as cluster:
    cluster.secrets.set("usage-signing-key", signing_key)
    cluster.deploy(
        UsageWebhook(url="https://billing.example.com/nca/usage", secret=Secret("usage-signing-key"),
                     every="60s", split_by="account"),
        App("api", image="ghcr.io/acme/api:2", scale=3, reserved_cpu=0.5, max_cpu=2,
            reserved_memory="512Mi", max_memory="1Gi", labels={"account": "acct_42", "env": "prod"}),
    )
    print(cluster.usage.get().undelivered)
```

Every `every` (`"10s"` to `"1h"`) the cluster posts signed batches of at most 100 records. A record is one app, job, volume or machine under one set of labels, with `start`, `end`, the non-zero quantities used in between (`cpu_reserved_core_ms`, `egress_bytes`, ...) and what it `held` at `end`. With `split_by`, no batch mixes two values of that label. A batch is retried with the same `id` and the same bytes until the receiver answers `2xx`. `cluster.usage.test()` sends one batch with no records, and `cluster.usage.remove()` discards the batches not delivered yet.

```python
from decimal import Decimal
from nabedra_container_apps import webhook

HOUR = Decimal(3_600_000)
RATES = {
    "cpu_reserved_core_ms": Decimal("0.040") / HOUR,         # $0.040 per core-hour
    "memory_reserved_mib_ms": Decimal("0.005") / HOUR / 1024, # $0.005 per GiB-hour
    "egress_bytes": Decimal("0.09") / 2**30,                  # $0.09 per GiB
}

def handler(event, context):
    batch = webhook.verify_usage(event["body"], event["headers"], secret=signing_key)
    if batch.id not in recorded:                              # a retry repeats the id
        recorded.add(batch.id)
        for record in batch.records:
            cost = sum(RATES.get(name, 0) * amount for name, amount in record.usage.items())
            charge(record.labels.get("account"), cost, record.id)
    return {"statusCode": 200}
```

`recorded` and `charge` stand for your own storage: record the batch id and the charge in one transaction, so a batch sent twice is charged once. The [repository README](../../README.md#usage-prices-and-quotas) has a complete AWS Lambda receiver that does this with DynamoDB. `verify_usage` raises `AuthenticationError` when the signature does not match and `ValidationError` for a signed body that is not a batch. Ignore usage names you do not know.

```python
with Cluster.from_env() as cluster:
    cluster.quotas.set({"account": "*"}, cpu=2, memory="4Gi", pods=4)      # an account nobody has sized yet
    cluster.quotas.set({"account": "acct_42"}, cpu=8, memory="32Gi", pods=50)
    quota = cluster.quotas.get({"account": "acct_42"})
    print(quota.cpu, quota.held.max_cpu, quota.held.pods)
```

A quota bounds the apps and jobs whose labels hold the pair. `cpu` and `memory` count them at `max_cpu` and `max_memory`, the most they can cost, so a pod without that maximum doesn't start there. `reserved_cpu` and `reserved_memory` count what they reserve, each pod with at least 0.05 CPU and 64 MiB, to divide a cluster between teams or environments: `cluster.quotas.set({"env": "production"}, reserved_cpu=4, reserved_memory="8Gi")`. They need 1.3.1 on every machine. A pod that would go over it stays pending, and its reason names the pair and the word `quota`. A limit left out is unlimited. Lowering a quota stops nothing: stop apps with `cluster.apps.stop()`. Give the receiver a key from `cluster.tokens.create(scope="billing")`. It may call the quota routes, `cluster.usage.get()`, `cluster.apps.list()`, `cluster.apps.stop()` and `cluster.apps.start()`, and nothing else.

## Serve your own certificate

```python
with Cluster.from_env() as cluster:
    cert = cluster.certificates.add("site.crt", "chain.crt", "site.key")
    print(cert.id, cert.domains, cert.expires_at, cert.routes)
```

Pass every file you were given, in any order, as paths or `bytes`. Add `password=` for an encrypted key or a PFX bundle. Every `https=True` route whose domain the certificate covers serves it at once. A failed check raises `ValidationError` and stores nothing. Renew by adding the new files. `cluster.certificates.remove(cert.id)` raises `ConflictError` while a route depends on it, unless `force=True`. The private key is never returned.

## Add a machine

```python
with Cluster.from_env() as cluster:
    invitation = cluster.machines.invite()
    print(invitation.scope)
```

Send `invitation.value` privately to the new host. Paste it at the hidden `sudo nca join` prompt,
pipe it to that command or save it in a private file for `sudo nca join --invite-file invitation.txt`.
The invitation includes a controller address and expires after 15 minutes by default.
Treat `invitation.bootstrap` as a secret too. The script installs NCA and uses the same invitation.

On a new cluster, an owner's default invitation permits the machine to become a controller
(`join-auto`). Specify `role="worker"` for a host that must stay a worker, `role="controller"`
to require controller access or `role="auto"` to allow a later promotion. Automatic invitations
are single-use and carry no labels. With labels or multiple uses, the default is worker.
Restricted callers, older servers and upgraded clusters without an applicable policy also
default to worker. A refused explicit role raises an error.

```python
with Cluster.from_env() as cluster:
    for machine in cluster.machines.list():
        print(machine.id, machine.constraint, machine.role, machine.voter)
    status = cluster.status()
    print(status.voters_ready, status.voters_current, status.voters_target, status.voter_zones)
    print(status.voter_action, status.voter_blocker)
```

`constraint` says which roles enrollment allows. `role` is the current worker or controller role.
`voter` says whether the controller's vote counts toward a change. On older servers the SDK
uses the original role as the constraint and counts leaders and followers as voters.
It counts current voters from their IDs and reports unknown actions and zero for unavailable counts.

## Runs and permissions

```python
nightly = Job("nightly", image="busybox", command=["date"], schedule="0 3 * * *")
observer = Job("audit", image="ghcr.io/acme/audit:2", on=["machine.idle"])
```

Scheduled jobs skip overlapping occurrences by default. `overlap="allow"` permits concurrency. Manual and scheduled attempts have a one-hour default timeout. Event jobs receive `Event.from_env()`. Only trusted infrastructure responders should declare `infrastructure=True`. On AWS the two responders are ready-made: see [Machines and disks on AWS](#machines-and-disks-on-aws).

`cluster.tokens.create(scope="deploy", workloads=["app/web", "job/report"])` issues a key scoped to existing ordinary workloads. The holder can change code and therefore has the workload's existing access. Use `cluster.machines.get(id).resources` for machine capacity. `cluster.machines.drain_status(id)` returns the progress of a drain as a dict, including `termination_remaining_ms` and `worker_count` (see [admin API v3](../../docs/api/v3.md)).

`cluster.watch()` yields events. Its `cursor` property is the cursor of the last event yielded. Pass that value as `cursor` to a later `cluster.watch()` to continue after it.

`cluster.apps.logs("web")` and `cluster.jobs.runs.logs(run_id)` return a `LogStream`, an iterator of `Log` that holds its own connection. Use it in a `with` block, or call `close()`, when you stop early.

Every class these calls return can be imported from the package root for type annotations, for example `JobRun`, `LogStream` and `Source` (an entry of `cluster.apps.sources("db")`), and the collections `JobCollection`, `JobRunCollection` and `MachineScaleCollection`.

## Updates

A cluster moves itself to a newer release of `nca` once a day while apps keep running. There is nothing to set up.

```python
from nabedra_container_apps import Cluster, Updates

with Cluster.from_env() as cluster:
    print(cluster.updates.status())                # version, state, last and next check, every machine
    cluster.updates.start()                        # look for a release now instead of waiting
    cluster.deploy(Updates(automatic=False))       # only when you call start()
```

`Updates(source="https://...")` reads releases from a mirror. This package is updated with `pip`.

## Links

A link lets a platform's website control the cluster, within the scope its token was made with. `nca setup TOKEN` on a controller adds one.

```python
with Cluster.from_env() as cluster:
    for link in cluster.links.list():
        print(link.id, link.url, link.scope, link.state, link.reason, link.last_answer_at)
    cluster.links.remove("link_3f9a1c2b7d40")      # ends the website's access
```

`state` is `connecting`, `connected` or `failing`, and `reason` says why it fails. `remove()` works while the website is down, leaves apps, jobs and machines as they are, and does nothing for an unknown ID. A read key can list links; removing one needs an admin key.

## Concurrency and errors

A fetched declaration's `version` is read-only. Pass it as `if_version` for removal or rollback. `to_dict()` excludes read metadata. A field the cluster returns that this SDK does not know is ignored, so it is not in the fetched object and deploying that object again leaves it out. Use `App.from_dict(data)` or `Job.from_dict(data)` to validate a declaration locally. `Cluster.resources_from_dict(data)` does the same for a whole `{"resources": [{"kind": ..., "spec": ...}]}` document, without a connection, and returns the declarations for `cluster.deploy(*resources)`.

`DeploymentError` carries the deployment ID, target details and `state` of `failed`, `stopped`, `superseded` or `timeout`. A caller timeout leaves the workload running. Other waits raise `WaitTimeoutError`, which also inherits Python's `TimeoutError`. After `UnknownOutcomeError` reconcile run history or other state before issuing another non-repeatable command.

See the [admin API](../../docs/api/v3.md) for request formats and permissions.
