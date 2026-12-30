//! The cron pass proposes due occurrences. Apply checks the cursor, pause state,
//! schedule and overlap policy before recording a run. The job pass places active
//! attempts, enforces timeouts and retries failed attempts after their allocations
//! are released, including runs started by a previous leader.

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::quota::QuotaBook;
use crate::state::{ActiveRun, ClusterSnapshot};
use crate::types::*;
use crate::{Error, Result};
use async_trait::async_trait;
use chrono::{DateTime, TimeZone, Utc};
use std::collections::BTreeMap;
use std::str::FromStr;
use std::time::Duration;

/// Expand each field before passing it to the calendar library.
fn parse_schedule(schedule: &str) -> Result<cron::Schedule> {
    let fields: Vec<&str> = schedule.split_whitespace().collect();
    if fields.len() != CRONTAB_FIELDS.len() {
        return Err(Error::invalid(format!(
            "bad cron schedule {schedule:?}: expected 5 fields"
        )));
    }
    let expr = crontab(&fields).map_err(Error::invalid)?;
    cron::Schedule::from_str(&expr)
        .map_err(|e| Error::invalid(format!("bad cron schedule {schedule:?}: {e}")))
}

/// One field of a five-field expression: its name in messages, its range, and its names
/// (`names[i]` is the value `low + i`).
struct CrontabField {
    what: &'static str,
    low: u32,
    high: u32,
    names: &'static [&'static str],
}

const CRONTAB_FIELDS: [CrontabField; 5] = [
    CrontabField {
        what: "minute",
        low: 0,
        high: 59,
        names: &[],
    },
    CrontabField {
        what: "hour",
        low: 0,
        high: 23,
        names: &[],
    },
    CrontabField {
        what: "day-of-month",
        low: 1,
        high: 31,
        names: &[],
    },
    CrontabField {
        what: "month",
        low: 1,
        high: 12,
        names: &[
            "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
        ],
    },
    CrontabField {
        what: "day-of-week",
        low: 0,
        high: 7,
        names: &["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"],
    },
];

/// A five-field expression (classic crontab) as the `cron` crate's six-field one:
/// second 0, then for each field the explicit list of the values it selects, the day of week
/// counted as the crate does (1-7, 1 Sunday). `Err` says which field is not in the grammar and
/// why (the first such field, the first such item in it).
fn crontab(fields: &[&str]) -> std::result::Result<String, String> {
    let mut out = vec!["0".to_string()];
    for (text, field) in fields.iter().zip(&CRONTAB_FIELDS) {
        out.push(if field.what == "day-of-week" {
            crontab_dow(text)?
        } else {
            join(crontab_values(text, field)?)
        });
    }
    Ok(out.join(" "))
}

fn join(values: impl IntoIterator<Item = u32>) -> String {
    values
        .into_iter()
        .map(|v| v.to_string())
        .collect::<Vec<_>>()
        .join(",")
}

/// Classic crontab day of week (0-7, 0 and 7 Sunday, `SUN`..`SAT`) to the `cron` crate's list
/// (1-7, 1 Sunday). Every day the field selects is kept: ranges and steps are expanded over
/// 0-7 first (`*/2` and `0-7/2` are 0,2,4,6; `5-7` is Friday to Sunday) and 7 then folds onto 0.
fn crontab_dow(text: &str) -> std::result::Result<String, String> {
    let days = crontab_values(text, &CRONTAB_FIELDS[4])?;
    let crate_days: std::collections::BTreeSet<u32> = days.into_iter().map(|d| d % 7 + 1).collect();
    Ok(join(crate_days))
}

/// The values one field of a five-field expression selects, or why it is not in the grammar:
/// a comma-separated list of `*`, a value, a range `a-b` (`a <= b`; two numbers or two names),
/// `*/n` or `a-b/n` (`n >= 1`). A value is a decimal number in the field's range or, in the
/// month and day-of-week fields, a three-letter name in any case.
fn crontab_values(
    text: &str,
    field: &CrontabField,
) -> std::result::Result<std::collections::BTreeSet<u32>, String> {
    let bad = |why: String| format!("the {} field {text:?}: {why}", field.what);
    let mut values = std::collections::BTreeSet::new();
    for item in text.split(',') {
        if item.is_empty() {
            return Err(bad("a list item is empty".into()));
        }
        let (base, step) = match item.split_once('/') {
            Some((b, s)) => (b, Some(s)),
            None => (item, None),
        };
        let every = match step {
            None => 1,
            Some(s) => crontab_number(s).filter(|&n| n >= 1).ok_or_else(|| {
                bad(format!(
                    "the step {s:?} is not a whole number of at least 1"
                ))
            })?,
        };
        let (first, last) = if base == "*" {
            (field.low, field.high)
        } else {
            let (a, b) = match base.split_once('-') {
                Some((a, b)) => (a, Some(b)),
                None => (base, None),
            };
            let (x, x_named) = crontab_value(a, field).map_err(bad)?;
            match b {
                None if step.is_some() => {
                    return Err(bad(format!(
                        "a step follows `*` or a range such as 1-5, not the single value {a:?}"
                    )));
                }
                None => (x, x),
                Some(b) => {
                    let (y, y_named) = crontab_value(b, field).map_err(bad)?;
                    if x_named != y_named {
                        return Err(bad(format!("the range {base:?} mixes a name and a number")));
                    }
                    if x > y {
                        return Err(bad(format!("the range {base:?} is reversed")));
                    }
                    (x, y)
                }
            }
        };
        let mut v = first;
        loop {
            values.insert(v);
            match v.checked_add(every) {
                Some(next) if next <= last => v = next,
                _ => break,
            }
        }
    }
    Ok(values)
}

/// A decimal number of ASCII digits (leading zeros allowed; one too large for `u32` reads as
/// `u32::MAX`, which is out of every range and a step past every range), `None` otherwise.
fn crontab_number(s: &str) -> Option<u32> {
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let digits = s.trim_start_matches('0');
    Some(if digits.is_empty() {
        0
    } else {
        digits.parse().unwrap_or(u32::MAX)
    })
}

