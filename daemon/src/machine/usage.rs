//! Owner: P10 (usage). The machine side of usage metering (plan `cluster/usage.md`): every
//! machine meters what it holds into its own `usage.db` and reports it (protocol in
//! [`crate::usage`]).
//!
//! What is metered, per allocation listed in this machine's view (app pods and handler runs
//! as kind `app`, cron runs as kind `cron`, attribution from the view's [`VIEW_KEY`]
//! section), from the commit that places it (the view's `placed`, leader clock) until the
//! commit that marks it stopped (its release, or the terminal state of a job attempt): the
//! meter closes when the allocation leaves the view and is then reconciled to that commit,
//! which the leader answers the report with (committed stops, below):
//!
//! - reserved CPU and memory: the allocation's reservation x elapsed time (exact ms; kept in
//!   milli-core-ms and KiB-ms locally, so no time is rounded away between settles);
//! - used CPU: the container's cgroup CPU time counter when the runtime has one
//!   (`ContainerRuntime::usage_counters`), else its sampled CPU rate integrated over time;
//! - used memory: sampled every 15 s and integrated (approximate);
//! - burst: per settle interval, usage above the reservation, at most what the pod's limits
//!   allow (a starting pod has no CPU limit yet);
//! - (1.2.3) network bytes (`ingress_bytes`, `egress_bytes`, `private_bytes`): the pod
//!   address's counters in the `inet nca_meter` table ([`super::netmeter`]), read once right
//!   before every settle; the growth since the last read is added to the pod's meter and to
//!   its day row of the settle's day (bytes are not spread over the interval). See "Network
//!   bytes" below.
//!
//! (1.2.3) The machine's own allocatable capacity is not metered here: apply meters it up to
//! every seal (`state::usage::meter_machines`), so a machine's record is exactly its capacity
//! times its window.
//! Elapsed time is the monotonic clock within one run of the daemon; days are wall-clock UTC
//! (plus `usage_clock_offset_ms`). A settle that crosses 00:00 UTC is split at the boundary.
//! Labels are read from the view: a label change settles the meter and starts a new row.
//!
//! Durability: meters and cumulative day rows are written to `usage.db` at every settle. After
//! a daemon restart or a reboot, a meter whose allocation is still listed is settled across
//! the outage (the reservation was held); one whose allocation disappeared meanwhile is
//! closed where it was last settled. Rows stay until the cluster has committed them. A meter is
//! written to `usage.db` when it opens.
//!
//! Committed stops (FT-307): every release of an allocation is a stop (leader clock) the
//! leader answers a report with; it takes no report until the meter is closed at it. Reserved
//! time counted past the stop is taken back (the view reaches this machine after the commit, a
//! restart settles across the outage, a cut-off machine kept counting) and time up to it not
//! counted yet is added; used usage stays as measured. A stop for a meter this machine never
//! had (it died before it saw the placement) is charged from the placement the stop carries up
//! to the stop.
//!
//! Network bytes: a pod meter keeps its pod address and the counter values it last charged
//! (`MeterRow::net`), written to `usage.db` in the same transaction as the day rows they were
//! added to. A daemon restart keeps the kernel's counters, so the next read charges exactly
//! what grew since the last settle: nothing twice and nothing lost. A counter found below what
//! was charged (the table was rebuilt, as after a reboot) starts over from zero; the bytes
//! between the last settle and the loss are lost. When a meter closes, the counters are read
//! once more, its last bytes charged, and its address forgotten (`netmeter::forget`); a meter
//! opened for a new pod forgets its address too before charging anything, so a pod never
//! inherits the bytes of an earlier pod with the same address. Used usage is never taken back
//! at a committed stop, and neither are bytes.

use super::MachineContext;
use super::netmeter::NetCounters;
use super::reconciler::AllocKey;
use crate::types::*;
use crate::usage::{REPORT_PATH, ReportAck, UsageStop, day_of, split_days};
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::net::Ipv4Addr;
use std::time::{Duration, Instant};

/// A report carries every meter that ended since the last one the cluster committed. In a burst
/// of pods that come and go, reports take one part in this many of the time, however many
/// meters that is; a change that comes alone is reported at once.
const REPORT_SHARE: u32 = 20;
/// The longest a change waits for its report, also when no voter answers.
const REPORT_REST_MAX: Duration = Duration::from_secs(30);

