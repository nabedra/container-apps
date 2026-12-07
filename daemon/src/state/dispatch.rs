//! Local wake hints for leader tasks. The state machine and the periodic passes remain
//! authoritative. A hint carries no state and is safe to coalesce across committed entries.

use crate::types::{Command, JobRunState, Kind, Outcome, Response};
use tokio::sync::watch;

#[derive(Clone, Copy)]
pub enum DispatchWake {
    Placement,
    Reconciliation,
    Jobs,
}

impl DispatchWake {
    const ALL: [Self; 3] = [Self::Placement, Self::Reconciliation, Self::Jobs];
}

pub(super) struct DispatchWatches([watch::Sender<()>; DispatchWake::ALL.len()]);

impl Default for DispatchWatches {
    fn default() -> Self {
        Self(std::array::from_fn(|_| watch::channel(()).0))
    }
}

impl DispatchWatches {
    pub(super) fn subscribe(&self, wake: DispatchWake) -> watch::Receiver<()> {
        self.0[wake as usize].subscribe()
    }

    pub(super) fn notify(&self, changes: DispatchChanges) {
        for wake in DispatchWake::ALL {
            if changes.0 & (1 << wake as usize) != 0 {
                self.0[wake as usize].send_replace(());
            }
        }
    }
}

#[derive(Default)]
pub(super) struct DispatchChanges(u8);

impl DispatchChanges {
    pub(super) const ALL: Self = Self(0b111);

    pub(super) fn include(&mut self, command: &Command, response: &Response) {
        let Ok(outcome) = response else { return };
        if matches!(outcome, Outcome::Ignored | Outcome::Replayed { .. }) {
            return;
        }

        use DispatchWake::{Jobs, Placement, Reconciliation};
        let wakes: &[DispatchWake] = match (command, outcome) {
            (Command::Batch { commands }, Outcome::Batch { results }) => {
                for (command, response) in commands.iter().zip(results) {
                    self.include(command, response);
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
            self.0 |= 1 << *wake as usize;
        }
    }
}
