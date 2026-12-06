//! Owner: M0 (shared; changes go through the integrator). Plan: Contracts, SQL block.
//!
//! The three databases. `raft.db` and `state.db` are verbatim from the plan, with one
//! contract extension marked `(M0)`: `allocation.ip`. Every database is opened with
//! [`PRAGMAS`].

/// Applied on every connection.
pub const PRAGMAS: &str = "PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;";

/// Voters and standbys only.
pub const RAFT_DB: &str = "
CREATE TABLE IF NOT EXISTS log  (idx INTEGER PRIMARY KEY, term INTEGER NOT NULL, entry BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value BLOB NOT NULL);          -- vote, committed, purged
";

/// The state machine. Snapshot and backup are `VACUUM INTO`.
pub const STATE_DB: &str = "
CREATE TABLE IF NOT EXISTS resource   (kind TEXT, app TEXT NOT NULL DEFAULT '', name TEXT, spec TEXT NOT NULL,
                         generation INTEGER NOT NULL, PRIMARY KEY (kind, app, name));
CREATE TABLE IF NOT EXISTS revision   (id INTEGER PRIMARY KEY, blueprint TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS machine    (id TEXT PRIMARY KEY, install_id TEXT UNIQUE, info TEXT NOT NULL,
                         state TEXT NOT NULL, reachable INTEGER NOT NULL DEFAULT 1,
                         joined INTEGER NOT NULL DEFAULT 0, token TEXT,
                         block TEXT UNIQUE, changed_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS allocation (instance TEXT PRIMARY KEY, machine TEXT NOT NULL, generation INTEGER NOT NULL,
                         state TEXT NOT NULL DEFAULT 'active', status TEXT NOT NULL DEFAULT 'scheduled',
                         cpu_milli INTEGER NOT NULL, memory_bytes INTEGER NOT NULL, digest TEXT NOT NULL,
                         changed_at INTEGER NOT NULL,
                         ip TEXT NOT NULL);                                            -- (M0) pod address
CREATE INDEX IF NOT EXISTS allocation_by_machine ON allocation (machine, changed_at);
CREATE TABLE IF NOT EXISTS job_run    (id TEXT, attempt INTEGER, state TEXT NOT NULL, PRIMARY KEY (id, attempt));
CREATE TABLE IF NOT EXISTS cron_occurrence (cron TEXT, scheduled_at INTEGER, job_run TEXT,      -- job_run NULL: skipped
                         PRIMARY KEY (cron, scheduled_at));
CREATE TABLE IF NOT EXISTS cron_state (cron TEXT PRIMARY KEY, paused INTEGER NOT NULL, cursor INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS idempotency (key TEXT PRIMARY KEY, token TEXT NOT NULL, request_hash BLOB NOT NULL,
                         response TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS token      (id TEXT PRIMARY KEY, hash BLOB NOT NULL, role TEXT NOT NULL, expires_at INTEGER, uses_left INTEGER);
CREATE TABLE IF NOT EXISTS secret     (name TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS event      (seq INTEGER PRIMARY KEY, type TEXT NOT NULL, ts INTEGER NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS webhook_cursor (webhook TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS applied    (id INTEGER PRIMARY KEY CHECK (id = 1), log_idx INTEGER NOT NULL);
-- A: extend here (job_run detail columns, membership blob for snapshots)
";

/// Every machine, never replicated: identity, cached view, daemon-local events and
/// webhooks, delivery attempts, unacknowledged status reports. (M0: the plan names the
/// contents; the tables are chosen here.)
pub const LOCAL_DB: &str = "
-- A: install_id, machine_id, cluster_id, ca.pem, cert.pem, key.pem, data_key, gossip_key, admin endpoint list
CREATE TABLE IF NOT EXISTS identity (key TEXT PRIMARY KEY, value BLOB NOT NULL);
-- D: the cached view (one row), with the time a voter last confirmed it (boot fencing)
CREATE TABLE IF NOT EXISTS view (id INTEGER PRIMARY KEY CHECK (id = 1), cursor INTEGER NOT NULL,
                         body TEXT NOT NULL, confirmed_at INTEGER);
-- D: status reports not yet acknowledged by a voter, resent until committed
CREATE TABLE IF NOT EXISTS pending_report (instance TEXT PRIMARY KEY, generation INTEGER NOT NULL,
                         body TEXT NOT NULL);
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
-- D: extend here
-- F: extend here
";
