//! Local wake hints for leader tasks. The state machine and the periodic passes remain
//! authoritative. A hint carries no state and is safe to coalesce across committed entries.

use crate::types::{
    Command, InstanceId, JobRunState, Kind, LogIndex, MachineId, Outcome, Response,
};
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::watch;
use tokio::time::Instant;

#[derive(Clone, Copy)]
pub enum DispatchWake {
    Placement,
    Reconciliation,
    Jobs,
}

impl DispatchWake {
    const ALL: [Self; 3] = [Self::Placement, Self::Reconciliation, Self::Jobs];
}

pub(super) struct DispatchWatches {
    tasks: [watch::Sender<()>; DispatchWake::ALL.len()],
    allocation_view: Mutex<BTreeMap<MachineId, Arc<AllocationViewWake>>>,
}

impl Default for DispatchWatches {
    fn default() -> Self {
        Self {
            tasks: std::array::from_fn(|_| watch::channel(()).0),
            allocation_view: Mutex::default(),
        }
    }
}

impl DispatchWatches {
    pub(super) fn subscribe(&self, wake: DispatchWake) -> watch::Receiver<()> {
        self.tasks[wake as usize].subscribe()
    }

    pub(super) fn notify(&self, changes: DispatchChanges) {
        for wake in DispatchWake::ALL {
            if changes.tasks & (1 << wake as usize) != 0 {
                self.tasks[wake as usize].send_replace(());
            }
        }
        if !changes.allocation_views.is_empty() || !changes.removed.is_empty() {
            let mut views = self
                .allocation_view
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            for (machine, index) in changes.allocation_views {
                let view = views.entry(machine).or_default();
                view.index.send_if_modified(|previous| {
                    if *previous < index {
                        *previous = index;
                        true
                    } else {
                        false
                    }
                });
            }
            for machine in changes.removed {
                if let Some(view) = views.remove(&machine) {
                    view.index.send_replace(0);
                }
            }
        }
    }

    pub(super) fn allocation_view(&self, machine: MachineId) -> Arc<AllocationViewWake> {
        self.allocation_view
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .entry(machine)
            .or_default()
            .clone()
    }

    pub(super) fn reset_views(&self) {
        let mut views = self
            .allocation_view
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        for view in views.values() {
            view.index.send_replace(0);
        }
        views.clear();
    }
}

#[derive(Default)]
pub(super) struct DispatchChanges {
    tasks: u8,
    allocation_views: BTreeMap<MachineId, LogIndex>,
    removed: BTreeSet<MachineId>,
}

impl DispatchChanges {
    pub(super) const ALL: Self = Self {
        tasks: 0b111,
        allocation_views: BTreeMap::new(),
        removed: BTreeSet::new(),
    };