/// The view section with each pod's attribution (`state::usage::attribution`).
pub const VIEW_KEY: &str = "usage";
/// Memory (and, without counters, CPU rate) sampling period.
const SAMPLE: Duration = Duration::from_secs(15);
const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS meter (id TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS day_row (day TEXT NOT NULL, kind TEXT NOT NULL, resource_id TEXT NOT NULL,
                         labels TEXT NOT NULL, machine_labels TEXT NOT NULL, q TEXT NOT NULL,
                         seq INTEGER NOT NULL, PRIMARY KEY (day, kind, resource_id, labels, machine_labels));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
";

/// The voter side's view section: how each pod in `allocations` is attributed (`pods`) and,
/// (1.2.3) while a `UsageWebhook` is deployed, its settle period `every` and `since`, where
/// metering for delivery starts (cluster clock).
pub(crate) fn view_section(
    state: &crate::state::StateReader,
    allocations: &[ViewAllocation],
    extra: &mut BTreeMap<String, serde_json::Value>,
) -> Result<()> {
    let webhook = state.usage_webhook()?;
    if allocations.is_empty() && webhook.is_none() {
        return Ok(());
    }
    let pods: Vec<(InstanceId, u64, LogIndex)> = allocations
        .iter()
        .map(|a| {
            (
                a.record.instance.clone(),
                a.record.generation,
                a.record.allocated_at,
            )
        })
        .collect();
    let mut section = serde_json::Map::new();
    section.insert("pods".into(), state.usage_attribution(&pods)?);
    if let Some(w) = webhook {
        section.insert("every".into(), w.every_ms.into());
        section.insert("since".into(), w.since.into());
    }
    extra.insert(VIEW_KEY.into(), serde_json::Value::Object(section));
    Ok(())
}

/// The view's usage section ([`view_section`]).
#[derive(Clone, Debug, Default, Deserialize)]
struct Section {
    #[serde(default)]
    pods: HashMap<String, Attribution>,
    #[serde(default)]
    every: Option<u64>,
    #[serde(default)]
    since: Option<Millis>,
}

#[derive(Clone, Debug, Deserialize)]
struct Attribution {
    kind: String,
    resource_id: String,
    #[serde(default)]
    labels: Labels,
    /// Generation -> when its allocation was placed (leader wall clock, ms).
    #[serde(default)]
    placed: BTreeMap<String, Millis>,
}

/// How far back a new meter may start, to its placement (the view reaches this machine a
/// moment after the placement commits). Bounded so a skewed clock cannot charge much.
const MAX_BACKDATE_MS: i64 = 60_000;

// ───────────────────────────── meters ─────────────────────────────

/// Quantities in fine units: ms, milli-core-ms, KiB-ms.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
struct Fine {
    pod_ms: u64,
    cpu_reserved: u64,
    cpu_used: u64,
    cpu_burst: u64,
    memory_reserved: u64,
    memory_used: u64,
    memory_burst: u64,
    /// (1.2.3) Bytes, from the pod address's counters ([`Recorder::net_pass`]).
    ingress: u64,
    egress: u64,
    private: u64,
}

impl Fine {
    fn add(&mut self, o: &Fine) {
        self.pod_ms = self.pod_ms.saturating_add(o.pod_ms);
        self.cpu_reserved = self.cpu_reserved.saturating_add(o.cpu_reserved);
        self.cpu_used = self.cpu_used.saturating_add(o.cpu_used);
        self.cpu_burst = self.cpu_burst.saturating_add(o.cpu_burst);
        self.memory_reserved = self.memory_reserved.saturating_add(o.memory_reserved);
        self.memory_used = self.memory_used.saturating_add(o.memory_used);
        self.memory_burst = self.memory_burst.saturating_add(o.memory_burst);
        self.ingress = self.ingress.saturating_add(o.ingress);
        self.egress = self.egress.saturating_add(o.egress);
        self.private = self.private.saturating_add(o.private);
    }

    /// The share `part / whole` of every quantity.
    fn share(&self, part: u64, whole: u64) -> Fine {
        let s = |v: u64| (u128::from(v) * u128::from(part) / u128::from(whole.max(1))) as u64;
        Fine {
            pod_ms: s(self.pod_ms),
            cpu_reserved: s(self.cpu_reserved),
            cpu_used: s(self.cpu_used),
            cpu_burst: s(self.cpu_burst),
            memory_reserved: s(self.memory_reserved),
            memory_used: s(self.memory_used),
            memory_burst: s(self.memory_burst),
            ingress: s(self.ingress),
            egress: s(self.egress),
            private: s(self.private),
        }
    }

    fn minus(&self, o: &Fine) -> Fine {
        Fine {
            pod_ms: self.pod_ms.saturating_sub(o.pod_ms),
            cpu_reserved: self.cpu_reserved.saturating_sub(o.cpu_reserved),
            cpu_used: self.cpu_used.saturating_sub(o.cpu_used),
            cpu_burst: self.cpu_burst.saturating_sub(o.cpu_burst),
            memory_reserved: self.memory_reserved.saturating_sub(o.memory_reserved),
            memory_used: self.memory_used.saturating_sub(o.memory_used),
            memory_burst: self.memory_burst.saturating_sub(o.memory_burst),
            ingress: self.ingress.saturating_sub(o.ingress),
            egress: self.egress.saturating_sub(o.egress),
            private: self.private.saturating_sub(o.private),
        }
    }

    /// In report units: core-ms and MiB-ms (rounded down once, on the cumulative value).
    fn row(&self) -> UsageRow {
        UsageRow {
            pod_ms: self.pod_ms,
            cpu_reserved_core_ms: self.cpu_reserved / 1000,
            cpu_used_core_ms: self.cpu_used / 1000,
            cpu_burst_core_ms: self.cpu_burst / 1000,
            memory_reserved_mib_ms: self.memory_reserved / 1024,
            memory_used_mib_ms: self.memory_used / 1024,
            memory_burst_mib_ms: self.memory_burst / 1024,
            ingress_bytes: self.ingress,
            egress_bytes: self.egress,
            private_bytes: self.private,
            ..UsageRow::default()
        }
    }
}

/// What `usage.db` keeps of a meter.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
struct MeterRow {
    id: String,
    kind: String,
    resource_id: String,
    labels: Labels,
    machine_labels: Labels,
    cpu_milli: u64,
    memory_bytes: u64,
    run: Option<String>,
    settled_ms: Millis,
    closed: bool,
    /// The settle that closed it; reported until the cluster committed that settle.
    closed_seq: Option<u64>,
    totals: Fine,
    /// The committed stop (leader clock) the meter was reconciled to ([`UsageStop`]).
    #[serde(default)]
    stop: Option<Millis>,
    /// (1.2.3) The pod address whose network counters are this meter's (`None`: the machine
    /// meter, or a meter made from a committed stop).
    #[serde(default)]
    ip: Option<Ipv4Addr>,
    /// (1.2.3) The counter values of `ip` already charged to this meter.
    #[serde(default)]
    net: NetSeen,
    /// A sandbox service continues across daemon updates. Persist its
    /// cgroup counter in the transaction that accounts for the growth.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    sandbox: Option<SandboxCursor>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
struct SandboxCursor {
    incarnation: u64,
    cpu_us: u64,
}

/// (1.2.3) Values of one pod address's three byte counters.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
struct NetSeen {
    ingress: u64,
    egress: u64,
    private: u64,
}

impl NetSeen {
    fn of(c: &NetCounters) -> NetSeen {
        NetSeen {
            ingress: c.ingress_bytes,
            egress: c.egress_bytes,
            private: c.private_bytes,
        }
    }

    /// What grew from `self` (charged) to `now` (read): a counter below what was charged
    /// started over from zero (its table was rebuilt), so all of it is new.
    fn growth(&self, now: &NetSeen) -> NetSeen {
        let g = |was: u64, is: u64| if is >= was { is - was } else { is };
        NetSeen {
            ingress: g(self.ingress, now.ingress),
            egress: g(self.egress, now.egress),
            private: g(self.private, now.private),
        }
    }

    fn is_zero(&self) -> bool {
        *self == NetSeen::default()
    }
}

/// A meter in memory: its row and what this run of the daemon sampled since the last settle.
struct Meter {
    row: MeterRow,
    /// Closed, and `usage.db` holds the row as it is.
    stored: bool,
    /// The most CPU its pod may use; 0 = no limit, or not known yet in this run.
    cpu_limit_milli: u64,
    /// The instant that corresponds to `settled_ms` in this run of the daemon.
    last: Option<Instant>,
    /// Matched to a listed allocation in this run of the daemon.
    seen: bool,
    /// Opened in this run of the daemon (its container's CPU counter is all its own).
    fresh: bool,
    sample_at: Option<Instant>,
    cpu_counter: Option<u64>,
    cpu_rate_milli: u64,
    memory_bytes: u64,
    /// Since the last settle: milli-core-ms and KiB-ms used.
    cpu_used: u128,
    memory_used: u128,
    /// (1.2.3) The last settled interval `[from, to)` and what it held, in case metering for
    /// delivery turns out to have started inside it ([`Recorder::on_metering`]).
    last_part: Option<(Millis, Millis, Fine)>,
}

impl Meter {
    fn new(row: MeterRow, last: Option<Instant>, fresh: bool) -> Meter {
        let cpu_counter = row.sandbox.as_ref().map(|s| s.cpu_us);
        Meter {
            row,
            stored: false,
            cpu_limit_milli: 0,
            last,
            seen: fresh,
            fresh,
            sample_at: last,
            cpu_counter,
            cpu_rate_milli: 0,
            memory_bytes: 0,
            cpu_used: 0,
            memory_used: 0,
            last_part: None,
        }
    }

    fn is_pod(&self) -> bool {
        self.row.kind != "machine"
    }

    /// Integrates the last sampled rate and memory up to `at`.
    fn integrate(&mut self, at: Instant, counters: bool) {
        let Some(from) = self.sample_at else {
            self.sample_at = Some(at);
            return;
        };
        let dt = at.saturating_duration_since(from).as_millis();
        if !counters {
            self.cpu_used += u128::from(self.cpu_rate_milli) * dt;
        }
        self.memory_used += u128::from(self.memory_bytes) * dt / 1024;
        self.sample_at = Some(at);
    }
}

/// The recorder: meters, cumulative day rows and the report state, backed by `usage.db`.
struct Recorder {
    conn: Connection,
    me: MachineId,
    clock_offset: i64,
    meters: BTreeMap<String, Meter>,
    /// Day rows changed since they were last written: key -> (quantities, seq).
    rows: BTreeMap<(String, String, String, String, String), (Fine, u64)>,
    dirty_rows: Vec<(String, String, String, String, String)>,
    seq: u64,
    acked: u64,
    /// `usage.db` holds the day rows up to this settle.
    stored_seq: u64,
    view_seen: bool,
    /// Whether the runtime has cgroup counters (learned at the first sample).
    counters: bool,
    /// Shared volumes without a size this machine measures (view `provisioned_volumes`,
    /// `ViewVolume::measure`): volume id -> (bytes, measured at, the settle it belongs to).
    /// Reported until the cluster committed that settle.
    volumes: BTreeMap<String, (u64, Millis, u64)>,
    /// (1.2.3) Where metering for delivery starts (cluster clock), from the view: day rows are
    /// kept only for time from here, and none without a `UsageWebhook`.
    since: Option<Millis>,
    /// (1.2.3) The settle period of the deployed `UsageWebhook`.
    every: Option<Duration>,
    /// (1.2.3) Meters closed since the last [`Self::net_pass`]: their last bytes are still to
    /// charge and their address to forget (kept here: a meter may be acknowledged and dropped
    /// before a pass reads the counters).
    net_closed: BTreeMap<String, Ipv4Addr>,
    /// (1.2.3) Addresses of meters opened for new pods since the last [`Self::net_pass`]:
    /// forgotten before anything is charged to them, so a new pod starts at zero.
    net_opened: BTreeSet<Ipv4Addr>,
    /// (1.2.3) The usage clock at the last [`Self::settle_all`]: every open meter is counted up
    /// to it in the totals and rows a report carries (`UsageReport::settled_ms`).
    settled_at: Millis,
}

fn key_labels(l: &Labels) -> String {
    serde_json::to_string(l).unwrap_or_else(|_| "{}".into())
}

impl Recorder {
    fn open(ctx: &MachineContext) -> Result<Recorder> {
        std::fs::create_dir_all(&ctx.cfg.data_dir).map_err(Error::internal)?;
        let conn = crate::local::open_database(&ctx.cfg.data_dir.join("usage.db"))?;
        conn.execute_batch(SCHEMA)?;
        let meta = |k: &str| -> Result<u64> {
            Ok(conn
                .query_row("SELECT value FROM meta WHERE key = ?1", [k], |r| {
                    r.get::<_, i64>(0)
                })
                .optional()?
                .map_or(0, |v| u64::try_from(v).unwrap_or(0)))
        };
        let seq = meta("seq")?;
        let acked = meta("acked")?;
        let since: Option<Millis> = conn
            .query_row("SELECT value FROM meta WHERE key = 'since'", [], |r| {
                r.get(0)
            })
            .optional()?;
        let mut meters = BTreeMap::new();
        {
            let mut st = conn.prepare("SELECT body FROM meter")?;
            let bodies = st.query_map([], |r| r.get::<_, String>(0))?;
            for body in bodies {
                let row: MeterRow = serde_json::from_str(&body?).map_err(Error::internal)?;
                meters.insert(row.id.clone(), Meter::new(row, None, false));
            }
        }
        let mut rows = BTreeMap::new();
        {
            let mut st = conn.prepare(
                "SELECT day, kind, resource_id, labels, machine_labels, q, seq FROM day_row",
            )?;
            let it = st.query_map([], |r| {
                Ok((
                    (
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, String>(3)?,
                        r.get::<_, String>(4)?,
                    ),
                    r.get::<_, String>(5)?,
                    r.get::<_, i64>(6)?,
                ))
            })?;
            for row in it {
                let (key, q, seq) = row?;
                let q: Fine = serde_json::from_str(&q).map_err(Error::internal)?;
                rows.insert(key, (q, u64::try_from(seq).unwrap_or(0)));
            }
        }
        Ok(Recorder {
            conn,
            me: ctx.me,
            clock_offset: ctx.cfg.usage_clock_offset_ms,
            meters,
            rows,
            dirty_rows: Vec::new(),
            seq,
            acked,
            stored_seq: seq,
            view_seen: false,
            counters: true,
            volumes: BTreeMap::new(),
            since,
            every: None,
            net_closed: BTreeMap::new(),
            net_opened: BTreeSet::new(),
            settled_at: now_ms() + ctx.cfg.usage_clock_offset_ms,
        })
    }

    /// (1.2.3) The view's `UsageWebhook` metering: a new `since` (a deploy, a redeploy after a
    /// removal, a restore) or none (removed) drops the day rows kept so far; they belong to
    /// metering that is over. The view reaches this machine a moment after the deploy commits:
    /// the part after `since` of each meter's last settle, taken in that moment, is charged to
    /// the new rows (time before that settle is not, so at most one settle is backfilled).
    fn on_metering(&mut self, since: Option<Millis>, every: Option<u64>) {
        self.every = every.map(Duration::from_millis);
        if since == self.since {
            return;
        }
        self.since = since;
        self.rows.clear();
        self.dirty_rows.clear();
        let write = || -> Result<()> {
            let tx = self.conn.unchecked_transaction()?;
            tx.execute("DELETE FROM day_row", [])?;
            match since {
                Some(v) => tx.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('since', ?1)",
                    [v],
                )?,
                None => tx.execute("DELETE FROM meta WHERE key = 'since'", [])?,
            };
            tx.commit()?;
            Ok(())
        };
        if let Err(e) = write() {
            tracing::warn!(error = %e, "could not write usage.db");
        }
        let Some(from) = self.rows_from() else {
            return;
        };
        let missed: Vec<_> = self
            .meters
            .values()
            .filter_map(|m| {
                let (lo, hi, part) = m.last_part?;
                (hi > from).then(|| {
                    let key = (
                        m.row.kind.clone(),
                        m.row.resource_id.clone(),
                        key_labels(&m.row.labels),
                        key_labels(&m.row.machine_labels),
                    );
                    (key, part, lo, hi)
                })
            })
            .collect();
        for (key, part, lo, hi) in missed {
            self.charge_rows(key, part, lo, hi, false);
        }
    }

    /// The settle period: `every` of the deployed `UsageWebhook`, else `usage_settle`.
    fn settle_every(&self, cfg: &crate::NodeConfig) -> Duration {
        self.every
            .unwrap_or(cfg.usage_settle)
            .max(Duration::from_millis(100))
    }

    /// How long until the next periodic settle. (1.2.3) With a `UsageWebhook` deployed, the
    /// settles fall on the instants of the usage clock that are whole multiples of `every`
    /// (ms since the Unix epoch), so every machine cuts its usage at the same instants and the
    /// leader's seal just after such an instant finds all of them in (`usage::UsageTask`).
    /// `fired`: called right after a settle at a boundary, which a timer may wake a moment
    /// early or late: the next boundary is then the one at least half a period away. Without
    /// a webhook: every `usage_settle`.
    fn until_settle(&self, cfg: &crate::NodeConfig, fired: bool) -> Duration {
        let period = self.settle_every(cfg);
        if self.every.is_none() {
            return period;
        }
        let every = i64::try_from(period.as_millis()).unwrap_or(i64::MAX).max(1);
        let wall = self.wall();
        let from = if fired { wall + every / 2 } else { wall };
        let next = (from.div_euclid(every) + 1) * every;
        Duration::from_millis(u64::try_from(next - wall).unwrap_or(0))
    }

    /// `since` on this machine's usage clock (`None`: no rows are kept).
    fn rows_from(&self) -> Option<Millis> {
        self.since.map(|s| s.saturating_add(self.clock_offset))
    }

    /// Adds `part`, metered over `[from, to)`, to the day rows of `key` (kind, resource,
    /// labels, machine labels), only for the time from [`Self::rows_from`]; `subtract` takes
    /// it back instead. The last day takes the remainder, so nothing is lost to rounding.
    fn charge_rows(
        &mut self,
        key: (String, String, String, String),
        part: Fine,
        from: Millis,
        to: Millis,
        subtract: bool,
    ) {
        let Some(start) = self.rows_from() else {
            return;
        };
        let lo = from.max(start);
        if lo >= to {
            return;
        }
        let ms = (to - from) as u64;
        let kept = if lo == from {
            part
        } else {
            part.share((to - lo) as u64, ms)
        };
        let days = split_days(lo, to);
        let n = days.len();
        let mut rest = kept;
        for (i, (day, len)) in days.into_iter().enumerate() {
            let share = if i + 1 == n {
                rest
            } else {
                kept.share(len, (to - lo) as u64)
            };
            rest = rest.minus(&share);
            let k = (
                day,
                key.0.clone(),
                key.1.clone(),
                key.2.clone(),
                key.3.clone(),
            );
            let entry = self.rows.entry(k.clone()).or_default();
            entry.0 = if subtract {
                entry.0.minus(&share)
            } else {
                let mut q = entry.0;
                q.add(&share);
                q
            };
            self.dirty_rows.push(k);
        }
    }

    /// Measures the shared volumes without a size this machine is the measurer of (once per
    /// settle; the walk runs on the blocking pool). The measurement belongs to the next settle.
    async fn measure_volumes(&mut self, ctx: &MachineContext) {
        let Some(view) = ctx.view.current() else {
            return;
        };
        let wanted: Vec<ViewVolume> = view
            .provisioned_volumes
            .iter()
            .filter(|v| v.measure)
            .cloned()
            .collect();
        if wanted.is_empty() {
            return;
        }
        let cfg = ctx.cfg.clone();
        let measured = tokio::task::spawn_blocking(move || {
            wanted
                .iter()
                .filter_map(|v| {
                    let bytes = super::volumes::mounted_bytes(&cfg, v)?;
                    Some((v.volume_id.clone(), bytes, now_ms()))
                })
                .collect::<Vec<_>>()
        })
        .await
        .unwrap_or_default();
        let seq = self.seq + 1;
        for (id, bytes, at) in measured {
            self.volumes
                .insert(id, (bytes, at + self.clock_offset, seq));
        }
    }

    fn wall(&self) -> Millis {
        now_ms() + self.clock_offset
    }

    /// Settles one meter up to `at` (an instant of this run) or, for a meter not yet timed in
    /// this run, up to the wall clock now. Charges the interval to the day rows.
    fn settle(&mut self, id: &str, at: Instant) {
        let wall = self.wall();
        let counters = self.counters;
        let Some(m) = self.meters.get_mut(id) else {
            return;
        };
        if m.row.closed {
            return;
        }
        m.integrate(at, counters);
        let from = m.row.settled_ms;
        let (to, last) = match m.last {
            Some(l) => {
                let elapsed = at.saturating_duration_since(l).as_millis() as u64;
                // The sub-millisecond rest carries over to the next settle.
                (from + elapsed as i64, l + Duration::from_millis(elapsed))
            }
            None => (wall.max(from), at),
        };
        m.last = Some(last);
        if to <= from {
            return;
        }
        let ms = (to - from) as u64;
        let pod = m.is_pod();
        let cpu_reserved = (u128::from(m.row.cpu_milli) * u128::from(ms)) as u64;
        let memory_reserved = (u128::from(m.row.memory_bytes) * u128::from(ms) / 1024) as u64;
        let cpu_used = if pod { m.cpu_used as u64 } else { 0 };
        let memory_used = if pod { m.memory_used as u64 } else { 0 };
        m.cpu_used = 0;
        m.memory_used = 0;
        let cpu_allowed = match m.cpu_limit_milli {
            0 => u64::MAX,
            limit => (u128::from(limit) * u128::from(ms)) as u64,
        };
        let mut interval = Fine {
            pod_ms: if pod { ms } else { 0 },
            cpu_reserved,
            cpu_used,
            cpu_burst: cpu_used.min(cpu_allowed).saturating_sub(cpu_reserved),
            memory_reserved,
            memory_used,
            memory_burst: memory_used.saturating_sub(memory_reserved),
            ..Fine::default()
        };
        if let Some(cursor) = &mut m.row.sandbox {
            cursor.cpu_us = m.cpu_counter.unwrap_or_default();
            // Apply owns these exact intervals. Use the reservation above
            // only as a threshold for measured burst here.
            interval.pod_ms = 0;
            interval.cpu_reserved = 0;
            interval.memory_reserved = 0;
        }
        m.row.totals.add(&interval);
        m.row.settled_ms = to;
        m.last_part = Some((from, to, interval));
        let key = (
            m.row.kind.clone(),
            m.row.resource_id.clone(),
            key_labels(&m.row.labels),
            key_labels(&m.row.machine_labels),
        );
        self.charge_rows(key, interval, from, to, false);
    }

    /// Closes a meter (settled up to `at` when it was seen in this run, else where it stood).
    /// Its last network bytes are charged by the next [`Self::net_pass`].
    fn close(&mut self, id: &str, at: Option<Instant>) {
        let seen = self.meters.get(id).is_some_and(|m| m.seen && !m.row.closed);
        if seen && let Some(at) = at {
            self.settle(id, at);
        }
        if let Some(m) = self.meters.get_mut(id) {
            if !m.row.closed
                && let Some(ip) = m.row.ip
            {
                self.net_closed.insert(id.to_string(), ip);
            }
            m.row.closed = true;
        }
    }

    /// (1.2.3) Adds what the counters of meter `id`'s address grew since it was last charged
    /// (`read`: the counters read now) to the meter and to its day row of the day of `at`.
    fn charge_net(&mut self, id: &str, read: &HashMap<Ipv4Addr, NetCounters>, at: Millis) {
        let Some(m) = self.meters.get_mut(id) else {
            return;
        };
        let Some(ip) = m.row.ip else {
            return;
        };
        let now = read.get(&ip).map(NetSeen::of).unwrap_or_default();
        let grown = m.row.net.growth(&now);
        m.stored &= m.row.net == now;
        m.row.net = now;
        if grown.is_zero() {
            return;
        }
        let part = Fine {
            ingress: grown.ingress,
            egress: grown.egress,
            private: grown.private,
            ..Fine::default()
        };
        m.row.totals.add(&part);
        m.stored = false;
        // Bytes are counted when read: the whole growth belongs to the day of `at`.
        let at = at.max(m.row.settled_ms);
        let key = (
            m.row.kind.clone(),
            m.row.resource_id.clone(),
            key_labels(&m.row.labels),
            key_labels(&m.row.machine_labels),
        );
        if self.rows_from().is_none_or(|from| at < from) {
            return;
        }
        let k = (day_of(at), key.0, key.1, key.2, key.3);
        self.rows.entry(k.clone()).or_default().0.add(&part);
        self.dirty_rows.push(k);
    }

    /// (1.2.3) One read of the network counters, right before a settle: the meters closed
    /// since the last pass get their last bytes, then every open pod meter its growth; then
    /// the addresses of the closed meters and of the meters opened for new pods are forgotten
    /// (an address an older open meter still holds is kept). A meter opened for a new pod is
    /// charged only from the pass after its address was forgotten. If the counters cannot be
    /// read, nothing is charged or forgotten now; the next pass charges the growth since.
    async fn net_pass(&mut self, ctx: &MachineContext) {
        let read = match super::netmeter::read(ctx).await {
            Ok(r) => r,
            Err(e) => {
                tracing::debug!(error = %e, "network counters could not be read");
                return;
            }
        };
        let wall = self.wall();
        let closed = std::mem::take(&mut self.net_closed);
        let opened = std::mem::take(&mut self.net_opened);
        let mut forget: BTreeSet<Ipv4Addr> = opened.clone();
        for (id, ip) in &closed {
            let at = self.meters.get(id).map_or(wall, |m| m.row.settled_ms);
            self.charge_net(id, &read, at);
            forget.insert(*ip);
        }
        let open: Vec<String> = self
            .meters
            .iter()
            .filter(|(_, m)| !m.row.closed && m.row.ip.is_some_and(|ip| !opened.contains(&ip)))
            .map(|(id, _)| id.clone())
            .collect();
        for id in &open {
            self.charge_net(id, &read, wall);
        }
        // An address an established meter holds keeps its counters.
        let held: BTreeSet<Ipv4Addr> = open
            .iter()
            .filter_map(|id| self.meters.get(id).and_then(|m| m.row.ip))
            .collect();
        for ip in forget.into_iter().filter(|ip| !held.contains(ip)) {
            if let Err(e) = super::netmeter::forget(ctx, ip).await {
                tracing::warn!(%ip, error = %e, "network counters of a pod address not reset");
                // The new pod is charged only what grows from what was read now.
                let now = read.get(&ip).map(NetSeen::of).unwrap_or_default();
                for m in self.meters.values_mut() {
                    if !m.row.closed && m.row.ip == Some(ip) {
                        m.row.net = now;
                    }
                }
            }
        }
    }

    /// Opens, relabels and closes meters from the current view. Returns whether to settle now: a
    /// meter closed (its allocation was released: report it, to learn its committed stop), was
    /// relabeled or opened for a new pod address (forget that address's counters now). And
    /// whether to report at once: a meter was relabeled (what it metered under the old labels).
    fn on_view(&mut self, view: &View) -> (bool, bool) {
        let now = Instant::now();
        let first = !self.view_seen;
        self.view_seen = true;
        let section: Section = view
            .extra
            .get(VIEW_KEY)
            .and_then(|v| serde_json::from_value(v.clone()).ok())
            .unwrap_or_default();
        self.on_metering(section.since, section.every);
        let attribution = section.pods;
        let machine_labels = view.record.info.labels.clone();
        // Meter id -> how long ago its pod was placed.
        let mut backdate: HashMap<String, i64> = HashMap::new();
        let mut cpu_limits: HashMap<String, u64> = HashMap::new();
        let real_now = now_ms();
        // Meter ids the view attributes (an app removed while its pod stops is not).
        let mut attributed: std::collections::HashSet<String> = std::collections::HashSet::new();
        let mut wanted: Vec<MeterRow> = Vec::new();
        for a in view
            .allocations
            .iter()
            .filter(|a| a.record.machine == self.me)
        {
            let instance = a.record.instance.to_string();
            let (kind, resource_id, labels) = match attribution.get(&instance) {
                Some(at) => (at.kind.clone(), at.resource_id.clone(), at.labels.clone()),
                None => ("app".into(), a.record.instance.app.clone(), Labels::new()),
            };
            let id = usage_meter_id(
                &a.record.instance,
                a.record.generation,
                a.record.allocated_at,
            );
            if attribution.contains_key(&instance) {
                attributed.insert(id.clone());
            }
            if let Some(placed) = attribution
                .get(&instance)
                .and_then(|at| at.placed.get(&a.record.generation.to_string()))
            {
                backdate.insert(
                    id.clone(),
                    real_now.saturating_sub(*placed).clamp(0, MAX_BACKDATE_MS),
                );
            }
            cpu_limits.insert(id.clone(), super::reconciler::cpu_limit(a));
            wanted.push(MeterRow {
                id,
                kind,
                resource_id,
                labels,
                machine_labels: machine_labels.clone(),
                cpu_milli: a.record.cpu_milli,
                memory_bytes: a.record.memory_bytes,
                run: a.job.as_ref().map(|j| j.run.0.clone()),
                settled_ms: 0,
                closed: false,
                closed_seq: None,
                totals: Fine::default(),
                stop: None,
                ip: Some(a.record.ip).filter(|ip| !ip.is_unspecified()),
                net: NetSeen::default(),
                sandbox: None,
            });
        }
        if view.machine == self.me {
            for a in crate::state::sandboxes::worker::assignments(view)
                .unwrap_or_default()
                .into_iter()
                .filter(|a| a.cpu_milli != 0)
            {
                let id = format!("sandbox/{}/{}", a.target.id, a.target.incarnation);
                attributed.insert(id.clone());
                cpu_limits.insert(id.clone(), a.cpu_milli.saturating_mul(4));
                wanted.push(MeterRow {
                    id,
                    kind: "sandbox".into(),
                    resource_id: a.target.id,
                    labels: a.labels,
                    machine_labels: machine_labels.clone(),
                    cpu_milli: a.cpu_milli,
                    memory_bytes: a.memory_bytes,
                    run: None,
                    settled_ms: 0,
                    closed: false,
                    closed_seq: None,
                    totals: Fine::default(),
                    stop: None,
                    ip: a.ip,
                    net: NetSeen::default(),
                    sandbox: Some(SandboxCursor {
                        incarnation: a.target.incarnation,
                        cpu_us: 0,
                    }),
                });
            }
        }
        let listed: std::collections::BTreeSet<String> =
            wanted.iter().map(|w| w.id.clone()).collect();
        let wall = self.wall();
        let mut opened: Vec<String> = Vec::new();
        let mut relabeled = false;
        for mut w in wanted {
            let cpu_limit = cpu_limits.get(&w.id).copied().unwrap_or(0);
            match self.meters.get(&w.id) {
                Some(m) if m.row.closed => {}
                Some(m) => {
                    // A pod belongs to one app or cron for its whole life; its labels follow
                    // the view only while the view still attributes it to that owner.
                    let owner = m.row.kind == w.kind && m.row.resource_id == w.resource_id;
                    if !owner || !attributed.contains(&w.id) {
                        w.kind = m.row.kind.clone();
                        w.resource_id = m.row.resource_id.clone();
                        w.labels = m.row.labels.clone();
                    }
                    let same = m.row.kind == w.kind
                        && m.row.resource_id == w.resource_id
                        && m.row.labels == w.labels
                        && m.row.machine_labels == w.machine_labels
                        && m.row.cpu_milli == w.cpu_milli
                        && m.row.memory_bytes == w.memory_bytes;
                    if !same {
                        // Usage so far belongs to the old labels: settle, then switch, and
                        // report at once (the cluster cuts the resource's records at the
                        // relabel and waits briefly for this usage).
                        self.settle(&w.id, now);
                        relabeled = true;
                    }
                    if let Some(m) = self.meters.get_mut(&w.id) {
                        m.seen = true;
                        m.cpu_limit_milli = cpu_limit;
                        if !same {
                            m.row.kind = w.kind;
                            m.row.resource_id = w.resource_id;
                            m.row.labels = w.labels;
                            m.row.machine_labels = w.machine_labels;
                            m.row.cpu_milli = w.cpu_milli;
                            m.row.memory_bytes = w.memory_bytes;
                            m.stored = false;
                        }
                    }
                }
                None => {
                    // Time starts at placement, not when this machine first saw the pod.
                    let back = backdate.get(&w.id).copied().unwrap_or(0);
                    let start = now
                        .checked_sub(Duration::from_millis(back as u64))
                        .unwrap_or(now);
                    let back = now.saturating_duration_since(start).as_millis() as i64;
                    let id = w.id.clone();
                    // A new pod's address may still hold an earlier pod's counters.
                    if let Some(ip) = w.ip {
                        self.net_opened.insert(ip);
                    }
                    let row = MeterRow {
                        settled_ms: wall - back,
                        ..w
                    };
                    let mut meter = Meter::new(row, Some(start), true);
                    meter.cpu_limit_milli = cpu_limit;
                    self.meters.insert(id.clone(), meter);
                    opened.push(id);
                }
            }
        }
        // A meter is on disk from its first moment, so after a restart this machine knows
        // every meter it ever had: one it no longer has was closed and committed.
        if !opened.is_empty()
            && let Err(e) = self.persist_meters(&opened)
        {
            tracing::warn!(error = %e, "could not write usage.db");
        }
        let gone: Vec<String> = self
            .meters
            .iter()
            .filter(|(id, m)| !m.row.closed && !listed.contains(*id))
            .map(|(id, _)| id.clone())
            .collect();
        let closed = !gone.is_empty();
        for id in gone {
            // Gone from the view before this run saw it (it ended during an outage): closed
            // where it was last settled.
            let at = (!first || self.meters.get(&id).is_some_and(|m| m.seen)).then_some(now);
            self.close(&id, at);
        }
        // A new pod's address is forgotten by the pass that runs with this settle, before its
        // container (started from the same view) sends anything.
        (
            closed || relabeled || !self.net_opened.is_empty(),
            relabeled,
        )
    }

    /// One sample of every open pod meter's container.
    async fn sample(&mut self, ctx: &MachineContext) {
        let containers = match ctx.runtime.list().await {
            Ok(c) => Some(c),
            Err(e) => {
                tracing::debug!(error = %e, "usage sampling: listing containers failed");
                None
            }
        };
        let mut by_meter: HashMap<String, &ContainerStatus> = HashMap::new();
        for c in containers.iter().flatten() {
            if let Some(k) = AllocKey::of_container(c) {
                let id = usage_meter_id(&k.instance, k.generation, k.allocated_at);
                // A running container wins over an exited one of the same allocation.
                if by_meter
                    .get(&id)
                    .is_none_or(|o| o.state != ContainerState::Running)
                {
                    by_meter.insert(id, c);
                }
            }
        }
        let ids: Vec<String> = self
            .meters
            .iter()
            .filter(|(_, m)| m.is_pod() && !m.row.closed)
            .map(|(id, _)| id.clone())
            .collect();
        for id in ids {
            let sandbox = self.meters.get(&id).and_then(|m| {
                m.row
                    .sandbox
                    .as_ref()
                    .map(|s| (m.row.resource_id.clone(), s.incarnation))
            });
            if sandbox.is_none() && containers.is_none() {
                continue;
            }
            let running = by_meter
                .get(&id)
                .filter(|c| c.state == ContainerState::Running)
                .map(|c| c.id.clone());
            let mut counters = None;
            let mut rate = None;
            if let Some((resource, incarnation)) = sandbox {
                counters = super::sandboxes::counters(ctx, &resource, incarnation).await;
            } else if let Some(cid) = &running {
                if self.counters {
                    match ctx.runtime.usage_counters(cid).await {
                        Ok(Some(c)) => counters = Some(c),
                        Ok(None) => self.counters = false,
                        Err(e) => tracing::debug!(error = %e, "usage counters failed"),
                    }
                }
                if !self.counters {
                    match ctx.runtime.stats(cid).await {
                        Ok(u) => rate = Some((u.cpu_milli, u.memory_bytes)),
                        Err(e) => tracing::debug!(error = %e, "usage stats failed"),
                    }
                }
            }
            let now = Instant::now();
            let with_counters = self.counters;
            let Some(m) = self.meters.get_mut(&id) else {
                continue;
            };
            // A sample stands for the interval it ends (Docker's rate is measured over the
            // last second; memory is sampled every 15 s and integrated).
            if let Some((cpu_milli, mem)) = rate {
                m.cpu_rate_milli = cpu_milli;
                m.memory_bytes = mem;
                m.integrate(now, false);
                continue;
            }
            match counters {
                Some((cpu_us, mem)) => {
                    let delta = match m.cpu_counter {
                        Some(prev) if cpu_us >= prev => cpu_us - prev,
                        // The container restarted: its counter started over.
                        Some(_) => cpu_us,
                        // A container this run placed: all its CPU time is this meter's.
                        None if m.fresh => cpu_us,
                        None => 0,
                    };
                    m.cpu_counter = Some(cpu_us);
                    // µs of CPU = milli-core-ms.
                    m.cpu_used += u128::from(delta);
                    m.memory_bytes = mem;
                }
                None => {
                    m.cpu_rate_milli = 0;
                    m.memory_bytes = 0;
                }
            }
            m.integrate(now, with_counters);
        }
    }

    /// Settles every open meter now and gives the settle the next sequence number.
    fn settle_all(&mut self) {
        if !self.view_seen {
            return;
        }
        let now = Instant::now();
        self.settled_at = self.wall();
        let ids: Vec<String> = self.meters.keys().cloned().collect();
        for id in &ids {
            self.settle(id, now);
        }
        self.seq += 1;
        let seq = self.seq;
        for m in self.meters.values_mut() {
            if m.row.closed && m.row.closed_seq.is_none() {
                m.row.closed_seq = Some(seq);
            }
        }
        for key in std::mem::take(&mut self.dirty_rows) {
            if let Some(e) = self.rows.get_mut(&key) {
                e.1 = seq;
            }
        }
        if let Err(e) = self.persist() {
            tracing::warn!(error = %e, "could not write usage.db");
        }
    }

    fn persist_meters(&mut self, ids: &[String]) -> Result<()> {
        let tx = self.conn.transaction()?;
        for m in ids.iter().filter_map(|id| self.meters.get(id)) {
            tx.execute(
                "INSERT OR REPLACE INTO meter (id, body) VALUES (?1, ?2)",
                params![m.row.id, serde_json::to_string(&m.row)?],
            )?;
        }
        tx.commit()?;
        Ok(())
    }

    /// Reconciles meters to the cluster's committed stops ([`UsageStop`]): the allocation was
    /// released without this machine confirming it (it was unreachable, or never acknowledged
    /// the placement), so its reserved time ends at the stop. Reserved time this machine
    /// counted past the stop (cut off from the cluster, or settled across a restart) is taken
    /// back; reserved time up to the stop it had not counted yet is added; used usage stays
    /// what was measured. A meter this machine does not have (it never saw the placement, or
    /// its `usage.db` was lost) is charged from where the cluster's charge stands
    /// (`UsageStop::from_ms`: the placement if it was never reported) up to the stop. `fresh`:
    /// the answer is at least as new as everything this machine had acknowledged; a stale one
    /// (a deposed leader) may name a stop this machine already reconciled and forgot, so it
    /// creates no meter. Returns whether anything changed.
    fn apply_stops(&mut self, stops: &[UsageStop], fresh: bool) -> bool {
        let mut changed = false;
        for s in stops {
            if self
                .meters
                .get(&s.id)
                .is_some_and(|m| m.row.stop == Some(s.stop_ms))
            {
                continue;
            }
            let target = s.stop_ms + self.clock_offset;
            let open = match self.meters.get(&s.id) {
                Some(m) => !m.row.closed,
                None if !fresh => continue,
                None => {
                    let from = s
                        .from_ms
                        .map_or(target, |f| (f + self.clock_offset).min(target));
                    let row = MeterRow {
                        id: s.id.clone(),
                        kind: if s.kind.is_empty() {
                            "app".into()
                        } else {
                            s.kind.clone()
                        },
                        resource_id: s.resource_id.clone(),
                        labels: s.labels.clone(),
                        machine_labels: s.machine_labels.clone(),
                        cpu_milli: s.cpu_milli,
                        memory_bytes: s.memory_bytes,
                        run: s.run.clone(),
                        settled_ms: from,
                        closed: true,
                        closed_seq: None,
                        totals: Fine::default(),
                        stop: None,
                        ip: None,
                        net: NetSeen::default(),
                        sandbox: None,
                    };
                    self.meters
                        .insert(s.id.clone(), Meter::new(row, None, false));
                    false
                }
            };
            changed = true;
            if open {
                // What was used up to now is measured usage: settle it first.
                self.settle(&s.id, Instant::now());
            }
            let Some(m) = self.meters.get(&s.id) else {
                continue;
            };
            let from = m.row.settled_ms;
            let (lo, hi, add) = if target >= from {
                (from, target, true)
            } else {
                // Never more than this meter counted (its time is contiguous up to
                // `settled_ms`), so no other pod's time in the same row is taken.
                let start = if m.is_pod() {
                    from.saturating_sub(i64::try_from(m.row.totals.pod_ms).unwrap_or(i64::MAX))
                } else {
                    target
                };
                (target.max(start), from, false)
            };
            let pod = m.is_pod();
            let (cpu_milli, memory_bytes) = (m.row.cpu_milli, m.row.memory_bytes);
            let (kind, resource, labels, machine_labels) = (
                m.row.kind.clone(),
                m.row.resource_id.clone(),
                key_labels(&m.row.labels),
                key_labels(&m.row.machine_labels),
            );
            let mut total = Fine::default();
            for (day, ms) in split_days(lo, hi) {
                let part = Fine {
                    pod_ms: if pod { ms } else { 0 },
                    cpu_reserved: (u128::from(cpu_milli) * u128::from(ms)) as u64,
                    memory_reserved: (u128::from(memory_bytes) * u128::from(ms) / 1024) as u64,
                    ..Fine::default()
                };
                total.add(&part);
                let start = crate::usage::day_start(&day).unwrap_or(lo).max(lo);
                let key = (
                    kind.clone(),
                    resource.clone(),
                    labels.clone(),
                    machine_labels.clone(),
                );
                self.charge_rows(key, part, start, start + ms as i64, !add);
            }
            if let Some(m) = self.meters.get_mut(&s.id) {
                // Bytes stay as measured; the last of them are charged when the meter closes.
                if !m.row.closed
                    && let Some(ip) = m.row.ip
                {
                    self.net_closed.insert(s.id.clone(), ip);
                }
                m.row.totals = if add {
                    let mut t = m.row.totals;
                    t.add(&total);
                    t
                } else {
                    m.row.totals.minus(&total)
                };
                m.row.settled_ms = target;
                m.row.closed = true;
                m.row.closed_seq = None;
                m.row.stop = Some(s.stop_ms);
                m.stored = false;
                m.last = None;
            }
        }
        changed
    }

    fn persist(&mut self) -> Result<()> {
        let tx = self.conn.transaction()?;
        for m in self.meters.values().filter(|m| !m.stored) {
            tx.execute(
                "INSERT OR REPLACE INTO meter (id, body) VALUES (?1, ?2)",
                params![m.row.id, serde_json::to_string(&m.row)?],
            )?;
        }
        for ((day, kind, resource, labels, machine_labels), (q, seq)) in &self.rows {
            if *seq <= self.stored_seq {
                continue;
            }
            tx.execute(
                "INSERT OR REPLACE INTO day_row (day, kind, resource_id, labels, machine_labels, q, seq)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                params![
                    day,
                    kind,
                    resource,
                    labels,
                    machine_labels,
                    serde_json::to_string(q)?,
                    i64::try_from(*seq).unwrap_or(i64::MAX)
                ],
            )?;
        }
        for (k, v) in [("seq", self.seq), ("acked", self.acked)] {
            tx.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?1, ?2)",
                params![k, i64::try_from(v).unwrap_or(i64::MAX)],
            )?;
        }
        tx.commit()?;
        self.stored_seq = self.seq;
        for m in self.meters.values_mut() {
            m.stored = m.row.closed;
        }
        Ok(())
    }

    /// Every row and meter the cluster has not committed yet.
    fn report(&self) -> UsageReport {
        let rows = self
            .rows
            .iter()
            .filter(|(_, (_, seq))| *seq > self.acked)
            .map(
                |((day, kind, resource, labels, machine_labels), (q, seq))| UsageRow {
                    day: day.clone(),
                    kind: kind.clone(),
                    resource_id: resource.clone(),
                    labels: serde_json::from_str(labels).unwrap_or_default(),
                    machine_labels: serde_json::from_str(machine_labels).unwrap_or_default(),
                    seq: *seq,
                    ..q.row()
                },
            )
            .collect();
        let mut meters: Vec<UsageMeter> = self
            .meters
            .values()
            .filter(|m| m.row.sandbox.is_none())
            .filter(|m| !m.row.closed || m.row.closed_seq.is_some_and(|s| s > self.acked))
            .map(|m| UsageMeter {
                id: m.row.id.clone(),
                kind: m.row.kind.clone(),
                resource_id: m.row.resource_id.clone(),
                labels: m.row.labels.clone(),
                machine_labels: m.row.machine_labels.clone(),
                cpu_milli: m.row.cpu_milli,
                memory_bytes: m.row.memory_bytes,
                run: m.row.run.clone(),
                settled_ms: m.row.settled_ms,
                closed: m.row.closed,
                totals: m.row.totals.row(),
                stop: m.row.stop,
                ..UsageMeter::default()
            })
            .collect();
        // The volume measurements of settles the cluster has not committed yet.
        meters.extend(
            self.volumes
                .iter()
                .filter(|(_, (_, _, seq))| *seq > self.acked)
                .map(|(id, (bytes, at, _))| UsageMeter {
                    id: format!("{USAGE_VOLUME_MEASUREMENT}:{id}"),
                    kind: USAGE_VOLUME_MEASUREMENT.into(),
                    resource_id: id.clone(),
                    settled_ms: *at,
                    closed: true,
                    measured_bytes: Some(*bytes),
                    ..UsageMeter::default()
                }),
        );
        UsageReport {
            machine: self.me,
            seq: self.seq,
            rows,
            meters,
            since: self.since,
            settled_ms: self.settled_at,
        }
    }

    /// The cluster committed everything up to `committed`: forget what no longer needs
    /// sending (closed meters, and rows of days before yesterday).
    fn acknowledge(&mut self, committed: u64) {
        if committed > self.seq {
            // `usage.db` was lost or reset: continue above what the cluster has.
            self.seq = committed;
        }
        if committed <= self.acked {
            return;
        }
        self.acked = committed;
        let acked = self.acked;
        self.meters
            .retain(|_, m| !(m.row.closed && m.row.closed_seq.is_some_and(|s| s <= acked)));
        self.volumes.retain(|_, (_, _, seq)| *seq > acked);
        let keep_from = day_of(self.wall() - crate::usage::DAY_MS);
        self.rows
            .retain(|(day, ..), (_, seq)| *seq > acked || *day >= keep_from);
        let cleanup = || -> Result<()> {
            let tx = self.conn.unchecked_transaction()?;
            tx.execute(
                "DELETE FROM day_row WHERE seq <= ?1 AND day < ?2",
                params![i64::try_from(acked).unwrap_or(i64::MAX), keep_from],
            )?;
            let ids: Vec<String> = {
                let mut st = tx.prepare("SELECT id FROM meter")?;
                let it = st.query_map([], |r| r.get::<_, String>(0))?;
                it.collect::<rusqlite::Result<_>>()?
            };
            for id in ids {
                if !self.meters.contains_key(&id) {
                    tx.execute("DELETE FROM meter WHERE id = ?1", [&id])?;
                }
            }
            tx.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('acked', ?1), ('seq', ?2)",
                params![
                    i64::try_from(acked).unwrap_or(i64::MAX),
                    i64::try_from(self.seq).unwrap_or(i64::MAX)
                ],
            )?;
            tx.commit()?;
            Ok(())
        };
        if let Err(e) = cleanup() {
            tracing::warn!(error = %e, "could not clean usage.db");
        }
    }
}

