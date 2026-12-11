//! Helpers of the usage, costs and prices tests (`v2_usage.rs`): test ids 126-131. Included by
//! that file with `#[path = "support/v2_usage.rs"] mod uh;` next to
//! `#[path = "support/v2_machines.rs"] mod mach;` (so `support/mod.rs` stays untouched).
//!
//! # What these tests drive
//!
//! In-process clusters of real nodes over the fake Docker ([`fleet`], the `Fleet` of
//! `support/v2_machines.rs` with machines of exact sizes). Every node settles its meters every
//! second (`NodeConfig.usage_settle`, 5 minutes in production), so a report reaches the leader
//! and is committed within about two seconds. `NodeConfig.usage_clock_offset_ms` moves one
//! node's day clock (the way a test crosses 00:00 UTC or files rows under a past day).
//!
//! Two kinds of data are used:
//!
//! - **Real metering**: pods placed and stopped through `/v2`; the oracle is the placement
//!   history in the event log ([`lives`]: `pod.scheduled` to `pod.stopped` per pod).
//! - **Synthetic rows** ([`Syn`], [`feed`]): worker reports of fabricated machines proposed
//!   straight into Raft (`Command::RecordUsage`, the entry the leader's usage task proposes),
//!   so a test controls every quantity, day, label and machine. The oracle is a second
//!   implementation of grouping, idle capacity and money in this file ([`oracle`], [`Big`]).
//!
//! # Tolerance
//!
//! The plan's clock-sync bound is 25 ms per pod interval. The event log stamps a stop when the
//! machine's report reaches the leader, a few status-report intervals after the container is
//! removed (the meter ends at removal), so [`TOL_MS`] is the 25 ms bound plus that harness
//! latency. Every wrong model the tests rule out is off by seconds, not by this.

#![allow(dead_code)]

use crate::mach::{Fleet, Spec};
use crate::support::cluster::{LONG, SHORT};
use crate::support::v2::*;
use crate::support::wait_until;
use nabedra_container_apps::types::{
    Command, MachineId, ReserveRequest, UsageReport, UsageRow as WireRow, now_ms,
};
use serde_json::{Value, json};
use std::cmp::Ordering;
use std::collections::BTreeMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering as AtomicOrdering};
use std::time::{Duration, Instant};

pub const DAY: i64 = 86_400_000;
pub const MIB: u64 = 1 << 20;
pub const GIB: u64 = 1 << 30;
/// Allowed difference between a metered interval and the placement history, per pod interval.
pub const TOL_MS: i64 = 250;

pub const FIELDS: [&str; 8] = [
    "pod_ms",
    "cpu_reserved_core_ms",
    "cpu_used_core_ms",
    "cpu_burst_core_ms",
    "memory_reserved_mib_ms",
    "memory_used_mib_ms",
    "memory_burst_mib_ms",
    "disk_mib_ms",
];

// ───────────────────────────── days ─────────────────────────────

/// `YYYY-MM-DD` (UTC) of a wall-clock time.
pub fn day_of(ms: i64) -> String {
    chrono::DateTime::from_timestamp_millis(ms.div_euclid(DAY) * DAY)
        .expect("a representable time")
        .format("%Y-%m-%d")
        .to_string()
}

/// The UTC day `n` days before now.
pub fn days_ago(n: i64) -> String {
    day_of(now_ms() - n * DAY)
}

/// 00:00 UTC of `day` in ms.
pub fn day_start_ms(day: &str) -> i64 {
    chrono::NaiveDate::parse_from_str(day, "%Y-%m-%d")
        .expect("a YYYY-MM-DD day")
        .and_hms_opt(0, 0, 0)
        .expect("midnight")
        .and_utc()
        .timestamp_millis()
}

/// Waits out the minutes around 00:00 UTC, so a test that reads today's rows or counts days
/// against the real clock does not straddle midnight.
pub async fn clear_of_midnight() {
    let into = now_ms().rem_euclid(DAY);
    if into > DAY - 150_000 {
        tokio::time::sleep(Duration::from_millis((DAY - into) as u64 + 3_000)).await;
    }
}

/// `(yesterday, tomorrow)`: a range that holds today whatever the clock does meanwhile.
pub fn around_today() -> (String, String) {
    (day_of(now_ms() - DAY), day_of(now_ms() + DAY))
}

// ───────────────────────────── the cluster ─────────────────────────────

/// What a usage cluster changes in its nodes' configuration.
#[derive(Clone, Debug, Default)]
pub struct Cfg {
    /// `usage_settle` of every node (default 1000 ms).
    pub settle_ms: Option<u64>,
    /// `usage_retention_days` of every node.
    pub retention: Option<u32>,
    /// `usage_clock_offset_ms` of every node.
    pub offset_ms: Option<i64>,
    /// `usage_settle` of single nodes (index, ms), over `settle_ms`.
    pub node_settle_ms: Vec<(usize, u64)>,
    /// `snapshot_logs_since_last` of every node (a small value makes the log compact early).
    pub snapshot: Option<u64>,
    /// Nodes created and configured but neither joined nor injected: the test joins them.
    pub late: Vec<usize>,
    /// Every node gets the fake block devices of the volumes tests (one shared directory), so
    /// an external persistent volume or a shared one can be mounted without a device.
    pub fake_disks: bool,
    /// `volume_idle_detach` of every node, in seconds (a slot with no pod this long has its
    /// disk detached).
    pub idle_detach_s: Option<u64>,
    /// `reschedule_delay` of every node, in milliseconds (the harness uses 2 s; 60 s in production).
    pub reschedule_ms: Option<u64>,
}