/// One value of a field and whether it was written as a name.
fn crontab_value(token: &str, field: &CrontabField) -> std::result::Result<(u32, bool), String> {
    if let Some(n) = crontab_number(token) {
        return if (field.low..=field.high).contains(&n) {
            Ok((n, false))
        } else {
            Err(format!(
                "{token} is out of range {}-{}",
                field.low, field.high
            ))
        };
    }
    if let Some(i) = field
        .names
        .iter()
        .position(|name| name.eq_ignore_ascii_case(token))
    {
        return Ok((field.low + i as u32, true));
    }
    Err(match field.names {
        [] => format!("{token:?} is not a number"),
        [first, .., last] => {
            format!("{token:?} is not a number or a three-letter name {first}..{last}")
        }
        _ => format!("{token:?} is not a number"),
    })
}

fn parse_tz(timezone: &str) -> Result<chrono_tz::Tz> {
    timezone
        .parse::<chrono_tz::Tz>()
        .map_err(|_| Error::invalid(format!("bad time zone {timezone:?}")))
}

fn to_utc(ms: Millis) -> Result<DateTime<Utc>> {
    Utc.timestamp_millis_opt(ms)
        .single()
        .ok_or_else(|| Error::invalid(format!("time out of range: {ms}")))
}

/// Checks a schedule and a time zone (for the API's validation of `Cron`).
pub fn validate(schedule: &str, timezone: &str) -> Result<()> {
    parse_schedule(schedule)?;
    parse_tz(timezone)?;
    Ok(())
}

/// (1.1.0, P4) The period of an interval schedule (`"5m"`, the normalized form: one token,
/// a whole number and a unit `s`, `m`, `h` or `d`), anchored to the Unix epoch: it fires at
/// every multiple of the period. `None` for a cron expression.
fn interval_ms(schedule: &str) -> Option<Millis> {
    let s = schedule.trim();
    let digits = s.strip_suffix(['s', 'm', 'h', 'd'])?;
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    crate::contract::units::parse_duration_ms(s)
        .ok()
        .and_then(|ms| Millis::try_from(ms).ok())
        .filter(|&ms| ms > 0)
}

/// More than any change of a zone's UTC offset at one transition (tzdb has at most 2 h).
const MAX_SHIFT_MS: Millis = 3 * 3_600_000;
/// Local times a calendar search looks at before it gives up (a schedule that matches only
/// local times inside daylight-saving gaps, say); far more than one search ever needs.
const MAX_CANDIDATES: usize = 100_000;

/// A cron expression evaluated in its time zone, with the daylight-saving rules of EDGE-028
/// (those of the classic Vixie cron). The expression matches local times; each matched local
/// time becomes the instants it names:
///
/// - a local time that exists once is that instant;
/// - a local time inside the spring gap (the clocks jump over it) fires at the first instant
///   after the gap, so a daily `30 2 * * *` runs once that day; several such times are one
///   occurrence, and one at the same instant as a real local time too;
/// - a local time that occurs twice in autumn fires at its first occurrence only.
///
/// Expressions whose minute or hour field is a wildcard (`*`, `*/n`: every-minute and
/// every-hour style) instead follow real time: a local time in the gap is skipped (the real
/// minute or hour after the gap has its own occurrence) and a local time that occurs twice
/// fires at both instants, so they fire once per real minute or hour through both transitions,
/// with no doubled or missing hour of runs.
struct Calendar {
    sched: cron::Schedule,
    tz: chrono_tz::Tz,
    wild: bool,
}

impl Calendar {
    fn new(schedule: &str, timezone: &str) -> Result<Calendar> {
        let wild = schedule
            .split_whitespace()
            .take(2)
            .any(|field| field.starts_with('*'));
        Ok(Calendar {
            sched: parse_schedule(schedule)?,
            tz: parse_tz(timezone)?,
            wild,
        })
    }

    /// The zone's UTC offset at instant `t`, in ms.
    fn offset_ms(&self, t: Millis) -> Result<Millis> {
        use chrono::Offset;
        let utc = to_utc(t)?.naive_utc();
        let secs = self
            .tz
            .offset_from_utc_datetime(&utc)
            .fix()
            .local_minus_utc();
        Ok(Millis::from(secs) * 1000)
    }

    /// The local wall-clock time at instant `t`, carried as a `DateTime<Utc>` so the `cron`
    /// crate iterates plain local times with no zone rules of its own.
    fn local(&self, t: Millis) -> Result<DateTime<Utc>> {
        Ok(Utc.from_utc_datetime(&to_utc(t)?.with_timezone(&self.tz).naive_local()))
    }

    /// The instants a matched local time names: (the first, the second for a wildcard
    /// expression at a local time that occurs twice).
    fn instants(&self, local: &DateTime<Utc>) -> (Option<Millis>, Option<Millis>) {
        use chrono::LocalResult;
        let naive = local.naive_utc();
        match self.tz.from_local_datetime(&naive) {
            LocalResult::Single(t) => (Some(t.timestamp_millis()), None),
            LocalResult::Ambiguous(first, second) => (
                Some(first.timestamp_millis()),
                self.wild.then(|| second.timestamp_millis()),
            ),
            LocalResult::None if self.wild => (None, None),
            LocalResult::None => (self.gap_end(naive), None),
        }
    }

    /// The first instant after the gap that local time `naive` falls in: the first whole local
    /// minute after it that exists (tzdb transitions fall on whole minutes).
    fn gap_end(&self, naive: chrono::NaiveDateTime) -> Option<Millis> {
        use chrono::Timelike;
        let base = naive.with_second(0)?.with_nanosecond(0)?;
        (1..=2 * 24 * 60).find_map(|k| {
            let m = base.checked_add_signed(chrono::Duration::minutes(k))?;
            self.tz
                .from_local_datetime(&m)
                .earliest()
                .map(|t| t.timestamp_millis())
        })
    }

