# Nabedra Container Apps

Nabedra Container Apps is a lightweight container orchestrator, a simpler alternative to Kubernetes. Every machine runs the same daemon. No machine is permanently privileged, the cluster keeps its own state, and the client you deploy from can disconnect at any time, even in the middle of a rollout.

It comes as two products:

- **`nca`**, a Rust daemon with a built-in CLI. You install it on every machine. It handles membership, consensus, scheduling, containers, networking, routing, jobs and events.
- **`nabedra_container_apps`**, a Python SDK with no dependencies outside the standard library. It describes the infrastructure you want and administers a running cluster. It schedules nothing, runs no containers and keeps no state file.

The CLI and the SDK are two clients of one admin API (version 2): HTTP/1.1 and JSON over TLS, with an API key as the bearer.

## Install

On every machine, use Linux with systemd, Docker Engine, nftables, kernel WireGuard support, and the `wg` command from `wireguard-tools`. Permit traffic between the machines' advertised addresses on WireGuard UDP 51820 as well as the daemon's TCP and UDP port (7400 by default). `wireguard_port` in `/etc/nca/config.json` changes the local WireGuard port and is advertised to peers automatically.

```sh
cargo install nabedra-container-apps     # installs the nca binary
```

Or take a prebuilt Linux binary (`nca-x86_64-linux` or `nca-aarch64-linux`, glibc 2.35 or later) from the GitHub release and check it against the release's `SHA256SUMS`:

```sh
sha256sum -c --ignore-missing SHA256SUMS
sudo install -m 0755 nca-x86_64-linux /usr/local/bin/nca
```

On the machine you administer from (Python 3.11 or later, any OS):

```sh
pip install nabedra-container-apps
```

## How it works

