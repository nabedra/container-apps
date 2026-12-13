# Cluster, apps and deployment

[1.2.0 plan](README.md) · [Jobs](jobs.md) · [Networking and storage](networking-and-storage.md)

## Connect deliberately

```python
import os
from nabedra_container_apps import App, Cluster, Job, Price, PriceSheet, Route, Secret, Webhook

ci = Cluster("https://cluster.example.com", api_key=os.environ["NCA_API_KEY"])
cluster = Cluster.from_env()
```

Keep the [existing constructor](../../sdk/python/src/nabedra_container_apps/cluster.py) and lazy identity check. `from_env()` reads exactly `NCA_ENDPOINT` and `NCA_API_KEY` and rejects either missing or malformed. No argument fallback, zero-argument constructor, admin-only variable or implicit CLI context. Explicit clients and event jobs use the same TLS, cluster identity, redaction and retry rules.

## Declare one replica

Only `id` is positional. `image` is required. The table gives Python defaults. Collections become fresh immutable values and serialize to plain JSON. Keep typed keyword signatures and one internal template used by SDK validation, wire conversion and daemon execution.

| Fields | Meaning |
|---|---|
| `image`, `command=None`, `env={}` | OCI reference, optional replacement argv, strings or `Secret` references |
| `reserved_cpu=0.25`, `max_cpu=None`, `reserved_memory="256Mi"`, `max_memory=None` | Per-pod reservations and caps |
| `files={}`, `stop_timeout="30s"` | Read-only files and graceful termination budget |
| `labels={}`, `requires={}`, `connects_to=[]` | Usage and filtering, mandatory machine labels, outgoing traffic grants |
| App only — `port=8080`, `health=None`, `metrics_port=None` | Primary listener, optional HTTP probe path, isolated metrics listener |
| App only — `routes=[]`, `volumes={}`, `scale=1` | HTTP routing, mounts and desired replica policy |
| App only — `max_runtime=None` | Optional time limit for the whole app from its first running pod until automatic stop |

Jobs share the first four rows subject to the [event execution rules](jobs.md). Reject unknown or inapplicable arguments at construction, JSON decode and daemon admission. Errors identify the original input, for example `resources[1].max_memory`. A Python call with an unknown keyword may fail directly with `TypeError`.

```python
worker = App(
    "worker", image="ghcr.io/acme/worker:2", port=None,
    command=["celery", "worker"], stop_timeout="5m",
    requires={"pool": "batch"}, connects_to=["queue"],
    files={"/etc/worker/settings.ini": "batch=10\n", "/run/keys/db": Secret("db-key")},
)
```

### Per-pod resource contract

Use the [v2 quantity rules](../../docs/api/v2.md) and [existing runtime controls](../../daemon/src/docker.rs). A reservation is capacity charged at placement. A maximum controls use at runtime.

| Declaration on one replica | Reserve | Cap |
|---|---|---|
| No resource fields | 0.25 core, 256 MiB | 0.25 core, 256 MiB |
| `reserved_cpu=1, reserved_memory="1Gi"` | 1 core, 1 GiB | 1 core, 1 GiB |
| `reserved_cpu=0.5, max_cpu=2` | 0.5 core, 256 MiB | 2 cores, 256 MiB |
| `max_memory="1Gi"` | 0.25 core, 256 MiB | 0.25 core, 1 GiB |

- Validate positive finite cores in whole millicores and integral byte sizes of at least 6 MiB. Reject booleans, overflow and any cap below its reservation. An omitted or null cap inherits that dimension's reservation. Explicit equality and omission compare equal for rollout purposes.
- Fit each pod on one eligible machine. Charge starting, running, surge and terminating pods until release is confirmed. Three replicas reserving 512 MiB each cannot use three machines with only 256 MiB free each. A job attempt gets its own limits. Account for controller reservations [separately](jobs.md).
- CPU above the reservation depends on available time. Use weights under contention and throttle at the cap. A memory cap can result in an OOM kill. Under host pressure, reclaim protection and victim selection are best effort. Never promise a particular victim order. Report observed OOMs and restarts.
- Keep autoscaling percentages relative to reservations. A pod using 0.4 core against `reserved_cpu=0.5, max_cpu=2` is at 80%. Meter reserved and actual usage separately. A cap is never billed as reserved capacity.
- Show effective `reserved_cpu`, `max_cpu`, `reserved_memory` and `max_memory` on the runtime pod next to observed usage, including during a mixed-generation rollout. Resource changes roll an app and affect future job runs. Size disk on each volume. Host system reserves are separate.
- All replicas of an app share the template. Use separate apps for independently sized roles. Per-slot overrides would make scaling and replacement ambiguous.