    /// Calls `keep` with each scheduled instant after `after`, in increasing order, until it
    /// returns `false` or the schedule ends.
    ///
    /// Local times are matched in order; their instants are in order too except the second
    /// instants of a local time that occurs twice: those all lie after the first instants of
    /// the repeated hour and before the instants of the local times after it, so they wait
    /// in `second` until an instant beyond them comes up. A search that starts inside the first
    /// pass of a repeated hour starts that far back in local time, to see the second instants
    /// of the local times before.
    fn forward(&self, after: Millis, mut keep: impl FnMut(Millis) -> bool) -> Result<()> {
        let back = if self.offset_ms(after.saturating_add(MAX_SHIFT_MS))? < self.offset_ms(after)? {
            chrono::Duration::milliseconds(MAX_SHIFT_MS)
        } else {
            chrono::Duration::zero()
        };
        let start = self.local(after)? - back - chrono::Duration::seconds(1);
        let mut second: std::collections::VecDeque<Millis> = std::collections::VecDeque::new();
        let mut last = after;
        let mut emit = |t: Millis, last: &mut Millis| -> bool {
            if t <= *last {
                return true;
            }
            *last = t;
            keep(t)
        };
        for local in self.sched.after(&start).take(MAX_CANDIDATES) {
            let (first, later) = self.instants(&local);
            if let Some(t) = first {
                while second.front().is_some_and(|&s| s < t) {
                    if let Some(s) = second.pop_front() {
                        if !emit(s, &mut last) {
                            return Ok(());
                        }
                    }
                }
                if !emit(t, &mut last) {
                    return Ok(());
                }
            }
            if let Some(s) = later {
                second.push_back(s);
            }
        }
        for s in second {
            if !emit(s, &mut last) {
                break;
            }
        }
        Ok(())
    }

    /// The latest scheduled instant at or before `at`: [`Calendar::forward`] mirrored (the
    /// first instants of a repeated hour wait behind its second instants).
    fn latest_at_or_before(&self, at: Millis) -> Result<Option<Millis>> {
        let ahead = if self.offset_ms(at.saturating_sub(MAX_SHIFT_MS))? > self.offset_ms(at)? {
            chrono::Duration::milliseconds(MAX_SHIFT_MS)
        } else {
            chrono::Duration::zero()
        };
        let start = self.local(at)? + ahead + chrono::Duration::seconds(1);
        let mut first: std::collections::VecDeque<Millis> = std::collections::VecDeque::new();
        let found = |t: Millis| (t <= at).then_some(t);
        for local in self.sched.after(&start).rev().take(MAX_CANDIDATES) {
            let (a, b) = self.instants(&local);
            // The larger instant comes first going backwards.
            let (high, low) = match (a, b) {
                (Some(a), Some(b)) => (Some(b), Some(a)),
                (a, _) => (a, None),
            };
            if let Some(t) = high {
                while first.front().is_some_and(|&f| f > t) {
                    if let Some(hit) = first.pop_front().and_then(found) {
                        return Ok(Some(hit));
                    }
                }
                if let Some(hit) = found(t) {
                    return Ok(Some(hit));
                }
            }
            if let Some(f) = low {
                first.push_back(f);
            }
        }
        Ok(first.into_iter().find_map(found))
    }
}

/// Next scheduled time of `schedule` in `timezone` strictly after `after`, as Unix ms
/// (`cron` + `chrono-tz`). `invalid` for a bad expression or zone. Daylight saving time as
/// [`Calendar`] says; an interval is on the epoch grid and has none.
pub fn next_after(schedule: &str, timezone: &str, after: Millis) -> crate::Result<Option<Millis>> {
    if let Some(period) = interval_ms(schedule) {
        return Ok(after
            .div_euclid(period)
            .checked_add(1)
            .and_then(|n| n.checked_mul(period)));
    }
    let mut next = None;
    Calendar::new(schedule, timezone)?.forward(after, |t| {
        next = Some(t);
        false
    })?;
    Ok(next)
}

/// Latest scheduled time of `schedule` in `timezone` at or before `at`, as Unix ms.
pub fn latest_at_or_before(
    schedule: &str,
    timezone: &str,
    at: Millis,
) -> crate::Result<Option<Millis>> {
    if let Some(period) = interval_ms(schedule) {
        return Ok(Some(at.div_euclid(period).saturating_mul(period)));
    }
    Calendar::new(schedule, timezone)?.latest_at_or_before(at)
}

/// (1.1.0, P4) A fresh run id: `r-` and 16 random hex digits. The caller chooses it before
/// proposing (on the API node), so a replayed proposal names the same run.
pub fn new_run_id() -> JobRunId {
    let mut random = [0u8; 8];
    if aws_lc_rs::rand::SecureRandom::fill(&aws_lc_rs::rand::SystemRandom::new(), &mut random)
        .is_err()
    {
        random.copy_from_slice(&uuid::Uuid::new_v4().as_bytes()[8..]);
    }
    JobRunId(format!("r-{}", hex::encode(random)))
}

/// Create a manual run with its first attempt pending. The API chooses the run id
/// before proposing, so a replay reuses the same run and its pinned settings.
pub fn start_run(app: &str, job: &str, run: JobRunId) -> Command {
    Command::RecordJobAttempt {
        app: app.to_string(),
        job: job.to_string(),
        run,
        attempt: 1,
        state: JobRunState::Pending,
        machine: None,
        cron: None,
    }
}

/// `"app/name"`, the cron's key in `cron_state` and in commands.
pub fn cron_key(app: &str, name: &str) -> String {
    format!("{app}/{name}")
}

/// Propose the newest due instant after the committed cursor. Apply decides
/// overlap from the runs still busy when the occurrence commits.
pub fn cron_pass(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    let states: BTreeMap<&str, &crate::state::CronRow> = snap
        .cron_state
        .iter()
        .map(|row| (row.cron.as_str(), row))
        .collect();
    let mut out = Vec::new();
    // A stopped app's crons keep their schedule (DECISIONS 26): a cron's app is network and
    // ownership context only; `crons.pause` is what holds a cron.
    for (app, cron) in &snap.crons {
        let key = cron_key(app, &cron.name);
        let Some(row) = states.get(key.as_str()) else {
            continue;
        };
        if row.paused {
            continue;
        }
        let due = match latest_at_or_before(&cron.schedule, &cron.timezone, now) {
            Ok(Some(t)) => t,
            Ok(None) => continue,
            Err(e) => {
                tracing::warn!(cron = %key, error = %e, "cron schedule cannot be evaluated");
                continue;
            }
        };
        // Avoid proposing a missed occurrence on each tick until the next instant.
        if now.saturating_sub(due) > crate::state::LATE_OCCURRENCE_MS {
            continue;
        }
        let floor = row
            .last_occurrence
            .map_or(row.cursor, |n| n.max(row.cursor));
        if due > floor {
            out.push(Command::RecordCronOccurrence {
                cron: key,
                scheduled_at: due,
            });
        }
    }
    out
}

/// CPU millicores and memory bytes a job asks for (requests, else the simple form).
fn job_request(job: &Job) -> (u64, u64) {
    resources_request(job.resources.as_ref())
}