    pub(super) fn include(
        &mut self,
        c: &Connection,
        index: LogIndex,
        command: &Command,
        response: &Response,
    ) {
        let Ok(outcome) = response else { return };
        if let Command::InfrastructureAction { command, .. } = command {
            return self.include(c, index, command, response);
        }
        // A label write answers `Replayed` when it commits too: it changed the machine when
        // the machine's row changed at this entry.
        let relabelled = match command {
            Command::LabelMachine { id, .. } => super::db::get_machine(c, *id)
                .is_ok_and(|m| m.is_some_and(|m| m.changed_at == index)),
            _ => false,
        };
        if matches!(outcome, Outcome::Ignored | Outcome::Replayed { .. }) && !relabelled {
            return;
        }

        use DispatchWake::{Jobs, Placement, Reconciliation};
        let wakes: &[DispatchWake] = match (command, outcome) {
            (Command::Batch { commands }, Outcome::Batch { results }) => {
                for (command, response) in commands.iter().zip(results) {
                    self.include(c, index, command, response);
                }
                return;
            }
            (
                Command::ApplyBlueprint { .. }
                | Command::DeployResources { .. }
                | Command::RollbackApp { .. }
                | Command::RemoveDecl { .. }
                | Command::Rollback { .. }
                | Command::RegisterMachine { .. }
                | Command::SetMachineState { .. }
                | Command::LabelMachine { .. }
                | Command::RemoveMachine { .. }
                // A drain that starts makes move copies wanted at once (decision 24); one
                // that completes, fails or is cancelled frees or returns a machine. A leave is
                // a `SetMachineState` (above).
                | Command::StartDrain { .. }
                | Command::FinishDrain { .. }
                | Command::DrainCell { .. }
                | Command::Release {
                    confirmed: true, ..
                }
                | Command::ReleaseUnacknowledged { .. }
                // An image's platform became known: copies elsewhere go, pods and runs wait
                // for a machine of it.
                | Command::RecordImagePlatform { .. },
                _,
            ) => &DispatchWake::ALL,
            (
                Command::ScalePod { .. }
                | Command::ScalePodBounded { .. }
                | Command::WakeApp { .. }
                | Command::SetStopped { .. }
                | Command::SetMaxRuntime { .. }
                | Command::ExpireApp { .. }
                | Command::Restart { .. }
                | Command::PutSecret { .. },
                _,
            ) => &[Placement, Reconciliation],
            (
                Command::PutResource { kind, .. }
                | Command::DeleteResource { kind, .. }
                | Command::DeleteResourceIfMatch { kind, .. },
                _,
            ) => match kind {
                Kind::App | Kind::Cell => &DispatchWake::ALL,
                Kind::Pod | Kind::Volume => &[Placement, Reconciliation],
                Kind::Job | Kind::Cron => &[Jobs],
                _ => &[],
            },
            (Command::RecordStatus { .. } | Command::PromoteRolloutPod { .. }, _) => {
                &[Reconciliation]
            }
            // An answered volume no longer holds its pod back: a pod with no machine is a
            // shortage from this entry on (`volumes_v2::volume_waits`).
            (Command::AnswerVolumeRequest { .. }, _) => &[Placement],
            // 1.2.3: a raised or removed quota may let pending pods and runs be placed.
            (Command::SetQuota { .. } | Command::RemoveQuota { .. }, _) => &[Placement, Jobs],
            (
                Command::RecordJobAttempt {
                    machine: None,
                    state: JobRunState::Pending,
                    ..
                }
                | Command::CancelRun { .. }
                | Command::FenceResponders
                | Command::RecordCronOccurrence { skipped: false, .. }
                | Command::RecordNextCronOccurrence { .. }
                | Command::RecoverCron { .. },
                _,
            ) => &[Jobs],
            (
                Command::RecordJobAttempt {
                    state: JobRunState::Succeeded | JobRunState::Failed | JobRunState::Cancelled,
                    ..
                },
                _,
            ) => &DispatchWake::ALL,
            _ => &[],
        };
        for wake in wakes {
            self.tasks |= 1 << *wake as usize;
        }
        match command {
            Command::DispatchEventJob {
                machine: Some(machine),
                ..
            }
            | Command::RecordJobAttempt {
                machine: Some(machine),
                state: JobRunState::Pending,
                ..
            } => {
                self.allocation_views.insert(*machine, index);
            }
            Command::RemoveMachine { id, .. } => {
                self.removed.insert(*id);
            }
            Command::Allocate {
                instance,
                generation,
                ..
            } if *generation > 1 => {
                self.include_rollout(c, index, instance, *generation, false);
            }
            Command::Release {
                instance,
                generation,
                confirmed: false,
                ..
            } => {
                self.include_rollout(c, index, instance, *generation, true);
            }
            _ => {}
        }
        if let Err(error) = self.include_stop_gates(c, index) {
            tracing::debug!(%error, "cannot prioritize stop gate view builds");
        }
    }

    /// Decision 55: a stop gate that opened at `index` waits until every other reachable
    /// machine loaded a view past it, so each is answered without waiting out its coalescing;
    /// a gate that passed at `index` lets its pod's machine stop the container.
    fn include_stop_gates(&mut self, c: &Connection, index: LogIndex) -> rusqlite::Result<()> {
        let i = super::db::i(index);
        let opened: bool = c
            .prepare_cached(
                "SELECT EXISTS(SELECT 1 FROM stop_gate
                               WHERE withdrawn_at = ?1 AND passed_at IS NULL)",
            )?
            .query_row([i], |r| r.get(0))?;
        let sql = if opened {
            "SELECT id FROM machine WHERE joined = 1 AND reachable = 1"
        } else {
            "SELECT DISTINCT machine FROM stop_gate WHERE passed_at = ?1"
        };
        let mut st = c.prepare_cached(sql)?;
        let mut rows = if opened {
            st.query([])?
        } else {
            st.query([i])?
        };
        while let Some(row) = rows.next()? {
            if let Ok(machine) = row.get::<_, String>(0)?.parse::<MachineId>() {
                self.allocation_views.insert(machine, index);
            }
        }
        Ok(())
    }

    fn include_rollout(
        &mut self,
        c: &Connection,
        index: LogIndex,
        instance: &InstanceId,
        generation: u64,
        retiring: bool,
    ) {
        match rollout_target(c, instance, generation, index, retiring) {
            Ok(Some(machine)) => {
                self.allocation_views.insert(machine, index);
            }
            Ok(None) => {}
            Err(error) => tracing::debug!(%error, "cannot prioritize rollout view build"),
        }
    }
}

/// One advisory expedited build per allocation cursor and per machine each quarter second.
/// A regular poll still catches every change, including after a snapshot or daemon restart.
pub(crate) struct AllocationViewWake {
    index: watch::Sender<LogIndex>,
    claimed: Mutex<(LogIndex, Instant)>,
}

/// A rollout may wake only the actual owner of a changed allocation. Both its old
/// and new generations have to be present in applied state.
fn rollout_target(
    c: &Connection,
    instance: &InstanceId,
    generation: u64,
    index: LogIndex,
    retiring: bool,
) -> rusqlite::Result<Option<MachineId>> {
    let machine: Option<String> = c
        .prepare_cached(
            "SELECT a.machine FROM allocation AS a
             WHERE a.instance = ?1 AND a.generation = ?2 AND a.changed_at = ?3
             AND a.state = CASE WHEN ?4 THEN 'stopping' ELSE 'active' END
             AND EXISTS (SELECT 1 FROM allocation AS b
                         WHERE b.instance = a.instance AND b.state = 'active' AND b.status = 'ready'
                         AND (CASE WHEN ?4 THEN b.generation > ?2 ELSE b.generation < ?2 END))",
        )?
        .query_row(
            params![
                instance.to_string(),
                super::db::i(generation),
                super::db::i(index),
                retiring
            ],
            |row| row.get(0),
        )
        .optional()?;
    Ok(machine.and_then(|id| id.parse().ok()))
}

