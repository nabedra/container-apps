//! Membership edits use OpenRaft's joint consensus. Each edit starts from an
//! applied configuration. On timeout, finish its committed target before any
//! further edit, even if a different leader now owns the work.

use super::{Membership, Metrics, RaftHandle, caught_up, membership_from};
use crate::cluster::voters::LOSS;
use crate::update::cluster::quorum_without;
use crate::{
    Error, Result,
    state::StateReader,
    types::{MachineId, now_ms},
};
use openraft::{ChangeMembers, Precondition, vote::RaftLeaderId};
use std::collections::BTreeSet;

pub(crate) struct VoterView {
    pub membership: Membership,
    pub revision: u64,
    pub commit: u64,
    pub joint_target: Option<BTreeSet<MachineId>>,
}

pub(super) fn committed(m: &Metrics) -> Membership {
    let membership = m.committed_membership_config.membership();
    Membership {
        voters: membership.voter_ids().map(MachineId).collect(),
        learners: membership.non_write_voter_ids().map(MachineId).collect(),
    }
}

fn applied(m: &Metrics) -> bool {
    m.membership_config.log_id() == m.committed_membership_config.log_id()
        && m.membership_config.log_id().as_ref().is_some_and(|id| {
            m.last_applied
                .as_ref()
                .is_some_and(|last| last.index >= id.index)
        })
}

pub(super) fn stable(m: &Metrics) -> bool {
    applied(m) && m.membership_config.get_joint_config().len() == 1
}

pub(crate) fn excluded(reader: &StateReader, id: MachineId) -> Result<bool> {
    reader.read(|c| {
        Ok(
            c.prepare_cached("SELECT EXISTS(SELECT 1 FROM raft_meta WHERE key = ?1)")?
                .query_row([format!("replaced/{id}")], |r| r.get(0))?,
        )
    })
}

impl RaftHandle {
    pub(crate) fn voter_view(&self, term: u64) -> Result<VoterView> {
        let m = self.require_leader()?;
        if m.current_term != term || !applied(&m) {
            return Err(Error::unavailable("waiting for committed membership"));
        }
        let configs = m.membership_config.get_joint_config();
        Ok(VoterView {
            membership: committed(&m),
            revision: m.membership_config.log_id().as_ref().unwrap().index,
            commit: m.local_committed.as_ref().map_or(0, |l| l.index),
            joint_target: configs
                .last()
                .filter(|_| configs.len() > 1)
                .map(|set| set.iter().copied().map(MachineId).collect()),
        })
    }

    pub(crate) fn voter_excluded(&self, id: MachineId) -> Result<bool> {
        excluded(&self.inner.store.reader(), id)
    }

    pub(crate) fn committed_membership(&self) -> Membership {
        committed(&self.metrics())
    }

    /// (1.3.2) The controller that moves to the target of an update now. The voting group stays
    /// as it is meanwhile, unless that one is lost: away for as long as any lost voter.
    pub(crate) fn controller_moves(&self) -> Result<Option<MachineId>> {
        let reader = self.inner.store.reader();
        let Some(m) = reader.controller_moving()? else {
            return Ok(None);
        };
        let lost = now_ms() - m.since >= LOSS.as_millis() as i64
            && self.acked_within(m.machine, LOSS) != Some(true)
            && reader.machine(m.machine)?.is_some_and(|r| !r.reachable);
        Ok((!lost).then_some(m.machine))
    }

    pub(crate) async fn remove_learner(&self, id: MachineId) -> Result<()> {
        let _guard = self.inner.membership_lock.lock().await;
        self.confirm_quorum().await?;
        let m = self.require_leader()?;
        if !stable(&m) || !membership_from(&m).learners.contains(&id) {
            return Err(Error::conflict("standby membership changed"));
        }
        self.change(ChangeMembers::RemoveNodes(BTreeSet::from([id.0])))
            .await
    }

    /// (1.3.2) Before `id` is told to restart for an update, with nothing between this and the
    /// write: the voting group does not change, and it keeps its majority meanwhile.
    pub(super) fn check_restart(&self, id: MachineId) -> Result<()> {
        let m = self.require_leader()?;
        let voters: BTreeSet<_> = membership_from(&m).voters.into_iter().collect();
        let fine =
            |v: &MachineId| *v == self.me() || caught_up(&m, self.inner.me, v.0, &self.inner.cfg);
        if !stable(&m) || voters.contains(&id) && !quorum_without(id, &voters, &fine) {
            return Err(Error::unavailable(format!(
                "the voting group can't spare controller {id} now"
            )));
        }
        Ok(())
    }