/// CPU millicores and memory bytes of a `Resources` (requests, else the simple form).
fn resources_request(r: Option<&Resources>) -> (u64, u64) {
    let Some(r) = r else {
        return (0, 0);
    };
    let cpu = r
        .requests
        .as_ref()
        .and_then(|c| c.cpu)
        .or(r.cpu)
        .map(cpu_milli)
        .unwrap_or(0);
    let mem = r
        .requests
        .as_ref()
        .and_then(|c| c.memory.clone())
        .or_else(|| r.memory.clone())
        .and_then(|m| parse_bytes(&m).ok())
        .unwrap_or(0);
    (cpu, mem)
}

/// What a run of `job` counts for on a machine (`state::least`), unless it is a handler's.
pub(crate) fn counted_request(snap: &ClusterSnapshot, job: &Job) -> (u64, u64) {
    let (cpu_milli, memory_bytes) = job_request(job);
    let q = snap.counting.of(Quantity {
        cpu_milli,
        memory_bytes,
        ..Default::default()
    });
    (q.cpu_milli, q.memory_bytes)
}

/// Pod addresses a machine block offers: all hosts but the gateway.
fn block_capacity(block: &Ipv4Net) -> u64 {
    let hosts = 1u64 << (32 - u32::from(block.prefix_len()).min(32));
    hosts.saturating_sub(3)
}

/// The eligible machine with the most free CPU that fits the job, honouring the app's
/// placement (cells, selector, isolation). `apply` re-checks capacity and eligibility.
/// (1.1.0, P4) Placed like any pod: the machine's allocatable CPU and memory (P6 rule 1) and
/// the architectures of the job's image (rule 2, from the app's or the cron's pins).
fn place(snap: &ClusterSnapshot, app: &str, job: &Job, archs: &[String]) -> Option<MachineId> {
    let mut placement = snap
        .apps
        .iter()
        .find(|a| a.name == app)
        .map(|a| a.placement.clone())
        .unwrap_or_default();
    if !job.requires.is_empty() {
        placement.selector = Some(MachineSelector {
            labels: job.requires.clone(),
            ..Default::default()
        });
    }
    // Decision 56: an attempt goes only to a machine the leader knows alive.
    best_machine_with(
        snap,
        &MachineUsage::of(snap),
        app,
        &placement,
        counted_request(snap, job),
        archs,
        true,
    )
}

/// Only app handlers use their job row. Job attempts use the spec pinned at creation.
pub(crate) fn run_job<'a>(snap: &'a ClusterSnapshot, r: &'a ActiveRun) -> Option<&'a Job> {
    match &r.spec {
        Some(spec) => Some(&spec.job),
        None if crate::state::handlers::is_handler_run_id(&r.run.0) => snap
            .jobs
            .iter()
            .find(|(app, j)| app == &r.app && j.name == r.job)
            .map(|(_, j)| j),
        None => None,
    }
}

/// The architectures run `r`'s image supports (`[]`: any): pinned with a cron run, else
/// those of its job's image under its app.
pub(crate) fn run_architectures<'a>(
    snap: &'a ClusterSnapshot,
    r: &'a ActiveRun,
    job: &Job,
) -> &'a [String] {
    match &r.spec {
        Some(spec) => &spec.architectures,
        None => snap
            .image_platforms
            .get(&r.app)
            .and_then(|images| images.get(&job.image))
            .map_or(&[], Vec::as_slice),
    }
}

/// (1.1.0, P8) Where the next attempt of run `r` goes: a handler run only on a controller,
/// within its handler reservation (`scheduler::handler_rule`); any other run by [`place`].
/// (1.2.3) Nowhere while one more pod would take a label group of its cron or app over its
/// quota (`state::quota`); a placed attempt counts in `quotas` for the rest of the pass.
fn place_run(
    snap: &ClusterSnapshot,
    quotas: &mut QuotaBook,
    r: &ActiveRun,
    job: &Job,
) -> Option<MachineId> {
    let need = (!quotas.is_empty()).then(|| crate::state::quota::need(job.resources.as_ref()));
    let instance = InstanceId::new(r.app.clone(), format!("{}.{}", r.job, r.run.0), 0);
    if let Some(n) = &need
        && let Some(why) = quotas.blocked(&instance, n)
    {
        tracing::debug!(app = %r.app, job = %r.job, run = %r.run, "run waits: {why}");
        return None;
    }
    let archs = run_architectures(snap, r, job);
    let machine = if !crate::state::handlers::is_handler_run_id(&r.run.0) {
        place(snap, &r.app, job, archs)
    } else {
        crate::scheduler::handler_rule::place(snap, job_request(job), archs)
    };
    if let (Some(_), Some(n)) = (machine, &need) {
        quotas.add(&instance, n);
    }
    machine
}

/// (1.1.0, P8) How long a handler run waits after its `failed`-th failed attempt before the
/// next one: 1 s, doubling, at most 5 minutes.
pub fn next_attempt_delay(failed: u32) -> Duration {
    let exp = failed.saturating_sub(1).min(20);
    Duration::from_secs(1u64 << exp).min(Duration::from_secs(300))
}

/// What [`best_machine_with`] needs of each machine's allocations, read from a snapshot once:
/// the shortage pass asks about every pending instance, and a scan of every allocation per
/// machine per instance is quadratic in the cluster size (seconds on the leader's runtime
/// with 5,000 pending instances on 200 machines).
pub(crate) struct MachineUsage<'a> {
    by_machine: std::collections::HashMap<MachineId, Usage<'a>>,
    isolated_apps: Vec<&'a str>,
}

#[derive(Default)]
struct Usage<'a> {
    cpu: u64,
    mem: u64,
    count: u64,
    apps: std::collections::BTreeSet<&'a str>,
}