impl Default for AllocationViewWake {
    fn default() -> Self {
        Self {
            index: watch::channel(0).0,
            claimed: Mutex::new((0, Instant::now())),
        }
    }
}

impl AllocationViewWake {
    pub(crate) async fn wait(&self, cursor: LogIndex, ordinary_at: Instant) {
        let mut updates = self.index.subscribe();
        loop {
            let index = *updates.borrow_and_update();
            let now = Instant::now();
            if now >= ordinary_at {
                return;
            }
            let at = {
                let mut claimed = self.claimed.lock().unwrap_or_else(|e| e.into_inner());
                if index > cursor && index > claimed.0 {
                    if now >= claimed.1 {
                        *claimed = (index, now + Duration::from_millis(250));
                        return;
                    }
                    ordinary_at.min(claimed.1)
                } else {
                    ordinary_at
                }
            };
            tokio::select! {
                _ = tokio::time::sleep_until(at) => {}
                _ = updates.changed() => {}
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::types::JobRunId;
    use futures_util::FutureExt;

    #[tokio::test]
    async fn job_placement_expediting_stays_on_its_machine_and_is_consumed_once() {
        let watches = DispatchWatches::default();
        let c = Connection::open_in_memory().unwrap();
        let assigned = MachineId(1);
        let other = MachineId(2);
        let command = Command::RecordJobAttempt {
            app: "app".into(),
            job: "batch".into(),
            run: JobRunId("id".into()),
            attempt: 1,
            state: JobRunState::Pending,
            machine: Some(assigned),
            cron: None,
        };
        let deadline = Instant::now() + Duration::from_secs(60);
        let target_view = watches.allocation_view(assigned);
        let other_view = watches.allocation_view(other);
        let mut target_poll = Box::pin(target_view.wait(9, deadline));
        let mut other_poll = Box::pin(other_view.wait(9, deadline));
        assert!(target_poll.as_mut().now_or_never().is_none());
        assert!(other_poll.as_mut().now_or_never().is_none());

        let mut ignored = DispatchChanges::default();
        ignored.include(&c, 10, &command, &Ok(Outcome::Ignored));
        watches.notify(ignored);
        assert!(target_poll.as_mut().now_or_never().is_none());

        let mut placed = DispatchChanges::default();
        placed.include(&c, 10, &command, &Ok(Outcome::Done));
        watches.notify(placed);
        assert!(target_view.wait(10, deadline).now_or_never().is_none());
        assert_eq!(target_poll.as_mut().now_or_never(), Some(()));
        assert!(other_poll.as_mut().now_or_never().is_none());
        assert!(target_view.wait(9, deadline).now_or_never().is_none());

        let mut next = DispatchChanges::default();
        next.include(&c, 11, &command, &Ok(Outcome::Done));
        watches.notify(next);
        target_view.claimed.lock().unwrap().1 = deadline;
        assert!(target_view.wait(10, deadline).now_or_never().is_none());
        watches.reset_views();
        assert_eq!(*target_view.index.borrow(), 0);
    }

    #[test]
    fn rollout_hint_requires_current_committed_change_and_old_and_new_generations() {
        let c = Connection::open_in_memory().unwrap();
        c.execute_batch(
            "CREATE TABLE allocation (
                 instance TEXT, generation INTEGER, changed_at INTEGER,
                 machine TEXT, state TEXT, status TEXT);
             INSERT INTO allocation VALUES ('app/web/0', 2, 10, '0000000000000002', 'active', 'scheduled');",
        ).unwrap();
        let instance = InstanceId::new("app", "web", 0);
        assert_eq!(rollout_target(&c, &instance, 2, 10, false).unwrap(), None);
        c.execute_batch(
            "INSERT INTO allocation VALUES ('app/web/0', 1, 4, '0000000000000001', 'active', 'ready');",
        ).unwrap();
        assert_eq!(
            rollout_target(&c, &instance, 2, 10, false).unwrap(),
            Some(MachineId(2))
        );
        assert_eq!(rollout_target(&c, &instance, 2, 9, false).unwrap(), None);
        c.execute_batch(
            "UPDATE allocation SET changed_at = 15, state = 'stopping' WHERE generation = 1;",
        )
        .unwrap();
        assert_eq!(rollout_target(&c, &instance, 1, 15, true).unwrap(), None);
        c.execute_batch("UPDATE allocation SET status = 'ready' WHERE generation = 2;")
            .unwrap();
        assert_eq!(
            rollout_target(&c, &instance, 1, 15, true).unwrap(),
            Some(MachineId(1))
        );
    }
}
