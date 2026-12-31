# Nabedra Container Apps

Nabedra Container Apps runs containers on your own Linux machines. You declare apps (an image,
how many pods, a domain, volumes, secrets) and the machines decide where each pod runs, start
it, keep it healthy and route traffic to it. It is for teams that want one program per machine
instead of a separate control plane, and want to describe their infrastructure in Python.

The daemon and its clients share one API.

- **`nca`**: one binary, installed on every machine. It is the daemon (membership, replicated
  state, scheduling, Docker containers, a WireGuard network between machines, routes with
  their HTTPS certificates, events) and the command line.
- **`nabedra_container_apps`**: a Python SDK (Python 3.11 or later, standard library only) that
  declares apps and administers a cluster from any computer. It runs nothing itself and keeps no
  state file.
- [`@nabedra/sandbox`](sdk/typescript/) gives Node.js clients the sandbox operations.

Run `nca setup` on the first machine and `nca join` on each additional one. The CLI and Python client use the [same API](docs/api/v3.md). NCA serves requests, gets and renews certificates, and [updates itself](docs/api/v3.md#updates). You can also [link a cluster to a website](#link-the-cluster-to-a-website).

## Quickstart

This takes two Linux machines, `10.0.1.10` and `10.0.1.11` (replace them with yours), and a
computer with Python 3.11. Check [Requirements](#requirements-and-limits) first.

### 1. Put `nca` on both machines

Build this checkout on Linux with Rust 1.94.1 and copy the binary to each machine.

```sh
cargo build --manifest-path daemon/Cargo.toml --release --locked
sudo install -m 0755 daemon/target/release/nca /usr/local/bin/nca
```

### 2. Create the cluster on the first machine

```sh
sudo nca setup --name demo
```

```text
cluster         demo (id 3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10)
machine         0000000000000001 at 10.0.1.10:7400
ca fingerprint  ...
api key         nca_v1.eyJ2...
```

This installs the daemon as the systemd unit `nca`, starts it and creates the cluster. Without
`--name` the cluster is called by the machine's host name. The other machines reach this one at
the address of its default route; `--advertise HOST:PORT` gives another one. With a token from a
platform's website, `sudo nca setup TOKEN` also [links the cluster](#link-the-cluster-to-a-website)
to it.

The API key is printed once: store it now. It carries the cluster's CA certificate, so it is
the only thing a client needs besides the address. `nca setup` also saves it as the current CLI
context of `root` on this machine, so the `sudo nca ...` commands below work there. The first
machine is a controller and serves the cluster's routes (ingress).

### 3. Join the second machine

On the first machine, make a private, single-use invitation. It lasts 15 minutes.

```sh
(umask 077 && set -C && sudo nca machine invite > invitation.txt)
```

Copy `invitation.txt` privately to the second machine. It contains the controller address
and a secret. On the second machine, join with that file. NCA installs the daemon there too.

```sh
sudo nca join --invite-file invitation.txt
```

You can also run `sudo nca join` and paste the invitation at the hidden prompt, or
pipe it to the same command. Keep it out of command arguments and logs. Delete both
copies after joining. Use `--peer 10.0.1.10:7400` to try a specific controller first.

Back on the first machine, `sudo nca machines` lists both machines as `active`. Each one
measured its own CPU, memory and disk when it joined.

### 4. Deploy from Python

Install the matching SDK from this checkout with `python -m pip install ./sdk/python`. Set `NCA_ENDPOINT` to `https://10.0.1.10:7400` and supply `NCA_API_KEY` through your secret manager. Point the domain at the ingress machine.

```python
from nabedra_container_apps import App, Cluster

with Cluster.from_env() as cluster:
    web = App("web", image="nginx", port=80, routes=["web.example.com"])
    deployment = cluster.deploy(web)
    deployment.wait_ready()
    for pod in cluster.apps.pods("web"):
        print(pod.slot, pod.state, pod.reserved_cpu, pod.max_cpu)
```

### 5. Preview from the CLI

Save the following as `release.json`. A deployment replaces each supplied declaration in full. Resources absent from the batch keep their current declarations.

```json
{"resources":[
  {"kind":"app","spec":{"id":"web","image":"nginx","port":80,"routes":["web.example.com"],"scale":3}},
  {"kind":"job","spec":{"id":"report","image":"busybox","command":["echo","hello"]}}
]}
```

```sh
nca deploy -f release.json --dry-run
nca deploy -f release.json --review-token "$REVIEW_TOKEN" --wait 5m
nca app pods web
nca job trigger report
nca job runs report
```

Use the `review_token` from the preview with the same file and credentials. If a reviewed dependency changed, preview again. A direct `nca deploy -f release.json` skips review.

## Give an agent a Linux machine

```python
from nabedra_container_apps import Cluster

with Cluster.from_env() as cluster:
    with cluster.sandboxes.create() as box:
        box.write("/tmp/answer.py", "print(6 * 7)\n")
        result = box.run("python3 /tmp/answer.py")
        print(result.exit_code, result.stdout)
```

In 1.3.0 a sandbox is a virtual machine with its own kernel and writable disk.
The inner `with` block removes it on exit. To come back later, use
`box = cluster.sandboxes.create("dev")` outside that block, then
`cluster.sandboxes.get("dev")` from a new client. Remove it with `box.remove()`.

Run `nca machines` first. A sandbox needs an x86-64 Linux host with kernel
6.8 or newer, access to `/dev/kvm`, the XFS and ext4 formatting tools, IPv4
and nftables support for filtering traffic in both directions on an interface.
The engine runs without root privileges. If it needs a group to read and
write `/dev/kvm`, the device's numeric group ID must identify a non-root
group on the worker. Machines without these prerequisites can still run apps.
The first sandbox also needs the
signed runtime and image for this release. See the [API](docs/api/v3.md#sandboxes)
and [verification status](docs/testing/1.3.0/README.md).

For private clusters on AWS, choose an instance type that advertises nested
virtualization. The helper enables it when launching a compatible worker.
To recover disks after losing a machine, configure a [sandbox
store](docs/api/v3.md#keeping-a-disk-after-host-loss) and its controller policy.
The store keeps encrypted disk blocks, including blocks left by deleted machines.

An agent that supports the Model Context Protocol (MCP) can start `nca` as a
local process. With a saved context called `ml`, use this client configuration.

```json
{"mcpServers":{"sandbox":{"command":"nca","args":["--context","ml","mcp"]}}}
```

Give that context a sandbox key scoped to the team's labels. To limit a session
to an existing machine, add `"--box","dev"` to the arguments. The agent can
still change or delete that machine. See [the tool list](docs/api/v3.md#agent-tools).

## Concepts

### Machines and roles

Each host measures its CPU, memory, disk and architecture when it joins. **Controllers**
hold cluster state and secrets. **Voters** are controllers whose votes count toward a change.
NCA keeps one vote for one or two machines and aims for three votes from the third machine
onward. With three voters, the cluster can accept changes after one voter fails.

On a new cluster, an owner's default invitation allows a machine to become a controller.
Use `--role worker` for machines that must stay workers. Invitations with labels or multiple
uses default to worker, as do invitations from restricted callers and older servers.
On an upgraded cluster, use `--role auto` to allow a trusted machine to become a controller.

```sh
sudo nca machine invite --role controller            # require a controller
sudo nca machine invite --label capacity_type=spot   # worker with this label
sudo nca join --role worker --reserve-memory 1Gi     # limit an automatic invitation to worker
```

`nca join --role controller` requires a controller invitation. A conflicting role leaves
the invitation unused. Run `nca machines` to see each machine's constraint, role and vote.

Each machine keeps a system reservation (by default 0.25 cores, 512Mi plus 5% of memory and
10% of disk); `--reserve-cpu`, `--reserve-memory` and `--reserve-disk` on `nca setup` and
`nca join` change it. For the rest of the machine a pod counts with what it reserves, and with at least
0.05 CPU and 64 MiB. Workloads can select machines with `requires={"capacity_type": "spot"}`.

### Apps, jobs and resources

An `App` keeps a set of replicas running. A `Job` runs to completion on demand, on a schedule, or in response to a committed event. Both take an image, command, environment, files, placement labels, outgoing grants, resource reservations and limits. See the [SDK guide](sdk/python/README.md) for examples.

```python
from nabedra_container_apps import App, Job

api = App("api", image="ghcr.io/acme/api:2", scale=3,
          reserved_cpu=0.5, max_cpu=2, reserved_memory="512Mi", max_memory="1Gi")
worker = App("worker", image="ghcr.io/acme/worker:2", port=None,
             max_runtime="2h", stop_timeout="5m")
report = Job("report", image="ghcr.io/acme/report:2", schedule="0 3 * * *")
```

A pod may take at most what it reserves, or `max_cpu` and `max_memory` if you set them. `None` takes that maximum away: the pod may then use all that is free on its machine. Without a memory maximum, a program that leaks memory takes what its machine has free before it is stopped.

Each API replica reserves half a core and 512 MiB. Three need 1.5 cores and 1.5 GiB. A rollout starts a new replica beside every old one, as far as there is room, so for a moment it uses up to twice that. Room for one more is enough: then the replicas are replaced in turn. A missing maximum caps that resource at the reservation. A portless worker becomes ready when its process runs. Its two-hour budget starts when the first replica runs. After expiration the cluster suspends the app and gives its processes five minutes to shut down.

### Release to a few visitors first

```python
from nabedra_container_apps import App, Cluster, Rollout

with Cluster.from_env() as cluster:
    cluster.deploy(App("web", image="ghcr.io/acme/web:latest", routes=["web.example.com"], scale=4,
                       rollout=Rollout([5, 20, 50], wait="10m")))
```

A new version goes to 5% of the visitors, ten minutes later to 20%, then to 50%, then to everybody. A visitor who has it keeps it. If it breaks, everybody goes back within a second and the deploy fails with the reason. `Rollout.blue_green()` gives it to nobody until you say so, and the status has a link to try it.

```sh
nca app status web         # the share, the next step, both versions and the link
nca app promote web        # the next step now
nca app rollback web       # back to the version before
nca app redeploy web       # the newest image behind latest, through the same steps
```

Without a `rollout` everybody gets a new version within seconds, and it goes back by itself if it breaks in the first ten. See [rollouts with steps](docs/api/v3.md#rollouts-with-steps).

### Scaling and private images

Scaling happens at two levels. An app scales its pods with `scale=` or `Autoscale`. The cluster bounds its workers with one `MachineScale`, and an infrastructure responder boots and terminates hosts when the cluster asks through `capacity.needed` and `machine.idle`.

```python
from nabedra_container_apps import App, Autoscale, Cluster, MachineScale, PrivateImage, Secret, aws

ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com"
ecr = aws.IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"))   # IAM() uses the machine's role

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=2, max=20),
        aws.Machines("m7i.large"),
        App("web", image=PrivateImage(f"{ECR}/web:3", credentials=ecr), routes=["example.com"],
            scale=Autoscale(min=0, max=20)),
    )
```

Two workers stay warm even with no pods on them, and the cluster never asks for more than 20. `web` stops its last pod a little over five minutes after its last request. The next request to `example.com` starts one pod and is served by it, after as long as the image takes to start on the machine; if the pod is not ready within 30 seconds the request gets `503` with `Retry-After: 5`. Set the secret first with `cluster.secrets.set("aws-secret-key", value)`. A private image on any other registry uses `PrivateImage(ref, credentials=Login(username=..., password=Secret("name")))`. See [private images](docs/api/v3.md#private-images).

### Machines and disks on AWS

```python
from nabedra_container_apps import Cluster, MachineScale, aws

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=1, max=20),
        aws.Machines("m7i.large"),
        aws.Volumes(),
    )
```

`aws.Machines` starts EC2 machines when pods don't fit and ends idle ones. `aws.Volumes` makes the disks that apps ask for and moves them with the app. Nothing has to be built or written. The type of machine is the only thing you must choose; system, disk, network, role, spot machines and more have [settings](sdk/python/README.md#machines-and-disks-on-aws) with defaults. When AWS refuses a machine, the waiting pod says why.

One step on AWS comes first, because NCA can't give itself rights. Give the IAM role of your controllers (the role says what AWS lets a machine do) the policy of each helper you use. Both files are in this repository:

```sh
aws iam put-role-policy --role-name YOUR-CONTROLLERS-ROLE --policy-name nca-machines \
  --policy-document file://aws-handler/policies/machines.json
aws iam put-role-policy --role-name YOUR-CONTROLLERS-ROLE --policy-name nca-volumes \
  --policy-document file://aws-handler/policies/volumes.json
```

For private workers, deploy `aws.Machines("m7i.large", nat=True)` with
`aws.Nat(private_subnets=private, public_subnet=public)`. One EC2 machine starts the pool.
New workers can use more as traffic grows. See [network setup and permissions](aws-handler/README.md#private-workers).

### Networking and storage

Apps expose their primary port to explicitly granted sources. For example, `connects_to=["api", "statsd/udp"]` permits the source to connect to `api.internal` over TCP and `statsd.internal` over UDP. A serving replica also has a zero-based slot address such as `0.api.internal` and receives `NCA_SLOT`. See [networking and storage](plans/1.2.0/networking-and-storage.md) for grant removal, storage classes and retention.

With `scale=Autoscale(min=0, max=3)`, `api` can sleep without a public route. An allowed TCP connection to `api.internal` on its primary port wakes it and waits for a ready pod. [See the Python example](sdk/python/README.md#wake-a-private-app).

Persistent and shared storage require an infrastructure responder, such as `aws.Volumes()`. A `local` volume pins a slot to one machine. Removing an app can leave billable retained data. Inspect `cluster.volumes.list(state="retained")` and review physical IDs before adoption or irreversible deletion.

### Certificates

A route gets a public certificate from Let's Encrypt by itself: point the domain's DNS records at the ingress machines and leave port 80 or 443 open to the internet. The cluster gets one certificate for each domain, serves it from every ingress machine and renews it. When something is wrong, `nca app status` and `nca cert list` say what to do.

To serve a certificate you already hold, such as one from your organization's CA, add its files. Matching routes switch to it without a deploy.

```sh
nca cert add site.crt chain.crt site.key
nca cert list
```

See [certificates](docs/api/v3.md#certificates).

### Usage, prices and quotas

The cluster measures usage and posts it to one HTTPS URL. It keeps no prices and, once a report is delivered, no usage: your receiver prices what it gets and keeps what it needs.

```python
from nabedra_container_apps import App, Cluster, Secret, UsageWebhook

with Cluster.from_env() as cluster:
    cluster.secrets.set("usage-signing-key", signing_key)       # the key your receiver checks with
    cluster.deploy(
        UsageWebhook(url="https://billing.example.com/nca/usage", secret=Secret("usage-signing-key"),
                     every="60s", split_by="account"),
        App("api", image="ghcr.io/acme/api:2", scale=3, reserved_cpu=0.5, max_cpu=2,
            reserved_memory="512Mi", max_memory="1Gi", labels={"account": "acct_42", "env": "prod"}),
    )
```

Every 60 seconds the cluster posts signed batches of at most 100 records. A record is one app, job, volume, sandbox or machine under one set of labels, with `start`, `end`, the non-zero quantities used in between (`pod_ms`, `cpu_reserved_core_ms`, `cpu_used_core_ms`, `memory_reserved_mib_ms`, `ingress_bytes`, `egress_bytes`, `private_bytes`, `disk_mib_ms`, ...) and what it `held` at `end`. With `split_by="account"`, one batch never mixes two accounts, and its `split` names the account. A batch is sent again with the same `id` and the same bytes until the receiver answers `2xx`, so the receiver deduplicates on that `id`. The [usage webhook API](docs/api/v3.md#usage-webhook) lists every field.

A receiver as an AWS Lambda function behind a function URL, with a DynamoDB table `usage_batches` (key `id`) and a table `balances` (key `account`):

```python
import base64
import os
from decimal import Decimal

import boto3
from nabedra_container_apps import AuthenticationError, ValidationError, webhook

SIGNING_KEY = os.environ["NCA_USAGE_SIGNING_KEY"]            # the value of the secret "usage-signing-key"
HOUR = Decimal(3_600_000)                                    # quantities are per millisecond
PRICES = {                                                   # your prices, per unit of the record
    "cpu_reserved_core_ms":   Decimal("0.040") / HOUR,        # 0.040 per core-hour
    "memory_reserved_mib_ms": Decimal("0.005") / HOUR / 1024, # 0.005 per GiB-hour
    "egress_bytes":           Decimal("0.09") / 2**30,        # 0.09 per GiB
}
dynamodb = boto3.client("dynamodb")


def handler(event, context):
    body = base64.b64decode(event["body"]) if event.get("isBase64Encoded") else event["body"]
    try:
        batch = webhook.verify_usage(body, event["headers"], secret=SIGNING_KEY)
    except (AuthenticationError, ValidationError):
        return {"statusCode": 401}
    if batch.split is None:                                  # machines, workloads without an account, tests
        return {"statusCode": 200}
    cost = sum(PRICES.get(name, 0) * amount                  # keys without a price cost nothing
               for record in batch.records for name, amount in record.usage.items())
    try:
        dynamodb.transact_write_items(TransactItems=[
            {"Put": {"TableName": "usage_batches", "Item": {"id": {"S": batch.id}},
                     "ConditionExpression": "attribute_not_exists(id)"}},
            {"Update": {"TableName": "balances", "Key": {"account": {"S": batch.split}},
                        "UpdateExpression": "ADD spent :cost",
                        "ExpressionAttributeValues": {":cost": {"N": f"{cost:f}"}}}},
        ])
    except dynamodb.exceptions.TransactionCanceledException as error:
        if error.response["CancellationReasons"][0]["Code"] != "ConditionalCheckFailed":
            raise                                            # not a repeat: answer 5xx, the cluster retries
    return {"statusCode": 200}                               # a repeat of a recorded batch is acknowledged too
```

The batch id and the charge commit together, so a batch the cluster sends twice is charged once. A key the receiver has no price for, such as `cpu_used_core_ms` here, is ignored; new keys may appear in later versions.

The cluster reports after the fact. What bounds an account between two reports is a quota on its label: the apps and jobs with that label may hold at most this much, counted at each pod's `max_cpu` and `max_memory`.

```python
with Cluster.from_env() as cluster:
    cluster.quotas.set({"account": "*"}, cpu=2, memory="4Gi", pods=4)        # every account without its own
    cluster.quotas.set({"account": "acct_42"}, cpu=8, memory="32Gi", pods=50)
    quota = cluster.quotas.get({"account": "acct_42"})
    print(quota.cpu, quota.held.max_cpu, quota.held.pods)
```

```sh
nca quota set 'account=*' --cpu 2 --memory 4Gi --pods 4
nca quota set account=acct_42 --cpu 8 --memory 32Gi --pods 50
nca quotas
```

A pod that would take the account over its quota stays pending, and its reason says so: `account=acct_42 holds 7.5 of its quota of 8 cores and this pod needs 1`. Lowering a quota does not stop a running pod; `cluster.apps.stop(id)` does. The most an account can run up between reports is the cost per second of its full quota × (`every` + the time your receiver takes to act): 8 cores at 0.04 per core-hour, 60 s and 5 s to act, is 8 × 0.04 / 3600 × 65 ≈ 0.006.

To divide a cluster between teams or environments, limit what their pods reserve instead. Each pod counts with at least 0.05 CPU and 64 MiB, and what it may take at most counts for nothing:

```sh
nca quota set env=production --reserved-cpu 4 --reserved-memory 8Gi
```

Give the receiver its own key, `nca token create --scope billing`: it may set and read quotas, read the usage webhook's status, list apps, and stop and start them, and nothing else.

```python
def stop_account(cluster, account):                          # called by the receiver with a billing key
    cluster.quotas.set({"account": account}, pods=0)         # nothing new starts
    for app in cluster.apps.list(labels={"account": account}):
        cluster.apps.stop(app.id)                            # what runs, stops
```

### Automation

Ordinary event jobs receive `NCA_EVENT`. Explicit infrastructure jobs can receive a short-lived credential for the request. Configure only trusted images as responders. On AWS [two are ready-made](#machines-and-disks-on-aws); elsewhere, or for your own rules, write a `Job` with `infrastructure=True`. Webhooks deliver signed notifications independently.

### Link the cluster to a website

A platform can control your cluster from its website. The website gives you a token. Run this on the first machine:

```sh
sudo nca setup TOKEN
```

This does what `nca setup` does and links the cluster to the website. The cluster is called what the website calls it, unless you give `--name`. Other machines join as in any cluster. On a controller of a cluster that already runs, the same command only adds the link. If it is interrupted, run it again with the same token. Once the cluster is linked the token is worthless, so it does not matter that it stays in your shell's history.

The cluster calls the website over HTTPS, never the other way round. No port has to be open to the website, so this works in a private network that can only reach it.

The website can do what an API key of the token's scope can do: `admin`, `read`, `infrastructure`, `billing`, or `deploy` for named workloads. You choose the scope on the website, and `nca setup` prints it. Whatever the scope, the website cannot take a backup, issue or revoke API keys, invite a controller, or add or remove links.

```sh
sudo nca link list                         # website, scope, state, last answer
sudo nca link remove link_3f9a1c2b7d40
```

```python
with Cluster.from_env() as cluster:
    for link in cluster.links.list():
        print(link.id, link.url, link.scope, link.state, link.reason, link.last_answer_at)
    cluster.links.remove("link_3f9a1c2b7d40")
```

Removing a link ends the website's access, also while the website is down, and leaves apps, jobs and machines as they are. Worker invites the website made before stay valid until they are used or expire; `nca token list` shows them and `nca token revoke` ends them. See the [cluster links API](docs/api/v3.md#cluster-links).

### Backup and restore

A backup holds the cluster state: declarations and their history, secrets, quotas, events and
run history, the certificates with their keys, and the root that signs `https="internal"`
certificates. The file also has the key that opens them, so keep it as you would keep those keys.
It does not hold the data in volumes. A restored cluster does not send the usage
the backup held: it discards it, starts a new series of batch ids and meters again from the
restore.

```sh
sudo nca cluster backup --out cluster.db
sudo nca cluster restore-authority --out authority.json     # prints its SHA-256
```

Keep `authority.json` and its SHA-256 apart from the backup. To restore, start a new cluster on
a fresh machine:

```sh
sudo nca setup --restore cluster.db \
  --restore-authority authority.json --restore-authority-sha256 "$AUTHORITY_SHA256"
```

The restored cluster has a new CA and prints a new API key; every key and token issued before
the backup is refused, and every other machine joins again with a new token. It has no links
either: link it again with a new token from the website. A backup that was changed or damaged is
refused before anything is written.

## CLI at a glance

Use `nca --help` for commands and `--json` for machine-readable output. Admin commands use a named `--context`, the current context or the local socket.

```sh
nca cluster status
nca machines
nca apps
nca app status worker
nca app set-max-runtime worker 3h
nca app set-max-runtime worker none
nca jobs
nca volumes --state retained
nca usage status
nca quotas
nca link list
```

## Requirements and limits

- **Machines**: Linux with systemd, Docker Engine 23.0 or later (API 1.42), a kernel with
  WireGuard, `br_netfilter` and the nftables `inet` family, and the programs `nft`
  (`nftables`) and `ip` (`iproute2`); x86_64 or arm64. `nca setup` and `nca join` check these
  first, and refuse, naming what is missing. The program `wg` is not needed. The release
  binaries need glibc 2.35 or later. Each cluster checks daily for [signed updates](docs/api/v3.md#updates).
  Controllers update one at a time, followed by workers. NCA refuses an unsupported data directory
  or backup before using it. Network bytes per pod are counted with nftables
  dynamic sets in the `inet` family.
- **Network**: between machines, TCP and UDP 7400 (API, calls between machines, membership)
  and UDP 51820 (WireGuard). Ingress machines take TCP 80 and 443
  ([all listening ports](docs/api/v3.md#listening-ports)). Clients reach a controller
  on TCP 7400; the admin certificate covers the advertised IP and the names given with
  `--admin-san` at `nca setup`.
- **Ingress machines** run [NCA’s built-in ingress](docs/api/v3.md#the-ingress) on ports 80 and 443.
  It keeps serving while the daemon restarts.
- **Clients**: the CLI runs on Linux, macOS and Windows. The SDK runs anywhere with Python 3.11 or later.
- **Data**: a local persistent volume stays on its machine: if the machine is lost, its slot
  waits rather than starting with empty data. Volume snapshots are not taken; snapshot cloud
  disks with your own tooling.
- **Requests**: a request is held only while its app wakes from zero pods, for at most 30 seconds,
  or while an update of an app with a disk changes its pod, for at most 15. With pods running
  nothing queues requests, and there is no per-pod request limit.
- **Not supported**: interactive `exec` into a container, GPU scheduling, several containers in
  one pod, custom roles (scopes are `admin`, `read`, `infrastructure`, `deploy`, `billing`,
  `join-as-worker`, `join-as-controller`), prices or usage history in the cluster (a usage
  webhook receiver keeps them), quotas on disk or network bytes, refreshing short-lived registry tokens other than ECR (use `Login` with a
  long-lived token for ACR or GAR), several machine pools, changing the admin certificate names
  after `nca setup`, and managing external DNS or load balancers. ECR pulls were verified against
  a stand-in endpoint, not against AWS.

## More

- [Python SDK](sdk/python/README.md): workload and administration examples.
- [Admin API](docs/api/v3.md) for routes and permissions.
- [Documentation](https://github.com/nabedra/docs/tree/main/container-apps): guides,
  troubleshooting and references (the Container Apps pages of the Nabedra docs site).
- [AWS helpers](aws-handler/README.md) for workers, shared internet access, disks and permissions.

## Repository layout

```text
daemon/        Rust daemon and CLI (crate nabedra-container-apps, binary nca)
sdk/python/    Python SDK (nabedra-container-apps on PyPI)
sdk/typescript/ The sandbox SDK for Node.js
aws-handler/   The image behind aws.Machines, aws.Nat and aws.Volumes, and their IAM policies
docs/api/      Admin API contract
docs/product/  Use cases, journeys and architecture
```

## License

Nabedra Container Apps is licensed under the Functional Source License, Version 1.1, with Apache 2.0 as the future license (FSL-1.1-ALv2). You may use, copy, modify and redistribute it for any purpose, including internal and commercial use, except offering it as a product or service that competes with it. Each version becomes available under the Apache License, Version 2.0 two years after its release. See [LICENSE](LICENSE) for the full terms.