impl<'a> MachineUsage<'a> {
    pub(crate) fn of(snap: &'a ClusterSnapshot) -> MachineUsage<'a> {
        let mut by_machine: std::collections::HashMap<MachineId, Usage<'a>> =
            std::collections::HashMap::new();
        for s in &snap.sandboxes {
            if let Some(m) = s.machine
                && s.holds_cpu()
            {
                let q = s.reservation();
                let u = by_machine.entry(m).or_default();
                u.cpu = u.cpu.saturating_add(q.cpu_milli);
                u.mem = u.mem.saturating_add(q.memory_bytes);
                u.count += 1;
                u.apps.insert("@sandbox");
            }
        }
        for a in &snap.allocations {
            let u = by_machine.entry(a.machine).or_default();
            // The controller pool was subtracted from ordinary allocatable once.
            // Retain every IP and isolation claim even for a pooled attempt.
            if !crate::state::handlers::is_handler_run(&a.instance) {
                let q = snap.counting.of(Quantity {
                    cpu_milli: a.cpu_milli,
                    memory_bytes: a.memory_bytes,
                    ..Default::default()
                });
                u.cpu = u.cpu.saturating_add(q.cpu_milli);
                u.mem = u.mem.saturating_add(q.memory_bytes);
            }
            u.count += 1;
            u.apps.insert(a.instance.app.as_str());
        }
        for (i, machine, left) in snap.kept() {
            let u = by_machine.entry(machine).or_default();
            u.cpu = u.cpu.saturating_add(left.cpu_milli);
            u.mem = u.mem.saturating_add(left.memory_bytes);
            u.apps.insert(i.app.as_str());
        }
        MachineUsage {
            by_machine,
            isolated_apps: snap
                .apps
                .iter()
                .filter(|a| a.placement.isolation != Isolation::Shared)
                .map(|a| a.name.as_str())
                .collect(),
        }
    }
}

/// The eligible machine with the most free CPU that has room for `cpu`/`mem` under
/// `placement` (cells, selector, isolation, pod addresses); never one that has less than
/// nothing available (`ClusterSnapshot::overcommitted`). Limited to machines of one of
/// `archs` (`[]`: any), and with `alive_only` to those the leader knows alive (`ClusterSnapshot::placeable`).
pub(crate) fn best_machine_with(
    snap: &ClusterSnapshot,
    usage: &MachineUsage<'_>,
    app: &str,
    placement: &Placement,
    (cpu, mem): (u64, u64),
    archs: &[String],
    alive_only: bool,
) -> Option<MachineId> {
    let empty = Usage::default();
    let mut best: Option<(u64, MachineId)> = None;
    for m in snap.machines.iter().filter(|m| {
        if !snap.zones.allows(m, snap.controllers.contains(&m.id)) {
            return false;
        }
        if alive_only {
            snap.placeable(m)
        } else {
            m.eligible()
        }
    }) {
        if snap.overcommitted.contains_key(&m.id) {
            continue;
        }
        if !archs.is_empty()
            && !archs.contains(&crate::scheduler::model::machine_architecture(&m.info))
        {
            continue;
        }
        if let Some(cells) = &placement.cells {
            if !m.info.cell.as_ref().is_some_and(|c| cells.contains(c)) {
                continue;
            }
        }
        if let Some(sel) = &placement.selector {
            if !sel
                .labels
                .iter()
                .all(|(k, v)| crate::scheduler::label_matches(m, k, v))
            {
                continue;
            }
            if sel
                .architecture
                .as_ref()
                .is_some_and(|a| a != &m.info.architecture)
            {
                continue;
            }
        }
        let u = usage.by_machine.get(&m.id).unwrap_or(&empty);
        let (used_cpu, used_mem, count) = (u.cpu, u.mem, u.count);
        // G06: another app on the machine conflicts when either side is isolated.
        let conflict = u.apps.iter().any(|other| {
            *other != app
                && (placement.isolation != Isolation::Shared || usage.isolated_apps.contains(other))
        });
        if conflict || count >= block_capacity(&m.block) {
            continue;
        }
        // 1.1.0 (P6 rule 1, as `apply` checks it): capacity minus the system reservation
        // and, on a controller, the handler reservation.
        let allocatable = crate::state::machines::allocatable(
            &m.info,
            snap.controllers.contains(&m.id),
            &snap.handler_reserve,
        );
        let free_cpu = allocatable.cpu_milli.saturating_sub(used_cpu);
        let free_mem = allocatable.memory_bytes.saturating_sub(used_mem);
        if free_cpu < cpu || free_mem < mem {
            continue;
        }
        if best.is_none_or(|(c, _)| free_cpu > c) {
            best = Some((free_cpu, m.id));
        }
    }
    best.map(|(_, id)| id)
}

fn attempt_cmd(
    r: &ActiveRun,
    attempt: u32,
    state: JobRunState,
    machine: Option<MachineId>,
) -> Command {
    Command::RecordJobAttempt {
        app: r.app.clone(),
        job: r.job.clone(),
        run: r.run.clone(),
        attempt,
        state,
        machine,
        cron: r.cron.clone(),
    }
}

/// (1.1.0, COR-093) AttemptsNeverOverlap: the allocation of run `r`'s latest attempt is still
/// there. An attempt failed at its timeout keeps it as a stop intent until its machine
/// confirms the container removed; the run's next attempt starts only after that (`apply`
/// re-checks). Overlap is allowed between runs of a cron, never between attempts of one run.
fn attempt_still_held(snap: &ClusterSnapshot, r: &ActiveRun) -> bool {
    let instance = InstanceId::new(r.app.clone(), format!("{}.{}", r.job, r.run.0), r.attempt);
    snap.allocations.iter().any(|a| a.instance == instance)
}

/// Placement, retries and timeouts of active runs. One step per run per pass; the next
/// pass sees the committed result.
pub fn job_pass(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    let mut out = Vec::new();
    // 1.2.3: what each label group holds, plus the attempts this pass places.
    let mut quotas = snap.quotas.clone();
    for r in &snap.active_runs {
        // COR-217: a cron run's retries, timeout, resources and image are those it pinned.
        let Some(job) = run_job(snap, r) else {
            tracing::debug!(app = %r.app, job = %r.job, run = %r.run, "active run names no job spec");
            continue;
        };
        // Preempted attempts (COR-019) do not count against the retries.
        let max_attempts = job.retries.saturating_add(1).saturating_add(r.preempted);
        let machine_row = r
            .machine
            .map(|id| snap.machines.iter().find(|m| m.id == id));
        let machine_lost = machine_row.is_some_and(|m| m.is_none_or(|m| !m.reachable));
        let machine_removed = machine_row.is_some_and(|m| m.is_none());
        // The handler task issues each handler attempt a fresh key (SEC-302).
        let handler_run = r.spec.is_none() && crate::state::handlers::is_handler_run_id(&r.run.0);
        let responder = r.spec.as_ref().is_some_and(|s| s.infrastructure);
        let retry = |out: &mut Vec<Command>, quotas: &mut QuotaBook| {
            if r.attempt < max_attempts && !handler_run {
                if attempt_still_held(snap, r) {
                    return;
                }
                if let Some(m) = place_run(snap, quotas, r, job) {
                    out.push(attempt_cmd(r, r.attempt + 1, JobRunState::Pending, Some(m)));
                }
            } else if machine_lost && !machine_removed {
                if !matches!(r.state, JobRunState::Unknown | JobRunState::Failed) {
                    out.push(attempt_cmd(r, r.attempt, JobRunState::Unknown, r.machine));
                }
            } else if r.state != JobRunState::Failed {
                out.push(attempt_cmd(r, r.attempt, JobRunState::Failed, r.machine));
            }
        };
        match (r.state, r.machine) {
            (JobRunState::Succeeded, _) => {}
            // A preempted attempt (its machine drained or left, COR-019; a cancelled attempt
            // otherwise ends its run): the next attempt starts elsewhere, not counted
            // against the retries. A handler run's next attempt comes with a new key from
            // `StartHandlerRun` (the handler task), never from here.
            (JobRunState::Cancelled, _) if handler_run => {}
            (JobRunState::Cancelled, _) => {
                if let Some(m) = place_run(snap, &mut quotas, r, job) {
                    out.push(attempt_cmd(r, r.attempt + 1, JobRunState::Pending, Some(m)));
                }
            }
            // A recorded run without a placed attempt: place it, whichever leader recorded it.
            (JobRunState::Pending | JobRunState::Running | JobRunState::Unknown, None) => {
                if let Some(m) = place_run(snap, &mut quotas, r, job) {
                    out.push(attempt_cmd(
                        r,
                        r.attempt.max(1),
                        JobRunState::Pending,
                        Some(m),
                    ));
                }
            }
            // A failed attempt (non-zero exit, timeout, lost machine) with attempts left.
            (JobRunState::Failed, _) => retry(&mut out, &mut quotas),
            // A removed machine took its attempt with it: the next attempt, or the run fails.
            (JobRunState::Pending | JobRunState::Running | JobRunState::Unknown, Some(_))
                if machine_removed =>
            {
                out.push(attempt_cmd(r, r.attempt, JobRunState::Failed, r.machine));
            }
            // (1.1.0, P8) A handler run is at-least-once: its attempt on a machine
            // committed unreachable fails now, so the handler task starts the next attempt on
            // another controller after its backoff, with a fresh key. `apply` keeps the
            // orphaned attempt's allocation as a stop intent until that machine confirms the
            // container removed or is removed (`HandlerOrphanFenced`, `state::jobs`).
            // The attempt of an infrastructure job fails the same way: its key is revoked, and
            // [`orphan_pass`] lets the next one start.
            (JobRunState::Pending | JobRunState::Running | JobRunState::Unknown, Some(m))
                if machine_lost && (handler_run || responder) =>
            {
                out.push(attempt_cmd(r, r.attempt, JobRunState::Failed, Some(m)));
            }
            // FT-029: an attempt on a machine committed unreachable is `unknown`, keeps its
            // allocation and is not retried; neither its timeout nor a retry ends it. It
            // takes the outcome its machine reports, or ends with the machine's removal.
            (JobRunState::Pending | JobRunState::Running | JobRunState::Unknown, Some(m))
                if machine_lost =>
            {
                if r.state != JobRunState::Unknown {
                    out.push(attempt_cmd(r, r.attempt, JobRunState::Unknown, Some(m)));
                }
            }
            // Reachable (again): the timeout counts from the first running report.
            (JobRunState::Pending | JobRunState::Running | JobRunState::Unknown, Some(m)) => {
                let timeout = job
                    .timeout
                    .as_deref()
                    .and_then(|t| parse_duration(t).ok())
                    .map(|d| i64::try_from(d.as_millis()).unwrap_or(i64::MAX));
                if let (Some(limit), Some(started)) = (timeout, r.started_at) {
                    if now.saturating_sub(started) >= limit {
                        out.push(attempt_cmd(r, r.attempt, JobRunState::Failed, Some(m)));
                    }
                }
            }
        }
    }
    out
}

/// Proposes `commands` one by one; a rejected command is logged and the rest go on. A
/// proposal error (term ended, no quorum) ends the pass.
async fn propose_each(ctx: &LeaderContext, task: &str, commands: Vec<Command>) -> Result<()> {
    for cmd in commands {
        match ctx.propose(cmd).await? {
            Ok(_) => {}
            Err(e) => tracing::debug!(task, error = %e, "proposal rejected by apply"),
        }
    }
    Ok(())
}

/// Proposes `commands` in entries of at most [`MAX_BATCH`] commands (`apply` checks each on
/// its own); a rejected command is logged and the rest go on.
async fn propose_batched(ctx: &LeaderContext, task: &str, commands: Vec<Command>) -> Result<()> {
    let mut commands = commands.into_iter().peekable();
    while commands.peek().is_some() {
        let mut chunk: Vec<Command> = commands.by_ref().take(MAX_BATCH).collect();
        let command = if chunk.len() == 1 {
            chunk.remove(0)
        } else {
            Command::Batch { commands: chunk }
        };
        match ctx.propose(command).await? {
            Ok(Outcome::Batch { results }) => {
                for error in results.into_iter().filter_map(std::result::Result::err) {
                    tracing::debug!(task, %error, "proposal rejected by apply");
                }
            }
            Ok(_) => {}
            Err(e) => tracing::debug!(task, error = %e, "proposal rejected by apply"),
        }
    }
    Ok(())
}

/// Leader task running [`cron_pass`] every `cron_interval`.
pub struct CronTask;

#[async_trait]
impl LeaderTask for CronTask {
    fn name(&self) -> &'static str {
        "cron"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.cron_interval
    }
    /// Fire only the latest due occurrence. Never replay a missed run after a pause or leader change.
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let reader = ctx.state.clone();
        let snap = crate::probe::blocking(move || reader.cron_inputs())
            .await
            .map_err(Error::internal)??;
        let commands = cron_pass(&snap, now_ms());
        propose_each(ctx, "cron", commands).await
    }
}

