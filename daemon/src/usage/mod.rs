//! Owner: P10 (usage). Usage metering shared by the worker side (`machine/usage.rs`), apply
//! (`state/usage.rs`): UTC day arithmetic, the leader's report inbox and the leader's
//! [`UsageTask`] (plan
//! `cluster/usage.md`, change-map 2.7).
//!
//! Report protocol as built:
//!
//! 1. Every machine settles its meters every `usage_settle` (5 min) and when a pod's
//!    container is removed, into its local `usage.db` (cumulative rows per UTC day), and
//!    assigns the settle the next sequence number.
//! 2. It then (in a burst of such changes, once for several of them) posts every row changed
//!    since the last committed sequence, plus its meters, to [`REPORT_PATH`] on the voters in
//!    turn until the leader takes it. A voter that is not the leader answers `unavailable`. The
//!    leader keeps the newest report per machine in memory and answers with the sequence its
//!    state has committed for that machine; the machine forgets nothing until that answer
//!    covers it.
//! 3. Each tick the leader proposes one `RecordUsage` with every report it holds (chunked only
//!    when very large). A machine whose report could not be recorded, because another of its pods
//!    stopped in the meantime, is recorded as soon as its next report is in. Apply skips a
//!    report whose sequence is not above the committed one and keeps the larger value of every
//!    column, so a duplicate, retried, late or out-of-order report never counts twice, and a
//!    report lost with a deposed leader is sent again.
//! 4. The same entry meters volumes (from the replicated volume rows) and fills the reserved
//!    usage of machines that were removed for good, from their last committed meters up to the
//!    release of each allocation, then fences the machine's reports.
//!
//! (1.2.3) While a `UsageWebhook` is deployed, machines settle at every whole multiple of
//! `every` on their usage clock (the view's usage section carries it and `since`, where
//! metering for delivery starts), report through when they settled (`UsageReport::settled_ms`)
//! and keep day rows only for time from `since`; without one they settle every `usage_settle`
//! and keep no rows (the meters and the run totals of `CronRun.usage` still work). The leader
//! proposes `RecordUsage` then `SealUsage` just after each multiple of `every`
//! ([`UsageTask`]; [`seal`]: records and batches into the outbox) and delivers the outbox
//! ([`deliver`]).

pub mod deliver;
pub mod seal;

use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use chrono::{DateTime, NaiveDate};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::{Arc, Mutex, OnceLock, Weak};
use std::time::Duration;

/// The peer path a machine posts its usage reports to (`/peer/v1/usage` is metric sharing
/// between voters).
pub const REPORT_PATH: &str = "/peer/v1/usage-report";
/// One UTC day in ms.
pub const DAY_MS: i64 = 86_400_000;
/// At most this many rows go in one `RecordUsage` entry; more are split over several.
const ROWS_PER_ENTRY: usize = 4_000;

// ───────────────────────────── days ─────────────────────────────

/// `YYYY-MM-DD` (UTC) of a wall-clock time in ms.
pub fn day_of(ms: Millis) -> String {
    DateTime::from_timestamp_millis(ms.div_euclid(DAY_MS) * DAY_MS)
        .map(|d| d.date_naive().format("%Y-%m-%d").to_string())
        .unwrap_or_else(|| "1970-01-01".into())
}

/// A strict `YYYY-MM-DD` date.
pub fn parse_day(s: &str) -> Option<NaiveDate> {
    if s.len() != 10 {
        return None;
    }
    NaiveDate::parse_from_str(s, "%Y-%m-%d").ok()
}

/// Wall-clock ms at 00:00 UTC of `day`.
pub fn day_start(day: &str) -> Option<Millis> {
    parse_day(day)?
        .and_hms_opt(0, 0, 0)
        .map(|t| t.and_utc().timestamp_millis())
}

/// `[from, to)` cut at every 00:00 UTC: `(day, ms in that day)`, in order, empty days left out.
pub fn split_days(from: Millis, to: Millis) -> Vec<(String, u64)> {
    let mut out = Vec::new();
    let mut at = from;
    while at < to {
        let midnight = (at.div_euclid(DAY_MS) + 1) * DAY_MS;
        let end = midnight.min(to);
        out.push((day_of(at), (end - at) as u64));
        at = end;
    }
    out
}

