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

**[1.2.2](docs/release-1.2.2.md).** The daemon, CLI and Python client use [admin API v3](docs/api/v3.md). 1.2.2 bounds the number of machines with `MachineScale`, wakes a web app from zero pods on a request, and pulls private images with credentials declared on the image. It reads no state written by an earlier version: start a new cluster. The [release review](docs/testing/1.2.2/daemon/STATUS.md) tracks outstanding release checks. Earlier notes: [1.2.0](docs/release-1.2.md), [1.2.1](docs/release-1.2.1.md) (your own certificates).

## Quickstart

This takes two Linux machines, `10.0.1.10` and `10.0.1.11` (replace them with yours), and a
computer with Python 3.11. Check [Requirements](#requirements-and-limits) first.

### 1. Install `nca` on both machines

Build this checkout on Linux with Rust 1.94.1 and install the binary on each machine.

```sh
cargo build --manifest-path daemon/Cargo.toml --release --locked
sudo install -m 0755 daemon/target/release/nca /usr/local/bin/nca
sudo nca install
```

### 2. Create the cluster on the first machine

```sh
sudo nca init --name demo --advertise 10.0.1.10:7400
```

```text
initialised cluster 3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10
machine         00000000000000a1
ca fingerprint  ...
api key         nca_v1.eyJ2...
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
`nca join` change it. Workloads can select machines with `requires={"capacity_type": "spot"}`.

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

Each API replica reserves half a core and 512 MiB. Three need 1.5 cores and 1.5 GiB. During a rollout a fourth needs another reservation. A missing maximum caps that resource at the reservation. A portless worker becomes ready when its process runs. Its two-hour budget starts when the first replica runs. After expiration the cluster suspends the app and gives its processes five minutes to shut down.

### Scaling and private images

Scaling happens at two levels. An app scales its pods with `scale=` or `Autoscale`. The cluster bounds its workers with one `MachineScale`, and an infrastructure responder boots and terminates hosts when the cluster asks through `capacity.needed` and `machine.idle`.

```python
from nabedra_container_apps import App, Autoscale, Cluster, Job, MachineScale, PrivateImage, Secret
from nabedra_container_apps.aws import IAM

ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com"
ecr = IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"))   # IAM() uses the machine's role

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=2, max=20),
        Job("nca-machines", image=PrivateImage(f"{ECR}/nca-machines:1.0", credentials=ecr),
            on=["capacity.needed", "machine.idle"], infrastructure=True),
        App("web", image=PrivateImage(f"{ECR}/web:3", credentials=ecr), routes=["example.com"],
            scale=Autoscale(min=0, max=20)),
    )
```

Two workers stay warm even with no pods on them, and the cluster never asks for more than 20. `web` stops its last pod a little over five minutes after its last request. The next request to `example.com` starts one pod and is served by it, after as long as the image takes to start on the machine; if the pod is not ready within 30 seconds the request gets `503` with `Retry-After: 5`. Set the secret first with `cluster.secrets.set("aws-secret-key", value)`. A private image on any other registry uses `PrivateImage(ref, credentials=Login(username=..., password=Secret("name")))`. See [release 1.2.2](docs/release-1.2.2.md).

### Networking and storage

Apps expose their primary port to explicitly granted sources. For example, `connects_to=["api", "statsd/udp"]` permits the source to connect to `api.internal` over TCP and `statsd.internal` over UDP. A serving replica also has a zero-based slot address such as `0.api.internal` and receives `NCA_SLOT`. See [networking and storage](plans/1.2.0/networking-and-storage.md) for grant removal, storage classes and retention.

Persistent and shared storage require an infrastructure responder. A `local` volume pins a slot to one machine. Removing an app can leave billable retained data. Inspect `cluster.volumes.list(state="retained")` and review physical IDs before adoption or irreversible deletion.

### Your own certificates

Routes get a public certificate through ACME by default. To serve a certificate you already hold, such as one from your organization's CA, add its files. Matching routes switch to it without a deploy.

```sh
nca cert add site.crt chain.crt site.key
nca cert list
```

See [release 1.2.1](docs/release-1.2.1.md) and the [certificates API](docs/api/v3.md#certificates).

### Automation

Ordinary event jobs receive `NCA_EVENT`. Explicit infrastructure jobs can receive a short-lived credential for the request. Configure only trusted images as responders. The [AWS responder](aws-handler/README.md) requires its own cloud permissions and a verified image. Webhooks deliver signed notifications independently.

### Backup and restore

A backup holds the cluster state: declarations and their history, secrets, usage, events and
run history. It does not hold the data in volumes.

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
```

