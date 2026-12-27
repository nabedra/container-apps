//! OpenRaft state machine adapter over [`crate::state::StateStore`].
//!
//! `state.db` records the last applied *normal* entry (`applied.log_idx`, written by `apply`
//! in the same transaction as the entry, plan "Writes"). OpenRaft also needs the full log id
//! of the last applied entry of any kind and the last applied membership.
//!
//! No batch waits for the disk: its entries are durable in the Raft log. A power loss takes
//! `state.db` back to an earlier batch, whole, and OpenRaft applies the rest again from the
//! log. Two rules make that safe. An entry at or below `applied.log_idx` is never applied
//! twice. And the log lets go of nothing that `state.db` does not hold on disk: a purge only
//! follows a snapshot, and a snapshot begins with [`StateMachine::settle`], which syncs
//! `state.db` and then records the position in `raft.db` (`sm_applied`, `sm_membership`). So
//! that record is never ahead of what is on disk, for any version that reads it; on open the
//! entries after it are read back from the log. Re-applying a blank or membership entry is
//! harmless.
//!
//! Snapshots are `VACUUM INTO` copies of `state.db`, taken while applies are held, so the
//! file and its meta describe the same log position.

use super::log::{META_SM_APPLIED, META_SM_MEMBERSHIP, META_SNAPSHOT, io_err};
use super::{LogStore, StateMachine, TypeConfig};
use crate::types::{Command, MachineId};
use futures_util::{Stream, StreamExt};
use openraft::entry::RaftEntry;
use openraft::storage::{EntryResponder, RaftStateMachine};
use openraft::type_config::alias::{LogIdOf, SnapshotMetaOf, SnapshotOf, StoredMembershipOf};
use openraft::vote::RaftLeaderId;
use openraft::{EntryPayload, RaftSnapshotBuilder};
use std::collections::HashSet;
use std::io;
use std::path::PathBuf;
use std::sync::Arc;

type LogId = LogIdOf<TypeConfig>;
type Meta = SnapshotMetaOf<TypeConfig>;
pub type Snapshot = SnapshotOf<TypeConfig, SnapshotBytes>;
type StoredMembership = StoredMembershipOf<TypeConfig>;

