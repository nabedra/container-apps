# Jobs and runs

[1.2.0 plan](README.md) · [Shared fields and resources](cluster.md) · [Volume requests](networking-and-storage.md)

## One job, one way to start it automatically

```python
from nabedra_container_apps import Cluster, Job

cluster = Cluster.from_env()
report = Job("report", image="ghcr.io/acme/report:2", schedule="0 3 * * *",
             timezone="Europe/Madrid", retries=2)
migrate = Job("migrate", image="ghcr.io/acme/api:2", command=["/app/migrate"],
              reserved_cpu=1, max_cpu=2, reserved_memory="1Gi", connects_to=["db"])
infra = Job("infra", image="ghcr.io/acme/infra:2",
            on=["capacity.needed", "machine.idle", "volume.*"],
            infrastructure=True, reserved_cpu=0.1, reserved_memory="128Mi", timeout="15m")

cluster.deploy(report, migrate, infra)
run = cluster.jobs.run("migrate")
result = cluster.jobs.runs.wait(run.id, timeout="20m")
if result.state != "succeeded":
    for line in cluster.jobs.runs.logs(run.id):
        print(line.message)
    raise RuntimeError(result.state)
```

The example assumes `db` exists. A `Job` requires `id` and `image`. It has no listener, probes, metrics port, scale, routes or volume mounts. Completion follows process exit. Use the same CPU, memory, files, environment, command, labels and stop grace as apps. The default timeout is one hour per attempt in every mode.

| Mode | Trigger | Behavior |
|---|---|---|
| Manual | Omit `schedule` and `on` | `jobs.run(id)` creates one logical run per caller request. |
| Scheduled | Set `schedule` | Also accepts manual runs. Keep [1.1 interval, timezone and calendar rules](../1.1.0/cluster/crons.md), default UTC. |
| Event | Set a nonempty `on` list | One logical run per matching committed event. Reject manual invocation, including attempts to supply a synthetic event. |

Reject `schedule` with `on`, timezone without a calendar expression, overlapping patterns within one job, unknown events and mode-specific options on the wrong mode. Event matching starts after registration. No handler-only app.

### Run policy

- Manual and scheduled jobs default to `timeout="1h"` per attempt and `retries=0`. Allow explicit positive timeouts. For scheduled jobs `overlap="skip"` records a skipped occurrence when a prior run is queued, active, stopping or awaiting retry. A concurrent manual request against that scheduled job gets a conflict. `overlap="allow"` opts into concurrent runs. Manual-only jobs allow independent invocations.
- Decide occurrence and overlap together in replicated state, keyed by job incarnation and scheduled instant. Never replay a backlog after downtime. Show the skip reason and instant in run history without creating a pod. Pause and resume affect future automatic triggers only. A paused schedule still allows manual runs.
- Pin job version, resolved image, secret versions and trigger input for each run. Each attempt gets its own pod ID and logs. Start the timeout when the attempt starts, record pending time separately and apply the stop grace on timeout. A timed-out process exiting zero during cleanup still timed out. Fence the previous attempt before starting a replacement. Unknown ownership must be visible.
- Keep `jobs.list/get/pause/resume/remove` and `jobs.runs.list/get/wait/logs/cancel`. List by job and optionally by state. Include trigger, event or scheduled instant, attempts, timestamps, failure reason, exit code and usage. Default logs to the latest attempt and allow `attempt=`. Cancellation is idempotent. Reject removal with unfinished runs. Preserve history across removal with incarnation identity.
- Retry a lost manual-run response with the same idempotency key. A second explicit call creates another run. Raise `UnknownOutcomeError` on ambiguous exhaustion and allow reconciliation via history. No exactly-once promise for external side effects.
- `apps.pods` lists app replicas only. `machines.pods` identifies the owner by `app_id` and `slot` or by `job_id` and `run_id`. Drop `Pod.kind`, `apps.deliveries` and handler deliveries. Keep webhook delivery records, signing and retries independent of runs.