## Requirements and limits

- **Machines**: Linux with systemd, Docker Engine 23.0 or later (API 1.42), a kernel with
  WireGuard, `br_netfilter` and the nftables `inet` family, and the programs `wg`
  (`wireguard-tools`), `nft` (`nftables`) and `ip` (`iproute2`); x86_64 or arm64. `nca install`,
  `nca init` and `nca join` check these first and refuse, naming what is missing. The release
  binaries need glibc 2.35 or later. Every machine runs the identical `nca` version: a daemon
  refuses peers of any other version, so there are no rolling upgrades. 1.2.2 reads no state
  of an earlier version: start a new cluster.
- **Network**: between machines, TCP and UDP 7400 (API, calls between machines, membership)
  and UDP 51820 (WireGuard). Ingress machines take TCP 80 and, while a route uses HTTPS, TCP and
  UDP 443 ([all listening ports](docs/api/v3.md#listening-ports)). Clients reach a controller
  on TCP 7400; the admin certificate covers the advertised IP and the names given with
  `--admin-san` at `nca init`.
- **Ingress machines** need `caddy:2.10.2` and
  `coredns/coredns:1.13.1`. The daemon uses the local copies when available.
  On isolated networks, preload both trusted images in Docker before enrollment.
- **Clients**: the CLI runs on Linux. The SDK runs anywhere with Python 3.11 or later.
- **Data**: a local persistent volume stays on its machine: if the machine is lost, its slot
  waits rather than starting with empty data. Volume snapshots are not taken; snapshot cloud
  disks with your own tooling.
- **Requests**: nothing queues them. A request is held only while its app wakes from zero pods,
  for at most 30 seconds; with pods running there is no per-pod request limit.
- **Not supported**: interactive `exec` into a container, GPU scheduling, several containers in
  one pod, custom roles (scopes are `admin`, `read`, `infrastructure`, `deploy`, `join-as-worker`,
  `join-as-controller`), refreshing short-lived registry tokens other than ECR (use `Login` with a
  long-lived token for ACR or GAR), several machine pools, changing the admin certificate names
  after `nca init`, and managing external DNS or load balancers. ECR pulls were verified against
  a stand-in endpoint, not against AWS.

## More

- [Python SDK](sdk/python/README.md): workload and administration examples.
- [Admin API v3](docs/api/v3.md): new routes and permissions.
- [Documentation](https://github.com/nabedra/docs/tree/main/container-apps): guides,
  troubleshooting and references (the Container Apps pages of the Nabedra docs site).
- [AWS handler](aws-handler/README.md): EC2 machines within the `MachineScale` bounds, and EBS/EFS volumes.

## Repository layout

```text
daemon/        Rust daemon and CLI (crate nabedra-container-apps, binary nca)
sdk/python/    Python SDK (nabedra-container-apps on PyPI)
aws-handler/   Reference handler for EC2, EBS and EFS
docs/api/      Admin API v3 contract
plans/1.2.0/   Interface specification
```

## License

Nabedra Container Apps is licensed under the Functional Source License, Version 1.1, with Apache 2.0 as the future license (FSL-1.1-ALv2). You may use, copy, modify and redistribute it for any purpose, including internal and commercial use, except offering it as a product or service that competes with it. Each version becomes available under the Apache License, Version 2.0 two years after its release. See [LICENSE](LICENSE) for the full terms.
