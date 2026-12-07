//! Owner: F. Plan: Protocol rules ("Events and webhooks"), Contracts (`GET /v1/events`),
//! SDK reference (events), Tests T6.
//!
//! Cluster events are committed (`AppendEvent`) and read from `state.db`; daemon events
//! (`daemon.*`) live in `local.db`. [`EventLog`] is the one handle for both. The leader's
//! [`HousekeepingTask`] proposes `TrimEvents` (never past the lowest webhook cursor) and
//! `ExpireIdempotency`.
//!
//! Cursor semantics (`WatchNoGap`): a cursor `c` means "every event up to `c` was seen".
//! Reading from `c > 0` when event `c + 1` was trimmed is `not_found`, never a silent gap;
//! `c = 0` reads from the oldest kept event. The persisted floor detects stale cursors
//! even when housekeeping has trimmed every cluster event.

use crate::Result;
use crate::error::Error;
use crate::types::*;
use std::time::Duration;

/// Rows scanned per read when a type filter skips events.
const SCAN_BATCH: u32 = 1_000;
/// A watch sends at most this many events ahead of a slow reader.
const WATCH_BUFFER: usize = 256;
/// `local.db` has no change feed: daemon-event watches poll it.
const LOCAL_POLL: Duration = Duration::from_millis(500);

struct Scan {
    items: Vec<Event>,
    frontier: u64,
    more: bool,
}

/// The command that appends a cluster event (for proposers and leader tasks).
pub fn event(event_type: &str, data: serde_json::Value) -> Command {
    Command::AppendEvent {
        event_type: event_type.to_string(),
        data,
    }
}

/// `types` filter: empty or `*` matches all; `pod.*` matches a scope; else exact names.
pub fn type_matches(types: &[String], t: &str) -> bool {
    types.is_empty()
        || types.iter().any(|f| {
            f == "*"
                || f == t
                || f.strip_suffix(".*")
                    .is_some_and(|s| t.strip_prefix(s).is_some_and(|r| r.starts_with('.')))
        })
}

/// Reads up to `limit` matching events after `cursor` from `table` (`event` or
/// `local_event`), and how far it scanned in one SQLite read snapshot.
fn scan(
    conn: &std::sync::Mutex<rusqlite::Connection>,
    table: &str,
    cursor: u64,
    types: &[String],
    limit: u32,
) -> Result<(Vec<Event>, u64)> {
    scan_after_cursor_check(conn, table, cursor, types, limit, || {})
}

fn scan_after_cursor_check(
    conn: &std::sync::Mutex<rusqlite::Connection>,
    table: &str,
    cursor: u64,
    types: &[String],
    limit: u32,
    after_cursor_check: impl FnOnce(),
) -> Result<(Vec<Event>, u64)> {
    let result = scan_snapshot(conn, table, cursor, types, limit, false, after_cursor_check)?;
    Ok((result.items, result.frontier))
}