### Lifecycle and configuration

- A numeric `port` injects `PORT` and uses the existing TCP or HTTP health checks. `port=None` means ready while running, subject to the normal rollout stability interval and crash-loop detection. Omit `PORT` and reject routes, `health` and incoming grants. An independent `metrics_port` remains valid. Running alone cannot detect a wedged worker.
- Remove traffic before SIGTERM. The `stop_timeout` clock starts at SIGTERM. Give the process that much time to finish cleanup, then send SIGKILL if still alive. Keep reservations and exclusive volume ownership until confirmed exit or fencing. Surface remaining termination time in drain diagnostics.
- `scale` owns the fixed count or the `Autoscale` policy. Only the autoscaler writes the observed target within policy bounds. Stop/start is a separate suspension flag. No-op redeploy preserves suspension, cooldowns and active counts. Keep [zero-scale metric restrictions](../1.1.0/cluster/app/scaling.md).
- `requires` matches every specified machine label in addition to architecture, resources, zone and volume constraints. Recheck on placement. Relabeling does not evict running pods. Show the unmet constraint and include it in capacity requests. Group incompatible needs separately and avoid requesting new machines for a lost pinned disk. A provider must refuse unsupported label sets instead of repeatedly launching unsuitable hosts.
- Files use absolute normalized container paths. Reject traversal, overlapping files or mounts, symlink escapes and reserved system paths. Bound total embedded content to 1 MiB per template. Literal UTF-8 is ordinary configuration stored in history. Secret files carry references only, are materialized read-only in memory for the workload user and removed on teardown. Redact contents in diagnostics, previews and logs produced by NCA. Changing file content or a referenced secret version rolls affected apps. Running jobs retain their inputs. Future runs see new versions.

### Temporary apps

Leave `max_runtime` unset for an always-on service. Set it for a temporary environment or a worker pool that should automatically stop. For a command that should finish once, use a [Job](jobs.md).

```python
preview_app = App("demo", image="nginx", port=80, max_runtime="2h", stop_timeout="30s")
cluster.deploy(preview_app)
cluster.apps.set_max_runtime("demo", "3h")  # three hours total from first start
print(cluster.apps.status("demo").expires_at)
cluster.apps.set_max_runtime("demo", None)  # clear the limit for this run
```

| Clock | Starts when | At expiry |
|---|---|---|
| `max_runtime` | The first replica starts running | The cluster stops the app and begins graceful shutdown. |
| `stop_timeout` | A process receives SIGTERM | The worker force-stops that process if still alive. |
| `wait_ready(timeout=...)` | The caller starts waiting | The caller receives a timeout. The app keeps its existing lifecycle. |

If the first pod starts at 10:00, a two-hour limit starts shutdown at 12:00. Changing the limit to three hours at 11:30 moves shutdown to 13:00. Cleanup may take another 30 seconds. The deadline bounds normal execution. It cannot guarantee exact process exit on an unreachable host.

- Use one clock per app activation across replicas, crashes, rolling restarts, autoscaling and leader changes. Exclude initial queue time. Once started, elapsed wall time continues even at zero replicas. A repeated deploy or start on an active app never resets the clock.
- `App.max_runtime` is the declared default. Changing it by deploy updates the active limit against the original start time unless a temporary override is in effect. `apps.set_max_runtime(id, duration)` overrides only the current activation, including while pending. Accept the same positive durations as other timeouts or explicit `None` to remove the limit. Reject changes to a stopped app. A new start after stop uses the declared default.
- Return the effective `max_runtime`, UTC `started_at` and `expires_at` from `apps.status`. The deadline is null before first execution and for an unlimited activation. Changing the limit requires app lifecycle authority. It does not roll pods, change the declaration or require the SDK to stay connected.
- Persist the activation ID, start time, override and deadline in replicated runtime state. Recheck activation and deadline when applying an expiry so a stale timer cannot stop an extended or restarted app. Shortening below elapsed time initiates stop immediately. If stop committed first, a late extension fails and never resumes the app.
- At expiry suspend all replicas, withdraw traffic and report `state="stopped"` with reason `max_runtime`. Keep the declaration, scale policy and durable volumes. Reconcile overdue timers on leader recovery and enforce the latest known deadline locally on disconnected workers. A disconnected worker can miss an extension. Require `cluster.apps.start("demo")` to resume after expiry.

## Apply one change

This example assumes the signing secret `hook-key` already exists. The price rule is illustrative.