/// A cluster of `specs.len()` nodes of exactly these sizes: the first `controllers` are
/// controllers (three make three voters), the rest workers. Takes lane `lane` (0..=5: test
/// ids 126-131).
pub async fn fleet(lane: usize, specs: Vec<Spec>, controllers: usize, cfg: Cfg) -> Fleet {
    assert!(
        lane < 6,
        "the usage tests own lanes 0..=5 (test ids 126-131)"
    );
    static FIRST: std::sync::Once = std::sync::Once::new();
    FIRST.call_once(|| crate::mach::set_first_id(126));
    let n = specs.len();
    let mut f = Fleet::empty(lane, n, true).await;
    let fake = f.c.tmp.path().join("fake-disks");
    for i in 0..n {
        let c = &mut f.c.nodes[i].cfg;
        if cfg.fake_disks {
            c.fake_block_devices = Some(fake.clone());
        }
        if let Some(s) = cfg.idle_detach_s {
            c.volume_idle_detach = Duration::from_secs(s);
        }
        c.usage_settle = Duration::from_millis(cfg.settle_ms.unwrap_or(1_000));
        if let Some(r) = cfg.retention {
            c.usage_retention_days = r;
        }
        if let Some(o) = cfg.offset_ms {
            c.usage_clock_offset_ms = o;
        }
        if let Some((_, ms)) = cfg.node_settle_ms.iter().find(|(k, _)| *k == i) {
            c.usage_settle = Duration::from_millis(*ms);
        }
        if let Some(s) = cfg.snapshot {
            c.snapshot_logs_since_last = s;
        }
        if let Some(ms) = cfg.reschedule_ms {
            c.reschedule_delay = Duration::from_millis(ms);
        }
    }
    f.init0(ReserveRequest::default()).await;
    for i in 1..controllers {
        if !cfg.late.contains(&i) {
            f.join_controller(i, ReserveRequest::default()).await;
        }
    }
    if controllers >= 3 && cfg.late.is_empty() {
        f.c.wait_voters(3).await;
    }
    for i in controllers..n {
        if !cfg.late.contains(&i) {
            f.join_worker(i, ReserveRequest::default()).await;
        }
    }
    for (i, s) in specs.iter().enumerate() {
        if !cfg.late.contains(&i) {
            f.inject(i, s).await;
        }
    }
    for (i, s) in specs.iter().enumerate() {
        if !cfg.late.contains(&i) {
            f.wait_applied(i, s).await;
        }
    }
    f
}

/// One node holding the whole control plane (synthetic-data tests).
pub async fn solo(lane: usize, cfg: Cfg) -> Fleet {
    fleet(lane, vec![Spec::roomy()], 1, cfg).await
}

/// Three roomy machines, one controller.
pub async fn trio(lane: usize) -> Fleet {
    fleet(lane, vec![Spec::roomy(); 3], 1, Cfg::default()).await
}

/// An app that becomes ready on the fake runtime (HTTP health path, default port).
pub fn uapp(id: &str, cpu: f64, mem_mib: u64, scale: u32) -> AppJson {
    app_json(id)
        .cpu(cpu)
        .memory(mem_mib * MIB)
        .scale(scale)
        .health("/h")
}

/// Pods of `app` with a machine, at least `n`, once they are.
pub async fn placed(api: &V2, app: &str, n: usize, secs: u64) -> Vec<Value> {
    wait_until(
        Duration::from_secs(secs),
        &format!("{n} pods of {app} placed on machines"),
        || async move {
            let r = api.get(&format!("/v2/apps/{}/pods", enc(app))).await;
            if r.status != 200 {
                return None;
            }
            // `apps.pods` also lists a pod that waits for a machine (`machine_id: null`, decision
            // 31): only the placed ones count.
            let pods: Vec<Value> = r
                .items()
                .into_iter()
                .filter(|p| p["machine_id"].is_string())
                .collect();
            (pods.len() >= n).then_some(pods)
        },
    )
    .await
}

// ───────────────────────────── the placement history ─────────────────────────────

/// One pod's life in the event log: placed (`pod.scheduled`), first `pod.ready`, `pod.stopped`.
#[derive(Clone, Debug)]
pub struct Life {
    pub pod: String,
    pub app: String,
    pub machine: String,
    pub placed: i64,
    pub ready: Option<i64>,
    pub stopped: Option<i64>,
}

impl Life {
    /// Milliseconds from placement to stop (to `end` while the pod has not stopped).
    pub fn span(&self, end: i64) -> i64 {
        self.stopped.unwrap_or(end) - self.placed
    }
}