## Event jobs

Ordinary `Job(on=[...])` runs on normal workload capacity with `NCA_EVENT`. No ambient API key or instance profile. Support `Event.from_env()`. Queue in event order per job, retry at most ten total attempts with exponential backoff from 1 second to 5 minutes. Preserve event IDs across retries. Suppress recursive triggering from the job's own lifecycle and propagate event ancestry to reject cycles between event jobs. Bound pending work and surface overload and expired events in history.

### Infrastructure responders

- `infrastructure=True` requires admin authorization, event mode and actionable events only. Match `capacity.needed`, `machine.idle` and the five volume operations, including their applicable wildcards. Reject `requires` and `connects_to` for these controller-only jobs. Inject `NCA_ENDPOINT` and a short-lived `NCA_API_KEY` for `Cluster.from_env()`. Restrict it to the relevant infrastructure operations and revoke at attempt end. Only these jobs may reach controller cloud metadata. Treat their image, file and secret changes as privileged.
- Allow one configured responder per action cluster-wide across jobs and explicitly designated external webhooks (`infrastructure=True` on the webhook). Expand wildcards before conflict checks. Ordinary webhooks, jobs and `watch` may observe the same events. Subscription alone never satisfies storage admission. External responders authenticate answers separately with an infrastructure key. Prevent pausing or removing required storage coverage while disks or outstanding requests depend on it.
- Run one attempt at a time **per family** for each responder, in commit order within each family. Machine drain, provisioning and volume work can progress together. Serialize all operations on one volume. Drop obsolete requests before dispatch, retry while the episode or request remains current and release a family while waiting for retry where order permits. Ordinary job `retries` and `overlap` options do not apply to event jobs. A timeout bounds one attempt. Revoke stale authority on failover. Provider operations must tolerate replay.
- Charge the sum of concurrent family reservations on **every controller** before ordinary placement. The example reserves 0.3 core and 384 MiB per controller, even while idle. Subtract this pool once from ordinary allocatable capacity. Report running responder consumption within the pool separately. Apply each attempt's own caps. Include old live attempts during updates. Never reuse their space before confirmed release.
- Check every controller at deploy and join. Reject a configuration that cannot fit after system reserves. If existing placements prevent reserving the room, report the shortfall and require capacity to be freed before activation. Pre-pull pinned images on every controller and expose pull failures. Never depend on a worker being provisioned to run the provisioning job.

## AWS convenience factory

```python
import os
from nabedra_container_apps import aws

cluster.deploy(aws.infra(image=os.environ["NCA_AWS_IMAGE"],
                         max_machines=20, subnets={"eu-west-1a": "subnet-aaa"},
                         launch_template="nca-worker"))
```

Supply a verified image reference by digest in `NCA_AWS_IMAGE`. This replaces the custom `infra` example. The factory returns an ordinary inspectable `Job`, default ID `aws`, with the three subscriptions above, `infrastructure=True`, 0.1 core, 128 MiB and a 15-minute attempt timeout. The [existing AWS code](../../aws-handler/aws_handler.py) waits up to 10 minutes for drain. Keep headroom for cleanup. Fail clearly if the remaining attempt budget cannot cover the next operation.

Ship and verify the corresponding image before advertising a default reference. Keep core Python dependency-free. Preserve minimum and maximum workers, instance types, launch template and optional EFS settings. Encode the zone mapping deterministically and check actual subnet zones in the provider. The existing comma-separated `SUBNETS` format alone cannot check a caller's zone assertion. Document controller identity, IAM, region and network prerequisites beside the example.

Deduplicate cloud actions by outstanding need. Distinguish a repeated notice from growth of the same shortage. Reconcile tagged instances, pending joins and the machine bound before requesting more. Use stable per-operation tokens for volume work. Test a lost provider reply followed by controller failover, including a ten-minute drain concurrent with an attachment.
