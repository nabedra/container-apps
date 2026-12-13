# Upgrading 1.1 state to the 1.2 candidate

This conversion targets 1.2.0. [1.2.2](release-1.2.2.md) reads no state written by an earlier version: start a new cluster.

**Rehearsal only.** Check [VMIG-001](testing/1.2.0/daemon/STATUS.md) before considering a real cutover. The converter handles state format 2 only. The new daemon refuses to open a live format 2 cluster. Running different minor versions together is unsupported.

## Translate declarations

| 1.1 | 1.2 |
|---|---|
| `App(id, pod_spec=PodSpec(...))` | Put the workload arguments directly on `App`. Rename `cpu` and `memory` to `reserved_cpu` and `reserved_memory`. Existing apps start without a runtime limit. |
| `Cron` | Use `Job`. Preserve concurrency with `overlap="allow"` on schedules. Choose a positive attempt timeout for unbounded old jobs. Review any network access inherited from an app. |
| `Handler` | Review an explicit event job ID, subscription, privilege and lifecycle. Resolve overlapping responders and reserve space on controllers. |
| `Connection` | Declare `connects_to` on each initiating workload. Translate a bidirectional connection to two grants. |
| Local-backed persistent disk | Verify original incarnation and host. Use `type="local"`. The converter keeps the original host directory. |
| Global `expected_revision` | Use a reviewed preview for deploy and resource-specific `if_version` for removal or rollback. |
| Handler volume replies | Respond using the operation's `request_id` with `volumes.done` or `volumes.failed`. |

Build the candidate from this checkout. See the [admin API](api/v3.md), [Python SDK](../sdk/python/README.md) and [resolution file](upgrade-1.2-input.md).

## Preflight

Use a private isolated environment with cloud actions, inbound traffic and external event delivery disabled. Inventory the machines, controller membership, versions, disks and external dependencies. Save a verified [backup and separate restore authority](../README.md#backup-and-restore), volume snapshots, node configuration and old binaries. A disaster restore changes cluster identity and credentials.

Stop changing declarations, pause automatic work and settle runs, outstanding volume operations, worker reports and metering. Stop and fence every writer and workload. Unmount external filesystems. Supply one complete checkpointed data directory per machine. The tool rejects nonempty journals. Use the matching 1.1 SQLite environment to complete a clean shutdown and checkpoint before copying. Use a private Linux filesystem with room for all copies and snapshots. The examples require Python 3.11 or newer and GNU `cp`.

```sh
python3 scripts/upgrade_1_2.py --nca ./daemon/target/release/nca \
    --source /isolated/controller-a --source /isolated/controller-b \
    --source /isolated/controller-c --source /isolated/worker-a
```

This invocation reads the source and performs the conversion on temporary copies. It checks the cluster ID, complete machine set, committed log boundary, applied position, membership and database integrity. Examine the mapping report, unresolved fields, image pins, usage, history and disk bindings. Supply explicit resolutions and repeat preflight until there are no blockers. Keep the report private.

## Stage and verify

With the original machines still fenced, use the same inputs and a fresh destination.

```sh
python3 scripts/upgrade_1_2.py --nca ./daemon/target/release/nca \
    --source /isolated/controller-a --source /isolated/controller-b \
    --source /isolated/controller-c --source /isolated/worker-a \
    --resolutions /private/review.json --fenced --output /private/v3
```

The converter verifies the copy and retained directory contents, rewrites private database copies, creates a format 3 snapshot at the committed boundary and drops pre-boundary commands from the staged Raft logs. Each output subdirectory is named by machine ID. `conversion.json` records the report. An interrupted attempt can leave a private `.nca-stage-` directory. Keep it isolated. Always start the next attempt with the original input and a new destination.

The tool does not start any daemon or fence external resources. Keep the staged build isolated from live networks and providers. Compare identity, secret version inventory, pins, histories, usage totals, storage checksums and suspended workloads before activation. Restore each directory only on its matching isolated host. Start the controllers together and then the workers. Verify quorum, membership, DNS and storage ownership before allowing any traffic or provider actions. Check one canary deployment and one job. Do not reconnect production systems while the rehearsal is running.

Before allowing writes or external effects, roll back by fencing the staged machines and restoring the complete matching 1.1 directories, configuration and binaries. After external effects have resumed, reconcile data and cloud ownership before attempting recovery. Never downgrade a live store.