/// Every pod life in the event log, in placement order.
pub async fn lives(api: &V2) -> Vec<Life> {
    let events = api
        .events_after(0, &["pod.scheduled", "pod.ready", "pod.stopped"])
        .await;
    let mut by: BTreeMap<String, Life> = BTreeMap::new();
    let mut order: Vec<String> = Vec::new();
    for e in events {
        let (Some(t), Some(pod), Some(ts)) = (
            e["type"].as_str(),
            e["data"]["pod_id"].as_str(),
            e["timestamp"].as_i64(),
        ) else {
            continue;
        };
        match t {
            "pod.scheduled" => {
                order.push(pod.to_string());
                by.insert(
                    pod.to_string(),
                    Life {
                        pod: pod.to_string(),
                        app: e["data"]["app_id"].as_str().unwrap_or("").to_string(),
                        machine: e["data"]["machine_id"].as_str().unwrap_or("").to_string(),
                        placed: ts,
                        ready: None,
                        stopped: None,
                    },
                );
            }
            "pod.ready" => {
                if let Some(l) = by.get_mut(pod) {
                    l.ready.get_or_insert(ts);
                }
            }
            "pod.stopped" => {
                if let Some(l) = by.get_mut(pod) {
                    l.stopped.get_or_insert(ts);
                }
            }
            _ => {}
        }
    }
    order.iter().filter_map(|p| by.remove(p)).collect()
}

pub fn of_app<'a>(ls: &'a [Life], app: &str) -> Vec<&'a Life> {
    ls.iter().filter(|l| l.app == app).collect()
}

/// Waits until at least `min` pods of `app` (all apps when `None`) were placed and every one
/// of them has a `pod.stopped`.
pub async fn all_stopped(api: &V2, app: Option<&str>, min: usize, secs: u64) -> Vec<Life> {
    wait_until(
        Duration::from_secs(secs),
        &format!("{min}+ pods of {app:?} placed and every one stopped"),
        || async move {
            let ls = lives(api).await;
            let mine: Vec<&Life> = ls
                .iter()
                .filter(|l| app.is_none_or(|a| l.app == a))
                .collect();
            (mine.len() >= min && mine.iter().all(|l| l.stopped.is_some())).then(|| ls.clone())
        },
    )
    .await
}

// ───────────────────────────── reading usage ─────────────────────────────

pub fn num(v: &Value) -> u64 {
    v.as_u64()
        .unwrap_or_else(|| panic!("not a non-negative integer: {v}"))
}

/// The eight quantities of a `UsageRow`, in [`FIELDS`] order.
pub fn qty(row: &Value) -> [u64; 8] {
    let mut out = [0u64; 8];
    for (i, f) in FIELDS.iter().enumerate() {
        out[i] = num(&row[*f]);
    }
    out
}

/// `GET /v2/usage` over [yesterday, tomorrow], every page.
pub async fn usage(api: &V2, group_by: &str, extra: &[(&str, &str)]) -> Vec<Value> {
    let (s, e) = around_today();
    usage_in(api, &s, &e, group_by, extra).await
}

pub async fn usage_in(
    api: &V2,
    start: &str,
    end: &str,
    group_by: &str,
    extra: &[(&str, &str)],
) -> Vec<Value> {
    let mut q: Vec<(&str, &str)> = vec![("start", start), ("end", end), ("group_by", group_by)];
    q.extend_from_slice(extra);
    api.list_all("/v2/usage", &q).await
}

/// The row whose `group[key]` is `value`.
pub fn by<'a>(rows: &'a [Value], key: &str, value: &str) -> Option<&'a Value> {
    rows.iter().find(|r| r["group"][key] == json!(value))
}

/// Polls a usage query until `keep`-filtered rows stay unchanged for `quiet`, and returns them.
/// Rows of a pod that stopped do not change any more; machine rows keep growing, so callers
/// filter them out with `keep`.
pub async fn quiet_rows(
    api: &V2,
    group_by: &str,
    extra: &[(&str, &str)],
    keep: impl Fn(&Value) -> bool,
    quiet: Duration,
) -> Vec<Value> {
    let start = Instant::now();
    let mut last: Option<Vec<Value>> = None;
    let mut since = Instant::now();
    loop {
        let rows: Vec<Value> = usage(api, group_by, extra)
            .await
            .into_iter()
            .filter(|r| keep(r))
            .collect();
        if last.as_ref() == Some(&rows) {
            if since.elapsed() >= quiet {
                return rows;
            }
        } else {
            last = Some(rows);
            since = Instant::now();
        }
        if start.elapsed() > Duration::from_secs(90) {
            panic!("usage rows keep changing: {last:?}");
        }
        tokio::time::sleep(Duration::from_millis(300)).await;
    }
}