/// How long a job attempt keeps running on a draining or leaving machine before its stop
/// intent: the default `drain_timeout` (a Job has no lifecycle of its own). The machine then
/// stops the container with the default `grace_period`, so the attempt ends once both have
/// passed (COR-019).
pub fn job_drain_timeout() -> Millis {
    parse_duration(&Lifecycle::default().drain_timeout)
        .ok()
        .and_then(|d| i64::try_from(d.as_millis()).ok())
        .unwrap_or(600_000)
}

/// COR-019: stop intents on the allocations of job attempts whose machine has been draining
/// or leaving for [`job_drain_timeout`] (`draining_since`: the committed time each machine
/// entered that state, or the drain's deadline minus [`job_drain_timeout`] when its drain has
/// one; [`JobTask`] fills it). Once the machine confirms the container removed,
/// `apply` records the attempt preempted and [`job_pass`] starts the next one elsewhere,
/// so a job that never ends never blocks a drain or a graceful leave.
pub fn drain_pass(
    snap: &ClusterSnapshot,
    now: Millis,
    draining_since: &BTreeMap<MachineId, Millis>,
    stopping: &std::collections::BTreeSet<JobRunId>,
) -> Vec<Command> {
    let limit = job_drain_timeout();
    let mut out = Vec::new();
    for r in &snap.active_runs {
        if stopping.contains(&r.run)
            || !matches!(r.state, JobRunState::Pending | JobRunState::Running)
        {
            continue;
        }
        let Some(m) = r.machine else { continue };
        let Some(since) = draining_since.get(&m) else {
            continue;
        };
        if now.saturating_sub(*since) < limit {
            continue;
        }
        let instance = InstanceId::new(r.app.clone(), format!("{}.{}", r.job, r.run.0), r.attempt);
        if let Some(a) = snap
            .allocations
            .iter()
            .find(|a| a.instance == instance && a.machine == m)
        {
            if a.state == AllocationState::Active {
                out.push(Command::Release {
                    instance: a.instance.clone(),
                    generation: a.generation,
                    confirmed: false,
                    allocated_at: None,
                });
            }
        }
    }
    out
}

