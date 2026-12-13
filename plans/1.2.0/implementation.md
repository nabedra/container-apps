# Implementation and release gates

[1.2.0 plan](README.md) · [Cluster](cluster.md) · [Jobs](jobs.md) · [Networking and storage](networking-and-storage.md)

## Release decision

The selected scope is the full **breaking 1.2.0 public beta**. Removing imports, changing defaults and changing persisted identities all affect existing users. Never silently reinterpret v2 input. The [launch review](../../docs/testing/1.2.0/LAUNCH.md) maps the 1.1 guarantees to 37 candidate checks.

For the proposed clean break, define admin API v3 and a versioned state transition. Publish a matching SDK, CLI, daemon, provider image and conversion guide. Refuse incompatible client/server or peer combinations before mutation, including the local socket. Keep existing TLS, cluster identity, authorization, idempotency, errors, pagination and event retention unless a plan section explicitly changes them. No 1.0 `App(pods=...)` importer in this cycle.

## Build in order

Each phase finishes with a working SDK → admin API → committed state → worker path for the features it introduces. Keep unfinished capabilities unavailable. Do not edit the frozen 1.1 rubrics or carry their verdicts forward.

| Phase | Deliverable and affected areas | Exit check |
|---|---|---|
| 1. Contract | Define v3 JSON, handshake, errors and CLI equivalents. Create paired conversion fixtures for typed SDK specs and [v2 wire data](../../docs/api/v2.md). Document changed guarantees and settle the version decision. | All fields have defaults, validation, serialization and effects. The conversion report identifies every ambiguous input. |
| 2. Workloads | Flatten declarations in [Python](../../sdk/python/src/nabedra_container_apps/) and Rust. Reuse an internal normalized pod template. Extend [placement](../../daemon/src/scheduler/), [machine reconciliation](../../daemon/src/machine/), [Docker controls](../../daemon/src/docker.rs), autoscaling and usage. Implement workers, files, stop grace and label matching. | One service and one portless worker run with independently verified resources and graceful termination. |
| 3. Desired state | Generalize [app batch apply](../../daemon/src/state/deploy.rs) to a typed resource set. Add preview, dependency checks, policy derivation, slot DNS, explicit disconnection and deployment results. Extend [networking](../../daemon/src/net/) and CLI JSON input. | Mixed batches validate and commit atomically. Stale previews fail without partial changes. |
| 4. Runs | Unify [cron state](../../daemon/src/state/decl_cron.rs), [jobs](../../daemon/src/jobs/) and [handler dispatch](../../daemon/src/handlers/) behind job and run records. Implement family reservations, responder roles and short-lived credentials. Convert history, event payloads, logs and usage grouping. | Manual, scheduled and event triggers share history. A blocked drain leaves capacity for storage work. |
| 5. Storage and AWS | Implement explicit backing, retention, recovery, operation IDs and [provider](../../aws-handler/) changes together. Add the AWS factory after verifying the image. | A real disk survives a replacement and explicit adoption. Duplicate and stale callbacks cannot advance another operation. |
| 6. Access and release | Finalize scoped deploy authorization, SDK exports, CLI, examples, migration tooling, upgrade rehearsal, performance comparison and release notes. | All gates below have reproducible evidence for the release candidate. |

Write the authorization matrix in phase 1 and enforce it on every new route from its first implementation. Phase 6 verifies the combined surface. The release includes the plan's contracts together. If scheduling requires a cut, defer a complete independent feature such as files and remove it from examples and accepted fields. Keep storage safety, authorization and migration coupled to the features they protect.

## Convert existing installations

Generate a read-only conversion report first. Include old and new object keys, normalized diffs, changed run policy, required capacity, unresolved permissions, storage bindings, pinned images and migration blockers. Omit secret values. Never infer ownership from a reused name.

| 1.1 input | Proposed conversion |
|---|---|
| Any `PodSpec` on an app, cron or handler | Move `cpu` to `reserved_cpu` and `memory` to `reserved_memory` on the new `App` or `Job`. Keep `max_cpu`, `max_memory` and all resource defaults unchanged. Use the same names in Python and v3 JSON. |
| `App(pod_spec=PodSpec(...))` | Preserve route options, scale, suspension, pins and app incarnation. Existing apps have `max_runtime=None`. |
| `Cron` | Use `Job(id=...)`. Keep schedule, timezone, retries, pause state and attribution. Translate `app_id` network context to explicit outgoing grants after review. Preserve existing concurrent schedules with `overlap="allow"`. Require a chosen bound for previously unlimited attempts. |
| Handler-only or mixed app | Split out event jobs. Keep any serving app. Review grouping, job IDs, stopped state, labels, timeout, trigger authority, old app lifecycle dependencies and controller headroom. Resolve overlapping responders explicitly. |
| Ignored job ports, checks or ephemeral retention | Discard known serialized defaults in the converter and report them. Require review of non-default values. Reject these fields on new input. |
| Named or bidirectional connection | Move each direction to its source. Report old names for audit. Block unresolved references. |
| Local-backed persistent disk | Use `local` with its existing slot, host and data identity. Preserve external IDs, zones, retained records and sharing mode. Refuse unknown or inconsistent backing. |
| Old deployment, run, delivery, event and usage history | Preserve original IDs, timestamps, cursors, digests and totals. Map owners explicitly. Keep historical records readable. Block rollback of an unconvertible revision with a reason. Never re-fire old work. |

### Maintenance window for 1.1 → 1.2

