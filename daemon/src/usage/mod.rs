//! Owner: P10 (usage). Usage metering shared by the worker side (`machine/usage.rs`), apply
//! (`state/usage.rs`) and the API (`api/v2/usage.rs`): UTC day arithmetic, the query and
//! price types, the leader's report inbox and the leader's [`UsageTask`] (plan
//! `cluster/usage.md`, change-map 2.7).
//!
//! Report protocol as built:
//!
//! 1. Every machine settles its meters every `usage_settle` (5 min) and when a pod's
//!    container is removed, into its local `usage.db` (cumulative rows per UTC day), and
//!    assigns the settle the next sequence number.
//! 2. It then posts every row changed since the last committed sequence, plus its meters, to
//!    [`REPORT_PATH`] on the voters in turn until the leader takes it. A voter that is not the
//!    leader answers `unavailable`. The leader keeps the newest report per machine in memory
//!    and answers with the sequence its state has committed for that machine; the machine
//!    forgets nothing until that answer covers it.
//! 3. Each tick the leader proposes one `RecordUsage` with every report it holds (chunked only
//!    when very large). Apply skips a report whose sequence is not above the committed one and
//!    keeps the larger value of every column, so a duplicate, retried, late or out-of-order
//!    report never counts twice, and a report lost with a deposed leader is sent again.
//! 4. The same entry meters volumes (from the replicated volume rows) and fills the reserved
//!    usage of machines that were removed for good, from their last committed meters up to the
//!    release of each allocation, then fences the machine's reports.

use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use chrono::{DateTime, NaiveDate};
use std::collections::{BTreeMap, HashMap};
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

// ───────────────────────────── queries ─────────────────────────────

/// One `group_by` key (v2.md §11.12).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum GroupKey {
    Kind,
    AppId,
    Cron,
    Volume,
    MachineId,
    InstanceType,
    Label(String),
    MachineLabel(String),
}

impl GroupKey {
    pub fn parse(s: &str) -> Option<GroupKey> {
        let label_key = |k: &str| {
            let ok = !k.is_empty()
                && k.len() <= 63
                && k.bytes().all(|b| {
                    b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'.' | b'_' | b'-')
                })
                && k.as_bytes()[0].is_ascii_alphanumeric()
                && k.as_bytes()[k.len() - 1].is_ascii_alphanumeric();
            ok.then(|| k.to_string())
        };
        Some(match s {
            "kind" => GroupKey::Kind,
            "app_id" => GroupKey::AppId,
            "job_id" => GroupKey::Cron,
            "volume" => GroupKey::Volume,
            "machine_id" => GroupKey::MachineId,
            "instance_type" => GroupKey::InstanceType,
            _ => {
                if let Some(k) = s.strip_prefix("label:") {
                    GroupKey::Label(label_key(k)?)
                } else if let Some(k) = s.strip_prefix("machine_label:") {
                    GroupKey::MachineLabel(label_key(k)?)
                } else {
                    return None;
                }
            }
        })
    }

    /// The name in a result's `group`.
    pub fn name(&self) -> String {
        match self {
            GroupKey::Kind => "kind".into(),
            GroupKey::AppId => "app_id".into(),
            GroupKey::Cron => "job_id".into(),
            GroupKey::Volume => "volume".into(),
            GroupKey::MachineId => "machine_id".into(),
            GroupKey::InstanceType => "instance_type".into(),
            GroupKey::Label(k) => format!("label:{k}"),
            GroupKey::MachineLabel(k) => format!("machine_label:{k}"),
        }
    }
}

/// A validated `usage.query` / `usage.costs` request.
#[derive(Clone, Debug)]
pub struct UsageQuery {
    pub start: String,
    pub end: String,
    pub group_by: Vec<GroupKey>,
    /// Workload label filter: every pair must match.
    pub labels: Vec<(String, String)>,
    pub daily: bool,
    /// Today (UTC): a range or day that includes it is not `complete`.
    pub today: String,
}

/// Summed quantities of one result row.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Quantities {
    pub pod_ms: u128,
    pub cpu_reserved_core_ms: u128,
    pub cpu_used_core_ms: u128,
    pub cpu_burst_core_ms: u128,
    pub memory_reserved_mib_ms: u128,
    pub memory_used_mib_ms: u128,
    pub memory_burst_mib_ms: u128,
    pub disk_mib_ms: u128,
}

impl Quantities {
    pub fn add(&mut self, o: &Quantities) {
        self.pod_ms += o.pod_ms;
        self.cpu_reserved_core_ms += o.cpu_reserved_core_ms;
        self.cpu_used_core_ms += o.cpu_used_core_ms;
        self.cpu_burst_core_ms += o.cpu_burst_core_ms;
        self.memory_reserved_mib_ms += o.memory_reserved_mib_ms;
        self.memory_used_mib_ms += o.memory_used_mib_ms;
        self.memory_burst_mib_ms += o.memory_burst_mib_ms;
        self.disk_mib_ms += o.disk_mib_ms;
    }