/// How long a controller has to answer the ping before an infrastructure attempt is placed.
const PING_LIMIT: Duration = Duration::from_secs(1);

/// The controllers that do not answer a ping now. An infrastructure attempt is never taken
/// back on suspicion: a machine that is only slow or cut off may still start it, and two at
/// once could undo each other's work at the provider. So the leader asks before it places one,
/// instead of finding out one failure-detection period later that the controller was gone.
async fn silent_controllers(ctx: &LeaderContext, snap: &ClusterSnapshot) -> Vec<MachineId> {
    let pool = ctx.raft.peer_pool();
    let pings = snap
        .machines
        .iter()
        .filter(|m| m.id != ctx.me && snap.controllers.contains(&m.id) && snap.placeable(m))
        .map(|m| {
            let pool = pool.clone();
            async move {
                let ping = pool.request(
                    m.info.advertise,
                    hyper::Method::GET,
                    "/peer/v1/ping",
                    &[],
                    Default::default(),
                );
                let answered = tokio::time::timeout(PING_LIMIT, ping).await;
                (!matches!(answered, Ok(Ok(_)))).then_some(m.id)
            }
        });
    let silent = futures_util::future::join_all(pings).await;
    silent.into_iter().flatten().collect()
}

/// The pool needs a health and traffic check even when no worker event fires.
/// The same readiness check runs inside the transaction that appends the event.
pub struct NatTask;

#[async_trait]
impl LeaderTask for NatTask {
    fn name(&self) -> &'static str {
        "nat"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(30)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if let Some(data) = ctx.state.read(crate::state::event_jobs::nat_due)? {
            ctx.propose(crate::events::event(event_type::NAT_RECONCILE, data))
                .await??;
        }
        Ok(())
    }
}

/// Leader task running [`job_pass`] on committed work and every `cron_interval`.
#[derive(Default)]
pub struct JobTask;

#[async_trait]
impl LeaderTask for JobTask {
    async fn start_term(&mut self, ctx: &LeaderContext) -> Result<()> {
        ctx.propose(Command::FenceResponders).await??;
        Ok(())
    }
    fn name(&self) -> &'static str {
        "jobs"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.cron_interval
    }
    fn wake_on_commit(&self) -> Option<crate::state::DispatchWake> {
        Some(crate::state::DispatchWake::Jobs)
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let reader = ctx.state.clone();
        let (mut snap, stopping, mut vacating, drains, events) =
            crate::probe::blocking(move || {
                let (snap, stopping) = reader.job_inputs()?;
                let events = reader.read(|c| {
                    let mut decisions = BTreeMap::new();
                    for r in &snap.active_runs {
                        if let Some(p) = &r.spec
                            && p.family.is_some()
                            && (r.attempt == 0
                                || matches!(r.state, JobRunState::Failed | JobRunState::Cancelled))
                        {
                            decisions.insert(
                                r.run.clone(),
                                (
                                    r.attempt + 1,
                                    p.infrastructure,
                                    crate::state::event_jobs::decision(c, &r.run, now_ms())?,
                                ),
                            );
                        }
                    }
                    Ok(decisions)
                })?;
                Ok::<_, Error>((
                    snap,
                    stopping,
                    reader.vacating_since()?,
                    reader.running_drains()?,
                    events,
                ))
            })
            .await
            .map_err(Error::internal)??;
        use crate::state::event_jobs::Decision;
        if events
            .values()
            .any(|(_, infra, decision)| *infra && *decision == Decision::Place)
        {
            let silent = silent_controllers(ctx, &snap).await;
            snap.not_alive.extend(silent);
        }
        let stopping: std::collections::BTreeSet<_> = stopping.into_iter().collect();
        let now = now_ms();
        // A committed deadline overrides the timeout from the start of the drain.
        // Both survive leader changes, so no leader-local timer is needed.
        for drain in drains {
            if let Some(deadline) = drain.deadline {
                vacating.insert(drain.machine, deadline.saturating_sub(job_drain_timeout()));
            }
        }
        // Runs with a stop intent must never be placed or retried.
        let mut commands: Vec<Command> = job_pass(&snap, now)
            .into_iter()
            .filter(|c| match c {
                Command::RecordJobAttempt { run, .. } => !stopping.contains(run),
                _ => true,
            })
            .collect();
        // The same admission check runs again in apply, in the transaction that
        // consumes a key, chooses an owner and records the new attempt.
        let mut keys = None;
        let mut placements = BTreeMap::new();
        commands.retain(|cmd| {
            if let Command::RecordJobAttempt {
                run,
                state: JobRunState::Pending,
                machine: Some(machine),
                ..
            } = cmd
                && events.contains_key(run)
            {
                placements.insert(run.clone(), *machine);
                return false;
            }
            true
        });
        for (run, (attempt, infra, decision)) in events {
            if decision == Decision::Wait || stopping.contains(&run) {
                continue;
            }
            let machine = placements.remove(&run);
            let key = if decision == Decision::Place {
                if machine.is_none() {
                    continue;
                }
                if infra {
                    if keys.is_none() {
                        keys = Some(crate::handlers::KeyMaterial::load(ctx)?)
                    }
                    keys.as_ref()
                        .map(crate::handlers::KeyMaterial::issue)
                        .transpose()?
                } else {
                    None
                }
            } else {
                None
            };
            commands.push(Command::DispatchEventJob {
                run,
                attempt,
                machine,
                key,
            });
        }
        // EDGE-019: the stop intents of one pass (every run of a deleted app, say) commit
        // in one entry, so each machine sees them in one view and stops those containers
        // concurrently instead of one grace period after another.
        let mut releases = stop_pass(&snap, &stopping);
        releases.extend(release_pass(&snap));
        releases.extend(orphan_pass(&snap, &ctx.state, now)?);
        releases.extend(drain_pass(&snap, now, &vacating, &stopping));
        let (releases, other): (Vec<_>, Vec<_>) = releases
            .into_iter()
            .partition(|c| matches!(c, Command::Release { .. }));
        commands.extend(other);
        propose_each(ctx, "jobs", commands).await?;
        propose_batched(ctx, "jobs", releases).await
    }
}