// ───────────────────────────── the leader's inbox ─────────────────────────────

/// The newest report per machine one node took while it led.
type Inbox = BTreeMap<MachineId, UsageReport>;

/// One node's inbox, tied to that node's own state database handle: the key is the address
/// of the node's `StateReader` connection, and the `Weak` kept with it holds that allocation,
/// so the address cannot be reused by another node while the entry exists. Several nodes,
/// of one or of several clusters, may share a process (tests); machine IDs repeat across
/// clusters, so a machine ID alone never identifies an inbox.
struct NodeInbox {
    node: Weak<Mutex<rusqlite::Connection>>,
    reports: Inbox,
}

fn inboxes() -> &'static Mutex<HashMap<usize, NodeInbox>> {
    static INBOX: OnceLock<Mutex<HashMap<usize, NodeInbox>>> = OnceLock::new();
    INBOX.get_or_init(|| Mutex::new(HashMap::new()))
}

/// Runs `f` on the inbox of the node `state` belongs to (`None`: the inbox lock is poisoned).
/// Inboxes of nodes that are gone are dropped on the way.
fn with_inbox<R>(state: &crate::state::StateReader, f: impl FnOnce(&mut Inbox) -> R) -> Option<R> {
    let mut all = inboxes().lock().ok()?;
    all.retain(|_, n| n.node.strong_count() > 0);
    let key = Arc::as_ptr(&state.conn) as usize;
    let entry = all.entry(key).or_insert_with(|| NodeInbox {
        node: Arc::downgrade(&state.conn),
        reports: Inbox::new(),
    });
    Some(f(&mut entry.reports))
}

/// The answer to a usage report: the sequence the cluster has committed for the machine, and
/// the committed stops of its released allocations the machine has not reconciled yet.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct ReportAck {
    pub committed_seq: u64,
    #[serde(default)]
    pub stops: Vec<UsageStop>,
}

/// An allocation of the reporting machine that the cluster released: its reserved time ends at
/// `stop_ms` (leader wall clock), the commit that marked it stopped, whether or not the machine
/// confirmed it. The cluster takes no report of the machine until the report carries that
/// meter closed with `UsageMeter::stop == Some(stop_ms)`, so time the machine metered after
/// the committed stop (it saw the release late, was cut off, or restarted and settled across
/// its outage) is never committed, and time up to it is. Used usage stays what the machine
/// measured.
///
/// A machine that has no such meter (it never saw the placement, died before it opened or
/// persisted the meter, or lost its `usage.db`) charges the reserved time from `from_ms` (where
/// the cluster's committed charge of the meter ends: the placement when the machine never
/// reported it, else its last committed settle) up to `stop_ms`, with the attribution and
/// reservation given here, so every placement is charged once from its placement to its stop.
/// A meter the machine closed and the cluster committed gets no stop (`state::usage`).
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct UsageStop {
    pub id: String,
    pub stop_ms: Millis,
    #[serde(default)]
    pub from_ms: Option<Millis>,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub resource_id: String,
    #[serde(default)]
    pub labels: Labels,
    #[serde(default)]
    pub machine_labels: Labels,
    #[serde(default)]
    pub cpu_milli: u64,
    #[serde(default)]
    pub memory_bytes: u64,
    #[serde(default)]
    pub run: Option<String>,
}

/// Whether `report` carries every committed stop of `stops` (see [`UsageStop`]).
pub fn stops_reconciled(report: &UsageReport, stops: &[UsageStop]) -> bool {
    let closed: HashSet<(&str, Millis)> = report
        .meters
        .iter()
        .filter(|m| m.closed)
        .filter_map(|m| Some((m.id.as_str(), m.stop?)))
        .collect();
    stops
        .iter()
        .all(|s| closed.contains(&(s.id.as_str(), s.stop_ms)))
}

