# Implementation plan

Part of [cluster](cluster.md).

## Phase 1 — client and API contract

1. Implement versioned self-contained credentials in Rust issuance, CLI contexts and Python transport. Keep server authorization unchanged. Add TLS SAN configuration for stable admin URLs.
2. Replace constructor/connection API with `Cluster(endpoint, *, api_key, timeout=...)`; one endpoint only. Verify identity and API compatibility without listing all machines. Close/context manager support.
3. Implement app-centric specs and detached DTOs. Export only the new interface at package root. Migrate docs/examples/tests.
4. Add authoritative app deploy/remove endpoints; e.g. `PUT /v2/apps/{app_id}`, `DELETE /v2/apps/{app_id}`. Keep leader forwarding, authentication, idempotency and expected-revision semantics.
5. Keep the existing internal scheduler and workload template where possible. Map one public app to one internal workload template; remove public pod identity from app-facing DNS, routing, connections, logs, crons and runtime APIs. Internal generations/incarnations remain fenced.
6. Add typed deployment/pod responses and generation-specific readiness. Implement immutable image pinning and explicit tag refresh.

## Phase 2 — batch deploy and operational parity

1. Add atomic multi-app `cluster.deploy(*apps)` (upsert only, no pruning) with one Raft commit for all passed apps. No local state file.
2. Migrate machines, secrets, registries, volumes, connections, crons and webhooks to the new collection APIs. Preserve existing run retry and trust guarantees. Drop cron backlog replay: the daemon skips occurrences missed during an outage.
3. Move operational suspension, restart and replica count to runtime state. Ensure unchanged deploys do not overwrite runtime state.
4. Provide migration from legacy `App(pods=[...])`: one independently scalable legacy pod template becomes one new app. For multi-pod apps, require explicit names, rewritten DNS/connection references and volume/secret mapping. Do not silently collapse distinct workloads. Preserve image digests and durable data identities or refuse migration.
5. Version wire formats and persisted state; reject incompatible clients/daemons. If safe mixed-version migration is unavailable, document a fenced maintenance-window migration with backup/restore and rollback instructions.

## Phase 3 — autoscaling