fn scan_snapshot(
    conn: &std::sync::Mutex<rusqlite::Connection>,
    table: &str,
    cursor: u64,
    types: &[String],
    limit: u32,
    detect_continuation: bool,
    after_cursor_check: impl FnOnce(),
) -> Result<Scan> {
    let conn = conn
        .lock()
        .map_err(|_| Error::internal("database lock poisoned"))?;
    // The writer uses a separate WAL connection. The reader mutex does not
    // stop it from committing a trim between the floor check and event reads.
    let snapshot = conn.unchecked_transaction()?;
    if cursor > 0 {
        let oldest: Option<i64> = if table == "event" {
            snapshot.query_row(
                "SELECT MAX(
                    COALESCE((SELECT value FROM state_meta WHERE key = 'event_floor'), 0),
                    COALESCE((SELECT MIN(seq) FROM event), 0))",
                [],
                |r| r.get(0),
            )?
        } else {
            snapshot.query_row("SELECT MIN(seq) FROM local_event", [], |r| r.get(0))?
        };
        if let Some(o) = oldest {
            if cursor.saturating_add(1) < o as u64 {
                return Err(Error::not_found(format!(
                    "cursor {cursor} is older than the oldest kept event {o}"
                )));
            }
        }
    }
    after_cursor_check();
    if cursor > i64::MAX as u64 {
        return Ok(Scan {
            items: Vec::new(),
            frontier: cursor,
            more: false,
        });
    }
    let limit = limit.max(1);
    let mut out = Vec::new();
    let mut scanned = cursor;
    let mut stmt = snapshot.prepare_cached(&format!(
        "SELECT seq, type, ts, data FROM {table} WHERE seq > ?1 ORDER BY seq LIMIT ?2"
    ))?;
    // Bounded work per call: a few batches, then the caller continues from `scanned`.
    for _ in 0..8 {
        let rows = stmt.query_map(rusqlite::params![scanned as i64, SCAN_BATCH as i64], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, i64>(2)?,
                r.get::<_, String>(3)?,
            ))
        })?;
        let mut n = 0;
        for row in rows {
            let (seq, t, ts, data) = row?;
            n += 1;
            scanned = seq as u64;
            if type_matches(types, &t) {
                out.push(Event {
                    seq: seq as u64,
                    event_type: t,
                    ts,
                    data: serde_json::from_str(&data).unwrap_or(serde_json::Value::Null),
                });
                if out.len() >= limit as usize {
                    return Ok(Scan {
                        items: out,
                        frontier: scanned,
                        more: false,
                    });
                }
            }
        }
        if n < SCAN_BATCH {
            return Ok(Scan {
                items: out,
                frontier: scanned,
                more: false,
            });
        }
    }
    let more = if detect_continuation {
        snapshot.query_row(
            &format!("SELECT EXISTS(SELECT 1 FROM {table} WHERE seq > ?1)"),
            [scanned as i64],
            |r| r.get(0),
        )?
    } else {
        false
    };
    Ok(Scan {
        items: out,
        frontier: scanned,
        more,
    })
}

fn page(
    conn: &std::sync::Mutex<rusqlite::Connection>,
    table: &str,
    cursor: u64,
    types: &[String],
    limit: u32,
) -> Result<Page<Event>> {
    let limit = limit.max(1);
    let Scan {
        mut items,
        frontier,
        more,
    } = scan_snapshot(
        conn,
        table,
        cursor,
        types,
        limit.saturating_add(1),
        true,
        || {},
    )?;
    let next = if items.len() > limit as usize {
        items.truncate(limit as usize);
        items.last().map(|event| event.seq)
    } else {
        more.then_some(frontier)
    };
    Ok(Page {
        items,
        next_page_token: next.map(|cursor| cursor.to_string()),
    })
}

#[cfg(test)]
mod wal_integration {
    use super::*;
    use crate::error::ErrorCode;
    use crate::state::{RaftApplyEntry, StateStore};

    #[test]
    fn a_concurrent_trim_cannot_make_a_valid_event_page_skip_rows() {
        let directory = tempfile::tempdir().unwrap();
        let store = StateStore::open(&directory.path().join("state.db")).unwrap();
        let reader = store.reader();
        let apply = |idx, at, command| {
            let mut replies = store
                .apply_raft_entries(&[RaftApplyEntry {
                    idx,
                    term: 1,
                    membership_idx: Some(1),
                    entry: Entry {
                        at,
                        command,
                        idempotency: None,
                    },
                }])
                .unwrap();
            replies.pop().unwrap().unwrap()
        };
        apply(
            2,
            1,
            Command::WebhookProtocol {
                action: WebhookCommand::Activate { membership_idx: 1 },
            },
        );
        for idx in 3..=5 {
            apply(idx, 2, event("pod.ready", serde_json::Value::Null));
        }

        let (page, cursor) = scan_after_cursor_check(&reader.conn, "event", 1, &[], 10, || {
            apply(
                6,
                4,
                Command::WebhookProtocol {
                    action: WebhookCommand::Trim { cutoff: 3 },
                },
            );
        })
        .unwrap();
        assert_eq!(
            page.iter().map(|event| event.seq).collect::<Vec<_>>(),
            [2, 3]
        );
        assert_eq!(cursor, 3);
        assert_eq!(
            scan(&reader.conn, "event", 1, &[], 10).unwrap_err().code,
            ErrorCode::NotFound
        );
        assert!(
            scan(&reader.conn, "event", 0, &[], 10)
                .unwrap()
                .0
                .is_empty()
        );
    }
}

/// Append, read and stream events. Cheap to clone.
#[derive(Clone)]
pub struct EventLog {
    pub raft: Option<crate::raft::RaftHandle>,
    pub state: Option<crate::state::StateReader>,
    pub local: crate::local::LocalHandle,
}