/// Voter side of [`REPORT_PATH`]: only the leader takes reports (any other voter answers
/// `unavailable`, and the machine tries the next voter). Keeps the newest report per machine.
pub fn accept_report(
    raft: &crate::raft::RaftHandle,
    state: &crate::state::StateReader,
    from: MachineId,
    report: UsageReport,
) -> Result<ReportAck> {
    if report.machine != from {
        return Err(crate::Error::forbidden(
            "a machine may only report its own usage",
        ));
    }
    if !raft.leader().is_some_and(|l| l.is_self) {
        return Err(crate::Error::unavailable("this voter is not the leader"));
    }
    let committed = state.usage_committed_seq(from)?;
    let stops = state.usage_stops(from)?;
    // A report that still counts time past a committed stop is not taken: the machine
    // reconciles its meters to the stops in this answer and reports again.
    if report.seq > committed && stops_reconciled(&report, &stops) {
        with_inbox(state, |mine| match mine.get(&from) {
            Some(held) if held.seq >= report.seq => {}
            _ => {
                mine.insert(from, report);
            }
        })
        .ok_or_else(|| crate::Error::internal("usage inbox poisoned"))?;
    }
    Ok(ReportAck {
        committed_seq: committed,
        stops,
    })
}

fn take_inbox(state: &crate::state::StateReader) -> Vec<UsageReport> {
    with_inbox(state, std::mem::take)
        .unwrap_or_default()
        .into_values()
        .collect()
}

fn put_back(state: &crate::state::StateReader, reports: Vec<UsageReport>) {
    with_inbox(state, |mine| {
        for r in reports {
            match mine.get(&r.machine) {
                Some(held) if held.seq >= r.seq => {}
                _ => {
                    mine.insert(r.machine, r);
                }
            }
        }
    });
}

// ───────────────────────────── the leader's task ─────────────────────────────

/// One `RecordUsage` with every report taken since the last pass (it also meters volumes and
/// fills removed machines) every `usage_settle`, or (1.2.3) while a `UsageWebhook` is
/// deployed, at every whole multiple of its `every` on the leader's clock plus
/// [`seal_grace_ms`], followed then by one `SealUsage` (`state::usage::seal`). The machines
/// settle at those multiples (`machine::usage`), so the seal finds the reports of that instant
/// in. A seal at another time (the first of a term, a late tick) distorts no window: an app's
/// or job's record ends where its machines' reports were settled, not at the seal.
#[derive(Default)]
pub struct UsageTask {
    next: Option<std::time::Instant>,
    /// (1.2.3) With a `UsageWebhook`: the leader wall-clock time of the next seal.
    next_seal: Option<Millis>,
    /// The machines whose report the last pass could not record, with the sequence they had
    /// committed: another pod had stopped in the meantime. Their next report is recorded as soon
    /// as it is in. Waiting a whole period for it would find the machine just as busy, and it
    /// keeps every ended meter until then.
    behind: BTreeMap<MachineId, u64>,
}

/// (1.2.3) How long after a boundary of `every` the leader seals: the smaller of 2 s and a fifth
/// of `every`.
pub fn seal_grace_ms(every_ms: i64) -> i64 {
    (every_ms / 5).clamp(0, 2_000)
}

/// (1.2.3) The first seal time after `now`: a whole multiple of `every_ms` plus its grace.
fn next_seal_after(now: Millis, every_ms: i64) -> Millis {
    let every = every_ms.max(1);
    let grace = seal_grace_ms(every);
    ((now - grace).div_euclid(every) + 1) * every + grace
}

