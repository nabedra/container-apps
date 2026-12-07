//! OpenRaft log store over `raft.db` (`log`, `meta`). Every write is one SQLite transaction
//! with `synchronous = FULL`, so a returned write is durable. Entries and meta values are
//! JSON. Work runs on the blocking pool so the Raft core never waits on disk inside a
//! runtime worker.

use super::{LogStore, TypeConfig};
use crate::state::schema;
use openraft::RaftLogReader;
use openraft::entry::RaftEntry;
use openraft::storage::{IOFlushed, LogState, RaftLogStorage};
use openraft::type_config::alias::{EntryOf, LogIdOf, VoteOf};
use openraft::vote::RaftLeaderId;
use rusqlite::OptionalExtension;
use std::fmt::Debug;
use std::io;
use std::ops::{Bound, RangeBounds};
use std::path::Path;
use std::sync::{Arc, Mutex};

type Entry = EntryOf<TypeConfig>;
type LogId = LogIdOf<TypeConfig>;
type Vote = VoteOf<TypeConfig>;

pub(crate) const META_VOTE: &str = "vote";
pub(crate) const META_COMMITTED: &str = "committed";
pub(crate) const META_PURGED: &str = "purged";
/// State machine bookkeeping kept beside the log (see `sm.rs`).
pub(crate) const META_SM_APPLIED: &str = "sm_applied";
pub(crate) const META_SM_MEMBERSHIP: &str = "sm_membership";
pub(crate) const META_SNAPSHOT: &str = "snapshot";

pub(crate) fn io_err(e: impl std::fmt::Display) -> io::Error {
    io::Error::other(e.to_string())
}

impl LogStore {
    pub fn open(path: &Path) -> crate::Result<LogStore> {
        let conn = rusqlite::Connection::open(path)?;
        conn.execute_batch(schema::PRAGMAS)?;
        conn.execute_batch(schema::RAFT_DB)?;
        Ok(LogStore {
            conn: Arc::new(Mutex::new(conn)),
            probe_id: 0,
        })
    }

    /// Persistent evidence that a Raft instance may already have taken part in the group.
    pub(crate) async fn has_recovery_state(&self) -> io::Result<bool> {
        self.with(|conn| {
            conn.query_row(
                "SELECT EXISTS(SELECT 1 FROM log)
                     OR EXISTS(SELECT 1 FROM meta WHERE key IN (?1, ?2, ?3, ?4, ?5, ?6))",
                rusqlite::params![
                    META_VOTE,
                    META_COMMITTED,
                    META_PURGED,
                    META_SNAPSHOT,
                    META_SM_APPLIED,
                    META_SM_MEMBERSHIP,
                ],
                |row| row.get(0),
            )
        })
        .await
    }

    /// Runs `f` on the connection on the blocking pool.
    pub(crate) async fn with<T: Send + 'static>(
        &self,
        f: impl FnOnce(&mut rusqlite::Connection) -> rusqlite::Result<T> + Send + 'static,
    ) -> io::Result<T> {
        self.with_stat(&crate::probe::LOG_OTHER, f).await
    }

    async fn with_stat<T: Send + 'static>(
        &self,
        stat: &'static crate::probe::Stat,
        f: impl FnOnce(&mut rusqlite::Connection) -> rusqlite::Result<T> + Send + 'static,
    ) -> io::Result<T> {
        let conn = self.conn.clone();
        crate::probe::blocking(move || {
            let t = std::time::Instant::now();
            let mut guard = conn.lock().map_err(|_| io_err("raft.db lock poisoned"))?;
            let r = f(&mut guard).map_err(io_err);
            stat.since(t);
            r
        })
        .await
        .map_err(io_err)?
    }

    pub(crate) async fn get_meta<T: serde::de::DeserializeOwned + Send + 'static>(
        &self,
        key: &'static str,
    ) -> io::Result<Option<T>> {
        let raw: Option<Vec<u8>> = self
            .with(move |c| {
                c.query_row("SELECT value FROM meta WHERE key = ?1", [key], |r| r.get(0))
                    .optional()
            })
            .await?;
        match raw {
            None => Ok(None),
            Some(v) => serde_json::from_slice(&v).map(Some).map_err(io_err),
        }
    }

    pub(crate) async fn put_meta<T: serde::Serialize>(
        &self,
        key: &'static str,
        value: &T,
    ) -> io::Result<()> {
        let v = serde_json::to_vec(value).map_err(io_err)?;
        self.with(move |c| {
            c.execute(
                "INSERT INTO meta (key, value) VALUES (?1, ?2)
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                rusqlite::params![key, v],
            )
            .map(|_| ())
        })
        .await
    }

    fn decode(raw: Vec<u8>) -> rusqlite::Result<Entry> {
        serde_json::from_slice(&raw).map_err(|e| {
            rusqlite::Error::FromSqlConversionFailure(0, rusqlite::types::Type::Blob, Box::new(e))
        })
    }

    /// Entries in `[start, end]`, in order.
    pub(crate) async fn range_inclusive(&self, start: u64, end: u64) -> io::Result<Vec<Entry>> {
        if start > end {
            return Ok(Vec::new());
        }
        self.with(move |c| {
            let mut stmt = c.prepare_cached(
                "SELECT entry FROM log WHERE idx >= ?1 AND idx <= ?2 ORDER BY idx",
            )?;
            let rows = stmt.query_map(
                rusqlite::params![start as i64, end.min(i64::MAX as u64) as i64],
                |r| r.get::<_, Vec<u8>>(0),
            )?;
            let mut out = Vec::new();
            for raw in rows {
                out.push(Self::decode(raw?)?);
            }
            Ok(out)
        })
        .await
    }
}