/// `POST /v2/usage:costs`, every page.
pub async fn costs_all(api: &V2, body: Value) -> Vec<Value> {
    let mut out = Vec::new();
    let mut token: Option<String> = None;
    for _ in 0..1000 {
        let mut call = api.call("POST", "/v2/usage:costs").json(body.clone());
        call = call.query("limit", "1000");
        if let Some(t) = &token {
            call = call.query("page_token", t);
        }
        let page = call.send().await.ok();
        out.extend(page["items"].as_array().cloned().unwrap_or_default());
        match page["next_page_token"].as_str() {
            Some(t) if !t.is_empty() => token = Some(t.to_string()),
            _ => return out,
        }
    }
    panic!("more than 1000 pages of costs");
}

/// Samples a usage query on several controllers every 150 ms and records every time a
/// quantity of a row went down (committed usage must only grow).
pub struct Monitor {
    stop: Arc<AtomicBool>,
    gates: Arc<Vec<AtomicBool>>,
    task: tokio::task::JoinHandle<MonReport>,
}

#[derive(Debug, Default)]
pub struct MonReport {
    pub polls: usize,
    pub regressions: Vec<String>,
    /// The last values seen per row (group JSON) on the first monitored node.
    pub last: BTreeMap<String, [u64; 8]>,
}

impl Monitor {
    /// Polls `GET /v2/usage` with `query` on each of `apis` (all must stay up) and watches the
    /// rows `keep` accepts.
    pub fn start(apis: Vec<V2>, query: Vec<(String, String)>, keep: fn(&Value) -> bool) -> Monitor {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let gates: Arc<Vec<AtomicBool>> =
            Arc::new((0..apis.len()).map(|_| AtomicBool::new(true)).collect());
        let open = gates.clone();
        let task = tokio::spawn(async move {
            let mut rep = MonReport::default();
            let mut seen: Vec<BTreeMap<String, [u64; 8]>> = vec![BTreeMap::new(); apis.len()];
            while !flag.load(AtomicOrdering::SeqCst) {
                for (i, api) in apis.iter().enumerate() {
                    if !open[i].load(AtomicOrdering::SeqCst) {
                        continue;
                    }
                    let q: Vec<(&str, &str)> = query
                        .iter()
                        .map(|(k, v)| (k.as_str(), v.as_str()))
                        .collect();
                    let r = api
                        .call("GET", "/v2/usage")
                        .queries(&q)
                        .query("limit", "1000")
                        .send()
                        .await;
                    if r.status != 200 {
                        continue;
                    }
                    rep.polls += 1;
                    for row in r.items().iter().filter(|x| keep(x)) {
                        let key = row["group"].to_string();
                        let now = qty(row);
                        if let Some(prev) = seen[i].get(&key) {
                            for (k, (a, b)) in prev.iter().zip(now.iter()).enumerate() {
                                if b < a {
                                    rep.regressions.push(format!(
                                        "node #{i} row {key}: {} went from {a} to {b}",
                                        FIELDS[k]
                                    ));
                                }
                            }
                        }
                        seen[i].insert(key, now);
                    }
                }
                tokio::time::sleep(Duration::from_millis(150)).await;
            }
            rep.last = seen.into_iter().next().unwrap_or_default();
            rep
        });
        Monitor { stop, gates, task }
    }

    /// Stops (`false`) or resumes (`true`) polling of node `i` (a node that is down answers
    /// nothing, and the shared client panics on a refused connection).
    pub fn gate(&self, i: usize, on: bool) {
        self.gates[i].store(on, AtomicOrdering::SeqCst);
    }

    pub async fn finish(self) -> MonReport {
        self.stop.store(true, AtomicOrdering::SeqCst);
        self.task.await.expect("the usage monitor task panicked")
    }
}

/// Rows of apps only (a pod's rows stop changing once it stops; machine rows never do).
pub fn app_rows(r: &Value) -> bool {
    r["group"]["kind"] == json!("app")
}

// ───────────────────────────── synthetic rows ─────────────────────────────

pub type Lbl = BTreeMap<String, String>;

pub fn lbl(pairs: &[(&str, &str)]) -> Lbl {
    pairs
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect()
}

/// A fabricated machine ID (never a real machine of the cluster).
pub fn fake_machine(k: u64) -> u64 {
    0xfa00 + k
}

pub fn machine_str(m: u64) -> String {
    MachineId(m).to_string()
}

/// One stored usage row: what a worker reports for a day. `q` is in [`FIELDS`] order.
#[derive(Clone, Debug)]
pub struct Syn {
    pub day: String,
    pub kind: &'static str,
    pub resource: String,
    pub machine: u64,
    pub labels: Lbl,
    pub mlabels: Lbl,
    pub q: [u64; 8],
}

pub fn syn(
    day: &str,
    kind: &'static str,
    resource: &str,
    machine: u64,
    labels: &[(&str, &str)],
    mlabels: &[(&str, &str)],
    q: [u64; 8],
) -> Syn {
    Syn {
        day: day.to_string(),
        kind,
        resource: resource.to_string(),
        machine,
        labels: lbl(labels),
        mlabels: lbl(mlabels),
        q,
    }
}