1. Rehearse on an isolated copy with cloud actions disabled. Check exact versions, disk inventory and space. Resolve every conversion blocker. Quiesce writes and triggers, finish or explicitly cancel active runs, settle provider requests, flush usage and verify no outstanding owner changes.
2. Take and verify the [cluster backup and separate restore authority](../../README.md#backup-and-restore). Snapshot actual volume contents separately. Preserve local host mappings, original state directories, binaries and configuration. Stop and fence all old writers, including external responders, before switching ownership.
3. Convert into new state directories offline. Validate checksums, identity mappings, consensus membership and replay boundaries before activation. Do not let old logs apply against a new schema. Use the rehearsed, versioned converter. A normal disaster restore changes credentials and membership and requires an explicit recovery procedure.
4. Start compatible controllers together, verify quorum and state, then workers. Keep traffic, timers and provider dispatch gated until inventory, disk ownership, credentials, DNS and read-only checks pass. Reopen deliberately and verify one canary rollout and job.
5. Before reopening writes or external effects, roll back by fencing the new cluster and restoring the complete matching old state and binaries. After reopening, stop and reconcile data and cloud effects before recovery. Never downgrade a live store or restore older metadata over newer data blindly.

## Evidence required to ship

The [daemon](../../docs/testing/1.2.0/daemon/STATUS.md) and [SDK](../../docs/testing/1.2.0/sdk/python/STATUS.md) ledgers track the scenarios below. Keep correctness and performance verdicts separate. Capture commit, fixture, commands, seeds, observations and a negative control for each applicable check.

Two details govern interpretation of the frozen records. For PYV-004, v3 uses canonical field order for shape defects as well as semantic defects, regardless of object key order. Preserve the original list index, order map keys lexically and report unknown fields in lexical order after known fields. For VRUN-005 each new attempt gets its own execution timeout. A current infrastructure request may outlive one attempt and continue retrying after backoff.

| Gate | Required observation |
|---|---|
| Public contract | Run all examples against a packaged client and live daemon. Round-trip canonical JSON through Python, CLI and Rust. Invalid inputs agree on paths. Unknown fields, wrong version and missing environment fail before any mutation. Revisit PYCOR-005/006/012/034/035/038. |
| Capacity and caps | Three replicas from the overview reserve exactly 1.5 cores and 1536 MiB, then 2 cores and 2048 MiB with one surge. Inspect actual cgroups, omitted and independent maxima, measured throttling, OOM and recovery on apps and jobs. Check 80% scaling example and usage totals. Reuse RES-012/013/301. Resolve the stronger RES-203 victim-order claim against the [runtime limitations](../../daemon/src/docker.rs) before freezing new criteria. |
| Worker lifecycle | Demonstrate a portless worker becoming ready, crash-loop failure, a 45-second clean shutdown under a 5-minute grace and forced exit after grace. Check label mismatch, no eligible host and pinned storage. Confirm a changed secret file rolls once and an equal value never rolls. |
| Temporary apps | Verify an unlimited app stays active. Run three replicas with a two-hour limit under a controlled clock. Replace a pod, redeploy, change leaders and extend to three hours after 90 minutes. Verify no stop at hour two, one app stop at hour three, separate shutdown grace and no replacement. Repeat with a cleared deadline, a limit below elapsed time and a stale expiry after explicit start. Verify the default returns on the new activation. |
| Atomicity and review | Submit all permutations of one app, job, webhook and sheet. Fail the last input, race a route claim, change a dependency, delete/recreate a target, lose a leader after commit and repeat an identical request. Observe zero partial changes, one revision for a changed batch and none on preview or repeat. An unrelated write leaves the preview valid. |
| Network and slots | Verify default denial, both protocols, source replacement, explicit disconnect, target recreation and metrics isolation on real hosts. Continuously resolve slot and service names during surge, scale-down and node loss. No simultaneous published owners for one slot. |
| Runs and responders | Skip a one-minute occurrence behind a hung run, allow explicit overlap, cancel during retry and lose a manual reply. On three controllers and one full worker, run a ten-minute drain and start a cached volume job within 10 seconds. Fail a controller and verify no duplicate logical request, double reservation or live stale key. Adapt RES-303 and COR-317. |
| Storage and provider | Exercise local, external, shared and ephemeral lifetimes, failed attach, stale answers, deletion racing adoption and loss of a pinned host. Verify sentinel bytes after restart and recovery. Replay AWS requests against a provider fixture and verify EC2, EBS and EFS on an isolated live deployment before publishing the helper. |
| Authorization | Exercise SDK, CLI and direct HTTP. Reject a mixed unauthorized batch in full, disallowed secret bindings, privileged event jobs, token minting and machine changes with a CI key. Verify no ordinary pod gains metadata access. Check redaction and file cleanup after crash and restart. |
| Recovery | Convert a populated 1.1 cluster, interrupt conversion, recover the original, repeat and switch over. Compare every identity, volume checksum, secret version, pin, cursor, run count and usage total. Reject incompatible peers and prove no old trigger replay. |

For performance, use matching hardware, cached images and identical cluster sizes. Compare five paired runs against 1.1 for equivalent single-app writes, rollout, DNS and job starts using [PERF-008/010/011/014/017/020/021](../../docs/testing/daemon/rubrics/performance.csv). Proposed regression budget is 10% on the median of the five p95 measurements for each latency. Report absolute times and raw samples. Measure preview and mixed batches separately at 1, 10 and 100 resources, checking one commit per changed batch and no growth in committed state from previews. Do not compare a preview plus commit to a single direct write.
