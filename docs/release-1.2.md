# 1.2.0 beta candidate

**Publication is blocked.** This is a breaking release for evaluation in an isolated cluster. Review the [daemon results](testing/1.2.0/daemon/STATUS.md) and [Python results](testing/1.2.0/sdk/python/STATUS.md) before relying on any guarantee. The [candidate manifest](testing/1.2.0/CANDIDATE.md) identifies the builds.

## Upgrading from 1.1

Update the CLI, Python package and all machines together. Admin API v3 retires v2, including calls over local sockets. Plan a maintenance window, preserve a complete backup and volume snapshots, and review the converter's read-only report. The [offline upgrade guide](upgrade-1.2.md) describes how to stage converted copies, resolve blockers and restore service. Mixed-minor rolling upgrades are unsupported.

## What changes in application code

- Give `App` or `Job` the image and workload fields directly. Each replica reserves `reserved_cpu` and `reserved_memory` and can burst up to `max_cpu` and `max_memory`. Each omitted cap inherits its own reservation. Use `port=None` for a worker without a listener.
- Put apps, jobs, webhooks and prices in one `cluster.deploy(...)` call. For a reviewed change, request `dry_run=True`, check the changes and resolved images, then call `cluster.deploy(preview)`. The declarations commit together. Wait for the deployed generations with `wait_ready()` and inspect `DeploymentError.state` if the wait fails.
- Use `Job` for manual runs, schedules and event subscriptions. Scheduled jobs skip overlapping occurrences by default. Manual and scheduled attempts have a one-hour default timeout. Infrastructure responders require explicit authorization. Review controller headroom for concurrent event families.
- Declare outgoing access with `connects_to`. Check `cluster.apps.sources(id)` before removing a target. Removing a referenced target requires explicit disconnection. For stable per-slot discovery use `NCA_SLOT` and names such as `0.db.internal`.
- Choose `local` for host-pinned storage. Persistent and shared storage need an active responder. Removing an app can leave retained disks and charges. Inspect the physical IDs before explicitly adopting or disposing of them. Provider callbacks identify the pending operation by request ID.
- Use `Cluster.from_env()` to opt into environment credentials. A scoped deploy key can update code on the listed existing workloads. Code inherits the workload's existing access. Use `machines.invite()` for enrollment.

## Temporary environments

The first running replica starts one clock for the app. A deployment can sit pending without using up the budget. A replacement, rollout or scale to zero keeps the clock running. Start at 10:00 with `max_runtime="2h"` and call `cluster.apps.set_max_runtime("demo", "3h")` at 11:30 to move the deadline to 13:00. Pass `None` to remove the current limit. A new activation after a stop returns to the declared default.

The deadline starts shutdown. The separate `stop_timeout` gives each pod time to exit after SIGTERM. An isolated worker can miss an extension and enforce its last known deadline. An ingress daemon that shuts down cleanly withdraws temporary routes until it restarts. An abrupt crash can leave stale proxy routes until recovery. Keep clocks synchronized.

See the [Python examples](../sdk/python/README.md), [wire format](api/v3.md) and [AWS provider prerequisites](../aws-handler/README.md). AWS verification is local only. The live provider rehearsal remains a launch requirement.