/// The wire form of a worker report holding `rows` of fabricated machine(s): one report per
/// machine, all with sequence `seq`.
pub fn reports(rows: &[Syn], seq: u64) -> Vec<UsageReport> {
    let mut by_machine: BTreeMap<u64, Vec<WireRow>> = BTreeMap::new();
    for r in rows {
        by_machine.entry(r.machine).or_default().push(WireRow {
            day: r.day.clone(),
            kind: r.kind.to_string(),
            resource_id: r.resource.clone(),
            labels: r.labels.clone(),
            machine_labels: r.mlabels.clone(),
            pod_ms: r.q[0],
            cpu_reserved_core_ms: r.q[1],
            cpu_used_core_ms: r.q[2],
            cpu_burst_core_ms: r.q[3],
            memory_reserved_mib_ms: r.q[4],
            memory_used_mib_ms: r.q[5],
            memory_burst_mib_ms: r.q[6],
            disk_mib_ms: r.q[7],
        });
    }
    by_machine
        .into_iter()
        .map(|(m, rows)| UsageReport {
            machine: MachineId(m),
            seq,
            rows,
            meters: Vec::new(),
        })
        .collect()
}

/// Proposes `cmd` through the leader (retried while there is none) and expects it to apply.
pub async fn propose(f: &Fleet, cmd: Command) {
    wait_until(LONG, "commit a proposal through the leader", || {
        let cmd = cmd.clone();
        async move {
            let l = f.c.leader().await;
            let raft = f.c.nodes[l].cluster().raft.as_ref()?;
            match raft.propose(cmd, None).await {
                Ok(Ok(_)) => Some(()),
                Ok(Err(e)) => panic!("proposal rejected by apply: {e}"),
                Err(_) => None,
            }
        }
    })
    .await;
}

/// Commits `rows` as worker reports with sequence `seq` (a fabricated machine's first report
/// is `seq = 1`; a later report must carry a higher one), at most 1000 rows per entry.
pub async fn feed(f: &Fleet, rows: &[Syn], seq: u64) {
    for chunk in rows.chunks(1000) {
        propose(
            f,
            Command::RecordUsage {
                reports: reports(chunk, seq),
            },
        )
        .await;
    }
}

/// Waits until `usage` over `[start, end]` grouped by `group_by` holds a row whose `field`
/// is at least `min` (the committed state, read after a barrier, includes the fed rows at
/// once; this is for rows that arrive through the leader's own tick).
pub async fn wait_row(api: &V2, start: &str, end: &str, group_by: &str, key: &str, value: &str) {
    wait_until(
        SHORT,
        &format!("a usage row with {key}={value}"),
        || async move {
            let rows = usage_in(api, start, end, group_by, &[]).await;
            by(&rows, key, value).map(|_| ())
        },
    )
    .await;
}

// ───────────────────────────── grouping oracle ─────────────────────────────

/// `group[key]` of a row, from the plan's definition of each key.
pub fn group_value(key: &str, r: &Syn) -> Option<String> {
    match key {
        "kind" => Some(r.kind.to_string()),
        "app_id" => match r.kind {
            "app" => Some(r.resource.clone()),
            "volume" => r.resource.split_once('/').map(|(a, _)| a.to_string()),
            _ => None,
        },
        "cron" => (r.kind == "cron").then(|| r.resource.clone()),
        "volume" => (r.kind == "volume").then(|| r.resource.clone()),
        "machine_id" => Some(machine_str(r.machine)),
        "instance_type" => None,
        k if k.starts_with("label:") => r.labels.get(&k["label:".len()..]).cloned(),
        k if k.starts_with("machine_label:") => {
            r.mlabels.get(&k["machine_label:".len()..]).cloned()
        }
        other => panic!("oracle: unknown group key {other}"),
    }
}

/// Group key of a result: (day, group values in `group_by` order).
pub type GKey = (Option<String>, Vec<Option<String>>);

/// One oracle group: summed quantities and exact costs (numerators over [`DENOM`]).
#[derive(Clone, Debug)]
pub struct Group {
    pub q: [u128; 8],
    pub cost: [Big; 3],
}

/// Idle capacity: a `machine` row becomes its capacity minus what app and cron rows reserved
/// on the same machine, day and machine labels (never below zero); only the reserved columns
/// are kept.
pub fn with_idle(rows: &[Syn]) -> Vec<Syn> {
    let mut reserved: BTreeMap<(String, u64, Lbl), (u64, u64)> = BTreeMap::new();
    for r in rows.iter().filter(|r| r.kind == "app" || r.kind == "cron") {
        let e = reserved
            .entry((r.day.clone(), r.machine, r.mlabels.clone()))
            .or_default();
        e.0 += r.q[1];
        e.1 += r.q[4];
    }
    rows.iter()
        .map(|r| {
            if r.kind != "machine" {
                return r.clone();
            }
            let (c, m) = reserved
                .get(&(r.day.clone(), r.machine, r.mlabels.clone()))
                .copied()
                .unwrap_or_default();
            let mut o = r.clone();
            o.q = [
                0,
                r.q[1].saturating_sub(c),
                0,
                0,
                r.q[4].saturating_sub(m),
                0,
                0,
                0,
            ];
            o
        })
        .collect()
}