impl RaftLogReader<TypeConfig> for LogStore {
    async fn try_get_log_entries<RB: RangeBounds<u64> + Clone + Debug + Send>(
        &mut self,
        range: RB,
    ) -> io::Result<Vec<Entry>> {
        let start = match range.start_bound() {
            Bound::Included(s) => *s,
            Bound::Excluded(s) => s.saturating_add(1),
            Bound::Unbounded => 0,
        };
        let end = match range.end_bound() {
            Bound::Included(e) => *e,
            Bound::Excluded(e) => match e.checked_sub(1) {
                Some(e) => e,
                None => return Ok(Vec::new()),
            },
            Bound::Unbounded => u64::MAX,
        };
        self.range_inclusive(start, end).await
    }

    async fn read_vote(&mut self) -> io::Result<Option<Vote>> {
        self.get_meta(META_VOTE).await
    }
}

impl RaftLogStorage<TypeConfig> for LogStore {
    type LogReader = Self;

    async fn get_log_state(&mut self) -> io::Result<LogState<TypeConfig>> {
        let purged: Option<LogId> = self.get_meta(META_PURGED).await?;
        let last_raw: Option<Vec<u8>> = self
            .with(|c| {
                c.query_row("SELECT entry FROM log ORDER BY idx DESC LIMIT 1", [], |r| {
                    r.get(0)
                })
                .optional()
            })
            .await?;
        let last = match last_raw {
            Some(raw) => Some(Self::decode(raw).map_err(io_err)?.log_id()),
            None => None,
        };
        Ok(LogState {
            last_purged_log_id: purged.clone(),
            last_log_id: last.or(purged),
        })
    }

    async fn get_log_reader(&mut self) -> Self {
        self.clone()
    }

    async fn save_vote(&mut self, vote: &Vote) -> io::Result<()> {
        self.put_meta(META_VOTE, vote).await
    }

    async fn save_committed(&mut self, id: Option<LogId>) -> io::Result<()> {
        if crate::probe::admin_active()
            && let Some(id) = &id
        {
            crate::probe::admin_record(
                0,
                "store_committed",
                format_args!(
                    "node={} index={} term={}",
                    self.probe_id,
                    id.index,
                    id.committed_leader_id().term()
                ),
            );
        }
        self.put_meta(META_COMMITTED, &id).await
    }

    async fn read_committed(&mut self) -> io::Result<Option<LogId>> {
        Ok(self
            .get_meta::<Option<LogId>>(META_COMMITTED)
            .await?
            .flatten())
    }

    async fn append<I: IntoIterator<Item = Entry> + Send>(
        &mut self,
        entries: I,
        callback: IOFlushed<TypeConfig>,
    ) -> io::Result<()>
    where
        I::IntoIter: Send,
    {
        let started = std::time::Instant::now();
        let mut rows = Vec::new();
        let mut encode_err = None;
        for e in entries {
            match serde_json::to_vec(&e) {
                Ok(v) => rows.push((e.index(), e.log_id().committed_leader_id().term(), v)),
                Err(err) => {
                    encode_err = Some(io_err(err));
                    break;
                }
            }
        }
        let traced = crate::probe::admin_active();
        let range = rows
            .first()
            .zip(rows.last())
            .map(|(first, last)| (first.0, last.0));
        if traced && let Some((first, last)) = range {
            crate::probe::admin_record(
                0,
                "append_begin",
                format_args!("node={} first={first} last={last}", self.probe_id),
            );
        }
        let result = match encode_err {
            Some(e) => Err(e),
            None => {
                crate::probe::LOG_ENTRIES.add(rows.len() as u64);
                self.with_stat(&crate::probe::LOG_APPEND, move |c| {
                    let tx = c.transaction()?;
                    {
                        let mut stmt = tx.prepare_cached(
                            "INSERT OR REPLACE INTO log (idx, term, entry) VALUES (?1, ?2, ?3)",
                        )?;
                        for (idx, term, v) in rows {
                            stmt.execute(rusqlite::params![idx as i64, term as i64, v])?;
                        }
                    }
                    tx.commit()
                })
                .await
            }
        };
        if traced && let Some((first, last)) = range {
            crate::probe::admin_record(
                0,
                "append_end",
                format_args!("node={} first={first} last={last}", self.probe_id),
            );
        }
        crate::probe::LOG_CORE.since(started);
        // OpenRaft waits on this callback on every path.
        callback.io_completed(
            result
                .as_ref()
                .map(|_| ())
                .map_err(|e| io::Error::new(e.kind(), e.to_string())),
        );
        result
    }

    async fn truncate_after(&mut self, last: Option<LogId>) -> io::Result<()> {
        let after = last.map(|l| l.index as i64).unwrap_or(-1);
        self.with(move |c| {
            c.execute("DELETE FROM log WHERE idx > ?1", [after])
                .map(|_| ())
        })
        .await
    }

    async fn purge(&mut self, id: LogId) -> io::Result<()> {
        let v = serde_json::to_vec(&id).map_err(io_err)?;
        let upto = id.index as i64;
        self.with(move |c| {
            let tx = c.transaction()?;
            tx.execute(
                "INSERT INTO meta (key, value) VALUES (?1, ?2)
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                rusqlite::params![META_PURGED, v],
            )?;
            tx.execute("DELETE FROM log WHERE idx <= ?1", [upto])?;
            tx.commit()
        })
        .await
    }
}