impl EventLog {
    /// The replicated state, while this machine is in the Raft group (checked on every call,
    /// so a member promoted after its daemon started serves events without a restart).
    fn state(&self) -> Result<&crate::state::StateReader> {
        let in_group = match &self.raft {
            Some(raft) => {
                let me = raft.me();
                let m = raft.membership();
                m.voters.contains(&me) || m.learners.contains(&me)
            }
            None => true,
        };
        self.state
            .as_ref()
            .filter(|_| in_group)
            .ok_or_else(|| Error::unavailable("cluster events are read on a voter"))
    }

    /// Commits a cluster event through Raft.
    pub async fn append(&self, event_type: &str, data: serde_json::Value) -> Result<u64> {
        let raft = self
            .raft
            .as_ref()
            .ok_or_else(|| Error::unavailable("events are committed on a voter"))?;
        match raft.propose(event(event_type, data), None).await?? {
            Outcome::Event { seq } => Ok(seq),
            other => Err(Error::internal(format!("unexpected outcome {other:?}"))),
        }
    }

    /// Records a daemon-scope event in `local.db`.
    pub fn append_local(&self, event_type: &str, data: serde_json::Value) -> Result<u64> {
        let conn = self
            .local
            .conn
            .lock()
            .map_err(|_| Error::internal("local.db lock poisoned"))?;
        let seq: i64 = conn.query_row(
            "INSERT INTO local_event (seq, type, ts, data)
             VALUES ((SELECT COALESCE(MAX(seq), 0) + 1 FROM local_event), ?1, ?2, ?3)
             RETURNING seq",
            rusqlite::params![event_type, now_ms(), data.to_string()],
            |r| r.get(0),
        )?;
        Ok(seq as u64)
    }

    /// Events after `cursor` (`not_found` if the cursor is older than the kept log).
    pub fn list(&self, cursor: u64, types: &[String], limit: u32) -> Result<Vec<Event>> {
        Ok(scan(&self.state()?.conn, "event", cursor, types, limit)?.0)
    }

    /// Like [`EventLog::list`], and how far it scanned (a filter may skip events).
    pub fn scan(&self, cursor: u64, types: &[String], limit: u32) -> Result<(Vec<Event>, u64)> {
        scan(&self.state()?.conn, "event", cursor, types, limit)
    }

    /// Daemon-scope events in `local.db`.
    pub fn list_local(&self, cursor: u64, types: &[String], limit: u32) -> Result<Vec<Event>> {
        Ok(scan(&self.local.conn, "local_event", cursor, types, limit)?.0)
    }

    pub(crate) fn page(
        &self,
        cursor: u64,
        types: &[String],
        limit: u32,
        daemon: bool,
    ) -> Result<Page<Event>> {
        if daemon {
            page(&self.local.conn, "local_event", cursor, types, limit)
        } else {
            page(&self.state()?.conn, "event", cursor, types, limit)
        }
    }

    pub fn scan_local(
        &self,
        cursor: u64,
        types: &[String],
        limit: u32,
    ) -> Result<(Vec<Event>, u64)> {
        scan(&self.local.conn, "local_event", cursor, types, limit)
    }

    /// Stream from `cursor`, waiting on `state.changes()` for more. In order, never skipping:
    /// if the log is trimmed past the reader the stream ends with `not_found`.
    pub fn watch(
        &self,
        cursor: u64,
        types: Vec<String>,
    ) -> tokio::sync::mpsc::Receiver<Result<Event>> {
        let (tx, rx) = tokio::sync::mpsc::channel(WATCH_BUFFER);
        let Ok(state) = self.state().cloned() else {
            let _ = tx.try_send(Err(Error::unavailable(
                "cluster events are read on a voter",
            )));
            return rx;
        };
        tokio::spawn(async move {
            let mut changes = state.changes();
            let mut cursor = cursor;
            loop {
                // Mark the current applied index seen before reading, so a commit that
                // lands during the read wakes the next wait.
                changes.borrow_and_update();
                match scan(&state.conn, "event", cursor, &types, WATCH_BUFFER as u32) {
                    Ok((events, scanned)) => {
                        for e in events {
                            if tx.send(Ok(e)).await.is_err() {
                                return;
                            }
                        }
                        if scanned > cursor {
                            cursor = scanned;
                            continue;
                        }
                    }
                    Err(e) => {
                        let _ = tx.send(Err(e)).await;
                        return;
                    }
                }
                tokio::select! {
                    r = changes.changed() => if r.is_err() { return },
                    _ = tx.closed() => return,
                }
            }
        });
        rx
    }