/// Posts the report to the voters in turn until the leader takes it.
async fn send(ctx: &MachineContext, report: &UsageReport) -> Option<ReportAck> {
    let body = serde_json::to_value(report).ok()?;
    for addr in super::voters(ctx) {
        let client = super::peer_client(ctx, addr);
        let call = client.request::<ReportAck>("POST", REPORT_PATH, Some(&body), &[]);
        match tokio::time::timeout(Duration::from_secs(10), call).await {
            Ok(Ok(ack)) => return Some(ack),
            Ok(Err(e)) => tracing::debug!(voter = %addr, error = %e, "usage report not taken"),
            Err(_) => tracing::debug!(voter = %addr, "usage report timed out"),
        }
    }
    None
}

/// The machine's usage recorder: samples, settles every `usage_settle` (at every whole multiple
/// of `every` on the usage clock while a `UsageWebhook` is deployed) and whenever a meter opens,
/// closes or is relabeled, and reports ([`REPORT_SHARE`]).
pub async fn run(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let mut rec = loop {
        match Recorder::open(&ctx) {
            Ok(r) => break r,
            Err(e) => tracing::error!(error = %e, "could not open usage.db"),
        }
        tokio::select! {
            _ = shutdown.changed() => return,
            _ = tokio::time::sleep(ctx.cfg.machine_reconcile_interval) => {}
        }
    };
    let base = ctx.cfg.usage_settle.max(Duration::from_millis(100));
    let mut sample = tokio::time::interval(SAMPLE.min(base));
    sample.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut views = ctx.view.subscribe();
    if let Some(v) = ctx.view.current() {
        rec.on_view(&v);
    }
    // (1.2.3) The settle period follows the view (`every` of a deployed `UsageWebhook`, on its
    // boundaries, [`Recorder::until_settle`]): a change takes effect at once.
    let mut period = (rec.settle_every(&ctx.cfg), rec.every.is_some());
    let mut next_settle = tokio::time::Instant::now() + rec.until_settle(&ctx.cfg, false);
    // A change is settled but not reported yet, and when the next report may go.
    let mut unreported = false;
    let mut rest_until = tokio::time::Instant::now();
    loop {
        let mut settle_now = false;
        let mut report_now = false;
        let now_period = (rec.settle_every(&ctx.cfg), rec.every.is_some());
        if now_period != period {
            period = now_period;
            let next = tokio::time::Instant::now() + rec.until_settle(&ctx.cfg, false);
            // A shorter periodic settle (no webhook) comes no later than it would have; a
            // webhook's settles move to its boundaries.
            next_settle = if period.1 {
                next
            } else {
                next_settle.min(next)
            };
        }
        tokio::select! {
            _ = shutdown.changed() => {
                if *shutdown.borrow() {
                    rec.settle_all();
                    return;
                }
            }
            r = views.changed() => {
                if r.is_err() {
                    return;
                }
                let v = views.borrow_and_update().clone();
                if let Some(v) = v {
                    (settle_now, report_now) = rec.on_view(&v);
                }
            }
            _ = tokio::time::sleep_until(rest_until), if unreported => {}
            _ = sample.tick() => rec.sample(&ctx).await,
            _ = tokio::time::sleep_until(next_settle) => {
                next_settle = tokio::time::Instant::now() + rec.until_settle(&ctx.cfg, true);
                rec.sample(&ctx).await;
                rec.measure_volumes(&ctx).await;
                report_now = true;
            }
        }
        unreported |= settle_now;
        report_now |= unreported && tokio::time::Instant::now() >= rest_until;
        if !report_now && settle_now {
            rec.net_pass(&ctx).await;
            rec.settle_all();
        }
        if report_now && rec.view_seen {
            unreported = false;
            let mut took = Duration::ZERO;
            // At most twice: a report the cluster refused for a committed stop is reconciled
            // and sent again at once.
            for _ in 0..2 {
                rec.net_pass(&ctx).await;
                rec.settle_all();
                let began = Instant::now();
                let report = rec.report();
                let ack = send(&ctx, &report).await;
                took += began.elapsed();
                let Some(ack) = ack else {
                    break;
                };
                let fresh = ack.committed_seq >= rec.acked;
                rec.acknowledge(ack.committed_seq);
                // What the second report leaves to reconcile goes with the next one.
                unreported = rec.apply_stops(&ack.stops, fresh);
                if !unreported {
                    break;
                }
            }
            // A seal waits for this machine's reports only briefly.
            let longest = rec.every.map_or(REPORT_REST_MAX, |every| {
                let every = i64::try_from(every.as_millis()).unwrap_or(i64::MAX);
                Duration::from_millis(crate::usage::seal_grace_ms(every).unsigned_abs() / 4)
            });
            let rest = (took * (REPORT_SHARE - 1)).min(longest);
            rest_until = tokio::time::Instant::now() + rest;
        }
    }
}
