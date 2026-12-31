//! Owner: M0 (shared; changes go through the integrator). Plan: Contracts, SQL block.
//!
//! The three databases. `raft.db` and `state.db` are verbatim from the plan, with contract
//! extensions marked `(M0)`: `allocation.ip`, and `(B3)`: `resource.version`. Every database is opened with
//! [`PRAGMAS`].

/// Applied on every connection.
pub const PRAGMAS: &str = "PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;";

/// Runs `f` on `conn` (opened with [`PRAGMAS`], in no transaction) without waiting for the disk
/// at its commits. The commits keep their order: the next commit that does wait makes them
/// durable too, and what a power loss takes is always the newest of them, never one in the
/// middle. A daemon that stops or is killed loses none. Only for what is derived from durable
/// data or is safe to do again.
pub(crate) fn unsynced<T>(
    conn: &mut rusqlite::Connection,
    f: impl FnOnce(&mut rusqlite::Connection) -> rusqlite::Result<T>,
) -> rusqlite::Result<T> {
    conn.pragma_update(None, "synchronous", "NORMAL")?;
    let result = f(conn);
    conn.pragma_update(None, "synchronous", "FULL")?;
    result
}

/// A pre-1.2.9 database gains only this table when it is opened. An empty
/// table is inert until every participant can enable a zone policy.
pub(crate) const ZONE_PROBE: &str = "CREATE TABLE IF NOT EXISTS zone_probe
    (machine TEXT PRIMARY KEY, epoch INTEGER NOT NULL, healthy INTEGER NOT NULL);";

/// Eligibility belongs to this enrollment. Retirement or a restore drops the identity
/// and its eligibility together. Changing the deployed role keeps the original constraint.
pub(crate) const MACHINE_AUTOMATIC: &str = "CREATE TABLE IF NOT EXISTS machine_automatic (
    machine TEXT PRIMARY KEY REFERENCES machine_identity(machine) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS machine_promotion (
    machine TEXT PRIMARY KEY REFERENCES machine_automatic(machine) ON DELETE CASCADE,
    install_id TEXT NOT NULL, recipient_key TEXT NOT NULL, generation INTEGER NOT NULL,
    membership_idx INTEGER, expires_at INTEGER NOT NULL, disk_bytes INTEGER NOT NULL,
    claimed_generation INTEGER
);";

/// A pending placement is exchanged for a machine at registration. Retain the
/// replacement link until retirement to fence concurrent replacement owners.
pub(crate) const MACHINE_PLACEMENT: &str = "
CREATE TABLE IF NOT EXISTS machine_placement (
    reservation TEXT PRIMARY KEY, owner TEXT NOT NULL, zone TEXT NOT NULL,
    profile TEXT NOT NULL CHECK(profile IN ('controller','ingress')),
    predecessor TEXT UNIQUE, expires_at INTEGER NOT NULL,
    instance TEXT UNIQUE, token TEXT UNIQUE, machine TEXT UNIQUE
);";

/// (1.2.12) Rollouts with steps (`state/steps.rs`). They have no rows before every controller
/// runs 1.2.12.
pub(crate) const ROLLOUT_STEPS: &str = "
CREATE TABLE IF NOT EXISTS rollout_step (                    -- beside its rollout_trial row
    app TEXT NOT NULL, pod TEXT NOT NULL, generation INTEGER NOT NULL,
    share INTEGER NOT NULL,                                  -- percent of the visitors
    at INTEGER NOT NULL,                                     -- log index of its last change
    since INTEGER,                                           -- ms, the pods it needs were all ready
    held INTEGER NOT NULL DEFAULT 0,                         -- set by hand: until the next promote
    token TEXT NOT NULL,
    policy TEXT NOT NULL,                                    -- the declared `rollout`
    passed INTEGER,                                          -- ms, everybody had it for the hold
    ending INTEGER NOT NULL DEFAULT 0,                       -- the version before goes, slot by slot
    exits_new INTEGER NOT NULL DEFAULT 0, exits_old INTEGER NOT NULL DEFAULT 0,
    hung INTEGER NOT NULL DEFAULT 0,                         -- of exits_new: failed liveness checks
    requests TEXT,                                           -- counted until it passed
    PRIMARY KEY (app, pod)
);
-- What the pods of an older version run, until the last one is gone and none can come back.
CREATE TABLE IF NOT EXISTS generation_template (
    app TEXT NOT NULL, pod TEXT NOT NULL, generation INTEGER NOT NULL,
    pod_spec TEXT NOT NULL, app_env TEXT NOT NULL, app_secrets TEXT NOT NULL,
    revision INTEGER NOT NULL,                               -- the last one that declared it
    pins TEXT NOT NULL,                                      -- its image, as in app_decl.resolved_images
    grants TEXT NOT NULL,                                    -- names of its connection resources
    served INTEGER NOT NULL,                                 -- when another version replaced it
    PRIMARY KEY (app, pod, generation)
);
-- What only an older version uses (`state/held.rs`), a connection or a volume, by resource name.
CREATE TABLE IF NOT EXISTS held_resource (
    app TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY (app, kind, name)
);
-- Revisions that `rollback` without a revision does not go back to.
CREATE TABLE IF NOT EXISTS withdrawn_revision (
    app TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY (app, revision)
);
-- 1.3.1: a slot with a disk whose declared version has not passed yet (`state/disk_slots.rs`).
CREATE TABLE IF NOT EXISTS disk_slot (
    app TEXT NOT NULL, pod TEXT NOT NULL, ordinal INTEGER NOT NULL,
    runs INTEGER NOT NULL,                                   -- the last generation that worked in it
    phase TEXT NOT NULL,                                     -- waits, fetch, try or back
    at INTEGER NOT NULL,                                     -- log index of the phase or download
    since INTEGER NOT NULL,                                  -- ms
    machine TEXT,                                            -- where its pod is, or was last
    fetched INTEGER NOT NULL DEFAULT 0,                      -- the new image is there
    message TEXT,                                            -- why the last download failed
    renew INTEGER NOT NULL DEFAULT 0,                        -- log index: older pods start again
    kept TEXT,                                               -- machine with room for what runs
    kept_cpu INTEGER NOT NULL DEFAULT 0,                     -- how much: milli
    kept_memory INTEGER NOT NULL DEFAULT 0,                  -- and bytes
    kept_max_cpu REAL, kept_max_memory INTEGER,              -- as in allocation_limits
    PRIMARY KEY (app, pod, ordinal)
);";

