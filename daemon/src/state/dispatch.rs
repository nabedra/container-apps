//! Local wake hints for leader tasks. The state machine and the periodic passes remain
//! authoritative. A hint carries no state and is safe to coalesce across committed entries.

use crate::types::{Command, JobRunState, Kind, LogIndex, MachineId, Outcome, Response};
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
    job_view: Mutex<BTreeMap<MachineId, Arc<JobViewWake>>>,
}

impl Default for DispatchWatches {
    fn default() -> Self {
        Self {
            tasks: std::array::from_fn(|_| watch::channel(()).0),
            job_view: Mutex::default(),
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
        if !changes.job_views.is_empty() || !changes.removed.is_empty() {
            let mut views = self.job_view.lock().unwrap_or_else(|e| e.into_inner());
            for (machine, index) in changes.job_views {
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

    pub(super) fn job_view(&self, machine: MachineId) -> Arc<JobViewWake> {
        self.job_view
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .entry(machine)
            .or_default()
            .clone()
    }

    pub(super) fn reset_views(&self) {
        let mut views = self.job_view.lock().unwrap_or_else(|e| e.into_inner());
        for view in views.values() {
            view.index.send_replace(0);
        }
        views.clear();
    }
}

#[derive(Default)]
pub(super) struct DispatchChanges {
    tasks: u8,
    job_views: BTreeMap<MachineId, LogIndex>,
    removed: BTreeSet<MachineId>,
}

impl DispatchChanges {
    pub(super) const ALL: Self = Self {
        tasks: 0b111,
        job_views: BTreeMap::new(),
        removed: BTreeSet::new(),
    };

    pub(super) fn include(&mut self, index: LogIndex, command: &Command, response: &Response) {
        let Ok(outcome) = response else { return };
        if matches!(outcome, Outcome::Ignored | Outcome::Replayed { .. }) {
            return;
        }

        use DispatchWake::{Jobs, Placement, Reconciliation};
        let wakes: &[DispatchWake] = match (command, outcome) {
            (Command::Batch { commands }, Outcome::Batch { results }) => {
                for (command, response) in commands.iter().zip(results) {
                    self.include(index, command, response);
                }
                return;
            }
            (
                Command::ApplyBlueprint { .. }
                | Command::Rollback { .. }
                | Command::RegisterMachine { .. }
                | Command::SetMachineState { .. }
                | Command::RemoveMachine { .. }
                | Command::DrainCell { .. }
                | Command::Release {
                    confirmed: true, ..
                },
                _,
            ) => &DispatchWake::ALL,
            (
                Command::ScalePod { .. }
                | Command::ScalePodBounded { .. }
                | Command::SetStopped { .. }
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
                Kind::Pod | Kind::Registry | Kind::Volume => &[Placement, Reconciliation],
                Kind::Job | Kind::Cron => &[Jobs],
                _ => &[],
            },
            (Command::RecordStatus { .. }, _) => &[Reconciliation],
            (
                Command::RecordJobAttempt {
                    machine: None,
                    state: JobRunState::Pending,
                    ..
                }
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
            Command::RecordJobAttempt {
                machine: Some(machine),
                state: JobRunState::Pending,
                ..
            } => {
                self.job_views.insert(*machine, index);
            }
            Command::RemoveMachine { id, .. } => {
                self.removed.insert(*id);
            }
            _ => {}
        }
    }
}

/// One advisory expedited build per job cursor and per machine each quarter second.
/// A regular poll still catches every change, including after a snapshot or daemon restart.
pub(crate) struct JobViewWake {
    index: watch::Sender<LogIndex>,
    claimed: Mutex<(LogIndex, Instant)>,
}

impl Default for JobViewWake {
    fn default() -> Self {
        Self {
            index: watch::channel(0).0,
            claimed: Mutex::new((0, Instant::now())),
        }
    }
}

impl JobViewWake {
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
        let target_view = watches.job_view(assigned);
        let other_view = watches.job_view(other);
        let mut target_poll = Box::pin(target_view.wait(9, deadline));
        let mut other_poll = Box::pin(other_view.wait(9, deadline));
        assert!(target_poll.as_mut().now_or_never().is_none());
        assert!(other_poll.as_mut().now_or_never().is_none());

        let mut ignored = DispatchChanges::default();
        ignored.include(10, &command, &Ok(Outcome::Ignored));
        watches.notify(ignored);
        assert!(target_poll.as_mut().now_or_never().is_none());

        let mut placed = DispatchChanges::default();
        placed.include(10, &command, &Ok(Outcome::Done));
        watches.notify(placed);
        assert!(target_view.wait(10, deadline).now_or_never().is_none());
        assert_eq!(target_poll.as_mut().now_or_never(), Some(()));
        assert!(other_poll.as_mut().now_or_never().is_none());
        assert!(target_view.wait(9, deadline).now_or_never().is_none());

        let mut next = DispatchChanges::default();
        next.include(11, &command, &Ok(Outcome::Done));
        watches.notify(next);
        target_view.claimed.lock().unwrap().1 = deadline;
        assert!(target_view.wait(10, deadline).now_or_never().is_none());
        watches.reset_views();
        assert_eq!(*target_view.index.borrow(), 0);
    }
}