/// A `state.db` image (`VACUUM INTO` output). Base64 on the wire.
#[derive(Clone, Debug, Default, serde::Serialize, serde::Deserialize)]
pub struct SnapshotBytes(#[serde(with = "b64_bytes")] pub Vec<u8>);

mod b64_bytes {
    use base64::Engine;
    use serde::{Deserialize, Deserializer, Serializer};
    pub fn serialize<S: Serializer>(v: &[u8], s: S) -> Result<S::Ok, S::Error> {
        s.serialize_str(&base64::engine::general_purpose::STANDARD.encode(v))
    }
    pub fn deserialize<'de, D: Deserializer<'de>>(d: D) -> Result<Vec<u8>, D::Error> {
        let s = String::deserialize(d)?;
        base64::engine::general_purpose::STANDARD
            .decode(s)
            .map_err(serde::de::Error::custom)
    }
}

pub(crate) struct SmInner {
    pub applied: Option<LogId>,
    pub membership: StoredMembership,
}

fn index(id: &Option<LogId>) -> Option<u64> {
    id.as_ref().map(|l| l.index)
}

impl StateMachine {
    /// Recovers the applied position from `state.db` and `raft.db`, and settles it.
    pub(crate) async fn open(
        store: crate::state::StateStore,
        log: LogStore,
        dir: PathBuf,
    ) -> crate::Result<StateMachine> {
        let mut applied: Option<LogId> = log.get_meta(META_SM_APPLIED).await?.flatten();
        let mut membership: StoredMembership =
            log.get_meta(META_SM_MEMBERSHIP).await?.unwrap_or_default();
        let state_idx = store.reader().applied();
        // The first entry the record does not cover. Entry 0 counts: it holds the first
        // membership, and a new cluster has no record yet at its first restart.
        let next = index(&applied).map_or(0, |i| i + 1);
        // The record is behind `state.db`, by entries the log still holds.
        let mut behind = false;
        if state_idx >= next.max(1) {
            // state.db is ahead: fold the gap from the log (it is never purged past the record).
            // Up to a whole snapshot interval, so in pieces.
            for from in (next..=state_idx).step_by(256) {
                for e in log.range_inclusive(from, state_idx.min(from + 255)).await? {
                    if let Some(m) = e.get_membership() {
                        membership = StoredMembership::new(Some(e.log_id()), m);
                    }
                    applied = Some(e.log_id());
                }
            }
            behind = index(&applied) == Some(state_idx);
            if !behind {
                tracing::warn!(
                    state_idx,
                    "state.db is ahead of the Raft log; relying on the stored snapshot"
                );
            }
        }
        let inner = SmInner {
            applied,
            membership,
        };
        let removed = read_removed(&store)?;
        let machine = StateMachine {
            store,
            log,
            dir,
            inner: Arc::new(tokio::sync::Mutex::new(inner)),
            removed: Arc::new(std::sync::RwLock::new(removed)),
        };
        if behind {
            machine.settle(&*machine.inner.lock().await).await?;
        }
        Ok(machine)
    }

    fn publish_removed(&self, set: Option<crate::Result<HashSet<MachineId>>>) {
        match set {
            None => {}
            Some(Ok(set)) => {
                if let Ok(mut w) = self.removed.write() {
                    *w = set;
                }
            }
            Some(Err(e)) => tracing::error!(error = %e, "reading the removed machines failed"),
        }
    }

    fn snapshot_path(&self) -> PathBuf {
        self.dir.join("snapshot.db")
    }

    /// Makes the applied state durable, then records its position in `raft.db`. Until then the
    /// log has to keep every entry after the last settled one.
    async fn settle(&self, inner: &SmInner) -> io::Result<()> {
        let store = self.store.clone();
        tokio::task::spawn_blocking(move || store.sync())
            .await
            .map_err(io_err)?
            .map_err(|e| io_err(format!("state.db sync failed: {e}")))?;
        let applied = serde_json::to_vec(&inner.applied).map_err(io_err)?;
        let membership = serde_json::to_vec(&inner.membership).map_err(io_err)?;
        self.log
            .with(move |c| {
                let tx = c.transaction()?;
                for (key, value) in [(META_SM_APPLIED, applied), (META_SM_MEMBERSHIP, membership)] {
                    LogStore::write_meta(&tx, key, &value)?;
                }
                tx.commit()
            })
            .await
    }
}

/// The machine ids `state.db` lists as removed (blocking: call on the blocking pool).
fn read_removed(store: &crate::state::StateStore) -> crate::Result<HashSet<MachineId>> {
    let reader = store.reader();
    let conn = reader
        .conn
        .lock()
        .map_err(|_| crate::Error::internal("state.db lock poisoned"))?;
    let mut stmt = conn.prepare_cached("SELECT id FROM removed_machine")?;
    let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
    let mut out = HashSet::new();
    for id in rows {
        if let Ok(id) = id?.parse::<MachineId>() {
            out.insert(id);
        }
    }
    Ok(out)
}

/// Builds nothing itself: the image was cut under the apply lock.
pub struct SnapshotBuilder {
    snapshot: io::Result<Snapshot>,
}

impl RaftSnapshotBuilder<TypeConfig> for SnapshotBuilder {
    type SnapshotData = SnapshotBytes;

    async fn build_snapshot(&mut self) -> io::Result<Snapshot> {
        match &self.snapshot {
            Ok(s) => Ok(Snapshot {
                meta: s.meta.clone(),
                snapshot: s.snapshot.clone(),
            }),
            Err(e) => Err(io::Error::new(e.kind(), e.to_string())),
        }
    }
}

impl RaftStateMachine<TypeConfig> for StateMachine {
    type SnapshotData = SnapshotBytes;
    type SnapshotBuilder = SnapshotBuilder;

    async fn applied_state(&mut self) -> io::Result<(Option<LogId>, StoredMembership)> {
        let inner = self.inner.lock().await;
        Ok((inner.applied.clone(), inner.membership.clone()))
    }

    async fn apply<S>(&mut self, mut entries: S) -> io::Result<()>
    where
        S: Stream<Item = io::Result<EntryResponder<TypeConfig>>> + Unpin + Send,
    {
        let mut inner = self.inner.lock().await;
        let already = self.store.reader().applied();
        let mut normal = Vec::new();
        let mut responders = Vec::new();
        let mut removal = false;
        while let Some(item) = entries.next().await {
            let (entry, responder) = item?;
            let id = entry.log_id();
            match entry.payload {
                EntryPayload::Blank => {
                    if let Some(r) = responder {
                        r.send(Ok(crate::types::Outcome::Done));
                    }
                }
                EntryPayload::Membership(m) => {
                    // A completed one-for-one replacement is durable even if the
                    // leader dies before its next pass. Membership is applied on
                    // every replica. Write the idempotent fence before publishing
                    // the new configuration, so snapshot and replay carry it too.
                    // A deliberate shrink leaves ordinary standbys eligible.
                    if let Some(old) = inner.membership.get_joint_config().first()
                        && let [new] = m.get_joint_config().as_slice()
                        && old.len() == new.len()
                        && old != new
                    {
                        let replaced: Vec<_> =
                            old.difference(new).copied().map(MachineId).collect();
                        let store = self.store.clone();
                        let revision = id.index.to_be_bytes();
                        crate::probe::blocking(move || -> crate::Result<()> {
                            let conn = store
                                .conn
                                .lock()
                                .map_err(|_| crate::Error::internal("state.db lock poisoned"))?;
                            for machine in replaced {
                                conn.execute(
                                    "INSERT OR IGNORE INTO raft_meta (key, value) VALUES (?1, ?2)",
                                    rusqlite::params![
                                        format!("replaced/{machine}"),
                                        revision.as_slice()
                                    ],
                                )?;
                            }
                            Ok(())
                        })
                        .await
                        .map_err(io_err)?
                        .map_err(io_err)?;
                    }
                    inner.membership = StoredMembership::new(Some(id.clone()), m);
                    if let Some(r) = responder {
                        r.send(Ok(crate::types::Outcome::Done));
                    }
                }
                EntryPayload::Normal(e) => {
                    if id.index <= already {
                        // Applied before a crash; never apply twice.
                        if let Some(r) = responder {
                            r.send(Err(crate::Error::unknown_outcome(
                                "entry was already applied",
                            )));
                        }
                    } else {
                        removal |= matches!(e.command, Command::RemoveMachine { .. });
                        normal.push(crate::state::RaftApplyEntry {
                            idx: id.index,
                            term: id.committed_leader_id().term(),
                            membership_idx: inner.membership.log_id().as_ref().map(|id| id.index),
                            entry: e,
                        });
                        responders.push(responder);
                    }
                }
            }
            inner.applied = Some(id);
        }
        if !normal.is_empty() {
            let store = self.store.clone();
            let (responses, removed) = crate::probe::blocking(move || {
                let t = std::time::Instant::now();
                crate::probe::APPLY_ENTRIES.add(normal.len() as u64);
                let r = store
                    .apply_raft_entries(&normal)
                    .map(|r| (r, removal.then(|| read_removed(&store))));
                crate::probe::APPLY.since(t);
                r
            })
            .await
            .map_err(io_err)?
            .map_err(|e| io_err(format!("apply failed: {e}")))?;
            self.publish_removed(removed);
            // A failed SQLite write stops this node (OpenRaft treats it as fatal) rather
            // than diverge from the other replicas.
            for (resp, responder) in responses.into_iter().zip(responders) {
                if let Some(r) = responder {
                    r.send(resp);
                }
            }
        }
        Ok(())
    }

    async fn get_snapshot_builder(&mut self) -> SnapshotBuilder {
        // Held across the copy so the image and the meta describe the same position.
        let inner = self.inner.lock().await;
        let meta = Meta {
            last_log_id: inner.applied.clone(),
            last_membership: inner.membership.clone(),
        };
        // OpenRaft purges the log once it has the snapshot, whatever became of the file.
        if let Err(e) = self.settle(&inner).await {
            return SnapshotBuilder { snapshot: Err(e) };
        }
        let store = self.store.clone();
        let path = self.snapshot_path();
        let tmp = self.dir.join("snapshot.db.tmp");
        let bytes = tokio::task::spawn_blocking(move || -> crate::Result<Vec<u8>> {
            let _ = std::fs::remove_file(&tmp);
            store.vacuum_into(&tmp)?;
            let bytes = std::fs::read(&tmp)?;
            std::fs::File::open(&tmp)?.sync_all()?;
            std::fs::rename(&tmp, &path)?;
            // On disk before the record that describes it.
            crate::install::sync_dir(&path)?;
            Ok(bytes)
        })
        .await;
        let bytes = match bytes {
            Ok(Ok(b)) => b,
            Ok(Err(e)) => {
                tracing::error!(error = %e, "snapshot copy failed");
                Vec::new()
            }
            Err(e) => {
                tracing::error!(error = %e, "snapshot task failed");
                Vec::new()
            }
        };
        if !bytes.is_empty() {
            if let Err(e) = self.log.put_meta(META_SNAPSHOT, &meta).await {
                tracing::error!(error = %e, "snapshot meta not saved");
            }
        }
        SnapshotBuilder {
            snapshot: Ok(Snapshot {
                meta,
                snapshot: SnapshotBytes(bytes),
            }),
        }
    }

    async fn install_snapshot(&mut self, meta: &Meta, snapshot: SnapshotBytes) -> io::Result<()> {
        if snapshot.0.is_empty() {
            return Err(io_err("empty snapshot"));
        }
        let mut inner = self.inner.lock().await;
        if index(&inner.applied) > index(&meta.last_log_id) {
            return Err(io_err("snapshot regresses the applied log"));
        }
        let store = self.store.clone();
        let path = self.snapshot_path();
        let tmp = self.dir.join("snapshot.db.tmp");
        let removed = tokio::task::spawn_blocking(move || -> crate::Result<_> {
            std::fs::write(&tmp, &snapshot.0)?;
            std::fs::File::open(&tmp)?.sync_all()?;
            // Validate and install from the staged image. A rejected snapshot must
            // leave the bytes associated with the existing Raft metadata intact.
            if let Err(error) = store.install(&tmp) {
                let _ = std::fs::remove_file(&tmp);
                return Err(error);
            }
            std::fs::rename(&tmp, &path)?;
            crate::install::sync_dir(&path)?;
            Ok(read_removed(&store))
        })
        .await
        .map_err(io_err)?
        .map_err(|e| io_err(format!("snapshot install failed: {e}")))?;
        self.publish_removed(Some(removed));
        inner.applied = meta.last_log_id.clone();
        inner.membership = meta.last_membership.clone();
        self.log.put_meta(META_SNAPSHOT, meta).await?;
        self.settle(&inner).await
    }

    async fn get_current_snapshot(&mut self) -> io::Result<Option<Snapshot>> {
        let meta: Option<Meta> = self.log.get_meta(META_SNAPSHOT).await?;
        let Some(meta) = meta else { return Ok(None) };
        let path = self.snapshot_path();
        let bytes = tokio::task::spawn_blocking(move || std::fs::read(path))
            .await
            .map_err(io_err)?;
        match bytes {
            Ok(b) if !b.is_empty() => Ok(Some(Snapshot {
                meta,
                snapshot: SnapshotBytes(b),
            })),
            _ => Ok(None),
        }
    }
}

#[cfg(test)]
mod snapshot_integration {
    use super::*;
    use crate::state::{RaftApplyEntry, StateStore};
    use crate::types::Entry;
    use openraft::type_config::alias::VoteOf;

    #[tokio::test]
    async fn incompatible_snapshot_keeps_the_previous_raft_cache_after_reopen() {
        let directory = tempfile::tempdir().unwrap();
        let dir = directory.path();
        let state_path = dir.join("state.db");
        let log_path = dir.join("raft.db");
        let store = StateStore::open(&state_path).unwrap();
        let log = LogStore::open(&log_path).unwrap();
        let leader = VoteOf::<TypeConfig>::new_committed(1, 1);
        let log_id = |idx| LogId::new(leader.leader_id().to_committed(), idx);
        let previous_position = Some(log_id(3));

        for idx in 2..=3 {
            let command = crate::events::event("pod.ready", serde_json::Value::Null);
            assert!(
                store
                    .apply_raft_entries(&[RaftApplyEntry {
                        idx,
                        term: 1,
                        membership_idx: Some(1),
                        entry: Entry {
                            at: 1,
                            command,
                            idempotency: None
                        },
                    }])
                    .unwrap()[0]
                    .is_ok()
            );
        }
        log.put_meta(META_SM_APPLIED, &previous_position)
            .await
            .unwrap();
        let mut machine = StateMachine::open(store, log, dir.to_owned())
            .await
            .unwrap();
        let cached = machine
            .get_snapshot_builder()
            .await
            .build_snapshot()
            .await
            .unwrap();
        let incoming = Meta {
            last_log_id: Some(log_id(4)),
            ..cached.meta.clone()
        };

        for (sql, expected) in [
            ("DROP TABLE cron_state", "snapshot lacks table cron_state"),
            (
                "UPDATE state_meta SET value = 5 WHERE key = 'state_format'",
                "the snapshot holds state format 5",
            ),
        ] {
            let fixture = dir.join("incompatible.db");
            std::fs::write(&fixture, &cached.snapshot.0).unwrap();
            let conn = rusqlite::Connection::open(&fixture).unwrap();
            conn.execute_batch(sql).unwrap();
            drop(conn);
            let bytes = SnapshotBytes(std::fs::read(&fixture).unwrap());
            let error = machine
                .install_snapshot(&incoming, bytes)
                .await
                .unwrap_err();
            assert!(error.to_string().contains(expected), "{error}");
        }
        drop(machine);

        let store = StateStore::open(&state_path).unwrap();
        let log = LogStore::open(&log_path).unwrap();
        let mut reopened = StateMachine::open(store, log, dir.to_owned())
            .await
            .unwrap();
        let recovered = reopened.get_current_snapshot().await.unwrap().unwrap();
        assert_eq!(recovered.meta, cached.meta);
        assert_eq!(recovered.snapshot.0, cached.snapshot.0);
        assert_eq!(reopened.applied_state().await.unwrap().0, previous_position);
        assert_eq!(reopened.store.reader().applied(), 3);
    }
}