    pub fn wire(
        &self,
        day: Option<String>,
        group: BTreeMap<String, Option<String>>,
        complete: bool,
    ) -> crate::v2::wire::UsageRow {
        let c = |v: u128| u64::try_from(v).unwrap_or(u64::MAX);
        crate::v2::wire::UsageRow {
            day,
            group,
            pod_ms: c(self.pod_ms),
            cpu_reserved_core_ms: c(self.cpu_reserved_core_ms),
            cpu_used_core_ms: c(self.cpu_used_core_ms),
            cpu_burst_core_ms: c(self.cpu_burst_core_ms),
            memory_reserved_mib_ms: c(self.memory_reserved_mib_ms),
            memory_used_mib_ms: c(self.memory_used_mib_ms),
            memory_burst_mib_ms: c(self.memory_burst_mib_ms),
            disk_mib_ms: c(self.disk_mib_ms),
            complete,
        }
    }
}

/// One rule of a parsed price sheet.
#[derive(Clone, Debug)]
pub struct PriceRule {
    pub match_labels: Labels,
    pub cpu_core_hour: crate::v2::decimal::Price,
    pub memory_gib_hour: crate::v2::decimal::Price,
    pub disk_gib_month: crate::v2::decimal::Price,
}

/// A price sheet ready for pricing (from its normalized declaration).
#[derive(Clone, Debug)]
pub struct Prices {
    pub currency: String,
    pub basis: crate::v2::wire::PriceBasis,
    pub rules: Vec<PriceRule>,
}

impl Prices {
    /// From a normalized `PriceSheet` declaration (`normalize::prices`).
    pub fn from_declared(v: &serde_json::Value) -> Result<Prices> {
        let sheet: crate::v2::wire::PriceSheet = crate::v2::wire::from_value(v)?;
        let mut rules = Vec::with_capacity(sheet.rules.len());
        for r in &sheet.rules {
            rules.push(PriceRule {
                match_labels: r.match_labels.clone().unwrap_or_default(),
                cpu_core_hour: crate::v2::decimal::Price::parse(&r.cpu_core_hour)?,
                memory_gib_hour: crate::v2::decimal::Price::parse(&r.memory_gib_hour)?,
                disk_gib_month: crate::v2::decimal::Price::parse(&r.disk_gib_month)?,
            });
        }
        Ok(Prices {
            currency: sheet.currency,
            basis: sheet.basis,
            rules,
        })
    }

    /// The first rule whose `match` labels are all present on the machine; the last rule is
    /// the default, so every row has one.
    pub fn rule_for(&self, machine_labels: &Labels) -> Option<&PriceRule> {
        self.rules.iter().find(|r| {
            r.match_labels
                .iter()
                .all(|(k, v)| machine_labels.get(k) == Some(v))
        })
    }
}

/// One result row of a query, with its exact cost when priced.
#[derive(Clone, Debug)]
pub struct Grouped {
    pub day: Option<String>,
    pub group: BTreeMap<String, Option<String>>,
    pub sums: Quantities,
    pub cost: [crate::v2::decimal::Money; 3],
    pub complete: bool,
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
    stops.iter().all(|s| {
        report
            .meters
            .iter()
            .any(|m| m.id == s.id && m.closed && m.stop == Some(s.stop_ms))
    })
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

/// Each `usage_settle`: one `RecordUsage` with every report taken since the last tick (it
/// also meters volumes and fills removed machines), and `TrimUsage` once rows are older than
/// the retention (`usage_retention_days`, cluster setting over node configuration).
#[derive(Default)]
pub struct UsageTask;

#[async_trait::async_trait]
impl LeaderTask for UsageTask {
    fn name(&self) -> &'static str {
        "usage"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.usage_settle
    }
    async fn start_term(&mut self, ctx: &LeaderContext) -> Result<()> {
        // Reports taken in an earlier term of this node are stale: every machine resends
        // whatever has not been committed.
        take_inbox(&ctx.state);
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let mut reports = take_inbox(&ctx.state);
        let state = ctx.state.clone();
        let cfg = ctx.cfg.clone();
        let now = now_ms();
        let (committed, pending, oldest, retention) = tokio::task::spawn_blocking(move || {
            let mut committed = BTreeMap::new();
            for m in state.usage_report_seqs()? {
                committed.insert(m.0, m.1);
            }
            let pending = state.usage_leader_work()?;
            let oldest = state.usage_oldest_day()?;
            let retention = state.usage_retention_days(cfg.usage_retention_days)?;
            Ok::<_, crate::Error>((committed, pending, oldest, retention))
        })
        .await
        .map_err(crate::Error::internal)??;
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
        let cutoff = day_of(now - i64::from(retention) * DAY_MS);
        if oldest.is_some_and(|d| d < cutoff) {
            match ctx
                .propose(Command::TrimUsage { before_day: cutoff })
                .await?
            {
                Ok(_) => {}
                Err(e) => tracing::warn!(error = %e, "usage trim rejected"),
            }
        }
        Ok(())
    }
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
