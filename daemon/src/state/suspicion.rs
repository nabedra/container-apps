//! Committed facts from the current leader's authenticated local SWIM observer.

use super::{apply::Ctx, db};
use crate::error::{Error, ErrorCode, Result};
use crate::leader::{LeaderContext, LeaderTask};
use crate::swim::{Liveness, Member, MembershipEvent};
use crate::types::*;
use rusqlite::{Connection, params};
use std::collections::{BTreeMap, HashMap};
use std::time::Duration;
use tokio::sync::broadcast::{Receiver, error::TryRecvError};

pub(super) fn active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, "machine_suspicion")? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Error::unavailable("unsupported machine suspicion protocol")),
    }
}

pub(super) fn validate_snapshot(c: &Connection) -> Result<()> {
    let version = c.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = 'machine_suspicion'), 0)",
        [],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(version, 0 | 1) || version == 0 && active(c)? {
        return Err(Error::unavailable(
            "incompatible snapshot machine suspicion protocol",
        ));
    }
    if version == 1
        && !c.query_row(
            "SELECT EXISTS(SELECT 1 FROM snap.sqlite_master
             WHERE type = 'table' AND name = 'machine_suspicion')",
            [],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Err(Error::unavailable(
            "snapshot lacks machine suspicion receipts",
        ));
    }
    Ok(())
}

pub(super) fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) {
        return Err(Error::conflict("Raft membership changed before activation"));
    }
    db::meta_set(ctx.c, "machine_suspicion", 1)?;
    Ok(Outcome::Done)
}

pub(super) fn observe(
    ctx: &Ctx<'_>,
    machine: MachineId,
    incarnation: u64,
    machine_changed_at: LogIndex,
    term: u64,
) -> Response {
    if term == 0 || term != ctx.term || !active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    let Some(record) = db::get_machine(ctx.c, machine)? else {
        return Ok(Outcome::Ignored);
    };
    if !record.joined || !record.reachable {
        return Ok(Outcome::Ignored);
    }
    if record.changed_at != machine_changed_at {
        return Err(Error::conflict(
            "machine changed before recording suspicion",
        ));
    }
    // Big-endian bytes preserve the ordering of the full SWIM u64 range in SQLite.
    let changed = ctx.c.execute(
        "INSERT INTO machine_suspicion (machine, incarnation) VALUES (?1, ?2)
         ON CONFLICT(machine) DO UPDATE SET incarnation = excluded.incarnation
         WHERE excluded.incarnation > machine_suspicion.incarnation",
        params![machine.to_string(), incarnation.to_be_bytes().as_slice()],
    )?;
    if changed == 0 {
        return Ok(Outcome::Ignored);
    }
    ctx.event(
        event_type::MACHINE_SUSPECTED,
        serde_json::json!({ "machine": machine.to_string(), "incarnation": incarnation }),
    )?;
    Ok(Outcome::Done)
}

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "machine-suspicion-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        #[cfg(feature = "integration-faults")]
        if crate::api::peer::fixture_suspicion_activation_deferred() {
            return Ok(());
        }
        if ctx.raft.machine_suspicion_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateMachineSuspicion { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "machine suspicion activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}

#[derive(Default)]
pub(crate) struct ObservationTask {
    events: Option<Receiver<MembershipEvent>>,
    pending: BTreeMap<MachineId, Pending>,
    acknowledged: HashMap<MachineId, u64>,
}

struct Pending {
    member: Member,
    snapshot_retry: bool,
}

#[async_trait::async_trait]
impl LeaderTask for ObservationTask {
    fn name(&self) -> &'static str {
        "machine-suspicion-observations"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_millis(100)
    }

    async fn start_term(&mut self, ctx: &LeaderContext) -> Result<()> {
        self.events = Some(ctx.swim.subscribe());
        Ok(())
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let Some(events) = self.events.as_mut() else {
            return Ok(());
        };
        let active = ctx.raft.machine_suspicion_active();
        // Consume what was queued at the start of this pass. A newer signal supersedes a
        // pending one. Never reconstruct an edge from a later roster after a lagged receiver.
        for _ in 0..events.len() {
            match events.try_recv() {
                Ok(MembershipEvent { member, .. }) => {
                    if active
                        && member.liveness == Liveness::Suspect
                        && member.id != ctx.me
                        && self
                            .acknowledged
                            .get(&member.id)
                            .is_none_or(|i| *i < member.incarnation)
                    {
                        self.pending.insert(
                            member.id,
                            Pending {
                                member,
                                snapshot_retry: true,
                            },
                        );
                    } else {
                        self.pending.remove(&member.id);
                    }
                }
                Err(TryRecvError::Lagged(skipped)) => {
                    self.pending.clear();
                    tracing::warn!(skipped, "machine suspicion observer missed SWIM changes");
                }
                Err(TryRecvError::Empty | TryRecvError::Closed) => break,
            }
        }
        if self.pending.is_empty() || !active {
            return Ok(());
        }
        let mut proposals = Vec::new();
        // The channel is the source of the fact. The current roster only rules out a
        // replaced incarnation/address or a signal that has already been refuted.
        let roster = ctx.swim.members();
        let mut discarded = Vec::new();
        for (&id, pending) in &mut self.pending {
            let member = &pending.member;
            let current = roster
                .binary_search_by_key(&id, |candidate| candidate.id)
                .is_ok_and(|at| roster[at] == *member);
            if !current {
                // SWIM publishes the change just before refreshing the snapshot.
                if !std::mem::take(&mut pending.snapshot_retry) {
                    discarded.push(id);
                }
                continue;
            }
            let record = ctx
                .state
                .machine(id)?
                .filter(|m| m.joined && m.reachable && m.info.advertise == member.addr);
            let Some(record) = record else {
                discarded.push(id);
                continue;
            };
            proposals.push((
                id,
                member.incarnation,
                Command::ObserveMachineSuspicion {
                    machine: id,
                    incarnation: member.incarnation,
                    machine_changed_at: record.changed_at,
                    term: ctx.term,
                },
            ));
        }
        for id in discarded {
            self.pending.remove(&id);
        }
        let results = ctx
            .propose_each(
                proposals
                    .iter()
                    .map(|(.., command)| command.clone())
                    .collect(),
            )
            .await;
        for ((id, incarnation, _), result) in proposals.into_iter().zip(results) {
            if matches!(result, Ok(Ok(Outcome::Done | Outcome::Ignored))) {
                self.acknowledged.insert(id, incarnation);
                self.pending.remove(&id);
            }
        }
        Ok(())
    }
}