/// (1.3.1) Both are tables of their own: a 1.3.0 controller copies the tables it knows from a
/// snapshot, column by column, and leaves the others out.
pub(crate) const RESERVED_LIMITS: &str = "
-- A row: machines count each pod with a least (`state/least.rs`), since that log index.
CREATE TABLE IF NOT EXISTS pod_least (id INTEGER PRIMARY KEY CHECK (id = 1), since INTEGER NOT NULL);
-- The limits of a quota on what its group reserves, beside its row in `quota`; NULL: unlimited.
CREATE TABLE IF NOT EXISTS quota_reserved (
    label_key TEXT NOT NULL, label_value TEXT NOT NULL, cpu_milli INTEGER, memory_bytes INTEGER,
    PRIMARY KEY (label_key, label_value)
);";

/// The hot reservation and metering path never reads environment, files or setup scripts.
macro_rules! sandbox_tables {
    () => {
        "
CREATE TABLE IF NOT EXISTS sandbox (
    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, record TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS sandbox_forks ON sandbox(json_extract(record, '$.fork_of'));
CREATE INDEX IF NOT EXISTS sandbox_sources ON sandbox(json_extract(record, '$.snapshot_id'));
CREATE UNIQUE INDEX IF NOT EXISTS sandbox_saves ON sandbox(json_extract(record, '$.task.name'));
CREATE TABLE IF NOT EXISTS sandbox_snapshot (
    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sandbox_holding (
    id TEXT PRIMARY KEY, machine TEXT NOT NULL, labels TEXT NOT NULL,
    cpu_milli INTEGER NOT NULL, memory_bytes INTEGER NOT NULL, disk_bytes INTEGER NOT NULL,
    metered_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS sandbox_machine ON sandbox_holding(machine);"
    };
}
pub(crate) const SANDBOXES: &str = sandbox_tables!();

/// (1.3.2) What a `state.db` of an earlier version gains when it is opened, in this order.
pub(crate) const ADDED: [&str; 6] = [
    ZONE_PROBE,
    MACHINE_PLACEMENT,
    MACHINE_AUTOMATIC,
    ROLLOUT_STEPS,
    RESERVED_LIMITS,
    SANDBOXES,
];

/// Voters and standbys only.
pub const RAFT_DB: &str = "
CREATE TABLE IF NOT EXISTS log  (idx INTEGER PRIMARY KEY, term INTEGER NOT NULL, entry BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value BLOB NOT NULL);          -- vote, committed, purged
";

/// The state machine. Snapshot and backup are `VACUUM INTO`.
pub const STATE_DB: &str = concat!(sandbox_tables!(),"
CREATE TABLE IF NOT EXISTS resource   (kind TEXT, app TEXT NOT NULL DEFAULT '', name TEXT, spec TEXT NOT NULL,
                         generation INTEGER NOT NULL,
                         version INTEGER NOT NULL DEFAULT 0,                           -- (B3) If-Match of the row
                         PRIMARY KEY (kind, app, name));
-- (1.2.6) A deploy looks up the owner of each of its routes: without this it reads every route of
-- the cluster for each. The queries must spell the two expressions and `kind = 'route'` like this.
CREATE INDEX IF NOT EXISTS route_by_address
    ON resource (json_extract(spec, '$.domain'), json_extract(spec, '$.path')) WHERE kind = 'route';
CREATE INDEX IF NOT EXISTS grant_by_target
    ON resource (json_extract(spec, '$.target'), json_extract(spec, '$.source')) WHERE kind = 'connection';
CREATE TABLE IF NOT EXISTS pod_scale_clock (app TEXT NOT NULL, pod TEXT NOT NULL,
                         changed_at INTEGER NOT NULL, PRIMARY KEY (app, pod));
CREATE TABLE IF NOT EXISTS machine    (id TEXT PRIMARY KEY, install_id TEXT UNIQUE, info TEXT NOT NULL,
                         state TEXT NOT NULL, reachable INTEGER NOT NULL DEFAULT 1,
                         joined INTEGER NOT NULL DEFAULT 0, token TEXT,
                         block TEXT UNIQUE, changed_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS machine_overlay (
    machine TEXT PRIMARY KEY REFERENCES machine(id) ON DELETE CASCADE,
    public_key TEXT NOT NULL UNIQUE, port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535)
);
CREATE TABLE IF NOT EXISTS machine_identity (
    machine TEXT PRIMARY KEY REFERENCES machine(id) ON DELETE CASCADE,
    recipient_key TEXT NOT NULL UNIQUE, control_plane INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS retired_overlay_key (public_key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS retired_recipient_key (recipient_key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS allocation (instance TEXT NOT NULL, machine TEXT NOT NULL, generation INTEGER NOT NULL,
                         state TEXT NOT NULL DEFAULT 'active', status TEXT NOT NULL DEFAULT 'scheduled',
                         cpu_milli INTEGER NOT NULL, memory_bytes INTEGER NOT NULL, digest TEXT NOT NULL,
                         changed_at INTEGER NOT NULL,
                         ip TEXT NOT NULL,                                             -- (M0) pod address
                         allocated_at INTEGER NOT NULL,                                -- (A16) names the allocation
                         PRIMARY KEY (instance, generation, allocated_at));
-- (1.1.0, decision 24) A slot and generation may have two copies while a drain moves it
-- (surge, then retire); `alloc::allocate` admits a second one only while every other copy is
-- being retired (stopping, or on a draining or leaving machine). Never two on one machine.
CREATE UNIQUE INDEX IF NOT EXISTS allocation_copy_on_machine ON allocation (instance, generation, machine);
CREATE INDEX IF NOT EXISTS allocation_by_machine ON allocation (machine, changed_at);
CREATE INDEX IF NOT EXISTS machine_by_cell
    ON machine (json_extract(info, '$.cell'), joined, reachable);
CREATE TABLE IF NOT EXISTS job_run    (id TEXT, attempt INTEGER, state TEXT NOT NULL, PRIMARY KEY (id, attempt));
CREATE TABLE IF NOT EXISTS cron_occurrence (cron TEXT, scheduled_at INTEGER, job_run TEXT NOT NULL,
                         PRIMARY KEY (cron, scheduled_at));
CREATE TABLE IF NOT EXISTS cron_state (cron TEXT PRIMARY KEY, paused INTEGER NOT NULL, cursor INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS idempotency (key TEXT PRIMARY KEY, token TEXT NOT NULL, request_hash BLOB NOT NULL,
                         response TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idempotency_by_time ON idempotency (created_at);
CREATE TABLE IF NOT EXISTS token      (id TEXT PRIMARY KEY, hash BLOB NOT NULL CHECK(length(hash) = 32),
                         expires_at INTEGER, uses_left INTEGER, scope TEXT NOT NULL,
                         state TEXT NOT NULL CHECK(state IN ('active', 'inactive')), labels TEXT NOT NULL,
                         created_by TEXT, pending_until INTEGER, sealed_response BLOB, run TEXT);
CREATE TABLE IF NOT EXISTS secret     (name TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, version INTEGER NOT NULL,
                         digest BLOB NOT NULL CHECK(length(digest) = 32), updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS secret_version (
    name TEXT NOT NULL, version INTEGER NOT NULL, ciphertext BLOB NOT NULL, PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS secret_version_floor (name TEXT PRIMARY KEY, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS allocation_secret_pins (
    instance TEXT NOT NULL, generation INTEGER NOT NULL, allocated_at INTEGER NOT NULL, spec TEXT NOT NULL,
    PRIMARY KEY (instance, generation, allocated_at),
    FOREIGN KEY (instance, generation, allocated_at) REFERENCES allocation (instance, generation, allocated_at)
        ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS event      (seq INTEGER PRIMARY KEY, type TEXT NOT NULL, ts INTEGER NOT NULL, data TEXT NOT NULL);
-- Observed transition markers outlive retention. Only current declarations have live targets.
CREATE TABLE IF NOT EXISTS lifecycle_app (app TEXT PRIMARY KEY, phase TEXT NOT NULL);
-- (1.1.0, decision 61) A slot a raised count added to an app, whose pod has not been ready and has
-- not failed yet: it does not make the app `degraded`. `autoscaled`: added by `ScalePod` (the
-- autoscaler), not by a deploy or rollback: the app keeps its state while it starts.
CREATE TABLE IF NOT EXISTS lifecycle_new_slot (app TEXT NOT NULL, pod TEXT NOT NULL, ordinal INTEGER NOT NULL,
                         autoscaled INTEGER NOT NULL, PRIMARY KEY (app, pod, ordinal));
CREATE TABLE IF NOT EXISTS machine_suspicion (machine TEXT PRIMARY KEY, incarnation BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS pod_start_receipt (
    instance TEXT NOT NULL, generation INTEGER NOT NULL, allocated_at INTEGER NOT NULL,
    PRIMARY KEY (instance, generation, allocated_at),
    FOREIGN KEY (instance, generation, allocated_at) REFERENCES allocation (instance, generation, allocated_at)
        ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS pod_restart_receipt (
    instance TEXT NOT NULL, generation INTEGER NOT NULL, allocated_at INTEGER NOT NULL,
    container TEXT NOT NULL, started_at_nanos INTEGER NOT NULL,
    PRIMARY KEY (instance, generation, allocated_at, container, started_at_nanos),
    FOREIGN KEY (instance, generation, allocated_at) REFERENCES allocation (instance, generation, allocated_at)
        ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS route_ready_receipt (
    app TEXT NOT NULL, route TEXT NOT NULL, version INTEGER NOT NULL,
    pod TEXT NOT NULL, has_upstreams INTEGER NOT NULL, PRIMARY KEY (app, route)
);
CREATE INDEX IF NOT EXISTS route_receipt_by_pod ON route_ready_receipt (app, pod);
CREATE TABLE IF NOT EXISTS observed_volume (
    machine TEXT NOT NULL, instance TEXT NOT NULL, generation INTEGER NOT NULL,
    allocated_at INTEGER NOT NULL, resource_app TEXT NOT NULL, volume TEXT NOT NULL,
    version INTEGER NOT NULL, container TEXT NOT NULL, effect TEXT NOT NULL, retired_at INTEGER,
    PRIMARY KEY (machine, instance, generation, allocated_at, resource_app, volume, version, container, effect)
);
CREATE TABLE IF NOT EXISTS job_mount_configuration (
    machine TEXT NOT NULL, instance TEXT NOT NULL, generation INTEGER NOT NULL,
    allocated_at INTEGER NOT NULL, spec TEXT NOT NULL,
    PRIMARY KEY (machine, instance, generation, allocated_at)
);
CREATE TABLE IF NOT EXISTS cell_drain (cell TEXT PRIMARY KEY, started_at INTEGER NOT NULL, completed_at INTEGER);
CREATE TABLE IF NOT EXISTS machine_drain_receipt (machine TEXT PRIMARY KEY,
                         started_at INTEGER NOT NULL, completed_at INTEGER);
-- COR-019: the leader-stamped time (Entry.at, Unix ms) a machine entered Draining or Leaving;
-- a job attempt there is stopped once the drain timeout has passed since then.
CREATE TABLE IF NOT EXISTS machine_vacate (machine TEXT PRIMARY KEY, since INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS machine_idle_episode (
    machine TEXT PRIMARY KEY, episode INTEGER NOT NULL, since INTEGER NOT NULL, emitted INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_cursor (webhook TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS webhook_claim (
    webhook TEXT PRIMARY KEY, term INTEGER NOT NULL, revision INTEGER NOT NULL,
    cursor INTEGER NOT NULL, event INTEGER NOT NULL, token INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS applied    (id INTEGER PRIMARY KEY CHECK (id = 1), log_idx INTEGER NOT NULL);
-- A: extend here (job_run detail columns, membership blob for snapshots)
-- (A2) Counters that must never go backwards: next event seq, next machine id, oldest kept event.
CREATE TABLE IF NOT EXISTS state_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
-- (A2) Raft state-machine metadata written with the applied index (last applied log id, membership).
CREATE TABLE IF NOT EXISTS raft_meta (key TEXT PRIMARY KEY, value BLOB NOT NULL);
-- (A2) Tombstones: a removed machine stays removed (RemovedStaysRemoved).
CREATE TABLE IF NOT EXISTS removed_machine (id TEXT PRIMARY KEY, install_id TEXT UNIQUE);
-- (A2) Reservation columns the allocation table lacks (disk, GPU). One row per slot and
-- generation, shared by its copies (they reserve the same); it goes with the last copy.
CREATE TABLE IF NOT EXISTS allocation_extra (instance TEXT NOT NULL, generation INTEGER NOT NULL,
                         disk_bytes INTEGER NOT NULL, gpu INTEGER NOT NULL, PRIMARY KEY (instance, generation));
-- (A2) One digest per generation (G22) and the secret versions a generation fixes (rule Secrets).
CREATE TABLE IF NOT EXISTS generation_digest (app TEXT, pod TEXT, generation INTEGER, digest TEXT NOT NULL,
                         PRIMARY KEY (app, pod, generation));
CREATE TABLE IF NOT EXISTS pinned_secret (app TEXT, pod TEXT, generation INTEGER, secret TEXT,
                         version INTEGER NOT NULL, PRIMARY KEY (app, pod, generation, secret));
-- The platform (`os/architecture`) a machine read from an image it pulled, by manifest digest,
-- for images whose registry answer named none (`RecordImagePlatform`, `read::learned_architectures`).
CREATE TABLE IF NOT EXISTS image_platform (digest TEXT PRIMARY KEY, platform TEXT NOT NULL);
-- (A2) Job runs (job_run holds one row per attempt) and attempt placement.
CREATE TABLE IF NOT EXISTS run (id TEXT PRIMARY KEY, app TEXT NOT NULL, job TEXT NOT NULL, cron TEXT,
                         scheduled_at INTEGER, created_at INTEGER NOT NULL,
                         stop INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0,
                         event_seq INTEGER,                                    -- (1.1.0, P8) handler run
                         -- (1.1.0, COR-217) a cron run's pinned spec (`state::RunSpec` JSON): what
                         -- every attempt runs, whatever is deployed after the run was created
                         spec TEXT);
CREATE INDEX IF NOT EXISTS run_by_cron ON run (cron, done);
CREATE TABLE IF NOT EXISTS run_trigger (
    id TEXT PRIMARY KEY REFERENCES run(id) ON DELETE CASCADE,
    job TEXT NOT NULL, incarnation INTEGER NOT NULL, event_seq INTEGER, event TEXT, ancestry TEXT,
    family TEXT, subject TEXT, retry_at INTEGER, authority_term INTEGER, dispatched INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS event_job_once ON run_trigger(job, incarnation, event_seq)
    WHERE event_seq IS NOT NULL;
CREATE INDEX IF NOT EXISTS event_family_order ON run_trigger(family,job,event_seq);
CREATE TABLE IF NOT EXISTS attempt_history (
    id TEXT REFERENCES run(id) ON DELETE CASCADE, attempt INTEGER,
    created_at INTEGER NOT NULL, finished_at INTEGER, message TEXT, exit_code INTEGER,
    PRIMARY KEY (id,attempt)
);
-- (1.1.0, P4) The public CronRun of a run of a cron (`state/decl_cron.rs`); `run` keeps the engine side.
CREATE TABLE IF NOT EXISTS cron_run (id TEXT PRIMARY KEY, cron_id TEXT NOT NULL, revision INTEGER NOT NULL,
                         state TEXT NOT NULL, attempt INTEGER NOT NULL, created_at INTEGER NOT NULL,
                         started_at INTEGER, finished_at INTEGER, exit_code INTEGER, message TEXT);
CREATE INDEX IF NOT EXISTS cron_run_by_cron ON cron_run (cron_id, created_at, id);
CREATE INDEX IF NOT EXISTS cron_run_by_time ON cron_run (created_at, id);
CREATE TABLE IF NOT EXISTS job_attempt (id TEXT, attempt INTEGER, machine TEXT, started_at INTEGER,
                         PRIMARY KEY (id, attempt));
-- (B4, G14) Where the data of an instance's pod-scoped `local` persistent volume lives. `scope` is the
-- app the volume row belongs to ('' for a top-level volume). Dropped with the volume. A machine's removal
-- (also the restored leader's removal of an old machine) drops only the rows of volumes no app declares;
-- a declared volume's row stays, naming the machine that is gone, so its slot stays pending (FT-304).
CREATE TABLE IF NOT EXISTS volume_home (instance TEXT NOT NULL, scope TEXT NOT NULL, volume TEXT NOT NULL,
                         machine TEXT NOT NULL, PRIMARY KEY (instance, scope, volume));
CREATE INDEX IF NOT EXISTS volume_home_by_machine ON volume_home (machine);
CREATE TABLE IF NOT EXISTS webhook_dead_letter (webhook TEXT, seq INTEGER, attempts INTEGER NOT NULL, error TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (webhook, seq));
-- ───── 1.1.0 (change-map 2.2). `state_meta.state_format` = 2 marks a 1.1.0 database.
-- extend here: P2 (declarations and history)
CREATE TABLE IF NOT EXISTS app_decl (app TEXT PRIMARY KEY, incarnation INTEGER NOT NULL, declared TEXT NOT NULL,
                         normalized_hash BLOB NOT NULL, resolved_images TEXT NOT NULL, revision INTEGER NOT NULL);
-- The effective limit may be explicitly unlimited even when the declaration is finite.
CREATE TABLE IF NOT EXISTS app_activation (
    app TEXT PRIMARY KEY, activation INTEGER NOT NULL, max_runtime INTEGER,
    overridden INTEGER NOT NULL, started_at INTEGER, expires_at INTEGER,
    stopped INTEGER NOT NULL, reason TEXT
);
CREATE INDEX IF NOT EXISTS app_expiries ON app_activation(expires_at)
    WHERE stopped = 0 AND expires_at IS NOT NULL;
-- kind: cron | webhook | machine_scale | usage_webhook | updates
CREATE TABLE IF NOT EXISTS decl (kind TEXT, id TEXT, declared TEXT NOT NULL, normalized_hash BLOB NOT NULL,
                         resolved_images TEXT NOT NULL DEFAULT '{}', revision INTEGER NOT NULL, PRIMARY KEY (kind, id));
CREATE TABLE IF NOT EXISTS job_identity (id TEXT PRIMARY KEY, incarnation INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS infrastructure_declarations ON decl(kind,id)
    WHERE json_extract(declared,'$.infrastructure')=1;
CREATE TABLE IF NOT EXISTS declaration_revision (kind TEXT, resource_id TEXT, revision INTEGER, spec TEXT NOT NULL,
                         resolved_images TEXT NOT NULL, created_at INTEGER NOT NULL, PRIMARY KEY (kind, resource_id, revision));
-- targets: [{app, incarnation, generation}]
CREATE TABLE IF NOT EXISTS deployment (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, resource_id TEXT NOT NULL,
                         revision INTEGER NOT NULL, targets TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS deployment_by_time ON deployment (created_at);
-- extend here: P3 (failed only; other rollout states are derived)
CREATE TABLE IF NOT EXISTS rollout_state (app TEXT, pod TEXT, generation INTEGER, state TEXT NOT NULL,
                         message TEXT, since INTEGER NOT NULL, PRIMARY KEY (app, pod, generation));
-- (1.2.6) A new version that gets its first requests beside the pods of the version before
-- (`state/trial.rs`).
CREATE TABLE IF NOT EXISTS rollout_trial (
    app TEXT NOT NULL, pod TEXT NOT NULL, generation INTEGER NOT NULL,
    started INTEGER NOT NULL,                                -- log index
    reserve INTEGER NOT NULL,                                -- the generation before
    failed INTEGER NOT NULL DEFAULT 0,                       -- the newest generation that failed
    exit_code INTEGER, exited_at INTEGER,                    -- of a pod that had been ready
    PRIMARY KEY (app, pod)
);
-- What a machine last reported about one placed pod (`state::rollout::PodDetail`); times in ms.
-- One row per copy (`allocated_at` names it).
CREATE TABLE IF NOT EXISTS allocation_ports (
    instance TEXT NOT NULL, generation INTEGER NOT NULL, allocated_at INTEGER NOT NULL,
    ports TEXT NOT NULL,
    PRIMARY KEY (instance, generation, allocated_at),
    FOREIGN KEY (instance, generation, allocated_at)
        REFERENCES allocation (instance, generation, allocated_at) ON DELETE CASCADE);
-- Below 0 (1.3.1): no maximum, and what the pod's machine has.
CREATE TABLE IF NOT EXISTS allocation_limits (
    instance TEXT NOT NULL, generation INTEGER NOT NULL, allocated_at INTEGER NOT NULL,
    max_cpu REAL NOT NULL, max_memory INTEGER NOT NULL,
    PRIMARY KEY (instance, generation, allocated_at),
    FOREIGN KEY (instance, generation, allocated_at)
        REFERENCES allocation (instance, generation, allocated_at) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS pod_detail (instance TEXT NOT NULL, generation INTEGER NOT NULL,
                         allocated_at INTEGER NOT NULL,
                         created_at INTEGER NOT NULL, status TEXT, message TEXT,
                         waiting_since INTEGER NOT NULL, ready_since INTEGER,
                         settled INTEGER NOT NULL DEFAULT 0, exits INTEGER NOT NULL DEFAULT 0,
                         PRIMARY KEY (instance, generation, allocated_at),
                         FOREIGN KEY (instance, generation, allocated_at)
                             REFERENCES allocation (instance, generation, allocated_at)
                             ON DELETE CASCADE);
-- (1.1.0, decision 55) The stop gate of a pod that was ready when it was retired. From
-- `withdrawn_at` (the log index of its stop intent) no view lists its address. Its machine sends
-- SIGTERM once the gate passed (`passed_at`, the log index that passed it: every other reachable
-- machine reported a loaded view at or past `withdrawn_at`, or 5 s went by after `withdrawn_ms`)
-- and its own resolver and proxy are past `withdrawn_at` too. Goes with the allocation.
CREATE TABLE IF NOT EXISTS stop_gate (instance TEXT NOT NULL, generation INTEGER NOT NULL,
                         allocated_at INTEGER NOT NULL, machine TEXT NOT NULL,
                         withdrawn_at INTEGER NOT NULL, withdrawn_ms INTEGER NOT NULL, passed_at INTEGER,
                         PRIMARY KEY (instance, generation, allocated_at),
                         FOREIGN KEY (instance, generation, allocated_at)
                             REFERENCES allocation (instance, generation, allocated_at)
                             ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS stop_gate_by_machine ON stop_gate (machine);
CREATE INDEX IF NOT EXISTS stop_gate_pending ON stop_gate (withdrawn_at) WHERE passed_at IS NULL;
CREATE INDEX IF NOT EXISTS stop_gate_passed ON stop_gate (passed_at);
-- (decision 55) The highest view index each machine reported its resolver and proxy loaded: they
-- send no new connection to a pod withdrawn at or before it.
CREATE TABLE IF NOT EXISTS machine_view_loaded (
    machine TEXT PRIMARY KEY REFERENCES machine(id) ON DELETE CASCADE, idx INTEGER NOT NULL
);
-- (1.1.0, decision 57) Pod addresses are handed out next-fit after the machine's last one
-- (`pod_address_cursor`); a released address (`released_ms`: the releasing entry's time) is not
-- handed out again for 60 s unless the block has no other free address.
CREATE TABLE IF NOT EXISTS pod_address_cursor (
    machine TEXT PRIMARY KEY REFERENCES machine(id) ON DELETE CASCADE, ip TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS released_address (machine TEXT NOT NULL, ip TEXT NOT NULL, released_ms INTEGER,
                         PRIMARY KEY (machine, ip));
CREATE INDEX IF NOT EXISTS released_address_by_time ON released_address (released_ms);
-- extend here: P8 (handlers; handler_cursor.run: the run in flight)
-- handler.since: the last event seq committed before the handler was deployed (it sees later ones).
CREATE TABLE IF NOT EXISTS handler (app TEXT, job TEXT, event TEXT NOT NULL, cpu_milli INTEGER NOT NULL,
                         memory_bytes INTEGER NOT NULL, since INTEGER NOT NULL DEFAULT 0,
                         PRIMARY KEY (app, job));
CREATE TABLE IF NOT EXISTS handler_cursor (app TEXT PRIMARY KEY, seq INTEGER NOT NULL, run TEXT);
-- P8: one row per handler run (`apps.deliveries`); idx: the log index that started it (newest first).
-- state: pending | delivered | failed.
CREATE TABLE IF NOT EXISTS handler_delivery (run TEXT PRIMARY KEY, app TEXT NOT NULL, event_seq INTEGER NOT NULL,
                         idx INTEGER NOT NULL, state TEXT NOT NULL, message TEXT, finished_at INTEGER);
CREATE INDEX IF NOT EXISTS handler_delivery_by_app ON handler_delivery (app, idx);
-- P5: the replicated delivery log of cluster webhooks (`webhooks.deliveries`): one row per
-- (webhook, event) the dispatcher claimed. state: pending | delivered | failed. Kept 7 days.
CREATE TABLE IF NOT EXISTS webhook_delivery (webhook TEXT NOT NULL, event_seq INTEGER NOT NULL,
                         attempts INTEGER NOT NULL, state TEXT NOT NULL, last_attempt_at INTEGER,
                         message TEXT, PRIMARY KEY (webhook, event_seq));
-- extend here: P0/P6 (admin_sans, capacity_grace, capacity_repeat, idle_after)
CREATE TABLE IF NOT EXISTS cluster_config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- extend here: P6 (machines)
CREATE TABLE IF NOT EXISTS drain_episode (machine TEXT PRIMARY KEY, started_at INTEGER NOT NULL, deadline INTEGER,
                         state TEXT NOT NULL, message TEXT, finished_at INTEGER,
                         -- why a failed episode failed (decision 30): 'timeout' | 'unsafe' | 'cancelled'
                         reason TEXT);
CREATE TABLE IF NOT EXISTS shortage (id INTEGER PRIMARY KEY, zone_key TEXT NOT NULL, opened_at INTEGER NOT NULL,
                         last_emit_at INTEGER NOT NULL, last_payload TEXT NOT NULL, closed_at INTEGER);
-- (1.2.2) The deployed MachineScale: bounds on the number of workers (`state/decl_machine_scale.rs`).
CREATE TABLE IF NOT EXISTS machine_scale (id INTEGER PRIMARY KEY CHECK (id = 1), min INTEGER NOT NULL, max INTEGER NOT NULL);
-- (1.2.3) Label quotas (`state/quota.rs`): label_value '*' is the quota of every value of the key
-- without its own; a NULL limit is unlimited.
CREATE TABLE IF NOT EXISTS quota        (label_key TEXT, label_value TEXT, cpu_milli INTEGER, memory_bytes INTEGER, pods INTEGER,
                           PRIMARY KEY (label_key, label_value));
-- extend here: P7 (volumes, `state/volumes.rs`): one row per externally provisioned volume
-- (a persistent slot's disk, or a shared export; `slot` NULL). `size_bytes` is the provisioned
-- size, `target_size` the size of a pending resize. `removed`: no longer declared; `retained`:
-- removed with `retain=True` (kept, never deleted). `pending_op` is the request in flight (kept
-- on `failed` to name what failed); `force` marks a forced detach. `labels` are the app's.
CREATE TABLE IF NOT EXISTS provisioned_volume (volume_id TEXT PRIMARY KEY, app TEXT NOT NULL, incarnation INTEGER NOT NULL,
                         name TEXT NOT NULL, slot INTEGER, type TEXT NOT NULL, backing TEXT NOT NULL, size_bytes INTEGER,
                         external_id TEXT, nfs TEXT, device TEXT, zone TEXT, machine TEXT, state TEXT NOT NULL,
                         retained INTEGER NOT NULL DEFAULT 0, pending_op TEXT, pending_event INTEGER,
                         pending_since INTEGER, message TEXT, removed INTEGER NOT NULL DEFAULT 0,
                         force INTEGER NOT NULL DEFAULT 0, target_size INTEGER, labels TEXT NOT NULL DEFAULT '{}',
                         UNIQUE (app, name, slot));
CREATE INDEX IF NOT EXISTS provisioned_volume_by_machine ON provisioned_volume (machine);
-- The original target and terminal digest outlive the event log and the disk itself.
CREATE TABLE IF NOT EXISTS volume_operation (
    request_id TEXT PRIMARY KEY, volume_id TEXT NOT NULL, op TEXT NOT NULL,
    target TEXT NOT NULL, receipt TEXT, current INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS current_volume_operation ON volume_operation(volume_id) WHERE current=1;
-- A permanent receipt per attested disk. Never reissue a grant on another create.
CREATE TABLE IF NOT EXISTS ebs_create (
    external_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, issued INTEGER NOT NULL, spent INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS local_disk (
    volume_id TEXT PRIMARY KEY, instance TEXT NOT NULL, app TEXT NOT NULL, name TEXT NOT NULL,
    incarnation INTEGER NOT NULL, machine TEXT NOT NULL, zone TEXT, removed_at INTEGER, deleting INTEGER NOT NULL DEFAULT 0,
    UNIQUE(instance,app,name)
);
CREATE INDEX IF NOT EXISTS local_disk_by_machine ON local_disk(machine,deleting);
-- Deleted volumes, so a late answer is `applied: false` rather than `404` (kept 7 days).
CREATE TABLE IF NOT EXISTS volume_gone (volume_id TEXT PRIMARY KEY, at INTEGER NOT NULL);
-- extend here: P10 (usage, plan cluster/usage.md)
-- (1.2.4) Updates of nca itself (`state/update.rs`). The release the cluster moves to: `versions` are
-- those the machines ran when it started (JSON), `manifest` the exact text of its release.json.
CREATE TABLE IF NOT EXISTS update_target (id INTEGER PRIMARY KEY CHECK (id = 1), version TEXT NOT NULL,
                         versions TEXT NOT NULL, source TEXT NOT NULL, manifest TEXT NOT NULL,
                         signature TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, leader TEXT);
-- The machines that move now (`updating`) or failed (`failed`). `attempt`: the log index of the grant.
CREATE TABLE IF NOT EXISTS update_machine (machine TEXT PRIMARY KEY, state TEXT NOT NULL,
                         attempt INTEGER NOT NULL, since INTEGER NOT NULL, reason TEXT);
-- The last check, and `base`, from which the next one is counted. `announced`: the last version
-- `update.available` named.
CREATE TABLE IF NOT EXISTS update_check (id INTEGER PRIMARY KEY CHECK (id = 1), base INTEGER NOT NULL,
                         at INTEGER, result TEXT, version TEXT, message TEXT, announced TEXT);
-- (1.2.3) The accumulator of what a UsageWebhook delivers, kept only while one is deployed: one
-- running total per resource, machine and day. The quantity columns are `types::USAGE_COLUMNS`
-- (checked at compile time). `sealed`: the part of each column already in a batch (JSON, column ->
-- value); `dirty`: changed since the last seal.
CREATE TABLE IF NOT EXISTS usage_days (day TEXT NOT NULL, kind TEXT NOT NULL, resource_id TEXT NOT NULL,
                         machine_id TEXT NOT NULL, labels TEXT NOT NULL, machine_labels TEXT NOT NULL,
                         pod_ms INTEGER NOT NULL DEFAULT 0, cpu_reserved_core_ms INTEGER NOT NULL DEFAULT 0,
                         cpu_used_core_ms INTEGER NOT NULL DEFAULT 0, cpu_burst_core_ms INTEGER NOT NULL DEFAULT 0,
                         memory_reserved_mib_ms INTEGER NOT NULL DEFAULT 0, memory_used_mib_ms INTEGER NOT NULL DEFAULT 0,
                         memory_burst_mib_ms INTEGER NOT NULL DEFAULT 0, disk_mib_ms INTEGER NOT NULL DEFAULT 0,
                         ingress_bytes INTEGER NOT NULL DEFAULT 0, egress_bytes INTEGER NOT NULL DEFAULT 0,
                         private_bytes INTEGER NOT NULL DEFAULT 0,
                         sealed TEXT NOT NULL DEFAULT '{}', dirty INTEGER NOT NULL DEFAULT 1,
                         updated_at_ms INTEGER NOT NULL,
                         PRIMARY KEY (day, kind, resource_id, machine_id, labels, machine_labels));
CREATE INDEX IF NOT EXISTS usage_days_dirty ON usage_days (dirty) WHERE dirty = 1;
-- `settled_ms`: the machine's usage clock at its last committed settle (1.2.3 trim).
CREATE TABLE IF NOT EXISTS usage_report (machine TEXT PRIMARY KEY, seq INTEGER NOT NULL,
                         settled_ms INTEGER NOT NULL DEFAULT 0);
-- (1.2.3) The deployed UsageWebhook (`state/decl_usage_webhook.rs`). `since`: metering for delivery
-- starts here; `sealed_at`: the last seal; `last_error`, `last_ack_at`, `failing_since`: delivery.
CREATE TABLE IF NOT EXISTS usage_webhook (id INTEGER PRIMARY KEY CHECK (id = 1), url TEXT NOT NULL,
                         secret TEXT NOT NULL, every_ms INTEGER NOT NULL, split_by TEXT, since INTEGER NOT NULL,
                         sealed_at INTEGER, last_error TEXT, last_ack_at INTEGER, failing_since INTEGER);
-- (1.2.3) One row per record key (`usage::seal`): `through` is the end of its last record, `busy_seq`
-- the undelivered batch that holds it. A resource's next record starts at the largest `through` of
-- its keys, and it gets none while any of its keys is in an undelivered batch.
CREATE TABLE IF NOT EXISTS usage_key (kind TEXT NOT NULL, resource_id TEXT NOT NULL, labels TEXT NOT NULL,
                         machine_labels TEXT NOT NULL, through INTEGER NOT NULL, busy_seq INTEGER,
                         PRIMARY KEY (kind, resource_id, labels, machine_labels));
-- (1.2.3) While a UsageWebhook is deployed, the labels of an app or cron (or the machine labels of a
-- machine) from `at` (cluster clock; the row at 0 holds those before the first change): where its
-- records are cut (`usage::seal`). Trimmed to what the next records need.
CREATE TABLE IF NOT EXISTS usage_labels (kind TEXT NOT NULL, resource_id TEXT NOT NULL, at INTEGER NOT NULL,
                         labels TEXT NOT NULL, PRIMARY KEY (kind, resource_id, at));
-- (1.2.3) Up to when each joined machine's allocatable capacity is metered (apply meters it at
-- every seal and just before every change of the machine, `state::usage::meter_machines`).
CREATE TABLE IF NOT EXISTS usage_machine (machine TEXT PRIMARY KEY, at INTEGER NOT NULL);
-- (1.2.3) Sealed, undelivered batches: the exact bytes every attempt sends.
CREATE TABLE IF NOT EXISTS usage_outbox (seq INTEGER PRIMARY KEY, split TEXT, body BLOB NOT NULL,
                         sealed_at INTEGER NOT NULL);
-- (1.2.3) The batch id series (grows at every restore) and the next batch sequence; never reset.
CREATE TABLE IF NOT EXISTS usage_series (id INTEGER PRIMARY KEY CHECK (id = 1), series INTEGER NOT NULL,
                         next_seq INTEGER NOT NULL);
-- What each machine meters, as of its last committed report (`state::usage`): the leader's fill
-- of a removed machine starts at `settled_ms`; `released_ms` is when apply released the allocation.
-- A meter the machine never reported starts at its placement. `closed`: the machine reported the
-- meter closed while its allocation was still held (its count is final; kept until the release).
CREATE TABLE IF NOT EXISTS usage_meter (machine TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL,
                         resource_id TEXT NOT NULL, labels TEXT NOT NULL, machine_labels TEXT NOT NULL,
                         cpu_milli INTEGER NOT NULL, memory_bytes INTEGER NOT NULL, run TEXT,
                         settled_ms INTEGER NOT NULL, released_ms INTEGER,
                         stop_ms INTEGER,  -- committed stop the machine must reconcile to
                         closed INTEGER NOT NULL DEFAULT 0,
                         PRIMARY KEY (machine, id));
-- Lifetime totals of each attempt of a cron run (`CronRun.usage`).
CREATE TABLE IF NOT EXISTS usage_run (run TEXT NOT NULL, machine TEXT NOT NULL, meter TEXT NOT NULL,
                         cron TEXT NOT NULL, totals TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0,
                         updated_at_ms INTEGER NOT NULL, PRIMARY KEY (run, machine, meter));
-- Up to when each volume's disk usage is metered (the leader meters volumes in apply).
CREATE TABLE IF NOT EXISTS usage_volume (volume_id TEXT PRIMARY KEY, at INTEGER NOT NULL);
-- The last measured bytes of each shared volume declared without a size (charged as its size).
CREATE TABLE IF NOT EXISTS usage_volume_bytes (volume_id TEXT PRIMARY KEY, bytes INTEGER NOT NULL,
                         measured_ms INTEGER NOT NULL, machine TEXT NOT NULL);
-- (1.2.1) Uploaded certificates (`state/certificates.rs`).
CREATE TABLE IF NOT EXISTS certificate (
    id TEXT PRIMARY KEY, fingerprint BLOB NOT NULL UNIQUE,   -- SHA-256 of the leaf DER
    domains TEXT NOT NULL,                                   -- JSON array, sorted
    issuer TEXT NOT NULL, key_type TEXT NOT NULL,
    not_before INTEGER NOT NULL, not_after INTEGER NOT NULL, created_at INTEGER NOT NULL,
    chain TEXT NOT NULL,                                     -- PEM, public
    key BLOB NOT NULL,                                       -- PKCS#8 PEM sealed with the data key
    warned INTEGER                                           -- smallest day threshold already announced
);
-- (1.2.5) Cluster links (`state/links.rs`).
CREATE TABLE IF NOT EXISTS link (
    id TEXT PRIMARY KEY,                                     -- link_<12 hex>, also the id of its token row
    url TEXT NOT NULL, name TEXT,                            -- the website, and its name for this cluster
    code_hash BLOB NOT NULL UNIQUE,                          -- the same token again is the same link
    code BLOB,                                               -- sealed with the data key; NULL once connected
    key BLOB NOT NULL,                                       -- sealed; 32 random bytes made by the cluster
    state TEXT NOT NULL,                                     -- connecting | connected | failing
    reason TEXT, last_answer_at INTEGER, created_at INTEGER NOT NULL
);
-- Only ingress failures are persisted. A healthy machine has no row.
CREATE TABLE IF NOT EXISTS ingress_problem (machine TEXT PRIMARY KEY, reason TEXT NOT NULL);
-- (1.2.6) Automatic certificates (`state/automatic.rs`). Every key is sealed with the data key.
CREATE TABLE IF NOT EXISTS acme_account (directory TEXT PRIMARY KEY, url TEXT, key BLOB NOT NULL,
                         fingerprint TEXT NOT NULL);        -- one key for all, whatever the authority
CREATE TABLE IF NOT EXISTS automatic_certificate (
    domain TEXT PRIMARY KEY, issuer TEXT NOT NULL,           -- acme | internal
    state TEXT NOT NULL, cause TEXT, reason TEXT,            -- waiting | issuing | ready | failing
    directory TEXT,                                          -- of the authority that issued it
    id TEXT, not_before INTEGER, not_after INTEGER,          -- the certificate it has
    renew_at INTEGER, window_start INTEGER, window_end INTEGER,
    next_try INTEGER, tries INTEGER NOT NULL, port INTEGER,  -- since the last success; of the last check
    checks TEXT NOT NULL,                                    -- JSON: when checks were asked for in the last hour
    warned INTEGER,
    order_url TEXT, order_key BLOB, order_token TEXT,        -- the open order
    since INTEGER NOT NULL,                                  -- when it was first asked for
    issued_at INTEGER, rushed INTEGER NOT NULL DEFAULT 0,    -- by the authority; early ones in a row
    kept_id TEXT, kept TEXT                                  -- JSON: the authority's, while the route is internal
);
CREATE INDEX IF NOT EXISTS automatic_certificate_id ON automatic_certificate (id) WHERE id IS NOT NULL;
CREATE INDEX IF NOT EXISTS automatic_certificate_kept ON automatic_certificate (kept_id) WHERE kept_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS automatic_certificate_pem (id TEXT PRIMARY KEY, leaf TEXT NOT NULL,
                         issuer_chain TEXT NOT NULL, key BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS automatic_certificate_pem_issuer ON automatic_certificate_pem (issuer_chain);
-- What follows the leaf in a chain, once for all certificates of one issuer.
CREATE TABLE IF NOT EXISTS issuer_chain (id TEXT PRIMARY KEY, pem TEXT NOT NULL);
-- The cluster authority that signs internal certificates.
CREATE TABLE IF NOT EXISTS internal_root (id INTEGER PRIMARY KEY CHECK (id = 1),
                         certificate TEXT NOT NULL, key BLOB NOT NULL);
-- One sealed WireGuard secret generated during cluster setup or restore.
CREATE TABLE IF NOT EXISTS pair_secret (
    id TEXT PRIMARY KEY, sealed BLOB NOT NULL,               -- with the data key; one row at most
    created_at INTEGER NOT NULL
);
-- (1.2.6) Why no machine was added for an open shortage (`state/shortage.rs`). `idx`: the log entry
-- that wrote it, so the highest is the newest.
CREATE TABLE IF NOT EXISTS shortage_failure (shortage INTEGER PRIMARY KEY, message TEXT NOT NULL,
                         idx INTEGER NOT NULL);
");

/// Every machine, never replicated: identity, cached view, daemon-local events and
/// webhooks, delivery attempts, unacknowledged status reports. (M0: the plan names the
/// contents; the tables are chosen here.)
pub const LOCAL_DB: &str = "
-- A: install_id, machine_id, cluster_id, ca.pem, cert.pem, key.pem, data_key, gossip_key, admin endpoint list
CREATE TABLE IF NOT EXISTS identity (key TEXT PRIMARY KEY, value BLOB NOT NULL);
-- D: the cached view (one row), with the time a voter last confirmed it (boot fencing)
CREATE TABLE IF NOT EXISTS view (id INTEGER PRIMARY KEY CHECK (id = 1), cursor INTEGER NOT NULL,
                         body TEXT NOT NULL, confirmed_at INTEGER);
-- D: the cached view's endpoints, one row each (`body` of `view` then lists none), written in the
-- same transaction as the `view` row, so a delta rewrites only the endpoints it changes
CREATE TABLE IF NOT EXISTS view_endpoint (key TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS worker_secret_cache (
    instance TEXT NOT NULL, generation INTEGER NOT NULL, allocated_at INTEGER NOT NULL, ciphertext BLOB NOT NULL,
    PRIMARY KEY (instance, generation, allocated_at)
);
-- 1.2.1: the keys of the stored certificates this ingress machine serves, sealed with
-- `worker_secret_cache_key`; a row whose ID left the view is deleted
CREATE TABLE IF NOT EXISTS ingress_certificate_key (id TEXT PRIMARY KEY, ciphertext BLOB NOT NULL);
-- 1.2.6: the automatic certificates this ingress machine serves, chain and key sealed the same way
CREATE TABLE IF NOT EXISTS ingress_certificate (id TEXT PRIMARY KEY, ciphertext BLOB NOT NULL);
-- D: status reports not yet acknowledged by a voter, resent until committed
CREATE TABLE IF NOT EXISTS pending_report (instance TEXT PRIMARY KEY, generation INTEGER NOT NULL,
                         body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pending_pod_start (
    instance TEXT NOT NULL, generation INTEGER NOT NULL, allocated_at INTEGER NOT NULL,
    started_at INTEGER,
    PRIMARY KEY (instance, generation, allocated_at)
);
CREATE TABLE IF NOT EXISTS armed_pod_restart (
    container TEXT PRIMARY KEY, allocation TEXT NOT NULL, previous_start INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_pod_restart (body TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS pending_route_ready (
    app TEXT NOT NULL, route TEXT NOT NULL, version INTEGER NOT NULL,
    PRIMARY KEY (app, route, version)
);
CREATE TABLE IF NOT EXISTS pending_volume_receipt (body TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS closing_volume_container (id TEXT PRIMARY KEY, body TEXT NOT NULL);
-- D: when this machine began the stop grace of a container it is stopping (Unix ms): a daemon
-- restart resumes the stop with what is left of the grace instead of starting it again
CREATE TABLE IF NOT EXISTS stop_began (container TEXT PRIMARY KEY, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS stop_grace (
    container TEXT PRIMARY KEY REFERENCES stop_began(container) ON DELETE CASCADE,
    duration_ms INTEGER NOT NULL
);
-- F: daemon-scope events (daemon.*) and webhooks; cursor is over local_event.seq
CREATE TABLE IF NOT EXISTS local_event (seq INTEGER PRIMARY KEY, type TEXT NOT NULL, ts INTEGER NOT NULL,
                         data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS daemon_webhook (name TEXT PRIMARY KEY, spec TEXT NOT NULL,
                         cursor INTEGER NOT NULL DEFAULT 0);
-- F: delivery attempts of both scopes (cluster scope recorded by the delivering leader)
CREATE TABLE IF NOT EXISTS delivery (id INTEGER PRIMARY KEY, webhook TEXT NOT NULL, scope TEXT NOT NULL,
                         event_seq INTEGER NOT NULL, attempt INTEGER NOT NULL, status INTEGER,
                         error TEXT, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS delivery_by_webhook ON delivery (webhook, id);
-- D (1.2.2): the images this machine pulled itself (`machine::images`), by the reference it
-- pulled (`repo@sha256:..`, Docker's short form), and how long no allocation of a fresh view
-- used each one (ms); an image that is not listed here is never removed
CREATE TABLE IF NOT EXISTS pulled_image (reference TEXT PRIMARY KEY, unused_ms INTEGER NOT NULL);
-- D: extend here
-- F: extend here
";