1. **Install.** `sudo nca install` writes the systemd unit and starts the daemon, uninitialised.
2. **Init.** On the first machine, `sudo nca init --name production --advertise 10.0.1.10:7400` creates the cluster CA, the cluster keys and a one-voter Raft group, and prints one API key (`nca_v1....`). The key is shown once. `nca init` also saves it as the current CLI context on that machine. `--admin-san NAME` (repeatable) adds names to the admin certificate. `--reserve-cpu`, `--reserve-memory` and `--reserve-disk` keep that much of the machine for the system.
3. **Join.** An administrator issues `nca token create --scope join-as-worker` for an ordinary worker or `nca token create --scope join-as-controller` for a trusted controller. `nca machine invite --role worker|controller [--bootstrap-out FILE]` does the same and can also write a bootstrap script. On each new machine, run `sudo nca join --peer 10.0.1.10:7400 --token-stdin` and pass the token on stdin. Only trusted controllers are eligible to become Raft voters or standbys. The cluster uses one voter until three trusted controllers have joined, then three voters plus up to two standbys.
4. **Connect.** From another machine, run `nca context add production --endpoint 10.0.1.10:7400 --api-key-stdin` and pass the key on stdin. The key carries the cluster CA, so there is no separate CA file to copy. The SDK takes the same endpoint and key.
5. **Deploy.** `nca app deploy -f app.json` (or the SDK's `apps.deploy`) commits the app's declaration and returns a deployment. Add `--wait 5m` to follow it until it is ready. The leader schedules the pods. Each machine sees its own pods, pulls the images and starts the containers. Readiness opens DNS (`<app>.internal`) and the Caddy routes.

### Cut over from a legacy cluster

Schedule a maintenance window, stop and fence the old deployment, and block its VXLAN UDP port between machines (4789 by default). Install WireGuard support and initialise a fresh cluster. Enrol controllers explicitly, deploy the apps again, and provision newly issued application secrets and registry credentials. Withdraw the old admin and join tokens and update clients to trust the new cluster CA. Legacy databases and backups created before separate worker trust require a fresh deployment.

Each machine keeps its own WireGuard private key under its local data directory (`/var/lib/nca/overlay.key` by default, mode `0600`). To rotate it, stop `nca` on that machine, move the current key into restricted storage, and start `nca`. It generates and publishes a replacement. Traffic to that machine can pause while peers apply the update.

### Restore a backup

Keep the current restore authority and its SHA-256 in protected deployment storage outside the backup. Export an updated authority from a healthy control-plane voter after a trust change. Use that independently maintained SHA-256 when recovering, even when the data backup is older.

```sh
nca cluster backup --out cluster.db
nca cluster restore-authority --out current-restore.json    # prints its SHA-256
sudo nca init --name recovered --advertise 10.0.1.10:7400 --restore cluster.db \
  --restore-authority current-restore.json --restore-authority-sha256 "$CURRENT_AUTHORITY_SHA256"
```

On a controller, `nca cluster backup` asks the local daemon to write the file. Through a context, it downloads the backup from the voter it reaches. Stop and fence the old deployment before serving from the restored cluster. Restore keeps the cluster ID, workload configuration and vault data, and issues fresh signing roots and a new API key. Recreate client contexts and re-enrol machines with fresh identities and tunnel keys. Previous placements remain fenced until the operator verifies that the old containers stopped. Volumes on former machines require operator recovery.

## Example

```python
import os
from nabedra_container_apps import (
    App, Autoscale, Cluster, Connection, Cron, PodSpec, Route, Secret, Volume,
)

web = App(
    "web",
    pod_spec=PodSpec(
        image="ghcr.io/acme/web:1.4.2",
        cpu=0.5,
        memory="512Mi",
        env={"API_URL": "http://api.internal:8080"},
        health="/healthz",
    ),
    scale=Autoscale(min=2, max=20),                     # CPU-driven, 70 % by default
    routes=[Route("app.example.com")],
    volumes={"/var/cache/web": Volume("cache")},          # ephemeral scratch space per pod
)
api = App(
    "api",
    pod_spec=PodSpec(
        image="ghcr.io/acme/api:1.4.2",
        env={"DATABASE_PASSWORD": Secret("db-password")},  # a reference, never the value
    ),
    scale=3,
)
db = App(
    "db",
    pod_spec=PodSpec(image="postgres:16", port=5432, memory="2Gi"),
    volumes={"/var/lib/postgresql/data": Volume("pgdata", type="persistent", size="50Gi")},
)

with Cluster("https://10.0.1.10:7400", api_key=os.environ["NCA_API_KEY"]) as cluster:
    cluster.secrets.set("db-password", os.environ["DB_PASSWORD"])

    revision = cluster.status().revision
    deployment = cluster.deploy(web, api, db, expected_revision=revision)  # one atomic commit
    for change in deployment.changes:
        print(change.action, change.kind, change.resource_id)
    deployment.wait_ready(timeout="5m")

    cluster.connections.deploy(Connection("web", "api"))  # web may reach api.internal
    cluster.connections.deploy(Connection("api", "db"))

    cluster.crons.deploy(Cron(
        "nightly-cleanup",
        pod_spec=PodSpec(image="ghcr.io/acme/api:1.4.2", command=["/app/cleanup"]),
        schedule="0 3 * * *",
        timeout="10m",
    ))

    for pod in cluster.apps.pods("api"):
        print(pod.id, pod.machine_id, pod.status)

    with cluster.watch(events=["app.*", "pod.failed"]) as events:
        for event in events:
            print(event.type, event.data)
```

`deploy()` is an upsert: apps you do not pass stay as they are, and `cluster.apps.remove("web")` deletes one explicitly. `app.to_dict()` is exactly the JSON that `nca app deploy -f app.json` reads and `PUT /v2/apps/{id}` takes. Every write the SDK sends carries an `Idempotency-Key`, and a write whose answer is lost is retried with the same key, so it applies once. `expected_revision=` makes a deploy fail with `ConflictError` if someone else committed a change first. The [SDK README](sdk/python/README.md) covers every collection.

## CLI equivalents

```sh
nca app deploy -f app.json [--expected-revision N] [--refresh-images] [--wait 5m]
nca app status web
nca app pods web
nca app logs web --follow
nca app history web
nca app rollback web 3
nca app stop web && nca app start web
nca cron deploy -f nightly.json && nca cron trigger nightly
nca connection deploy web db             # web may open connections to db
nca secret set db-password --value-stdin < password.txt
nca machines
nca machine drain 0000000000000002 --timeout 10m
nca machine invite --role worker --label tier=gold --bootstrap-out join.sh
nca events --follow
nca token create --scope read --expires-in 24h
```

A `-f` file holds exactly the JSON the SDK's `to_dict()` writes. Every command accepts `--json`, which prints the API's response body. Errors print as `error: <code>: <message> (request <id>)`. Secrets, passwords, tokens and keys are read from stdin and never echoed. Every write carries an `Idempotency-Key`, and a write whose outcome is unknown is retried with the same key. The daemon commands (`install`, `uninstall`, `status`, `init`, `join`, `machine leave`, `webhook`, `events --daemon`) talk to the local daemon over `/run/nca/nca.sock`. All the others use the admin API through the current context (`nca context add|use|list`), or the local socket when no context is selected. `nca uninstall --purge` removes everything the daemon created on the machine: containers, the Docker network, nftables tables, the WireGuard device and the data directories.

## Features

- Machine install, init, join and leave. SWIM membership, Raft-replicated state (OpenRaft on SQLite), and control-plane backup and restore (`nca cluster backup --out FILE`, `nca init --restore FILE`).
- Blueprint plan, apply, history and rollback.
- Apps, pods, scaling and rolling updates. Health checks, lifecycle hooks and `depends_on`.
- A scheduler that handles resources, pack and spread, isolation, selectors and distinct machines.
- The Docker runtime, private registries (username with a password or a token) and logs.
- A routed WireGuard overlay for cross-host pod and Caddy upstream traffic, internal DNS (`<pod>.<app>.internal`), `Connection` policies enforced with nftables, and public routes with HTTPS through Caddy.
- Secrets. Local and operator-mounted shared volumes. Jobs, crons and events.
- Planned but cut first if time runs short: machine autoscaling requests, custom roles, `exec`, cells as placement domains, cluster webhooks and pod autoscaling. When a cluster does not ship one of these, the SDK call raises `UnavailableError`.

## Limitations

- **Trust model.** Trusted control-plane hosts hold the signing and vault keys and can decrypt the cluster's secrets. Workers use a locally generated certificate key and receive only secret versions pinned to their current allocations, over mutual TLS. Worker caches use per-machine encryption keys. A worker can retain values it received while authorized. SWIM uses per-machine packet signatures. Receivers require quorum-backed worker authorization for RPC, gossip and WireGuard and may rely on a cached grant only until its original deadline, at most 15 minutes. Admin tokens are stored hashed, and secret values are encrypted before they enter the Raft log.
- **One Raft group.** The whole cluster is a single consensus group. A cell is only a placement domain inside it. Per-machine cost does not grow with cluster size, but the leader's scheduling throughput and view fan-out set a ceiling that has not been measured. The test suite covers 2,000 members for membership and 200 machines with 5,000 instances for the control plane. Larger sizes are unverified.
- **Failure handling.** Instances without persistent volumes are rescheduled after a machine has been unreachable for 60 s. Instances with a persistent volume are never moved automatically. They show `Unknown` until the operator runs `nca machine remove ID --force`.
- **Deferred features.** Independent Raft groups per cell, cross-cell routing and quotas. Volume snapshots, named networks and cloud block-storage drivers. GPU scheduling and interactive `exec`. Registry credential providers (ECR, ACR, GAR). Wake from zero replicas on request. Shared certificate storage across ingress machines. Rolling daemon upgrades with mixed versions. A remote CLI on macOS and Windows. The SDK handles remote administration from any OS.

## Guarantees

The guarantees and the tests that check them are in [`docs/guarantees.md`](docs/guarantees.md), the test rubrics and their evidence are under [`docs/testing/`](docs/testing/), and the plan is [`plans/1.0.0.md`](plans/1.0.0.md).

## Repository layout

```text
daemon/        Rust daemon and CLI (crate nabedra-container-apps, binary nca)
sdk/python/    Python SDK (nabedra-container-apps on PyPI)
scripts/live/  Three-machine live check
plans/         Design plans
```

## License

[MIT](LICENSE)
