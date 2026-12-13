# Networking and storage

[1.2.0 plan](README.md) · [Deploy contract](cluster.md) · [Responders](jobs.md)

## Declare access at the source

```python
from nabedra_container_apps import App, Cluster, Route

cluster = Cluster.from_env()
web = App("web", image="ghcr.io/acme/web:2", routes=["web.example.com"],
          connects_to=["api"])
api = App("api", image="ghcr.io/acme/api:2", connects_to=["db", "statsd/udp"],
          routes=[Route("admin.example.com", path="/api", https="internal")])
db = App("db", image="redis:7", port=6379)
statsd = App("statsd", image="ghcr.io/acme/statsd:2", port=8125)
cluster.deploy(web, api, db, statsd)
```

- A string route means `Route(domain)` with HTTPS and root path. Keep advanced path and TLS options. Normalize before checking duplicates and before producing a diff. Route changes alone do not restart pods.
- `"db"` means TCP to the target app's primary port. `"statsd/udp"` means UDP to that port. The target still needs a working TCP or HTTP health check on its declared port in 1.2.0. The StatsD example requires an image listening on both protocols. A UDP-only workload needs a separate probe design. Reject malformed protocols, duplicates, self-grants, missing targets and targets with `port=None`.
- Only a source app or ordinary job owns grants. Replies work automatically. Two initiators need two declarations. Keep a read-only reverse lookup for operators via `cluster.apps.sources("db")`. Return source kind, ID and protocol. Never grant access to `metrics_port`.
- The daemon validates the final graph, including both ends in the same commit, and derives network policy. Deny cross-workload traffic by default. DNS never authorizes a packet. Install applicable policy before admitting new endpoints to traffic. During rollout enforce the actual primary port of each destination generation. Revoke stale policy on address reuse.
- Replacing the source's list revokes omitted grants. Removing a source removes its grants. Removing a referenced target alone returns a conflict listing sources. `cluster.apps.remove("db", disconnect=True)` explicitly removes incoming grants and the target together, checking authority over all affected declarations, versioning each changed source and reporting the edits. Recreating `db` never restores those grants. Other storage and deletion checks still apply.

## Give replicas stable addresses

Every app pod gets a zero-based `NCA_SLOT` and a read-only `pod.slot`. A slot identifies a replica across replacements within an app incarnation. Pod IDs still identify individual attempts. The general name `pg.internal` returns ready serving replicas. `0.pg.internal` resolves only to the serving owner of slot zero. During surge retain the old owner until handoff, then switch. Return no address for a missing, stopped, unreachable or unready slot. Apply identical grant checks to both names.

**Three Postgres replicas with three disks are three separate databases.** Slot DNS helps clients address them. It does not configure replication, choose a primary or make round-robin writes safe. Use one replica unless the application coordinates replicas itself.

## Choose where data lives

```python
from nabedra_container_apps import App, Secret, Volume

cache = App("cache", image="redis:7", port=6379,
            volumes={"/data": Volume("data", type="local", size="10Gi")})
pg = App("pg", image="postgres:16", port=5432,
         env={"POSTGRES_PASSWORD": Secret("pg-password")},
         volumes={"/var/lib/postgresql/data": Volume("data", type="persistent", size="50Gi")})
```

The Postgres example requires an existing secret and an external volume responder, which can be deployed alongside the app.

| Type | Identity and size | On removal |
|---|---|---|
| `ephemeral` (default) | Local scratch per pod, optional disk reservation | Always discard. Reject an explicitly supplied `retain`, even `False`. |
| `local` | One directory per slot, required size reserved on its host | Retain by default. Pinned to that machine even while detached. |
| `persistent` | One external block volume per slot, required size, zone constrained | Retain by default. Require a responder for the full storage lifecycle. |
| `shared` | One external NFS export for the app, optional size hint | Retain by default. Require a responder for the full storage lifecycle. |

No implicit local fallback. Provisioning can wait when the configured provider is unavailable. A missing required responder is an admission error. Keep external storage out of local disk accounting. A reservation alone does not enforce a filesystem quota. Reject size reductions and in-place type changes. Report local growth that cannot fit. Never silently relocate pinned data.

Exclusive slots stop before replacement. Confirm unmount and detach or fence the old writer before another mount. If ownership is uncertain, keep the replacement pending. Scale-down parks the highest slots and keeps their data for scale-up, even with `retain=False`. Deleting the declaration or app is the point at which retention applies. Shared volumes permit concurrent writers by design.

### Retain, recover or delete

```python
retained = cluster.volumes.list(state="retained", app_id="pg")
for volume in retained:
    print(volume.id, volume.name, volume.slot, volume.backing, volume.state)
```

List physical records, including detached records after app removal. Keep opaque ID, original app incarnation, name, slot, type, backing, size, location and chargeable usage. `volumes.get(id)` returns one such record. Read declarations via `apps.get(id).volumes`. Explain drain blockers by volume ID. Keep local disk charged until actual deletion. Surface retained external capacity separately from any provider invoice.

A deployment reusing an app ID after deletion gets a new identity. If it collides with retained data for that name and slot, report the matching IDs and require an explicit choice. To start fresh use another name. To recover, pass the reviewed IDs on the deployment.

```python
# The operator selected this retained disk for pg's data slot 0.
preview = cluster.deploy(pg, adopt=["vol-reviewed-id"], dry_run=True)
cluster.deploy(preview).wait_ready()
```

`adopt` is a one-time admin instruction, excluded from persistent declarations and rollback. Validate original app ID, name, slot, size, type, location, freedom from writers and exclusive ownership at apply. Reject ambiguous, mismatched, already claimed or deleting IDs atomically. Show the proposed binding in preview. An idempotent retry returns the original outcome.

For irreversible disposal, `cluster.volumes.remove(volume_id)` accepts only an unclaimed retained ID with no live mount or pending conflicting operation. Require admin. Atomically claim deletion, reject concurrent adoption, and expose `deleting` until local cleanup or confirmed provider deletion. Preserve failures, reason and retry identity. Never report success from a lost reply. If a pinned host is offline, report pending cleanup. Never infer destruction from loss of contact.

### Answer exactly one operation

```python
from nabedra_container_apps import Cluster, Event

event = Event.from_env()
with Cluster.from_env() as cluster:
    cluster.volumes.done(event.data["request_id"], external_id="vol-123")
```

For the example above the provider has completed a block volume create. Add a durable `request_id` to each volume request and preserve it across retries and repeat events. This differs from both the long-lived `volume_id` and an individual event ID.

| Reply | Required validation |
|---|---|
| `done(request_id, external_id=..., nfs=..., device=...)` | Create or attach requires matching external identity, NFS address for shared, optional validated device for block. Reject irrelevant fields. |
| `done(request_id)` | Detach, resize or delete only. Confirm the corresponding pending operation. |
| `failed(request_id, message)` | Record a permanent failure for the current request. Sanitize messages. Transient errors use retry. |

At apply, check authority, operation, expected target and current request ID. Replay identical completions idempotently. Reject conflicting or superseded answers without advancing the volume. A late detach can never complete a later delete. Keep terminal receipts across failover and update the AWS image and external webhook protocol together.