/// Expected result of a usage query (and, with `sheet`, of a costs query) over synthetic rows:
/// rows of days in `[start, end]` that carry every label of `labels`, idle capacity for machine
/// rows, grouped by `group_by` (and day when `daily`).
pub fn oracle(
    rows: &[Syn],
    group_by: &[&str],
    labels: &[(&str, &str)],
    daily: bool,
    range: (&str, &str),
    sheet: Option<&Sheet>,
) -> BTreeMap<GKey, Group> {
    let mut out: BTreeMap<GKey, Group> = BTreeMap::new();
    for r in with_idle(rows) {
        if r.day.as_str() < range.0 || r.day.as_str() > range.1 {
            continue;
        }
        if !labels
            .iter()
            .all(|(k, v)| r.labels.get(*k).map(String::as_str) == Some(*v))
        {
            continue;
        }
        let key: GKey = (
            daily.then(|| r.day.clone()),
            group_by.iter().map(|k| group_value(k, &r)).collect(),
        );
        let g = out.entry(key).or_insert_with(|| Group {
            q: [0; 8],
            cost: [Big::zero(), Big::zero(), Big::zero()],
        });
        for i in 0..8 {
            g.q[i] += u128::from(r.q[i]);
        }
        if let Some(s) = sheet {
            let c = row_cost(s, &r);
            for i in 0..3 {
                g.cost[i] = g.cost[i].add(&c[i]);
            }
        }
    }
    out
}

/// Exact `[cpu, memory, disk]` cost numerators (over [`DENOM`]) of one (idle-transformed) row.
pub fn row_cost(s: &Sheet, r: &Syn) -> [Big; 3] {
    let rule = s.rule_for(&r.mlabels);
    let basis = s.basis.as_deref().unwrap_or("reserved+burst");
    let (cpu, mem) = if r.kind == "machine" {
        (r.q[1], r.q[4])
    } else {
        match basis {
            "reserved" => (r.q[1], r.q[4]),
            "used" => (r.q[2], r.q[5]),
            "reserved+burst" => (r.q[1] + r.q[3], r.q[4] + r.q[6]),
            other => panic!("oracle: unknown basis {other}"),
        }
    };
    [
        cost_n(cpu, &rule.cpu, Unit::CoreHour),
        cost_n(mem, &rule.mem, Unit::GibHour),
        cost_n(r.q[7], &rule.disk, Unit::GibMonth),
    ]
}

/// The key of a wire row in `group_by` order.
pub fn key_of(item: &Value, group_by: &[&str]) -> GKey {
    (
        item["day"].as_str().map(str::to_string),
        group_by
            .iter()
            .map(|k| item["group"][*k].as_str().map(str::to_string))
            .collect(),
    )
}

/// Asserts a usage answer equals the oracle: same groups, same eight quantities.
#[track_caller]
pub fn assert_usage(items: &[Value], want: &BTreeMap<GKey, Group>, group_by: &[&str], what: &str) {
    let mut got: BTreeMap<GKey, [u64; 8]> = BTreeMap::new();
    for it in items {
        let prev = got.insert(key_of(it, group_by), qty(it));
        assert!(prev.is_none(), "{what}: group listed twice: {it}");
        assert_eq!(
            it["group"].as_object().map(|g| g.len()),
            Some(group_by.len()),
            "{what}: group keys differ from {group_by:?}: {it}"
        );
    }
    let want_q: BTreeMap<GKey, [u64; 8]> = want
        .iter()
        .map(|(k, g)| (k.clone(), g.q.map(|v| u64::try_from(v).expect("fits"))))
        .collect();
    assert_eq!(got, want_q, "{what}: usage differs from the oracle");
}

/// Asserts a costs answer equals the oracle's exact figures rounded once, half up, per row.
#[track_caller]
pub fn assert_costs(
    items: &[Value],
    want: &BTreeMap<GKey, Group>,
    group_by: &[&str],
    currency: &str,
    what: &str,
) {
    let digits = minor_digits(currency);
    let mut seen = 0;
    for it in items {
        let key = key_of(it, group_by);
        let g = want
            .get(&key)
            .unwrap_or_else(|| panic!("{what}: unexpected group {key:?}: {it}"));
        let cpu = round_half_up(&g.cost[0], digits);
        let mem = round_half_up(&g.cost[1], digits);
        let disk = round_half_up(&g.cost[2], digits);
        let total = round_half_up(&g.cost[0].add(&g.cost[1]).add(&g.cost[2]), digits);
        assert_eq!(it["currency"], json!(currency), "{what}: {it}");
        assert_eq!(
            (
                it["cpu"].as_str(),
                it["memory"].as_str(),
                it["disk"].as_str(),
                it["total"].as_str()
            ),
            (
                Some(cpu.as_str()),
                Some(mem.as_str()),
                Some(disk.as_str()),
                Some(total.as_str())
            ),
            "{what}: cost of {key:?} differs from the exact value ({it})"
        );
        seen += 1;
    }
    assert_eq!(seen, want.len(), "{what}: groups returned vs expected");
}

// ───────────────────────────── price sheets ─────────────────────────────

#[derive(Clone, Debug)]
pub struct Rule {
    pub m: Lbl,
    pub cpu: String,
    pub mem: String,
    pub disk: String,
}