    /// Retain displaced controllers as learners. A planned departure removes
    /// its learner in a later pass, after confirming the new majority.
    pub(crate) async fn set_voters(
        &self,
        term: u64,
        view: &VoterView,
        target: &BTreeSet<MachineId>,
        through: u64,
        lost: Option<(MachineId, u64)>,
    ) -> Result<()> {
        let _guard = self.inner.membership_lock.lock().await;
        self.confirm_quorum().await?;
        // The grant of a restart may still be on its way through the log: one of the leader
        // before, or one whose answer never came. The lock keeps new ones out.
        let log = self.metrics().last_log_index;
        self.inner
            .raft
            .wait(Some(self.inner.cfg.propose_timeout))
            .applied_index_at_least(log, "the log before a change of the voters")
            .await
            .map_err(|e| Error::unavailable(e.to_string()))?;
        let m = self.require_leader()?;
        if m.current_term != term
            || !applied(&m)
            || m.membership_config.log_id().as_ref().map(|l| l.index) != Some(view.revision)
            || !target.contains(&self.me())
            || view
                .joint_target
                .as_ref()
                .is_some_and(|next| next != target)
        {
            return Err(Error::conflict("leadership or voting group changed"));
        }
        let reader = self.inner.store.reader();
        if view.joint_target.is_none() {
            let snap = reader.cron_inputs()?;
            let wanted = crate::cluster::voters::target(&snap.machines);
            let handover = view.membership.voters.len() == 1
                && target.len() == 2
                && reader.machine(self.me())?.is_some_and(|m| {
                    matches!(
                        m.state,
                        crate::types::OperationalState::Leaving
                            | crate::types::OperationalState::Draining
                    )
                });
            let departing = target.len() < view.membership.voters.len()
                && target.iter().all(|id| view.membership.voters.contains(id))
                && view
                    .membership
                    .voters
                    .iter()
                    .filter(|id| !target.contains(id))
                    .all(|id| {
                        snap.machines
                            .range(|m| m.id.cmp(id))
                            .next()
                            .is_none_or(|m| m.state == crate::types::OperationalState::Leaving)
                    });
            if !handover && !departing && target.len() != wanted {
                return Err(Error::conflict("the voter target changed"));
            }
            if let Some(id) = self.controller_moves()? {
                return Err(Error::conflict(format!("controller {id} is being updated")));
            }
        }
        if let Some((id, changed)) = lost
            && (!reader
                .machine(id)?
                .is_some_and(|r| !r.reachable && r.changed_at == changed)
                || self.acked_within(id, self.inner.cfg.raft_catch_up_window) != Some(false))
        {
            return Err(Error::conflict("lost voter recovered or observation ended"));
        }

        let configs = m.membership_config.get_joint_config();
        let healthy =
            |id: u64| id == self.inner.me || caught_up(&m, self.inner.me, id, &self.inner.cfg);
        if configs
            .iter()
            .any(|set| set.iter().filter(|id| healthy(**id)).count() * 2 <= set.len())
            || target.iter().filter(|id| healthy(id.0)).count() * 2 <= target.len()
        {
            return Err(Error::unavailable(
                "waiting for a majority of each voting group",
            ));
        }
        let versions = reader.voter_versions()?;
        let old = &configs[0];
        for id in target {
            if old.contains(&id.0) {
                continue;
            }
            if !reader
                .machine_identity(*id)?
                .is_some_and(|(_, control)| control)
                || excluded(&reader, *id)?
            {
                return Err(Error::forbidden(
                    "a new voter must be an eligible controller",
                ));
            }
            if view.joint_target.is_none() {
                let matched = m
                    .replication
                    .as_ref()
                    .and_then(|r| r.get(&id.0))
                    .and_then(|l| l.as_ref())
                    .map(|l| l.index);
                if !view.membership.learners.contains(id)
                    || !healthy(id.0)
                    || matched.is_none_or(|index| index < through)
                    || !reader
                        .machine(*id)?
                        .is_some_and(|r| r.eligible() && versions.contains(&r.info.daemon_version))
                {
                    return Err(Error::conflict(
                        "waiting for eligible standbys to copy the committed log",
                    ));
                }
            }
        }
        let edit = ChangeMembers::ReplaceAllVoters(target.iter().map(|id| id.0).collect());
        let guards = [
            Precondition::LastMembershipLogId {
                last_membership_log_id: m.membership_config.log_id().clone(),
            },
            Precondition::CommittedLeaderId {
                committed_leader_id: m.vote.leader_id().to_committed(),
            },
        ];
        let fut = self.inner.raft.change_membership_if(edit, true, guards);
        tokio::time::timeout(self.inner.cfg.propose_timeout, fut)
            .await
            .map_err(|_| Error::unknown_outcome("membership change timed out"))?
            .map_err(super::map_write_err)?;
        self.confirm_quorum().await
    }
}