#[async_trait::async_trait]
impl LeaderTask for UsageTask {
    fn name(&self) -> &'static str {
        "usage"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        // The period follows the deployed `UsageWebhook`: tick often and keep the deadline here.
        cfg.usage_settle
            .min(Duration::from_millis(500))
            .max(Duration::from_millis(10))
    }
    async fn start_term(&mut self, ctx: &LeaderContext) -> Result<()> {
        // Reports taken in an earlier term of this node are stale: every machine resends
        // whatever has not been committed.
        take_inbox(&ctx.state);
        self.next = None;
        self.next_seal = None;
        self.behind.clear();
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let webhook = ctx.state.usage_webhook()?;
        let Some(w) = webhook else {
            self.next_seal = None;
            let period = ctx.cfg.usage_settle;
            let now = std::time::Instant::now();
            match self.next {
                Some(at) if at > now && at <= now + period => return self.catch_up(ctx).await,
                _ => {}
            }
            self.next = Some(now + period);
            self.behind.clear();
            let before = committed(ctx).await?;
            record(ctx, take_inbox(&ctx.state)).await?;
            let state = ctx.state.clone();
            let stops = tokio::task::spawn_blocking(move || state.usage_machines_with_stops())
                .await
                .map_err(crate::Error::internal)??;
            let after = committed(ctx).await?;
            let seq = |of: &BTreeMap<MachineId, u64>, m| of.get(m).copied().unwrap_or(0);
            self.behind = stops
                .iter()
                .filter(|m| seq(&before, m) == seq(&after, m))
                .map(|m| (*m, seq(&after, m)))
                .collect();
            return Ok(());
        };
        self.behind.clear();
        // (1.2.3) At the boundaries of `every`, plus the grace; the first tick of a term (or of
        // a deploy) seals at once, and a new, shorter `every` takes effect at once. A wall clock
        // that stands still or steps back delays a seal by at most one period of the
        // monotonic clock (`next`, the time of the last seal plus `every` and the grace).
        let every = w.every_ms.max(1);
        let span = Duration::from_millis(u64::try_from(every + seal_grace_ms(every)).unwrap_or(0));
        let now = now_ms();
        let mono = std::time::Instant::now();
        match (self.next_seal, self.next) {
            (Some(at), Some(by))
                if at > now && at <= now + every + seal_grace_ms(every) && by > mono =>
            {
                return Ok(());
            }
            _ => {}
        }
        self.next_seal = Some(next_seal_after(now, every));
        self.next = Some(mono + span);
        record(ctx, take_inbox(&ctx.state)).await?;
        let batch_records = ctx.cfg.usage_batch_records.max(1);
        ctx.propose(Command::SealUsage { batch_records }).await??;
        Ok(())
    }
}

impl UsageTask {
    /// Records the reports that came in from the machines that are [`Self::behind`].
    async fn catch_up(&mut self, ctx: &LeaderContext) -> Result<()> {
        if self.behind.is_empty() {
            return Ok(());
        }
        let reports: Vec<UsageReport> = with_inbox(&ctx.state, |mine| {
            self.behind.keys().filter_map(|m| mine.remove(m)).collect()
        })
        .unwrap_or_default();
        if reports.is_empty() {
            return Ok(());
        }
        record(ctx, reports).await?;
        let now = committed(ctx).await?;
        self.behind
            .retain(|m, seq| now.get(m).copied().unwrap_or(0) == *seq);
        Ok(())
    }
}

/// The sequence committed for each machine.
async fn committed(ctx: &LeaderContext) -> Result<BTreeMap<MachineId, u64>> {
    let state = ctx.state.clone();
    let seqs = tokio::task::spawn_blocking(move || state.usage_report_seqs())
        .await
        .map_err(crate::Error::internal)??;
    Ok(seqs.into_iter().collect())
}

/// One `RecordUsage` with `reports`, when there is anything.
async fn record(ctx: &LeaderContext, mut reports: Vec<UsageReport>) -> Result<()> {
    let state = ctx.state.clone();
    let pending = tokio::task::spawn_blocking(move || state.usage_leader_work())
        .await
        .map_err(crate::Error::internal)??;
    let committed = committed(ctx).await?;
    reports.retain(|r| committed.get(&r.machine).is_none_or(|c| r.seq > *c));
    reports.sort_by_key(|r| r.machine);
    if !reports.is_empty() || pending {
        for chunk in chunks(reports) {
            let held = chunk.clone();
            match ctx.propose(Command::RecordUsage { reports: chunk }).await {
                Ok(Ok(_)) => {}
                Ok(Err(e)) => tracing::warn!(error = %e, "usage reports rejected"),
                Err(e) => {
                    put_back(&ctx.state, held);
                    return Err(e);
                }
            }
        }
    }
    Ok(())
}

/// Reports in entries of at most [`ROWS_PER_ENTRY`] rows (a report is never split).
fn chunks(reports: Vec<UsageReport>) -> Vec<Vec<UsageReport>> {
    let mut out: Vec<Vec<UsageReport>> = Vec::new();
    let mut rows = 0;
    for r in reports {
        let n = r.rows.len() + r.meters.len();
        if out.is_empty() || (rows + n > ROWS_PER_ENTRY && rows > 0) {
            out.push(Vec::new());
            rows = 0;
        }
        rows += n;
        if let Some(last) = out.last_mut() {
            last.push(r);
        }
    }
    if out.is_empty() {
        out.push(Vec::new());
    }
    out
}
