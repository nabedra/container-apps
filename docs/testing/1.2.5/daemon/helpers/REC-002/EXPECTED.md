# REC-002 on 1.2.5: expectations, fixed before the first run

Product under test: `release/1.2.5` at `5b6b96b6`, release build, `nca 1.2.5`, SHA-256
`8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`. Patch build: the same commit plus
`patch-build.patch` (version 1.2.6, the log line `nca daemon starting` gets ` (patch build)`). Control:
the same commit plus `patch-build-with-layout-rename.patch` (the patch build, and the column
`cron_protocol.activated_at` renamed `activated_ms` with no migration). Both built with
`cargo build --release --locked` by `~/nca127/bin/build`.

Topology: three machines of the shared fixture (`cluster.sh up --controllers 3 --workers 0`), all
controllers (three voters), no link. One machine that is only a worker is therefore not covered. Apps:
`pin-m1` to `pin-m3` (3 pods each, pinned to one machine by a label), `web` (3 revisions: scale 4, 5,
6), `api` (2 revisions: scale 2, 3), and one secret `seed` so that the secret tables are not empty.

## Steps

- Baseline: two full readings 15 s apart with nothing done, compared like step 1.
- Step 1, one machine at a time (the two followers, then the leader): the same bytes are written as a
  new file over `/usr/local/bin/nca` (`docker cp` to a temporary name and `mv -f`, a new inode, as
  `cargo install` leaves it), then `nca restart`. Nothing else. `cargo install` itself is not run.
- Step 2: `nca stop` on all three at once, the patch build written as a new file on all three, `nca
  start` on all three at once.
- Before each counted part (each restart of step 1, the start of step 2) wait for a 1-minute load below
  8 (looked at every 30 s, at most 30 minutes, then run anyway and say so).

## "Equal", for every item

Read on every machine and through the API before and after each restart and step 2.

1. Workload containers (label `nca.alloc` in the machine's Docker): the set of (full id, `StartedAt`,
   pid, restart count, status) is equal and not empty. Helper containers (the ingress proxy) are
   reported apart.
2. Machine ids: `machine_id`, `install_id`, `cluster_id` of `local.db` equal; the ids printed by `nca
   --json machines` on each machine and by `machines.list()` equal; three machines.
3. Certificate: SHA-256 fingerprint of the DER of `local.db` `cert.pem` equal; SHA-256 of `key.pem`,
   `ca.pem`, `worker_ca.pem` equal. The certificate a controller presents on 7400 is reported; it is
   required equal only if it equals `cert.pem` at the baseline.
4. Address block: `local.db` `block`, `machine.block` of `state.db` and every pod's addresses equal.
5. Cached view: the `body` of `local.db` `view`, parsed, equal outside `cursor` and `endpoints_at`
   (not lower), `sections_hash`, `reach_hash`, `extra.leader` (only when the leader changed) and, in
   step 2, `record.info.daemon_version`; the rows of `view_endpoint` equal; `confirmed_at` not lower.
6. `apps.list()` (every field and version) and every app's `apps.history(app_id)` (every field) equal;
   the raw JSON of `GET /v3/apps` and `GET /v3/apps/{id}/history` equal; the same through each
   controller. `apps.pods` (id, app, slot, machine, generation, image, state, ready, addresses) equal.
   `machines.list()` (id, address, role, ingress, labels, architecture, state, resources) equal;
   `last_seen` not lower; `daemon_version` equal in step 1, reported in step 2.
7. Replicated log (`raft.db`): every entry of the earlier reading whose index the later log still
   covers is there with the same term and bytes; anything no longer there is at or below the later
   `purged` index; the list of distinct terms before is a prefix of the one after; `sm_membership`
   (the voter group) equal; `committed` and `sm_applied` indexes not lower; `voter_ids` equal.
8. State store (`state.db`, every table): each table's rows equal, except the tables named here, which
   move in a running cluster and are only reported:
   `event`, `idempotency`, `applied`, `state_meta`, `raft_meta`, `update_check`, `usage_report`,
   `usage_meter`, `usage_machine`, `usage_run`, `usage_volume`, `usage_volume_bytes`, `pod_detail`,
   `machine_view_loaded`, `stop_gate`, `rollout_traffic_hold`, `lifecycle_app`, `lifecycle_revision`,
   `lifecycle_target`, `lifecycle_new_slot`, `machine_suspicion`, `route_ready_receipt`,
   `pod_start_receipt`, `pod_restart_receipt`, `machine_idle_episode`, `machine_vacate`,
   `drain_episode`, `shortage`, `webhook_cursor`, `webhook_claim`, `webhook_delivery`,
   `webhook_dead_letter`, `observed_volume`, `job_mount_configuration`, `cell_drain`,
   `machine_drain_receipt`, `pod_scale_clock`.
   Of those: every `event` and `idempotency` row of the earlier reading is still there, the applied
   index is not lower, `state_format` is 5 both times. Columns left out of the equal tables:
   `allocation.status` and `.changed_at`, `machine.changed_at`, and in step 2
   `machine.info.daemon_version` (a machine reports its new version, `update/machine.rs`). Rows of
   `secret*` whose name starts with `probe-` are the writes of this check and are left out. A table
   that `state.db` has before must exist after. `revision_v2`, `app_decl`, `machine`, `allocation`,
   `cron_protocol` and `secret` are not empty. `local.db` `data_format` is 5 both times.
9. A write (`secrets.set("probe-...")`, retried every 0.25 s with a 4 s client timeout) succeeds within
   the leader wait W of the daemon's `/etc/nca/config.json`, `max(propose_timeout, 2 *
   election_timeout_max)`, counted from the moment the daemon command is issued. Step 1: through
   another controller and through the restarted machine. Step 2: through each controller, from the
   first `nca start`.

## Also

- Step 1, "`nca restart` follows the new binary": `nca restart` exits 0; the daemon has a new pid and
  `/proc/<pid>/exe` is the inode of the new file, not marked `(deleted)`.
- Step 2: every daemon is `inactive` before the files are placed and the containers are unchanged;
  `nca version` says 1.2.6 on all three; the journal of every machine holds the changed line with
  version 1.2.6.
- Each machine has at least 3 Ready pods immediately before each restart and before step 2.
- "Real systemd": PID 1 of the machine containers, its version and state are recorded. This is systemd
  in a privileged container, not a VM, a physical host or a GitHub runner.

## Negative control

A fresh cluster of the product build with the same apps, then step 2 alone with the control build.
Prediction: `StateStore::open` runs `CREATE TABLE IF NOT EXISTS`, so the old table stays, and then
prepares `SELECT activated_ms ...`, which SQLite refuses (`no such column`). Every controller's daemon
exits at start and systemd starts it again. Failing: "the daemon reports running", the write through
each controller, "cluster healthy again", the patch build running, the cluster reads through the SDK.
Still passing, because no daemon touches them: the machine-level comparisons (containers, ids,
certificates, blocks, view, log, state store).