1. Implement app-level metric collection, stale-data handling, durable policy/cooldowns and leader-fenced scaling. Reject unsupported zero-replica policies.
2. Measured machine resources: detect CPU, memory, disk and architecture on join and daemon start (honoring the daemon's own cgroup limits), apply the system reservation, and read zone/instance ID/instance type from cloud metadata (AWS IMDSv2 first). Track allocatable/allocated/available per machine, including volume `size` against disk, and make the scheduler fit on all three.
3. `capacity.needed`: detect pods pending for lack of room (excluding pods no new machine can fix), shortage episodes with stable `shortage_id`, re-emit on growth, on join-with-shortage and every `capacity_repeat`; report `joining` from unused worker invites. `machine.idle`: set-based removability check, `idle_after` stabilization, one event per episode. Timing settings persisted in Raft.
4. Volume provisioning: `volume.create`/`attach`/`detach`/`resize`/`delete` events, the `volumes.ready()`/`detached()`/`resized()`/`deleted()`/`failed()` answers, per-slot persistent volumes, zone-bound scheduling with `required_zone`, forced detach after 5 minutes unreachable, disk discovery by serial, format-if-empty and online grow, NFS mounts for shared volumes, local fallback without a handler. Test the EBS/EFS handler example on real instances.
5. Handlers: `App(handlers=[Handler(event, pod_spec=...)])` on any app (`pod_spec` optional for handler-only apps), `"prefix.*"` event patterns, one run per event with `NCA_EVENT`, `NCA_ENDPOINT` and a per-run `infrastructure`/`read` key, `Event.from_env()` / `Cluster.from_env()`, runs one at a time per app in commit order on controllers only with the largest handler's resources reserved on every controller, handler images pre-pulled on controllers, timeout kill and backoff retries while the event applies, `Pod.kind`, `apps.deliveries()` with `Delivery.pod_id`, cloud metadata reachable from handler pods only. Webhooks stay for HTTPS URLs, with `webhook.verify` and `infrastructure`-scoped keys. `invite(labels=...)`, `Token.bootstrap`, and confirmed (two-step) token issuance. Publish `ghcr.io/nabedra/nca-aws-handler` (EC2, EBS, EFS) as the tested reference; test against real EC2 instances. No independent worker-triggered or ECS container scheduler.

## Phase 4 — usage and costs

1. Add `labels` to `Cron`; make label-only changes non-rollout changes on apps and crons.
2. Worker metering: a local SQLite `usage.db`, settled every 5 minutes and on pod stop, from placement events and cgroup counters (`cpu.stat`, `memory.current`). One row per day per (kind, resource, machine, labels, machine labels); split at 00:00 UTC.
3. Replication: workers report cumulative day totals with increasing sequence numbers; the leader commits one batched Raft entry per tick; every controller applies it to its own `usage.db`. Include `usage.db` in snapshots and backups. Fill reserved usage for dead workers from placement state.
4. `PriceSheet` declaration (`cluster.prices`) and read APIs `usage.query` / `usage.costs` with label grouping, computed on read with exact decimals. `CronRun.usage`.
5. Retention (400 days by default) and deletion of expired rows.

## Acceptance tests (minimum)

| ID | Guarantee | Pass condition |
|---|---|---|
| SDK-01 | Single credential | Connect with URL + key only; private CA verified; invalid CA/SAN/cluster ID rejected |
| SDK-02 | Single endpoint | Any reachable trusted controller accepts operations; leader failover needs no client topology config |
| SDK-03 | No-op deploy | Identical effective spec repeated/concurrently submitted produces no new desired revision or rollout |
| SDK-04 | Image immutability | Mutable tag changes do not affect unchanged deploy; explicit refresh updates only if digest changed; rollback uses historical digest |
| SDK-05 | Runtime separation | Autoscaled counts and stopped state survive identical redeploys; explicit start/restart works |
| SDK-06 | Upsert only | Deploy never deletes resources not passed; explicit `remove()` deletes only the named resource and keeps retained volumes |
| SDK-07 | Atomicity/CAS | Concurrent incompatible deploy fails on stale revision; invalid resource/reference commits no partial changes |
| SDK-08 | Lost responses | Dropping the connection after a write commits produces exactly one revision/run; the SDK's transparent retry returns the original result |
| SDK-09 | App-centric API | `apps.list/get` return `App`; no declarable pod spec or handles; logs/pods/DNS target app IDs |
| SDK-10 | Rollout readiness | Wait tracks intended generation; failed/superseded generations cannot report ready |
| SDK-11 | Security | Secrets never returned/logged; worker join cannot become controller; read token cannot write |
| SDK-12 | Autoscaling | App rules (default CPU 70%, memory, custom) respect min/max, stale metrics and cooldowns across leader change |
| SDK-13 | Machine capacity | Joined machines report measured allocatable resources within the reservation rules; a pod that fits nowhere produces exactly one `capacity.needed` per episode plus the documented re-emits; `machine.idle` is never emitted for a set of machines that cannot all be removed together, nor for voters or machines holding local persistent volumes; an `infrastructure` key cannot deploy, read secrets or invite controllers; webhook payloads contain no join token; handler pods start on a full cluster and never runs on a machine it could remove; app pods cannot reach cloud metadata |
| SDK-14 | Stateful workloads | A persistent slot never has two pods mounting its volume; an external disk moves only after a confirmed detach (forced when its host is unreachable) and only within its zone; a local volume on a failed host is never replaced with empty data; a disk that already has a filesystem is never formatted; deletion retains configured durable data |
| SDK-15 | Operational parity | Crons, run history, webhooks/events and machine drain preserve existing guarantees |
| SDK-16 | Lifecycle | Closing client during rollout does not interrupt cluster convergence; streams close safely |
| SDK-17 | Usage accuracy | Reserved core-ms and MiB-ms for a pod match its placement-to-stop time within clock-sync tolerance; rows split correctly at 00:00 UTC; a label change starts a new row without restarting pods |
| SDK-18 | Usage durability | Duplicate, retried and out-of-order worker reports do not double count; leader failover loses no committed usage; a killed worker loses at most one interval of used CPU/memory and none of reserved |
| SDK-19 | Costs | Costs are recomputed from the current price sheet; `prices=` does not persist; first-matching rule on machine labels applies; idle capacity rows reconcile to machine capacity minus reservations |

Use the existing test rubric/evidence structure. Add SDK contract tests, Rust API/state-machine integration tests and live three-machine deployment tests. Test all capabilities advertised by the server; do not mark unsupported features as passing.

## Explicitly deferred

- Interactive container exec; GPU-aware scheduling; multi-container sidecars.
- Persistent-volume snapshots, cloud API calls inside the daemon (storage and machines go through handlers) and native registry credential providers.
- Request-triggered wake from zero replicas; custom Python code executed on daemons.
- Independent per-zone Raft groups and cross-zone routing guarantees.
- Custom RBAC roles, mixed-version rolling daemon upgrades and automatic management of external DNS/load balancers.
- Reference autoscaling handlers for GCP/Azure/Hetzner (the EC2 example comes first).
- Syncing usage rows to Nabedra databases; budget alert events; machine-hour pricing.

## Existing implementation references

This design is based on the agreed app-centric interface and the existing repository. The following files establish the baseline, not evidence that the proposed methods are already implemented:

- [README](https://github.com/nabedra/container-apps/blob/main/README.md)
- [Current Cluster client](https://github.com/nabedra/container-apps/blob/main/sdk/python/src/nabedra_container_apps/cluster.py)
- [Current spec classes](https://github.com/nabedra/container-apps/blob/main/sdk/python/src/nabedra_container_apps/specs.py)
- [Current handles and collections](https://github.com/nabedra/container-apps/blob/main/sdk/python/src/nabedra_container_apps/handles.py)
- [Current credentials](https://github.com/nabedra/container-apps/blob/main/sdk/python/src/nabedra_container_apps/credentials.py)
- [Current result/status classes](https://github.com/nabedra/container-apps/blob/main/sdk/python/src/nabedra_container_apps/status.py)
- [Original implementation plan](https://github.com/nabedra/container-apps/blob/main/plans/1.0.0.md)