pub fn rule(m: &[(&str, &str)], cpu: &str, mem: &str, disk: &str) -> Rule {
    Rule {
        m: lbl(m),
        cpu: cpu.into(),
        mem: mem.into(),
        disk: disk.into(),
    }
}

#[derive(Clone, Debug)]
pub struct Sheet {
    pub currency: String,
    /// `None` leaves `basis` out of the JSON (the default `reserved+burst`).
    pub basis: Option<String>,
    pub rules: Vec<Rule>,
}

impl Sheet {
    pub fn new(currency: &str, basis: Option<&str>, rules: Vec<Rule>) -> Sheet {
        Sheet {
            currency: currency.into(),
            basis: basis.map(str::to_string),
            rules,
        }
    }

    pub fn json(&self) -> Value {
        let mut v = json!({
            "currency": self.currency,
            "rules": self.rules.iter().map(|r| json!({
                "match": r.m, "cpu_core_hour": r.cpu, "memory_gib_hour": r.mem, "disk_gib_month": r.disk
            })).collect::<Vec<_>>(),
        });
        if let Some(b) = &self.basis {
            v["basis"] = json!(b);
        }
        v
    }

    /// The first rule whose `match` labels are all present, equal, on the machine.
    pub fn rule_for(&self, machine_labels: &Lbl) -> &Rule {
        self.rules
            .iter()
            .find(|r| r.m.iter().all(|(k, v)| machine_labels.get(k) == Some(v)))
            .expect("the sheet ends with a default rule")
    }
}

/// Digits of the currency's minor unit (ISO 4217) for the codes the tests use.
pub fn minor_digits(currency: &str) -> u32 {
    match currency {
        "BIF" | "CLP" | "DJF" | "GNF" | "ISK" | "JPY" | "KMF" | "KRW" | "PYG" | "RWF" | "UGX"
        | "UYI" | "VND" | "VUV" | "XAF" | "XOF" | "XPF" => 0,
        "BHD" | "IQD" | "JOD" | "KWD" | "LYD" | "OMR" | "TND" => 3,
        "CLF" | "UYW" => 4,
        _ => 2,
    }
}

// ───────────────────────────── exact money ─────────────────────────────
//
// A cost is `quantity x price / divisor`: core-ms / 3,600,000 ms per hour x price per core-hour;
// MiB-ms / 1024 MiB per GiB / 3,600,000 x price per GiB-hour; MiB-ms / 1024 / 3,600,000 / 730
// hours per month x price per GiB-month. With the price as an integer count of 1e-18 and the
// common denominator `DENOM = 1e18 x 3,600,000 x 1024 x 730`, every cost is an integer
// numerator, so sums are exact; rounding to `d` digits is `floor((2 x n x 10^d + DENOM) / (2 x DENOM))`.

#[derive(Clone, Copy, Debug)]
pub enum Unit {
    CoreHour,
    GibHour,
    GibMonth,
}

/// `DENOM` as a number.
pub fn denom() -> Big {
    Big::from_u128(1_000_000_000_000_000_000)
        .mul(&Big::from_u128(3_600_000))
        .mul(&Big::from_u128(1024))
        .mul(&Big::from_u128(730))
}

/// A price string as an integer count of 1e-18.
pub fn price_units(p: &str) -> u128 {
    let (int, frac) = p.split_once('.').unwrap_or((p, ""));
    assert!(frac.len() <= 18, "price {p}");
    let mut s = String::from(int);
    s.push_str(frac);
    for _ in frac.len()..18 {
        s.push('0');
    }
    s.parse().unwrap_or_else(|_| panic!("price {p}"))
}

/// Exact numerator over [`denom`] of `quantity` at `price`.
pub fn cost_n(quantity: u64, price: &str, unit: Unit) -> Big {
    let factor: u128 = match unit {
        Unit::CoreHour => 1024 * 730,
        Unit::GibHour => 730,
        Unit::GibMonth => 1,
    };
    Big::from_u128(u128::from(quantity))
        .mul(&Big::from_u128(price_units(price)))
        .mul(&Big::from_u128(factor))
}

/// `n / DENOM` rounded half up to `digits` fractional digits, as a decimal string.
pub fn round_half_up(n: &Big, digits: u32) -> String {
    let d = denom();
    let scaled = n.mul(&Big::from_u128(10u128.pow(digits)));
    let (q, r) = scaled.divrem(&d);
    // half up: remainder >= DENOM / 2, i.e. 2r >= DENOM
    let q = if r.add(&r).cmp_big(&d) != Ordering::Less {
        q.add(&Big::from_u128(1))
    } else {
        q
    };
    let digits_s = q.to_dec();
    let m = digits as usize;
    if m == 0 {
        return digits_s;
    }
    let padded = if digits_s.len() <= m {
        format!("{}{digits_s}", "0".repeat(m + 1 - digits_s.len()))
    } else {
        digits_s
    };
    let (i, f) = padded.split_at(padded.len() - m);
    format!("{i}.{f}")
}

