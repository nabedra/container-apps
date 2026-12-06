//! Owner: C. Plan: Protocol rules ("Cron pass"), SDK reference (jobs), Tests T6.
//!
//! Jobs and crons, I/O-free: the cron pass (latest due occurrence after the newest recorded
//! one and after the resume cursor; `forbid` records a skip when the previous run is running
//! or unknown; `replace` cancels it), and the job pass (place attempts, retries with distinct
//! attempt numbers, timeouts). Job attempts run as allocations with `nca.op=job` on the
//! chosen machine through the machine's view (`ViewAllocation.job`).

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::types::*;

/// Next scheduled time of `schedule` in `timezone` strictly after `after`, as Unix ms
/// (`cron` + `chrono-tz`). `invalid` for a bad expression or zone.
pub fn next_after(schedule: &str, timezone: &str, after: Millis) -> crate::Result<Option<Millis>> {
    todo!("C")
}

/// `RecordCronOccurrence` (+ `RecordJobAttempt` for the run) commands due at `now`.
pub fn cron_pass(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    todo!("C")
}

/// Placement, retries and timeouts of active runs.
pub fn job_pass(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    todo!("C")
}

pub struct CronTask;
pub struct JobTask;