/// Stop intents on job attempt allocations that no longer belong to the latest attempt of an
/// active run: an attempt left behind on a machine committed unreachable when the next
/// attempt was placed (its container may still run there). The machine removes the
/// container when it reports again, and its removal report deletes the row (rule "Release").
/// The latest attempt's allocation ends with the attempt (`apply` deletes it on a terminal
/// state). Explicit cancellations go through [`stop_pass`].
pub fn release_pass(snap: &ClusterSnapshot) -> Vec<Command> {
    let latest: BTreeMap<&str, u32> = snap
        .active_runs
        .iter()
        .map(|r| (r.run.0.as_str(), r.attempt))
        .collect();
    snap.allocations
        .iter()
        .filter(|a| a.state == AllocationState::Active)
        .filter_map(|a| {
            let (_, run) = a.instance.pod.split_once('.')?;
            let current = latest.get(run) == Some(&a.instance.ordinal);
            (!current).then(|| Command::Release {
                instance: a.instance.clone(),
                generation: a.generation,
                confirmed: false,
                allocated_at: None,
            })
        })
        .collect()
}

/// Ends the stop intents of infrastructure job attempts on machines committed unreachable, as
/// a stateless pod's allocation ends there. Such an attempt has ended and holds no key, but
/// while its allocation exists no attempt of its job is placed (`event_jobs::decision`): one
/// lost controller would hold every later run until it is removed. A controller that comes
/// back finds the attempt gone from its view and removes the container.
fn orphan_pass(
    snap: &ClusterSnapshot,
    state: &crate::state::StateReader,
    now: Millis,
) -> Result<Vec<Command>> {
    use crate::state::event_jobs;
    let lost = |id| snap.machines.iter().any(|m| m.id == id && !m.reachable);
    let mut releases = Vec::new();
    for a in snap.allocations.iter().filter(|a| {
        a.state == AllocationState::Stopping
            && event_jobs::is_responder(&a.instance)
            && lost(a.machine)
    }) {
        if state.read(|c| event_jobs::awaiting_nat_exit(c, &a.instance, now))? {
            continue;
        }
        releases.push(Command::Release {
            instance: a.instance.clone(),
            generation: a.generation,
            confirmed: true,
            allocated_at: Some(a.allocated_at),
        });
    }
    Ok(releases)
}

/// Stop cancelled jobs and retired app handlers. An allocated attempt keeps
/// its stop intent until the machine confirms that the container is gone.
pub fn stop_pass(
    snap: &ClusterSnapshot,
    stopping: &std::collections::BTreeSet<JobRunId>,
) -> Vec<Command> {
    let mut out = Vec::new();
    for r in snap
        .active_runs
        .iter()
        .filter(|r| stopping.contains(&r.run))
    {
        if r.state == JobRunState::Succeeded {
            continue;
        }
        if r.spec.is_some() {
            if !attempt_still_held(snap, r) {
                out.push(Command::CancelRun { run: r.run.clone() });
            } else {
                let i = InstanceId::new(r.app.clone(), format!("{}.{}", r.job, r.run.0), r.attempt);
                if snap
                    .allocations
                    .iter()
                    .any(|a| a.instance == i && a.state == AllocationState::Active)
                {
                    out.push(Command::CancelRun { run: r.run.clone() });
                }
            }
            continue;
        }
        let machine_row = r
            .machine
            .map(|id| snap.machines.iter().find(|m| m.id == id));
        // An app handler may have been removed between attempts. If the previous
        // attempt already ended, its terminal state cannot be changed.
        let ended = matches!(r.state, JobRunState::Failed | JobRunState::Cancelled);
        let cancel = if ended {
            attempt_cmd(r, r.attempt + 1, JobRunState::Cancelled, None)
        } else {
            attempt_cmd(r, r.attempt.max(1), JobRunState::Cancelled, r.machine)
        };
        if ended {
            out.push(cancel);
            continue;
        }
        if machine_row.is_some_and(|m| m.is_none()) {
            out.push(cancel);
            continue;
        }
        if machine_row.is_some_and(|m| m.is_some_and(|m| !m.reachable)) {
            // A lost controller cannot keep a removed handler alive. Apply
            // fences the orphan and revokes its key (HandlerOrphanFenced).
            out.push(cancel);
            continue;
        }
        let instance = InstanceId::new(r.app.clone(), format!("{}.{}", r.job, r.run.0), r.attempt);
        match snap.allocations.iter().find(|a| a.instance == instance) {
            Some(a) if a.state == AllocationState::Stopping => {}
            Some(a) => out.push(Command::Release {
                instance: a.instance.clone(),
                generation: a.generation,
                confirmed: false,
                allocated_at: None,
            }),
            None => out.push(cancel),
        }
    }
    out
}
