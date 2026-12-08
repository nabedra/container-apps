# Nabedra Container Apps

Nabedra Container Apps is a lightweight container orchestrator, a simpler alternative to Kubernetes. Every machine runs the same daemon. No machine is permanently privileged, the cluster keeps its own state, and the client you deploy from can disconnect at any time, even in the middle of a rollout.

It comes as two products:

- **`nca`**, a Rust daemon with a built-in CLI. You install it on every machine. It handles membership, consensus, scheduling, containers, networking, routing, jobs and events.
- **`nabedra_container_apps`**, a Python SDK with no dependencies outside the standard library. It describes the infrastructure you want and administers a running cluster. It schedules nothing, runs no containers and keeps no state file.

The CLI and the SDK are two clients of one admin API: HTTP/1.1 and JSON over TLS, with a bearer token.

## Install

On every machine, use Linux with systemd, Docker Engine, nftables, kernel WireGuard support, and the `wg` command from `wireguard-tools`. Permit traffic between the machines' advertised addresses on WireGuard UDP 51820 as well as the daemon's TCP and UDP port (7400 by default). `wireguard_port` in `/etc/nca/config.json` changes the local WireGuard port and is advertised to peers automatically.

```sh
cargo install nabedra-container-apps     # installs the nca binary
```

On the machine you administer from (Python 3.9 or later, any OS):

```sh
pip install nabedra-container-apps
```

## How it works

1. **Install.** `sudo nca install` writes the systemd unit and starts the daemon, uninitialised.
2. **Init.** On the first machine, `sudo nca init --name production --advertise 10.0.1.10:7400` creates the cluster CA, the cluster keys, a one-voter Raft group and an admin token.
3. **Join.** An administrator issues `nca token create --scope join` for an ordinary worker or `nca token create --scope join-control-plane` for a trusted controller. On each new machine, run `sudo nca join --peer 10.0.1.10:7400 --token-stdin` with the appropriate token. Only trusted controllers are eligible to become Raft voters or standbys. The cluster uses one voter until three trusted controllers have joined, then three voters plus up to two standbys.
4. **Connect.** From a laptop, connect with one or more control-plane endpoints and the admin token. One reachable endpoint is enough.
5. **Apply.** `cluster.apply(blueprint)` commits a new blueprint revision and returns. The leader schedules the instances. Each machine sees its own instances, pulls the images and starts the containers. Readiness opens DNS and the Caddy routes.

### Cut over from a legacy cluster

Schedule a maintenance window, stop and fence the old deployment, and block its VXLAN UDP port between machines (4789 by default). Install WireGuard support and initialise a fresh cluster. Enrol controllers explicitly, reapply the blueprints, and provision newly issued application secrets and registry credentials. Withdraw the old admin and join tokens and update clients to trust the new cluster CA. Legacy databases and backups created before separate worker trust require a fresh deployment.

Each machine keeps its own WireGuard private key under its local data directory (`/var/lib/nca/overlay.key` by default, mode `0600`). To rotate it, stop `nca` on that machine, move the current key into restricted storage, and start `nca`. It generates and publishes a replacement. Traffic to that machine can pause while peers apply the update.

### Restore a backup

Keep the current restore authority and its SHA-256 in protected deployment storage outside the backup. Export an updated authority from a healthy control-plane voter after a trust change. Use that independently maintained SHA-256 when recovering, even when the data backup is older.

```sh
nca cluster backup cluster.db
nca --json cluster restore-authority current-restore.json
sudo nca init --name recovered --advertise 10.0.1.10:7400 --restore cluster.db \
  --restore-authority current-restore.json --restore-authority-sha256 "$CURRENT_AUTHORITY_SHA256"
```

Stop and fence the old deployment before serving from the restored cluster. Restore keeps the cluster ID, workload configuration and vault data, and issues fresh signing roots and an admin token. Recreate client contexts and re-enrol machines with fresh identities and tunnel keys. Previous placements remain fenced until the operator verifies that the old containers stopped. Volumes on former machines require operator recovery.

## Example