    /// Daemon-scope watch (polls `local.db`).
    pub fn watch_local(
        &self,
        cursor: u64,
        types: Vec<String>,
    ) -> tokio::sync::mpsc::Receiver<Result<Event>> {
        let (tx, rx) = tokio::sync::mpsc::channel(WATCH_BUFFER);
        let local = self.local.clone();
        tokio::spawn(async move {
            let mut cursor = cursor;
            loop {
                match scan(
                    &local.conn,
                    "local_event",
                    cursor,
                    &types,
                    WATCH_BUFFER as u32,
                ) {
                    Ok((events, scanned)) => {
                        for e in events {
                            if tx.send(Ok(e)).await.is_err() {
                                return;
                            }
                        }
                        if scanned > cursor {
                            cursor = scanned;
                            continue;
                        }
                    }
                    Err(e) => {
                        let _ = tx.send(Err(e)).await;
                        return;
                    }
                }
                tokio::select! {
                    _ = tokio::time::sleep(LOCAL_POLL) => {}
                    _ = tx.closed() => return,
                }
            }
        });
        rx
    }
}

/// The highest `before` that `TrimEvents` may take now: events older than the retention,
/// never past the lowest cursor of any cluster webhook (a webhook without a committed cursor
/// counts as 0), and never the newest event. `None`: nothing to trim.
pub fn trim_point(
    state: &crate::state::StateReader,
    now: Millis,
    retention: Duration,
) -> Result<Option<u64>> {
    let conn = state
        .conn
        .lock()
        .map_err(|_| Error::internal("state.db lock poisoned"))?;
    let (oldest, head): (Option<i64>, Option<i64>) =
        conn.query_row("SELECT MIN(seq), MAX(seq) FROM event", [], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })?;
    let (Some(oldest), Some(head)) = (oldest, head) else {
        return Ok(None);
    };
    let cutoff = now.saturating_sub(i64::try_from(retention.as_millis()).unwrap_or(i64::MAX));
    let expired: Option<i64> =
        conn.query_row("SELECT MAX(seq) FROM event WHERE ts < ?1", [cutoff], |r| {
            r.get(0)
        })?;
    let Some(expired) = expired else {
        return Ok(None);
    };
    let lowest_cursor: Option<i64> = conn.query_row(
        "SELECT MIN(COALESCE(c.seq, 0)) FROM resource r
         LEFT JOIN webhook_cursor c ON c.webhook = r.name
         WHERE r.kind = 'webhook'",
        [],
        |r| r.get(0),
    )?;
    // Safe under either reading of `before` (exclusive or inclusive): it never exceeds the
    // lowest cursor, and stays below the newest event.
    let mut before = expired.min(head - 1);
    if let Some(c) = lowest_cursor {
        before = before.min(c);
    }
    if before < oldest {
        return Ok(None);
    }
    Ok(Some(before as u64))
}

/// Leader task: `TrimEvents` and `ExpireIdempotency` every `housekeeping_interval`.
pub struct HousekeepingTask;

#[async_trait::async_trait]
impl crate::leader::LeaderTask for HousekeepingTask {
    fn name(&self) -> &'static str {
        "housekeeping"
    }

    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.housekeeping_interval
    }

    async fn tick(&mut self, ctx: &crate::leader::LeaderContext) -> Result<()> {
        if let Err(e) = ctx.propose(Command::ExpireIdempotency).await? {
            tracing::warn!(error = %e, "ExpireIdempotency rejected");
        }
        if ctx.state.webhook_protocol_active()? {
            let retention = i64::try_from(ctx.cfg.event_retention.as_millis()).unwrap_or(i64::MAX);
            let cutoff = now_ms().saturating_sub(retention);
            ctx.propose(Command::WebhookProtocol {
                action: WebhookCommand::Trim { cutoff },
            })
            .await??;
        } else if let Some(before) = trim_point(&ctx.state, now_ms(), ctx.cfg.event_retention)? {
            if let Err(e) = ctx.propose(Command::TrimEvents { before }).await? {
                tracing::warn!(error = %e, "TrimEvents rejected");
            }
        }
        Ok(())
    }
}