/// An unsigned integer of any size: little-endian 32-bit limbs, no trailing zero limb.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Big(Vec<u32>);

impl Big {
    pub fn zero() -> Big {
        Big(Vec::new())
    }

    pub fn from_u128(mut v: u128) -> Big {
        let mut l = Vec::new();
        while v > 0 {
            l.push(v as u32);
            v >>= 32;
        }
        Big(l)
    }

    fn trim(mut self) -> Big {
        while self.0.last() == Some(&0) {
            self.0.pop();
        }
        self
    }

    pub fn is_zero(&self) -> bool {
        self.0.is_empty()
    }

    pub fn add(&self, o: &Big) -> Big {
        let n = self.0.len().max(o.0.len());
        let mut out = Vec::with_capacity(n + 1);
        let mut carry = 0u64;
        for i in 0..n {
            let t = u64::from(*self.0.get(i).unwrap_or(&0))
                + u64::from(*o.0.get(i).unwrap_or(&0))
                + carry;
            out.push(t as u32);
            carry = t >> 32;
        }
        if carry > 0 {
            out.push(carry as u32);
        }
        Big(out).trim()
    }

    pub fn mul(&self, o: &Big) -> Big {
        if self.is_zero() || o.is_zero() {
            return Big::zero();
        }
        let mut out = vec![0u32; self.0.len() + o.0.len() + 1];
        for (i, a) in self.0.iter().enumerate() {
            let mut carry = 0u64;
            for (j, b) in o.0.iter().enumerate() {
                let t = u64::from(*a) * u64::from(*b) + u64::from(out[i + j]) + carry;
                out[i + j] = t as u32;
                carry = t >> 32;
            }
            let mut k = i + o.0.len();
            while carry > 0 {
                let t = u64::from(out[k]) + carry;
                out[k] = t as u32;
                carry = t >> 32;
                k += 1;
            }
        }
        Big(out).trim()
    }

    pub fn cmp_big(&self, o: &Big) -> Ordering {
        self.0
            .len()
            .cmp(&o.0.len())
            .then_with(|| self.0.iter().rev().cmp(o.0.iter().rev()))
    }

    /// `self - o`, `self >= o`.
    fn sub(&self, o: &Big) -> Big {
        let mut out = Vec::with_capacity(self.0.len());
        let mut borrow = 0i64;
        for i in 0..self.0.len() {
            let mut t = i64::from(self.0[i]) - i64::from(*o.0.get(i).unwrap_or(&0)) - borrow;
            if t < 0 {
                t += 1 << 32;
                borrow = 1;
            } else {
                borrow = 0;
            }
            out.push(t as u32);
        }
        assert_eq!(borrow, 0, "Big::sub underflow");
        Big(out).trim()
    }

    fn bits(&self) -> usize {
        match self.0.last() {
            None => 0,
            Some(top) => (self.0.len() - 1) * 32 + (32 - top.leading_zeros() as usize),
        }
    }

    fn bit(&self, i: usize) -> bool {
        self.0.get(i / 32).is_some_and(|l| (l >> (i % 32)) & 1 == 1)
    }

    fn shl1_or(&self, bit: bool) -> Big {
        let mut out = Vec::with_capacity(self.0.len() + 1);
        let mut carry = u32::from(bit);
        for l in &self.0 {
            out.push((l << 1) | carry);
            carry = l >> 31;
        }
        if carry > 0 {
            out.push(carry);
        }
        Big(out).trim()
    }

    /// Quotient and remainder (binary long division).
    pub fn divrem(&self, d: &Big) -> (Big, Big) {
        assert!(!d.is_zero(), "division by zero");
        let mut q = vec![0u32; self.0.len()];
        let mut r = Big::zero();
        for i in (0..self.bits()).rev() {
            r = r.shl1_or(self.bit(i));
            if r.cmp_big(d) != Ordering::Less {
                r = r.sub(d);
                q[i / 32] |= 1 << (i % 32);
            }
        }
        (Big(q).trim(), r)
    }

    fn divrem_small(&self, d: u32) -> (Big, u32) {
        let mut out = vec![0u32; self.0.len()];
        let mut rem = 0u64;
        for i in (0..self.0.len()).rev() {
            let cur = (rem << 32) | u64::from(self.0[i]);
            out[i] = (cur / u64::from(d)) as u32;
            rem = cur % u64::from(d);
        }
        (Big(out).trim(), rem as u32)
    }

    pub fn to_dec(&self) -> String {
        if self.is_zero() {
            return "0".into();
        }
        let mut chunks = Vec::new();
        let mut v = self.clone();
        while !v.is_zero() {
            let (q, r) = v.divrem_small(1_000_000_000);
            chunks.push(r);
            v = q;
        }
        let mut s = chunks.pop().expect("a chunk").to_string();
        while let Some(c) = chunks.pop() {
            s.push_str(&format!("{c:09}"));
        }
        s
    }
}

/// How many seconds of idle time the harness lets a test spend polling.
pub const POLL: Duration = Duration::from_millis(250);

/// Convenience for tests that wait for something on the cluster with the shared deadline.
pub const WAIT: Duration = LONG;