```python
from nabedra_container_apps import (
    App, Blueprint, Cluster, Connection, Credentials, HealthCheck, Lifecycle,
    Mount, Placement, Pod, Resources, Route, Secret, Volume, Job, Cron,
)

web = App(
    "web",
    placement=Placement(strategy="spread"),
    secrets={"DATABASE_PASSWORD": Secret("db-password")},
    volumes=[Volume("cache", type="ephemeral")],
    pods=[
        Pod(
            "api",
            image="ghcr.io/acme/api:1.4.2",
            replicas=2,
            resources=Resources(cpu=0.5, memory="512Mi"),
            ports=[8080],
            mounts=[Mount("cache", "/var/cache/api")],
            readiness=HealthCheck.http("/healthz", port=8080),
            lifecycle=Lifecycle(on_drain=["/app/drain"], grace_period="30s"),
        ),
        Pod("worker", image="ghcr.io/acme/worker:1.4.2", depends_on=["api"]),
    ],
    routes=[Route("public", domain="app.example.com", target="api:8080")],
    jobs=[Job("cleanup", image="ghcr.io/acme/api:1.4.2", command=["/app/cleanup"], timeout="10m")],
    crons=[Cron("nightly-cleanup", schedule="0 3 * * *", job="cleanup", concurrency="forbid")],
)
blueprint = Blueprint(
    apps=[web],
    connections=[Connection(source="web/worker", target="web/api", ports=[8080])],
)
blueprint.validate()                      # names, references, durations and sizes, client-side

cluster = Cluster.connect(
    ["10.0.1.10:7400", "10.0.1.11:7400", "10.0.1.12:7400"],
    Credentials.from_token(admin_token, ca="cluster-ca.pem"),
)
cluster.secrets.set("db-password", db_password)   # the value never appears in a blueprint

print(cluster.plan(blueprint).changes)    # what would change; mutates nothing
revision = cluster.apply(blueprint)       # commits a revision and returns
cluster.wait_ready(timeout="5m")

api = cluster.apps.get("web").pods.get("api")
api.scale(4)
for instance in api.instances():
    print(instance.name, instance.machine_id, instance.status)

for event in cluster.watch(events=["pod.ready", "pod.failed"]):
    print(event.type, event.data)
```

`blueprint.save("blueprint.json")` writes the same JSON that `nca blueprint apply` reads and `GET /v1/blueprint` returns. Every write the SDK sends carries an `Idempotency-Key`, so retrying after a lost answer (`UnknownOutcomeError`) is safe. `expected_revision=` makes an apply fail with `ConflictError` if someone else committed a revision first.

## CLI equivalents

```sh
nca blueprint plan blueprint.json
nca blueprint apply blueprint.json [--expected-revision N] [--prune]
nca blueprint history
nca blueprint rollback 3
nca secret set db-password < password.txt
nca pod scale web/api --replicas 4
nca pod logs web/api/0 --follow
nca machines list
nca machine drain 0000000000000002
nca events watch
nca token create --scope read --ttl 24h
```

Every command accepts `--json`. The daemon commands (`install`, `init`, `join`, `status`, `logs`) talk to the local daemon over `/run/nca/nca.sock`. All the others use the admin API, locally or through a context (`nca context add NAME --endpoint ADDR`). The SDK reads the same contexts (`Cluster.load_profile(name)`).

## Cron recovery after an outage

Crons normally replay unresolved scheduled times in order. If an operator wants to coalesce a backlog, a recovery cutoff records only the latest unresolved scheduled time through that cutoff and applies the cron's concurrency policy. Already committed occurrences and runs stay in place.

Read the current fence and choose a Unix-millisecond cutoff at least 5 seconds behind the leader's time. Use the same values when retrying after an unknown result.

```sh
nca --json crons recovery web/nightly-cleanup
nca --json crons recover web/nightly-cleanup --cutoff 1796585040000 \
  --version 17 --resume-cursor 1796584800000 --floor 1796584800000
nca --json crons recovery web/nightly-cleanup --version 17 --cutoff 1796585040000
```

The numeric fence values above are examples. Copy the current version, resume cursor and floor from the first command. If normal replay wins the race, the stale write conflicts. Refresh the fence and decide whether to cover the remaining window.

The equivalent API reads are `GET /v1/apps/web/crons/nightly-cleanup/recovery` and the same route with `?version=17&cutoff=1796585040000` for a saved receipt. To write, send the following JSON to `POST /v1/apps/web/crons/nightly-cleanup:recover`. Use an `Idempotency-Key` when retrying an HTTP request.

```json
{
  "cutoff": 1796585040000,
  "fence": { "version": 17, "resume_cursor": 1796584800000, "floor": 1796584800000 }
}
```

Read tokens can inspect fences and receipts. Recovery and activation require an admin token or local administrator access on the Unix socket. Fresh clusters enable ordered replay during initialization. For an existing cluster, upgrade every admitted voter and learner and prevent old binaries from rejoining. Then read `nca crons replay-status` and run `nca crons activate-replay --membership-idx INDEX` with the returned index.

## Features

- Machine install, init, join and leave. SWIM membership, Raft-replicated state (OpenRaft on SQLite), and control-plane backup and restore (`nca cluster backup FILE`, `nca init --restore FILE`).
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
- **Failure handling.** Instances without persistent volumes are rescheduled after a machine has been unreachable for 60 s. Instances with a persistent volume are never moved automatically. They show `Unknown` until the operator runs `nca machine leave --force`.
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