```python
db = App("db", image="redis:7", port=6379)
api = App("api", image="ghcr.io/acme/api:2", connects_to=["db"],
          routes=[Route("api.example.com", path="/v1")])
report = Job("report", image="ghcr.io/acme/report:2", schedule="0 3 * * *",
             connects_to=["db"])

hook = Webhook("alerts", url="https://alerts.example.com/nca",
               events=["app.degraded"], secret=Secret("hook-key"))
sheet = PriceSheet(rules=[Price(cpu_core_hour="0.04", memory_gib_hour="0.005")])
preview = cluster.deploy(api, db, report, hook, sheet, dry_run=True)
for change in preview.changes:
    print(change.action, change.resource_id, change.requires_rollout)

deployment = cluster.deploy(preview)
deployment.wait_ready(timeout="10m")
```

1. `cluster.deploy(*resources, refresh_images=False, dry_run=False, adopt=None)` accepts a nonempty mix of `App`, `Job`, `Webhook` and at most one `PriceSheet`. Identity is (kind, id), with one singleton price sheet. Reject duplicates. Replace each supplied declaration in full. Preserve omitted resources. No collection-specific deploy methods. Provision secrets and registry logins separately. Reserve `adopt` for [retained volumes](networking-and-storage.md).
2. Authorize the complete request. Normalize, resolve new or refreshed tags and validate the resulting graph independent of argument order. Include grants, route ownership, secret references, responder coverage, controller fit and storage constraints. Reuse unchanged pins. Reject the entire request on any error.
3. Preview returns a detached `Preview` with redacted changes, pinned digests, rollout impact and an opaque review token. It may read registries. It allocates no cluster resources, emits no events and writes no desired state. Bind the token to cluster, canonical request, pins, affected object versions and dependencies, including absence and incarnation. Exclude unrelated revisions and transient load.
4. `cluster.deploy(preview)` submits exactly those inputs and pins. Reject additional arguments. Reauthorize and compare at replicated apply. A touched resource, relevant dependency or ownership change invalidates the preview with `ConflictError`. Unrelated writes leave the preview valid. Direct deploy uses the same validation with no user-supplied precondition, so a later valid write can replace an earlier one. Use the preview path for reviewed writes. Retain optional single-resource `if_version` for removal and rollback using that resource's last change version, available as read-only `.version` on fetched declarations and excluded from `to_dict()`. Drop global `expected_revision`.
5. Apply one Raft entry and one desired revision for a changed batch. Preserve original idempotency keys through retries, including a lost reply. Replay a recorded result before rechecking a now-stale precondition. An unchanged batch creates no revision or rollout. Keep global revision for audit and per-resource history. Rollback revalidates historical input and uses historical image pins.
6. Reconcile after commit. `wait_ready` follows only the submitted app generations, including unchanged targets still rolling. Jobs, webhooks and prices are ready at registration. This never runs a migration or waits for a schedule. Dependent clients must tolerate unready services. For a required migration, deploy the job, run it, verify success, then deploy the app. No automatic reversal of committed resources on rollout failure.

`DeploymentError` carries `state` (`failed`, `superseded`, `stopped` or `timeout`), deployment ID and per-target details. `timeout` describes the caller's wait only. Other waits use `WaitTimeoutError` inheriting both `ContainerAppsError` and built-in `TimeoutError`. Keep transport and unknown-write-outcome errors distinct. Accept positive duration strings, numeric seconds or `timedelta` in duration arguments, normalized to exact integer milliseconds. Reject non-finite, boolean and sub-millisecond inputs. Cron expressions retain their own grammar.

## Smaller administrative surface

- `machines.get(id)` returns `state` and `resources`. Keep live `metrics` and `pods`. Drop redundant machine status and resource reads. Standardize runtime `.state` and top-level resource `.id` while keeping descriptive foreign keys such as `job_id`.
- `machines.invite(role=...)` alone issues join tokens with the existing expiry, use limits, labels and confirmation flow. `tokens.create` issues API keys for `admin`, `read`, `infrastructure` and `deploy`.
- Require an explicit workload allowlist for `tokens.create(scope="deploy", workloads=["app/api", "job/report"])`. Permit preview, deploy and readiness for those existing ordinary workloads only. Deny removals, machine operations, token issuance, infrastructure jobs, webhooks, prices and changes to grants, routes, secret bindings, placement or storage. Check expanded diffs server-side, including indirect effects. A deployer can run arbitrary code with the workload's existing access. Only grant it to a pipeline trusted with that data.
- `secrets.set` is idempotent on equal values. Use `apps.restart` for a deliberate restart with unchanged data. Remove `rotate` and the standalone `images.resolve` surface. Show resolved digests in preview, history and pod reads.
