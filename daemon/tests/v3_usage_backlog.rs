//! VUSE-003 (docs/testing/1.2.3/daemon/rubrics/usage_webhook.csv): a receiver that is down
//! widens records and storage does not grow with time. The tests observe each scenario of the
//! pass criteria in an in-process cluster of three controllers (three Raft voters, size 0, so
//! they hold no pods) and three workers (16, 16 and 8 cores) with the harness's fake runtime,
//! network and proxy (`support/fakes.rs`). A `UsageWebhook` with `every` 10 s posts to an HTTPS
//! receiver in this process (`support/usage_receiver.rs`); the real clock runs.
//!
//! Three tests, one cluster each (the third also starts a second, restored, one):
//!
//! - `a_receiver_that_is_down_keeps_the_outbox_still_and_widens_the_records`: 8 apps of one pod;
//!   the receiver answers `200` for 3 windows, `503` for 30 windows, then `200`. The rows of
//!   `usage_outbox` and the row count of `usage_days` are read from each controller's `state.db`
//!   twice a second: the rows of the second failed window are the baseline, whatever number of
//!   batches the cluster had sealed by then (an app's usage can reach the leader one seal after
//!   a machine's, so its records can sit in the first failed batch or in the next one). An app
//!   is deployed in the middle of the outage. After the recovery (up to 5 minutes of delivery
//!   backoff) each app's wide record is compared with the end of that app's own undelivered
//!   record, and the records and their sums are compared with the event log. An app's or job's
//!   record ends where its usage was measured, up to 2 s before the seal; only a machine's
//!   record ends at the seal's own time.
//! - `a_settle_that_crosses_midnight_is_split_and_the_earlier_day_is_deleted`: the usage clock of
//!   the three workers is moved with `NodeConfig::usage_clock_offset_ms` so that 00:00 UTC falls
//!   about two minutes into the run; the receiver is down for a short while around midnight so
//!   that the rows of both days can be read before they are deleted.
//! - `a_backup_with_undelivered_batches_restores_empty_and_remove_discards_them`: the receiver is
//!   down, two batches are undelivered, a backup is taken, `DELETE /v3/usage-webhook` (what
//!   `cluster.usage.remove()` sends) discards them, then the backup is restored into a new
//!   cluster.
//!
//! Every test keeps going after a false observation and fails at the end with every observation
//! that was false. Each observation is printed as a line starting `OBS`, `OK` or `FAIL`.

#![cfg(feature = "integration-faults")]

#[path = "support/v2_connections_webhooks.rs"]
mod cw;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/usage_receiver.rs"]
mod ur;

use mach::Spec;
use nabedra_container_apps::{
    NodeConfig,
    cluster::{InitOptions, init, keys},
    types::{FactsReport, now_ms},
    usage::{DAY_MS, day_of},
};
use rusqlite::OptionalExtension;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, LONG, NodeOpts, SHORT, db, wait_until};

const MIB: u64 = 1 << 20;
const SECRET: &str = "vuse-003-signing-key-value";
const EVERY_MS: i64 = 10_000;

/// At most two of these clusters at once on a shared machine.
static CLUSTERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(2);

// ───────────────────────────────────────── the cluster ─────────────────────────────────────────

/// The daemons trust the receiver's certificate and may send to loopback; machines have no
/// allocatable room until their size is injected.
fn with_webhook(cfg: &mut NodeConfig) {
    cfg.reserve = mach::hidden();
    cw::hooks(cfg);
}

fn sizes() -> [Spec; 6] {
    [
        Spec::exact(0., 0, 0),
        Spec::exact(0., 0, 0),
        Spec::exact(0., 0, 0),
        Spec::exact(16., 32 * 1024, 200),
        Spec::exact(16., 24 * 1024, 200),
        Spec::exact(8., 16 * 1024, 200),
    ]
}

struct Fx {
    cluster: Cluster,
    _slot: Option<tokio::sync::SemaphorePermit<'static>>,
    /// `(real time of 00:00 UTC of the workers' usage clock, offset of that clock)`.
    midnight: Option<(i64, i64)>,
}

impl Fx {
    /// Three controllers (nodes 0 to 2, the Raft voters) and three workers (nodes 3 to 5) on the
    /// v3 start-up path, each sized by [`sizes`].
    async fn start(test_id: u8, tweak: fn(&mut NodeConfig)) -> Fx {
        Fx::start_with(test_id, tweak, None).await
    }

    /// Like [`Fx::start`]; with `midnight_in`, the usage clock of the three workers is moved
    /// (`usage_clock_offset_ms`, before their last start) so that it reads 00:00 UTC, `midnight_in`
    /// after the first worker starts.
    async fn start_with(
        test_id: u8,
        tweak: fn(&mut NodeConfig),
        midnight_in: Option<Duration>,
    ) -> Fx {
        let slot = CLUSTERS.acquire().await.expect("semaphore");
        let mut cluster = Cluster::new(test_id).await;
        cluster.tweak = Some(tweak);
        for _ in 0..6usize {
            cluster.add_node(NodeOpts::default()).await;
        }
        cluster.start(0).await;
        let initialised = init(
            cluster.nodes[0].node.as_ref().unwrap(),
            InitOptions {
                name: format!("usage-backlog-{test_id}"),
                advertise: cluster.nodes[0].advertise(),
                pod_cidr: "100.64.0.0/10".parse().unwrap(),
                machine_prefix: 24,
                restore: None,
                restore_authority: None,
                admin_sans: Vec::new(),
                reserve: Default::default(),
            },
        )
        .await
        .expect("init node 0");
        cluster.nodes[0].machine = Some(initialised.machine);
        cluster.admin_token = Some(initialised.api_key.clone());
        cluster.init_result = Some(initialised);
        cluster.kill(0).await;
        cluster.start(0).await;
        wait_serving_v3(&cluster, 0, true).await;
        let mut midnight = None;
        for node in 1..6 {
            if node == 3
                && let Some(lead) = midnight_in
            {
                let t_m = now_ms() + lead.as_millis() as i64;
                midnight = Some((t_m, 10 * DAY_MS - t_m.rem_euclid(DAY_MS)));
            }
            if node >= 3
                && let Some((_, offset)) = midnight
            {
                cluster.nodes[node].cfg.usage_clock_offset_ms = offset;
            }
            let role = if node < 3 { "controller" } else { "worker" };
            let token = invite_v3(&cluster, 0, role).await;
            cluster
                .try_join(node, 0, &token)
                .await
                .unwrap_or_else(|e| panic!("join node {node}: {e}"));
            cluster.kill(node).await;
            cluster.start(node).await;
            wait_serving_v3(&cluster, node, node < 3).await;
        }
        wait_until(LONG, "three voting controllers", || async {
            let leader = cluster.nodes.iter().find_map(|node| {
                let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
                raft.leader()?.is_self.then_some(raft)
            })?;
            (leader.membership().voters.len() == 3).then_some(())
        })
        .await;
        let fx = Fx {
            cluster,
            _slot: Some(slot),
            midnight,
        };
        let specs = sizes();
        for (n, spec) in specs.iter().enumerate() {
            fx.inject(n, spec).await;
        }
        for (n, spec) in specs.iter().enumerate() {
            fx.wait_applied(n, spec).await;
        }
        fx
    }

    /// Makes node `n` report exactly `spec` (the way `v3_placement.rs` sizes its machines).
    async fn inject(&self, n: usize, spec: &Spec) {
        wait_until(SHORT, &format!("node {n} measured its facts"), || async {
            let raw = self.cluster.nodes[n]
                .node
                .as_ref()?
                .local
                .get(keys::FACTS)
                .ok()??;
            serde_json::from_slice::<FactsReport>(&raw).ok().map(|_| ())
        })
        .await;
        let raw = serde_json::to_vec(&spec.report()).unwrap();
        self.cluster.nodes[n]
            .node
            .as_ref()
            .expect("node is up")
            .local
            .put(keys::FACTS, &raw)
            .expect("write facts");
    }

    async fn wait_applied(&self, n: usize, spec: &Spec) {
        let path = format!("/v3/machines/{}", self.cluster.nodes[n].id());
        let expected = (spec.cpu_milli as i64, spec.memory as i64, spec.disk as i64);
        wait_until(LONG, &format!("node {n} shows its size"), || async {
            let machine = self.api().await.get(&path).await.ok()?;
            let r = mach::four(&machine["resources"]);
            (r[0] == expected && r[1] == expected).then_some(())
        })
        .await;
    }

    fn leader_index(&self) -> Option<usize> {
        self.cluster.nodes.iter().find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(node.idx)
        })
    }

    async fn leader(&self) -> usize {
        wait_until(LONG, "a leader", || async { self.leader_index() }).await
    }

    /// The admin API (Unix socket, local admin) of the current leader.
    async fn api(&self) -> Admin {
        self.cluster.admin_of(self.leader().await)
    }

    async fn deploy(&self, resources: Vec<Value>) -> Value {
        let shown = resources.clone();
        self.api()
            .await
            .post("/v3/deploy", json!({"resources": resources}))
            .await
            .unwrap_or_else(|e| panic!("deploy {shown:?} refused: {e}"))
    }

    async fn events(&self, types: &str) -> Vec<Value> {
        self.api()
            .await
            .list_all(&format!("/v3/events?types={types}"))
            .await
            .unwrap_or_else(|e| panic!("GET /v3/events?types={types}: {e}"))
    }

    fn state_db(&self, idx: usize) -> PathBuf {
        self.cluster.nodes[idx].cfg.state_db()
    }
}

// ───────────────────────────────────────── declarations ─────────────────────────────────────────

fn app(id: &str, cpu_milli: u64, mem: u64, labels: Value) -> Value {
    let cpu = cpu_milli as f64 / 1000.0;
    json!({"kind": "app", "spec": {
        "id": id, "image": {"ref": format!("fixtures/{id}:1")}, "port": null, "scale": 1,
        "reserved_cpu": cpu, "reserved_memory": mem, "max_cpu": cpu * 2.0, "max_memory": mem * 2,
        "labels": labels, "stop_timeout": 1_000,
    }})
}

fn usage_webhook(url: &str) -> Value {
    json!({"kind": "usage_webhook", "spec": {
        "url": url, "secret": {"secret": "usage-key"}, "every": EVERY_MS, "split_by": null,
    }})
}

async fn set_secret(admin: &Admin) {
    admin
        .put("/v3/secrets/usage-key", json!({"value": SECRET}))
        .await
        .unwrap_or_else(|e| panic!("set the usage secret: {e}"));
}

// ───────────────────────────────────────── observations ─────────────────────────────────────────

/// The observations of one test: each is printed, a false one is kept and fails the test at the
/// end.
#[derive(Default)]
struct Obs {
    fails: Vec<String>,
}

impl Obs {
    fn check(&mut self, ok: bool, what: impl Into<String>) {
        let what = what.into();
        println!("{} {what}", if ok { "OK  " } else { "FAIL" });
        if !ok {
            self.fails.push(what);
        }
    }

    fn finish(self) {
        assert!(
            self.fails.is_empty(),
            "VUSE-003: {} observation(s) were false:\n{}",
            self.fails.len(),
            self.fails.join("\n")
        );
    }
}

fn note(what: impl AsRef<str>) {
    println!("OBS  {}", what.as_ref());
}

fn event_ts(events: &[Value], ty: &str, app: &str) -> Vec<i64> {
    events
        .iter()
        .filter(|e| e["type"] == ty && e["data"]["app_id"] == app)
        .filter_map(|e| e["timestamp"].as_i64())
        .collect()
}

/// The time of the newest seal the receiver has heard of. Only a machine's record ends at the
/// seal's own time; an app's or a job's record ends where its usage was measured, up to a grace
/// (at most 2 s) before the seal, so it is not a seal time and is left out.
fn latest_seal(rx: &ur::UsageReceiver) -> Option<i64> {
    ur::unique_batches(&rx.requests())
        .ok()?
        .iter()
        .flat_map(|b| &b.records)
        .filter(|r| r.kind == "machine")
        .map(|r| r.end)
        .max()
}

/// The ids of the batches the receiver answered `503` at least once: the batches that were
/// undelivered at some time.
fn refused_ids(reqs: &[ur::Received]) -> BTreeSet<String> {
    reqs.iter()
        .filter(|r| r.answered == Some(ur::Answered::Status(503)))
        .filter_map(|r| r.batch_id())
        .collect()
}

/// The `end` of the record of the app `id` that sat in an undelivered batch (the newest, should
/// there be several), whichever batch that was.
fn undelivered_end(batches: &[ur::Batch], refused: &BTreeSet<String>, id: &str) -> Option<i64> {
    ur::records_of(batches, "app", id)
        .iter()
        .filter(|r| refused.contains(&r.batch))
        .map(|r| r.end)
        .max()
}

async fn sleep_until_ms(t: i64) {
    let d = t - now_ms();
    if d > 0 {
        tokio::time::sleep(Duration::from_millis(d as u64)).await;
    }
}

/// A test that must not see the real 00:00 UTC (the machine rows of apply are kept by the real
/// day) waits for it when it is closer than `need`.
async fn clear_of_real_midnight(need: Duration) {
    let left = DAY_MS - now_ms().rem_euclid(DAY_MS);
    if left < need.as_millis() as i64 + 30_000 {
        note(format!(
            "real 00:00 UTC is {left} ms away: waiting for it to pass before the run"
        ));
        tokio::time::sleep(Duration::from_millis(left as u64 + 5_000)).await;
    }
}

/// A key of the seal a batch belongs to: the largest `end` of its records. It is the seal's own
/// time for a batch with a machine record, and up to 2 s before it for a batch of apps only; two
/// batches of different seals never share it.
fn seal_end(body: &[u8]) -> Option<i64> {
    ur::Batch::parse(body)
        .ok()?
        .records
        .iter()
        .map(|r| r.end)
        .max()
}

fn sha16(b: &[u8]) -> String {
    hex::encode(&aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, b).as_ref()[..8])
}

/// `(placed, stopped)` oracle input of every app of the event log, with `from` the first
/// instant metered for delivery.
async fn lives(admin: &Admin) -> Vec<ur::PodLife> {
    ur::pod_lives(&ur::pod_events(admin).await)
}

/// Stops `apps`, waits until every pod of the event log has stopped, two seals have followed
/// the last stop and nothing is undelivered; returns the pod lives and the deduplicated batches.
async fn stop_and_collect(
    fx: &Fx,
    rx: &ur::UsageReceiver,
    admin: &Admin,
    apps: &[String],
    expected_pods: usize,
    o: &mut Obs,
) -> (Vec<ur::PodLife>, Vec<ur::Batch>) {
    for a in apps {
        admin
            .post(&format!("/v3/apps/{a}:stop"), json!({}))
            .await
            .unwrap_or_else(|e| panic!("stop {a}: {e}"));
    }
    let lv = wait_until(LONG, "every pod stopped", || async {
        let l = lives(admin).await;
        (l.len() >= expected_pods && l.iter().all(|l| l.stopped.is_some())).then_some(l)
    })
    .await;
    let last_stop = lv.iter().filter_map(|l| l.stopped).max().unwrap();
    let end = Instant::now() + Duration::from_secs(120);
    let mut heard = false;
    let mut last_print = Instant::now();
    while Instant::now() < end {
        if latest_seal(rx).is_some_and(|s| s >= last_stop + 12_000) {
            heard = true;
            break;
        }
        if last_print.elapsed() >= Duration::from_secs(20) {
            last_print = Instant::now();
            note(format!(
                "waiting for two seals after the last stop ({} ms ago): newest record end {:+?} ms from the last stop; {} requests; usage.sealed_at on the controllers {:?}",
                now_ms() - last_stop,
                latest_seal(rx).map(|s| s - last_stop),
                rx.count(),
                (0..3)
                    .map(|n| counts(&fx.state_db(n))
                        .and_then(|k| k.sealed_at)
                        .map(|s| s - last_stop))
                    .collect::<Vec<_>>()
            ));
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    if !heard {
        let reqs = rx.requests();
        let status = fx.api().await.get("/v3/usage-webhook").await;
        o.check(
            false,
            format!(
                "two seals were heard after the last stop within 120 s: newest record end {:+?} ms from the last stop; {} requests, the last {:?} ms ago, answered {:?}; usage tables on the controllers {:?}; GET /v3/usage-webhook {status:?}",
                latest_seal(rx).map(|s| s - last_stop),
                reqs.len(),
                reqs.last().map(|r| now_ms() - r.at_ms),
                reqs.last().map(|r| r.answered.clone()),
                (0..3).map(|n| counts(&fx.state_db(n))).collect::<Vec<_>>()
            ),
        );
    }
    let end = Instant::now() + Duration::from_secs(60);
    let mut undelivered = Value::Null;
    while Instant::now() < end {
        if let Ok(u) = fx.api().await.get("/v3/usage-webhook").await {
            undelivered = u["undelivered"].clone();
            if undelivered == 0 {
                break;
            }
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    o.check(
        undelivered == 0,
        format!("nothing is undelivered after the last stop (undelivered {undelivered})"),
    );
    let batches = ur::unique_batches(&rx.requests()).expect("every body parses");
    (lv, batches)
}

// ───────────────────────────────────────── reading state.db ─────────────────────────────────────────

#[derive(Clone, Debug, PartialEq, Eq)]
struct OutRow {
    seq: i64,
    sealed_at: i64,
    len: usize,
    sha: String,
}

impl OutRow {
    fn show(&self) -> String {
        format!("{}:{}:{}", self.seq, self.len, self.sha)
    }
}

fn show_rows(rows: &[OutRow]) -> String {
    format!(
        "[{}]",
        rows.iter().map(OutRow::show).collect::<Vec<_>>().join(" ")
    )
}

/// What one controller's `state.db` holds, read in one transaction.
#[derive(Clone, Debug)]
struct Snap {
    at_ms: i64,
    sealed_at: Option<i64>,
    outbox: Vec<OutRow>,
    days: i64,
    days_late: i64,
    busy_keys: i64,
}

fn snap(path: &Path, late: &str) -> Option<Snap> {
    let c = db::open(path).ok()?;
    let tx = c.unchecked_transaction().ok()?;
    let at_ms = now_ms();
    let sealed_at: Option<i64> = tx
        .query_row(
            "SELECT sealed_at FROM usage_webhook WHERE id = 1",
            [],
            |r| r.get(0),
        )
        .optional()
        .ok()?
        .flatten();
    let outbox = {
        let mut st = tx
            .prepare("SELECT seq, sealed_at, body FROM usage_outbox ORDER BY seq")
            .ok()?;
        let rows = st
            .query_map([], |r| {
                let body: Vec<u8> = r.get(2)?;
                Ok(OutRow {
                    seq: r.get(0)?,
                    sealed_at: r.get(1)?,
                    len: body.len(),
                    sha: sha16(&body),
                })
            })
            .ok()?;
        rows.collect::<Result<Vec<_>, _>>().ok()?
    };
    let days: i64 = tx
        .query_row("SELECT COUNT(*) FROM usage_days", [], |r| r.get(0))
        .ok()?;
    let days_late: i64 = tx
        .query_row(
            "SELECT COUNT(*) FROM usage_days WHERE kind = 'app' AND resource_id = ?1",
            [late],
            |r| r.get(0),
        )
        .ok()?;
    let busy_keys: i64 = tx
        .query_row(
            "SELECT COUNT(*) FROM usage_key WHERE busy_seq IS NOT NULL",
            [],
            |r| r.get(0),
        )
        .ok()?;
    Some(Snap {
        at_ms,
        sealed_at,
        outbox,
        days,
        days_late,
        busy_keys,
    })
}

/// Row counts of the usage tables of one `state.db`.
#[derive(Clone, Debug, Default)]
struct Counts {
    outbox: i64,
    outbox_seqs: Vec<i64>,
    days: i64,
    keys: i64,
    webhook: i64,
    series: Option<(i64, i64)>,
    sealed_at: Option<i64>,
}

fn counts(path: &Path) -> Option<Counts> {
    let c = db::open(path).ok()?;
    let tx = c.unchecked_transaction().ok()?;
    let n = |sql: &str| tx.query_row(sql, [], |r| r.get::<_, i64>(0)).ok();
    let outbox_seqs = {
        let mut st = tx
            .prepare("SELECT seq FROM usage_outbox ORDER BY seq")
            .ok()?;
        let rows = st.query_map([], |r| r.get::<_, i64>(0)).ok()?;
        rows.collect::<Result<Vec<_>, _>>().ok()?
    };
    Some(Counts {
        outbox: n("SELECT COUNT(*) FROM usage_outbox")?,
        outbox_seqs,
        days: n("SELECT COUNT(*) FROM usage_days")?,
        keys: n("SELECT COUNT(*) FROM usage_key")?,
        webhook: n("SELECT COUNT(*) FROM usage_webhook")?,
        series: tx
            .query_row(
                "SELECT series, next_seq FROM usage_series WHERE id = 1",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .ok()?,
        sealed_at: tx
            .query_row(
                "SELECT sealed_at FROM usage_webhook WHERE id = 1",
                [],
                |r| r.get::<_, Option<i64>>(0),
            )
            .optional()
            .ok()?
            .flatten(),
    })
}

/// `(kind, resource_id, updated_at_ms)` of every row of `usage_days`.
fn day_rows(path: &Path) -> Option<Vec<(String, String, i64)>> {
    let c = db::open(path).ok()?;
    let mut st = c
        .prepare("SELECT kind, resource_id, updated_at_ms FROM usage_days ORDER BY rowid")
        .ok()?;
    let rows = st
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
        .ok()?;
    rows.collect::<Result<Vec<_>, _>>().ok()
}

// ═══════════════════ the outage ═══════════════════

/// The receiver's script of the outage: `200` for the first three batches (windows), `503` for
/// every later one until [`Gate::recover`], then `200`. A retry of a batch gets the answer of its
/// seal.
#[derive(Default)]
struct Gate {
    good: Mutex<Vec<i64>>,
    first_failed: AtomicI64,
    first_failed_id: Mutex<Option<String>>,
    recovered: AtomicBool,
}

impl Gate {
    fn reply(&self, r: &ur::Received) -> ur::Reply {
        if self.recovered.load(Ordering::SeqCst) {
            return ur::Reply::status(200);
        }
        let Some(end) = seal_end(&r.body) else {
            return ur::Reply::status(200);
        };
        let mut good = self.good.lock().unwrap();
        if good.contains(&end) {
            return ur::Reply::status(200);
        }
        if good.len() < 3 {
            good.push(end);
            return ur::Reply::status(200);
        }
        if self
            .first_failed
            .compare_exchange(0, end, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            *self.first_failed_id.lock().unwrap() = r.batch_id();
        }
        ur::Reply::status(503)
    }

    fn first_failed(&self) -> Option<i64> {
        match self.first_failed.load(Ordering::SeqCst) {
            0 => None,
            t => Some(t),
        }
    }
}

/// What one controller must show from the second failed window to the last.
#[derive(Default)]
struct Track {
    base: Option<Snap>,
    extra: Option<OutRow>,
    outbox_bad: usize,
    days_bad: usize,
    samples: usize,
    max_late_rows: i64,
}

impl Track {
    fn observe(&mut self, node: usize, s: &Snap, f: usize, late_t: Option<i64>, o: &mut Obs) {
        self.samples += 1;
        if self.base.is_none() {
            self.base = Some(s.clone());
            note(format!(
                "controller {node}, failed window {f}: base outbox {}; usage_days {} rows",
                show_rows(&s.outbox),
                s.days
            ));
        }
        let b = self.base.clone().unwrap();
        let after = late_t.is_some_and(|t| s.at_ms >= t);
        if s.outbox != b.outbox {
            let n = b.outbox.len();
            let one_more = s.outbox.len() == n + 1
                && s.outbox[..n] == b.outbox[..]
                && s.outbox[n].seq > b.outbox.last().map_or(0, |r| r.seq);
            let ok = after && one_more && self.extra.as_ref().is_none_or(|e| *e == s.outbox[n]);
            if ok {
                if self.extra.is_none() {
                    self.extra = Some(s.outbox[n].clone());
                    note(format!(
                        "controller {node}, failed window {f}: the app deployed during the outage is in a new batch: outbox {}",
                        show_rows(&s.outbox)
                    ));
                }
            } else {
                self.outbox_bad += 1;
                if self.outbox_bad <= 3 {
                    o.check(
                        false,
                        format!(
                            "controller {node}, failed window {f}, t={}: the rows of usage_outbox changed: {} (base {}; app deployed {})",
                            s.at_ms,
                            show_rows(&s.outbox),
                            show_rows(&b.outbox),
                            if after { "yes" } else { "not yet" }
                        ),
                    );
                }
            }
        } else if self.extra.is_some() {
            self.outbox_bad += 1;
            if self.outbox_bad <= 3 {
                o.check(
                    false,
                    format!(
                        "controller {node}, failed window {f}: the new row of usage_outbox went away"
                    ),
                );
            }
        }
        // usage_days: without the app deployed during the outage, the count never changes;
        // the app's own rows are what the deployment adds.
        let excl = s.days - s.days_late;
        let base_excl = b.days - b.days_late;
        self.max_late_rows = self.max_late_rows.max(s.days_late);
        let grew_before = !after && s.days_late == 0 && s.days != b.days;
        if excl != base_excl || grew_before {
            self.days_bad += 1;
            if self.days_bad <= 3 {
                o.check(
                    false,
                    format!(
                        "controller {node}, failed window {f}, t={}: usage_days has {} rows ({} outside the late app), base {} ({})",
                        s.at_ms, s.days, excl, b.days, base_excl
                    ),
                );
            }
        }
    }
}

const LATE: &str = "ob-late";

fn outage_spec(i: usize) -> (u64, u64) {
    (250 + 50 * i as u64, (64 + 16 * i as u64) * MIB)
}

/// VUSE-003, the outage: the receiver answers `200` for 3 windows, `503` for 30, then `200`.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn a_receiver_that_is_down_keeps_the_outbox_still_and_widens_the_records() {
    clear_of_real_midnight(Duration::from_secs(16 * 60)).await;
    let fx = Fx::start(240, with_webhook).await;
    let mut o = Obs::default();
    let rx = ur::UsageReceiver::start(cw::trusted_acceptor()).await;
    let gate = Arc::new(Gate::default());
    {
        let g = gate.clone();
        rx.script(move |r| g.reply(r));
    }
    let admin = fx.api().await;
    set_secret(&admin).await;

    // The webhook and the 8 apps of one pod each commit in one entry: its time is the deploy.
    let mut resources = vec![usage_webhook(&rx.url)];
    let names: Vec<String> = (0..8).map(|i| format!("ob-{i}")).collect();
    for (i, n) in names.iter().enumerate() {
        let (cpu, mem) = outage_spec(i);
        resources.push(app(n, cpu, mem, json!({"env": "vuse003"})));
    }
    let deployed = fx.deploy(resources).await;
    let created = fx.events("app.created").await;
    let since = names
        .iter()
        .flat_map(|a| event_ts(&created, "app.created", a))
        .min()
        .expect("app.created events");
    let t0 = since;
    note(format!(
        "deploy: UsageWebhook (every {EVERY_MS} ms, split_by null) and 8 apps of one pod; answered {deployed}; t0 = {since}"
    ));

    // ───── the windows, sampled twice a second on the three controllers ─────
    let mut seals: BTreeSet<i64> = BTreeSet::new();
    let mut track: Vec<Track> = (0..3).map(|_| Track::default()).collect();
    let mut all: Vec<(usize, usize, Snap)> = Vec::new(); // (controller, failed window, snapshot)
    let mut late_t: Option<i64> = None;
    let mut late_f = 0usize;
    let mut last_f = 0usize;
    let flip_ms;
    let mut first_failed_ms = 0i64;
    let phase = Instant::now() + Duration::from_secs(480);
    loop {
        assert!(
            Instant::now() < phase,
            "the outage did not reach its 31st failed seal within 480 s (seals seen {}; first failed {:?})",
            seals.len(),
            gate.first_failed()
        );
        let mut newest = 0usize;
        let mut line = Vec::new();
        for n in 0..3 {
            let Some(s) = snap(&fx.state_db(n), LATE) else {
                continue;
            };
            if let Some(sa) = s.sealed_at {
                seals.insert(sa);
            }
            let f = gate
                .first_failed()
                .zip(s.sealed_at)
                .filter(|(ff, sa)| sa >= ff)
                .map(|(ff, sa)| seals.range(ff..=sa).count());
            if let Some(f) = f {
                if first_failed_ms == 0 {
                    first_failed_ms = s.at_ms;
                }
                newest = newest.max(f);
                if (2..=30).contains(&f) {
                    track[n].observe(n, &s, f, late_t, &mut o);
                }
                line.push(format!(
                    "c{n} outbox {} days {}({} late) busy keys {}",
                    show_rows(&s.outbox),
                    s.days,
                    s.days_late,
                    s.busy_keys
                ));
                all.push((n, f, s));
            }
        }
        if newest != last_f {
            last_f = newest;
            note(format!(
                "failed window {newest} (seals so far {}): {}",
                seals.len(),
                line.join(" | ")
            ));
        }
        if newest >= 15 && late_t.is_none() {
            late_t = Some(now_ms());
            late_f = newest;
            let r = fx
                .deploy(vec![app(LATE, 250, 64 * MIB, json!({"env": "vuse003"}))])
                .await;
            note(format!(
                "failed window {newest}: {LATE} (1 pod) deployed during the outage: {r}"
            ));
        }
        if newest >= 31 {
            gate.recovered.store(true, Ordering::SeqCst);
            flip_ms = now_ms();
            break;
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    let status_at_flip = admin.get("/v3/usage-webhook").await.unwrap();
    note(format!(
        "the receiver answers 200 again from {flip_ms}, 31st failed seal reached {} ms after the first failed answer; GET /v3/usage-webhook: {status_at_flip}",
        flip_ms - first_failed_ms
    ));

    // ───── what the windows showed ─────
    let first_failed = gate.first_failed().unwrap();
    let in_range = |f: usize| (2..=30).contains(&f);
    let windows_seen: BTreeSet<usize> = all
        .iter()
        .map(|(_, f, _)| *f)
        .filter(|f| in_range(*f))
        .collect();
    o.check(
        windows_seen.len() == 29,
        format!(
            "failed windows 2 to 30 were all sampled ({} distinct windows; first failed seal {first_failed})",
            windows_seen.len()
        ),
    );
    for n in 0..3 {
        let t = &track[n];
        o.check(
            t.samples >= 29 && t.outbox_bad == 0,
            format!(
                "controller {n}: from the second failed window to the last (window 30) the rows of usage_outbox are the same rows (same seq values, same bodies): {} samples, {} different; base {}; the new row {:?}",
                t.samples,
                t.outbox_bad,
                t.base.as_ref().map(|b| show_rows(&b.outbox)).unwrap_or_default(),
                t.extra.as_ref().map(OutRow::show)
            ),
        );
        o.check(
            t.days_bad == 0,
            format!(
                "controller {n}: the row count of usage_days does not grow: {} samples; base {} rows; rows of {LATE} at most {}; {} samples outside the base",
                t.samples,
                t.base.as_ref().map_or(-1, |b| b.days),
                t.max_late_rows,
                t.days_bad
            ),
        );
        o.check(
            t.extra.is_some(),
            format!(
                "controller {n}: the app deployed in failed window {late_f} adds a row to usage_outbox ({:?})",
                t.extra.as_ref().map(OutRow::show)
            ),
        );
    }
    // The same rows on the three controllers at the end of the outage.
    let last_rows: Vec<Vec<OutRow>> = (0..3)
        .map(|n| {
            all.iter()
                .rev()
                .find(|(c, f, _)| *c == n && in_range(*f))
                .map(|(_, _, s)| s.outbox.clone())
                .unwrap_or_default()
        })
        .collect();
    // At the end of the outage each controller holds the rows of its second failed window and
    // the one row the app deployed during the outage added (how many rows the second failed
    // window held is whatever the cluster sealed by then, one or more).
    for n in 0..3 {
        let expected: Vec<OutRow> = track[n]
            .base
            .iter()
            .flat_map(|b| b.outbox.iter().cloned())
            .chain(track[n].extra.iter().cloned())
            .collect();
        o.check(
            !expected.is_empty() && last_rows[n] == expected,
            format!(
                "controller {n}: at the end of the outage usage_outbox holds the rows of the second failed window plus the one row of {LATE}: {} (expected {})",
                show_rows(&last_rows[n]),
                show_rows(&expected)
            ),
        );
    }
    note(format!(
        "the three controllers hold the same rows at the end of the outage: {} ({:?})",
        last_rows.iter().all(|r| *r == last_rows[0]),
        last_rows.iter().map(|r| show_rows(r)).collect::<Vec<_>>()
    ));
    // Row counts per window, for the record.
    for f in 1..=31usize {
        let rows: Vec<String> = (0..3)
            .map(|n| {
                let v: Vec<&Snap> = all
                    .iter()
                    .filter(|(c, ff, _)| *c == n && *ff == f)
                    .map(|(_, _, s)| s)
                    .collect();
                match (v.first(), v.last()) {
                    (Some(a), Some(z)) => format!(
                        "c{n}: outbox {}->{} rows, usage_days {}->{} ({} of {LATE}), {} samples",
                        a.outbox.len(),
                        z.outbox.len(),
                        a.days,
                        z.days,
                        z.days_late,
                        v.len()
                    ),
                    _ => format!("c{n}: no sample"),
                }
            })
            .collect();
        note(format!("window {f}: {}", rows.join(" | ")));
    }

    // ───── the recovery ─────
    let first_failed_id = gate
        .first_failed_id
        .lock()
        .unwrap()
        .clone()
        .expect("the id of the first failed batch");
    let wide_at_least = 29 * EVERY_MS;
    // Every undelivered batch keeps its own delivery backoff (1 s doubling to 5 min), so after
    // the outage the first acknowledgement can come up to 5 minutes after the receiver answers
    // `200` again; the wide records follow at the seal after it.
    let recovered = wait_until(
        Duration::from_secs(720),
        "the backlog delivered and every app's wide record received",
        || async {
            let u = admin.get("/v3/usage-webhook").await.ok()?;
            if u["undelivered"] != 0 {
                return None;
            }
            let reqs = rx.requests();
            let b = ur::unique_batches(&reqs).ok()?;
            let refused = refused_ids(&reqs);
            let done_apps = names.iter().all(|a| {
                ur::records_of(&b, "app", a)
                    .iter()
                    .any(|r| r.end - r.start >= wide_at_least)
            });
            // The late app's wide record starts where its undelivered record ended.
            let late_recs = ur::records_of(&b, "app", LATE);
            let done_late = match undelivered_end(&b, &refused, LATE) {
                Some(e) => late_recs.iter().any(|r| r.start == e),
                None => late_recs.iter().any(|r| r.end - r.start >= 14 * EVERY_MS),
            };
            (done_apps && done_late).then_some(u)
        },
    )
    .await;
    let recovery_ms = now_ms();
    note(format!(
        "recovered {} s after the receiver answered 200 again: GET /v3/usage-webhook {recovered}",
        (recovery_ms - flip_ms) as f64 / 1000.0
    ));
    let events = fx
        .events("usage.delivery_failing,usage.delivery_recovered")
        .await;
    note(format!(
        "usage.delivery_failing / usage.delivery_recovered events: {}",
        events
            .iter()
            .map(|e| format!("{} {} {}", e["type"], e["timestamp"], e["data"]))
            .collect::<Vec<_>>()
            .join("; ")
    ));

    let mut stop_apps = names.clone();
    stop_apps.push(LATE.to_string());
    let (lv, batches) = stop_and_collect(&fx, &rx, &admin, &stop_apps, 9, &mut o).await;
    let reqs = rx.requests();
    note(format!(
        "the receiver got {} requests, {} distinct batches, {} records",
        reqs.len(),
        batches.len(),
        batches.iter().map(|b| b.records.len()).sum::<usize>()
    ));

    // The batch of the first failed window and the batch the late app is in.
    let b4 = batches.iter().find(|b| b.id == first_failed_id);
    note(format!(
        "first failed batch {first_failed_id}: {} records, {} requests, answered {:?}, at {:?}",
        b4.map_or(0, |b| b.records.len()),
        b4.map_or(0, |b| b.attempts),
        reqs.iter()
            .filter(|r| r.batch_id().as_deref() == Some(first_failed_id.as_str()))
            .map(|r| r.answered.clone())
            .collect::<Vec<_>>(),
        reqs.iter()
            .filter(|r| r.batch_id().as_deref() == Some(first_failed_id.as_str()))
            .map(|r| r.at_ms - first_failed_ms)
            .collect::<Vec<_>>()
    ));
    let refused = refused_ids(&reqs);
    note(format!(
        "batches the receiver refused at least once: {refused:?}; batches holding records of {LATE}: {:?}",
        batches
            .iter()
            .filter(|b| b.records.iter().any(|r| r.resource_id == LATE))
            .map(|b| (&b.id, b.records.len()))
            .take(3)
            .collect::<Vec<_>>()
    ));
    // The row the app deployed during the outage added is a new batch (not one of the rows of
    // the second failed window) that holds that app's record. Other records in it are not
    // asserted, only shown.
    for n in 0..3 {
        let Some(row) = track[n].extra.as_ref() else {
            continue;
        };
        let suffix = format!(".{}", row.seq);
        let b = batches.iter().find(|b| b.id.ends_with(&suffix));
        let base_seqs: Vec<i64> = track[n]
            .base
            .iter()
            .flat_map(|s| s.outbox.iter().map(|r| r.seq))
            .collect();
        o.check(
            !base_seqs.contains(&row.seq)
                && b.is_some_and(|b| {
                    b.records
                        .iter()
                        .any(|r| r.kind == "app" && r.resource_id == LATE)
                }),
            format!(
                "controller {n}: the new row {} of usage_outbox (rows of the second failed window had seq {base_seqs:?}) is a new batch that holds the record of {LATE}: {:?}",
                row.seq,
                b.map(|b| (
                    &b.id,
                    b.records
                        .iter()
                        .map(|r| (r.kind.clone(), r.resource_id.clone(), r.start - t0, r.end - t0))
                        .collect::<Vec<_>>()
                ))
            ),
        );
    }

    // Each app: exactly one record that covers the outage, starting where its undelivered record
    // ended (whichever undelivered batch held that record).
    for a in &names {
        let recs: Vec<&ur::Record> = {
            let mut v = ur::records_of(&batches, "app", a);
            v.sort_by_key(|r| (r.start, r.end));
            v
        };
        let wide: Vec<&&ur::Record> = recs
            .iter()
            .filter(|r| r.end - r.start >= wide_at_least)
            .collect();
        let und_end = undelivered_end(&batches, &refused, a);
        let und_batches: Vec<&str> = recs
            .iter()
            .filter(|r| refused.contains(&r.batch))
            .map(|r| r.batch.as_str())
            .collect();
        note(format!(
            "{a}: records (start,end,end-start) {:?}; in refused batches {und_batches:?}",
            recs.iter()
                .map(|r| (r.start - t0, r.end - t0, r.end - r.start))
                .collect::<Vec<_>>()
        ));
        o.check(
            wide.len() == 1 && und_end.is_some() && und_end == Some(wide[0].start),
            format!(
                "{a}: exactly one record covers the outage: {} record(s) of at least 29 windows; its start {:?} is the end of the undelivered record {und_end:?} (in {und_batches:?}); its end - start {:?} ms = {:?} windows",
                wide.len(),
                wide.first().map(|r| r.start - t0),
                wide.first().map(|r| r.end - r.start),
                wide.first().map(|r| (r.end - r.start) as f64 / EVERY_MS as f64)
            ),
        );
    }
    {
        let recs = ur::records_of(&batches, "app", LATE);
        note(format!(
            "{LATE}: records (start,end,end-start) {:?}",
            recs.iter()
                .map(|r| (r.start - t0, r.end - t0, r.end - r.start))
                .collect::<Vec<_>>()
        ));
    }

    // The sums against the event log.
    let all_apps: Vec<(String, u64, u64)> = names
        .iter()
        .enumerate()
        .map(|(i, a)| (a.clone(), outage_spec(i).0, outage_spec(i).1))
        .chain(std::iter::once((LATE.to_string(), 250, 64 * MIB)))
        .collect();
    for (a, cpu, mem) in &all_apps {
        let exp = ur::expected(&lv, a, *cpu, *mem, Some(since), None);
        let got = ur::sums_of(&batches, "app", a);
        for line in ur::check_sums(&got, &exp, *cpu, *mem) {
            o.check(
                line.ok && exp.intervals == 1,
                format!(
                    "{a}: after deduplicating on id, the sum of the records equals the event-log oracle ({} pod interval): {line}",
                    exp.intervals
                ),
            );
        }
    }
    let conflicts = ur::id_body_conflicts(&reqs);
    o.check(
        conflicts.is_empty(),
        format!("one body per batch id {conflicts:?}"),
    );
    let gaps = ur::continuity_problems_by_time(&batches);
    o.check(
        gaps.is_empty(),
        format!("for each resource the start of a record equals the end of the one before in time {gaps:?}"),
    );
    let zeros = ur::zero_usage_problems(&batches);
    o.check(zeros.is_empty(), format!("no usage holds a zero {zeros:?}"));
    o.finish();
}

// ═══════════════════ midnight ═══════════════════

#[derive(Clone, Debug)]
struct MidRow {
    day: String,
    resource: String,
    machine: String,
    pod_ms: i64,
    cpu: i64,
    mem: i64,
    dirty: i64,
}

#[derive(Clone, Debug)]
struct Mid {
    rows: Vec<MidRow>,
    /// `usage_report.settled_ms` per machine (the machine's usage clock).
    settled: BTreeMap<String, i64>,
    /// `(resource, busy_seq, through)` of the `usage_key` rows of kind `app`.
    keys: Vec<(String, Option<i64>, i64)>,
}

fn read_mid(path: &Path) -> Option<Mid> {
    let c = db::open(path).ok()?;
    let tx = c.unchecked_transaction().ok()?;
    let rows = {
        let mut st = tx
            .prepare(
                "SELECT day, resource_id, machine_id, pod_ms, cpu_reserved_core_ms,
                        memory_reserved_mib_ms, dirty
                 FROM usage_days WHERE kind = 'app' ORDER BY day, resource_id, machine_id",
            )
            .ok()?;
        let it = st
            .query_map([], |r| {
                Ok(MidRow {
                    day: r.get(0)?,
                    resource: r.get(1)?,
                    machine: r.get(2)?,
                    pod_ms: r.get(3)?,
                    cpu: r.get(4)?,
                    mem: r.get(5)?,
                    dirty: r.get(6)?,
                })
            })
            .ok()?;
        it.collect::<Result<Vec<_>, _>>().ok()?
    };
    let settled = {
        let mut st = tx
            .prepare("SELECT machine, settled_ms FROM usage_report")
            .ok()?;
        let it = st
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))
            .ok()?;
        it.collect::<Result<BTreeMap<_, _>, _>>().ok()?
    };
    let keys = {
        let mut st = tx
            .prepare(
                "SELECT resource_id, busy_seq, through FROM usage_key WHERE kind = 'app'
                 ORDER BY resource_id",
            )
            .ok()?;
        let it = st
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
            .ok()?;
        it.collect::<Result<Vec<_>, _>>().ok()?
    };
    Some(Mid {
        rows,
        settled,
        keys,
    })
}

fn day_sums(rows: &[&MidRow]) -> BTreeMap<String, i64> {
    let mut m = BTreeMap::new();
    m.insert("pod_ms".to_string(), rows.iter().map(|r| r.pod_ms).sum());
    m.insert(
        "cpu_reserved_core_ms".to_string(),
        rows.iter().map(|r| r.cpu).sum(),
    );
    m.insert(
        "memory_reserved_mib_ms".to_string(),
        rows.iter().map(|r| r.mem).sum(),
    );
    m
}

/// An oracle for one pod over `ms` milliseconds.
fn interval(ms: i64, cpu_milli: u64, mem: u64) -> ur::Expected {
    ur::Expected {
        intervals: 1,
        pod_ms: ms,
        cpu_reserved_core_ms: ms as f64 * cpu_milli as f64 / 1000.0,
        memory_reserved_mib_ms: ms as f64 * mem as f64 / MIB as f64,
    }
}

/// VUSE-003, midnight: with the usage clock of the workers offset so that 00:00 UTC falls inside
/// the run.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn a_settle_that_crosses_midnight_is_split_and_the_earlier_day_is_deleted() {
    clear_of_real_midnight(Duration::from_secs(10 * 60)).await;
    // The usage clock of the three workers is `offset` ahead of the real one: the offset clock
    // reads 00:00 UTC of a day ten days ahead at real time `t_m`, 170 s after the first worker
    // starts (`NodeConfig::usage_clock_offset_ms`, set before the workers' last start).
    let fx = Fx::start_with(241, with_webhook, Some(Duration::from_secs(170))).await;
    let mut o = Obs::default();
    let rx = ur::UsageReceiver::start(cw::trusted_acceptor()).await;
    let admin = fx.api().await;
    set_secret(&admin).await;
    let (t_m, offset) = fx.midnight.expect("the workers' clock was offset");
    let m_off = t_m + offset;
    assert_eq!(m_off.rem_euclid(DAY_MS), 0);
    let (d1, d2) = (day_of(m_off - 1), day_of(m_off));
    note(format!(
        "usage clock offset of the workers {offset} ms; 00:00 UTC of the usage clock ({d2}) falls at real time {t_m}, {} ms after the cluster is up; the earlier day is {d1}",
        t_m - now_ms()
    ));

    let apps = [("mid-a", 500u64, 256 * MIB), ("mid-b", 250u64, 128 * MIB)];
    let mut resources = vec![usage_webhook(&rx.url)];
    for (a, cpu, mem) in &apps {
        resources.push(app(a, *cpu, *mem, json!({"env": "midnight"})));
    }
    let deploy_at = now_ms();
    fx.deploy(resources).await;
    let created = fx.events("app.created").await;
    let since = apps
        .iter()
        .flat_map(|(a, _, _)| event_ts(&created, "app.created", a))
        .min()
        .expect("app.created");
    let t0 = since;
    note(format!(
        "deploy at {} (t_m {:+} ms away): the apps are created at {since}",
        deploy_at,
        t_m - deploy_at
    ));
    assert!(
        t_m - deploy_at > 50_000,
        "set-up took too long: midnight is only {} ms after the deploy",
        t_m - deploy_at
    );

    // The receiver is down from 15 s before midnight to about 30 s after it.
    sleep_until_ms(t_m - 15_000).await;
    rx.answer(503);
    let down_at = now_ms();
    note(format!(
        "the receiver answers 503 from t_m {:+} ms",
        down_at - t_m
    ));
    sleep_until_ms(t_m + 28_000).await;
    let workers: Vec<String> = (3..6)
        .map(|i| fx.cluster.nodes[i].id().to_string())
        .collect();
    let snapshot = wait_until(
        Duration::from_secs(40),
        "every worker settled past midnight and both days' rows on every controller",
        || async {
            let mut out = Vec::new();
            for n in 0..3 {
                let m = read_mid(&fx.state_db(n))?;
                let past = workers
                    .iter()
                    .all(|w| m.settled.get(w).is_some_and(|s| *s >= m_off + 12_000));
                let both = m.rows.iter().any(|r| r.day == d1) && m.rows.iter().any(|r| r.day == d2);
                if !(past && both) {
                    return None;
                }
                out.push(m);
            }
            Some(out)
        },
    )
    .await;
    let snap_ms = now_ms();
    let lv = lives(&admin).await;
    note(format!(
        "snapshot at t_m {:+} ms; pods {:?}",
        snap_ms - t_m,
        lv.iter()
            .map(|l| (l.app.clone(), l.machine.clone(), l.placed - t0))
            .collect::<Vec<_>>()
    ));
    for (n, m) in snapshot.iter().enumerate() {
        note(format!(
            "controller {n}: usage_days rows of kind app (day, app, machine, pod_ms, dirty): {:?}; settled (usage clock minus 00:00): {:?}",
            m.rows
                .iter()
                .map(|r| (
                    r.day.clone(),
                    r.resource.clone(),
                    r.machine.clone(),
                    r.pod_ms,
                    r.dirty
                ))
                .collect::<Vec<_>>(),
            m.settled
                .iter()
                .filter(|(k, _)| workers.contains(k))
                .map(|(k, v)| (k.clone(), v - m_off))
                .collect::<Vec<_>>()
        ));
        for (a, cpu, mem) in &apps {
            let Some(life) = lv.iter().find(|l| l.app == *a) else {
                o.check(false, format!("{a} has no pod in the event log"));
                continue;
            };
            let on_machine = |day: Option<&str>| -> Vec<&MidRow> {
                m.rows
                    .iter()
                    .filter(|r| {
                        r.resource == *a
                            && r.machine == life.machine
                            && day.is_none_or(|d| r.day == d)
                    })
                    .collect()
            };
            let before = day_sums(&on_machine(Some(&d1)));
            let after = day_sums(&on_machine(Some(&d2)));
            let both = day_sums(&on_machine(None));
            let want_before = interval(t_m - life.placed, *cpu, *mem);
            for line in ur::check_sums(&before, &want_before, *cpu, *mem) {
                o.check(
                    line.ok,
                    format!(
                        "controller {n}, {a}: the row of {d1} holds the time from the placement to 00:00 UTC ({} ms): {line}",
                        t_m - life.placed
                    ),
                );
            }
            let settled = m.settled.get(&life.machine).copied().unwrap_or(0);
            let total_ms = settled - offset - life.placed;
            let want_total = interval(total_ms, *cpu, *mem);
            for line in ur::check_sums(&both, &want_total, *cpu, *mem) {
                o.check(
                    line.ok,
                    format!(
                        "controller {n}, {a}: the rows of {d1} and {d2} together sum to the interval from the placement to the machine's last settle ({total_ms} ms): {line}"
                    ),
                );
            }
            o.check(
                after.get("pod_ms").copied().unwrap_or(0) > 0,
                format!(
                    "controller {n}, {a}: the row of {d2} holds the time after 00:00 UTC: {} ms ({d1}: {} ms)",
                    after["pod_ms"], before["pod_ms"]
                ),
            );
        }
    }

    // The receiver is up again: the backlog is acknowledged and the earlier day's rows go.
    rx.answer(200);
    let up_at = now_ms();
    note(format!(
        "the receiver answers 200 again from t_m {:+} ms",
        up_at - t_m
    ));
    let mut acked_at = None;
    let mut gone_at = None;
    let end = Instant::now() + Duration::from_secs(100);
    let mut last_rows = Vec::new();
    let mut last_detail = Instant::now() - Duration::from_secs(60);
    while Instant::now() < end {
        let u = admin.get("/v3/usage-webhook").await.unwrap();
        if last_detail.elapsed() >= Duration::from_secs(10)
            && let Some(m) = read_mid(&fx.state_db(0))
        {
            last_detail = Instant::now();
            note(format!(
                "t_m {:+} ms, controller 0: rows of {d1} (app, machine, dirty) {:?}; usage_key of the apps (app, busy_seq, through minus 00:00) {:?}",
                now_ms() - t_m,
                m.rows
                    .iter()
                    .filter(|r| r.day == d1)
                    .map(|r| (r.resource.clone(), r.machine.clone(), r.dirty))
                    .collect::<Vec<_>>(),
                m.keys
                    .iter()
                    .map(|(a, b, t)| (a.clone(), *b, t - offset - t_m))
                    .collect::<Vec<_>>()
            ));
        }
        if u["undelivered"] == 0 && acked_at.is_none() {
            acked_at = Some(now_ms());
            note(format!(
                "nothing is undelivered from t_m {:+} ms",
                now_ms() - t_m
            ));
        }
        let per: Vec<usize> = (0..3)
            .map(|n| {
                read_mid(&fx.state_db(n)).map_or(usize::MAX, |m| {
                    m.rows.iter().filter(|r| r.day == d1).count()
                })
            })
            .collect();
        if per != last_rows {
            note(format!(
                "t_m {:+} ms: rows of {d1} on controllers 0, 1, 2: {per:?}; undelivered {}",
                now_ms() - t_m,
                u["undelivered"]
            ));
            last_rows = per.clone();
        }
        if per.iter().all(|c| *c == 0) && acked_at.is_some() {
            gone_at = Some(now_ms());
            break;
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    let after_mid: Vec<Mid> = (0..3)
        .map(|n| read_mid(&fx.state_db(n)).expect("read usage_days"))
        .collect();
    let reqs = rx.requests();
    let batches = ur::unique_batches(&reqs).unwrap();
    let late_batches: Vec<&ur::Batch> = batches
        .iter()
        .filter(|b| b.records.iter().any(|r| r.end > t_m))
        .collect();
    let unacked: Vec<&str> = late_batches
        .iter()
        .filter(|b| {
            !reqs.iter().any(|r| {
                r.batch_id().as_deref() == Some(b.id.as_str())
                    && r.answered == Some(ur::Answered::Status(200))
            })
        })
        .map(|b| b.id.as_str())
        .collect();
    o.check(
        gone_at.is_some() && unacked.is_empty(),
        format!(
            "once the records that end after midnight are acknowledged ({} batches hold one, {} unacknowledged {unacked:?}; nothing undelivered from t_m {:+?} ms) and every machine has settled past midnight, no controller holds a usage_days row of {d1}: rows of {d1} gone from t_m {:+?} ms (controllers: {:?})",
            late_batches.len(),
            unacked.len(),
            acked_at.map(|t| t - t_m),
            gone_at.map(|t| t - t_m),
            after_mid
                .iter()
                .map(|m| m.rows.iter().filter(|r| r.day == d1).count())
                .collect::<Vec<_>>()
        ),
    );
    o.check(
        after_mid.iter().all(|m| {
            workers
                .iter()
                .all(|w| m.settled.get(w).is_some_and(|s| *s >= m_off))
        }),
        format!(
            "every worker's last committed settle is past midnight on every controller (settled minus 00:00: {:?})",
            after_mid
                .iter()
                .map(|m| workers.iter().map(|w| m.settled.get(w).map(|s| s - m_off)).collect::<Vec<_>>())
                .collect::<Vec<_>>()
        ),
    );
    o.check(
        after_mid.iter().all(|m| m.rows.iter().any(|r| r.day == d2)),
        format!("the rows of {d2} (the pods still run) are still there on every controller"),
    );

    // Everything stops; the sums of the delivered records against the event log.
    for w in &workers {
        let m = admin.get(&format!("/v3/machines/{w}")).await;
        note(format!(
            "worker {w} before the stop: resources {:?}",
            m.as_ref().map(|m| m["resources"].clone())
        ));
    }
    let names: Vec<String> = apps.iter().map(|(a, _, _)| a.to_string()).collect();
    let (lv, batches) = stop_and_collect(&fx, &rx, &admin, &names, 2, &mut o).await;
    // For information (not a sentence of the record): do the rows of the earlier day go once the
    // pods have stopped and everything is delivered?
    {
        let stop_seen = now_ms();
        let mut gone_after_stop = None;
        let end = Instant::now() + Duration::from_secs(60);
        while Instant::now() < end {
            let per: Vec<usize> = (0..3)
                .map(|n| {
                    read_mid(&fx.state_db(n)).map_or(usize::MAX, |m| {
                        m.rows.iter().filter(|r| r.day == d1).count()
                    })
                })
                .collect();
            if per.iter().all(|c| *c == 0) {
                gone_after_stop = Some(now_ms());
                break;
            }
            tokio::time::sleep(Duration::from_millis(500)).await;
        }
        let per: Vec<(usize, usize)> = (0..3)
            .map(|n| {
                read_mid(&fx.state_db(n)).map_or((usize::MAX, usize::MAX), |m| {
                    (
                        m.rows.iter().filter(|r| r.day == d1).count(),
                        m.rows.iter().filter(|r| r.day == d2).count(),
                    )
                })
            })
            .collect();
        note(format!(
            "after the pods stopped and everything was delivered: rows of {d1} gone at t_m {:+?} ms ({:?} ms after the check began); rows of ({d1}, {d2}) per controller now {per:?}",
            gone_after_stop.map(|t| t - t_m),
            gone_after_stop.map(|t| t - stop_seen)
        ));
    }
    for (a, cpu, mem) in &apps {
        let exp = ur::expected(&lv, a, *cpu, *mem, Some(since), None);
        let got = ur::sums_of(&batches, "app", a);
        for line in ur::check_sums(&got, &exp, *cpu, *mem) {
            o.check(
                line.ok && exp.intervals == 1,
                format!(
                    "{a}: the records on both sides of midnight sum to the pod's interval ({} ms) within 25 ms: {line}",
                    exp.pod_ms
                ),
            );
        }
        let recs = ur::records_of(&batches, "app", a);
        let sum = |f: &dyn Fn(&&ur::Record) -> bool| -> i64 {
            recs.iter().filter(|r| f(r)).map(|r| r.get("pod_ms")).sum()
        };
        note(format!(
            "{a}: records ending at or before real 00:00 {} ms of pod_ms, records starting at or after it {} ms, records straddling it {:?}; {} records",
            sum(&|r| r.end <= t_m),
            sum(&|r| r.start >= t_m),
            recs.iter()
                .filter(|r| r.start < t_m && r.end > t_m)
                .map(|r| (r.start - t_m, r.end - t_m, r.get("pod_ms")))
                .collect::<Vec<_>>(),
            recs.len()
        ));
    }
    let gaps = ur::continuity_problems_by_time(&batches);
    o.check(
        gaps.is_empty(),
        format!("for each resource the start of a record equals the end of the one before in time {gaps:?}"),
    );
    o.finish();
}

// ═══════════════════ backup, restore and remove ═══════════════════

/// The restored cluster's daemon: trust for the receiver's certificate, loopback allowed.
fn restored_cfg(cfg: &mut NodeConfig) {
    cfg.reserve = mach::hidden();
    cw::hooks(cfg);
}

/// Waits until `usage_outbox` has `n` rows on each of the three controllers.
async fn wait_outbox(fx: &Fx, n: i64) {
    wait_until(
        Duration::from_secs(90),
        &format!("{n} rows in usage_outbox on the three controllers"),
        || async {
            for c in 0..3 {
                let k = counts(&fx.state_db(c))?;
                if k.outbox != n {
                    return None;
                }
            }
            Some(())
        },
    )
    .await
}

/// VUSE-003, `nca cluster backup` taken while two batches are undelivered and restored into a
/// new cluster; `cluster.usage.remove()` (`DELETE /v3/usage-webhook`) with undelivered batches.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn a_backup_with_undelivered_batches_restores_empty_and_remove_discards_them() {
    let mut fx = Fx::start(242, with_webhook).await;
    let mut o = Obs::default();
    let rx = ur::UsageReceiver::start(cw::trusted_acceptor()).await;
    let admin = fx.api().await;
    set_secret(&admin).await;
    let (a, b) = ("bk-a", "bk-b");
    fx.deploy(vec![
        usage_webhook(&rx.url),
        app(a, 250, 64 * MIB, json!({"env": "backup"})),
        app(b, 300, 96 * MIB, json!({"env": "backup"})),
    ])
    .await;

    // Two windows are delivered, then the receiver goes down.
    wait_until(
        Duration::from_secs(120),
        "two delivered batches",
        || async {
            let bs = ur::unique_batches(&rx.requests()).ok()?;
            (bs.len() >= 2 && bs.iter().any(|b| b.records.iter().any(|r| r.kind == "app")))
                .then_some(())
        },
    )
    .await;
    rx.answer(503);
    note("the receiver answers 503");
    let first_down = rx.count();
    // The first batch the receiver refuses is the first undelivered one; only then is the second
    // app deployed, so that it cannot be in the same batch.
    wait_until(Duration::from_secs(90), "a batch refused", || async {
        rx.requests()
            .into_iter()
            .any(|q| q.n > first_down && q.answered == Some(ur::Answered::Status(503)))
            .then_some(())
    })
    .await;
    // The records of the apps may be in the refused batch or, when their usage had not reached
    // the leader at that seal, in the one after it: the late app is deployed only while the
    // refused batch is the only row, so that two batches are undelivered when the backup is
    // taken; if there are already two, nothing more is deployed.
    let rows = wait_until(
        Duration::from_secs(90),
        "a row in usage_outbox, the same on the three controllers",
        || async {
            let mut n = None;
            for c in 0..3 {
                let k = counts(&fx.state_db(c))?;
                if k.outbox == 0 || n.is_some_and(|n| n != k.outbox) {
                    return None;
                }
                n = Some(k.outbox);
            }
            n
        },
    )
    .await;
    note(format!(
        "{rows} row(s) in usage_outbox once a batch was refused"
    ));
    if rows == 1 {
        fx.deploy(vec![app(
            "bk-late",
            250,
            64 * MIB,
            json!({"env": "backup"}),
        )])
        .await;
    }
    wait_outbox(&fx, 2).await;
    let before: Vec<Counts> = (0..3).map(|c| counts(&fx.state_db(c)).unwrap()).collect();
    let status = admin.get("/v3/usage-webhook").await.unwrap();
    note(format!(
        "two undelivered batches: GET /v3/usage-webhook {status}; usage tables on controllers {before:?}"
    ));
    o.check(
        status["undelivered"] == 2 && before.iter().all(|c| c.outbox == 2),
        "two batches are undelivered (usage.get() reports 2, usage_outbox has 2 rows on every controller)",
    );
    // Wait until the receiver has refused both at least once.
    let refused = wait_until(
        Duration::from_secs(60),
        "both undelivered batches tried",
        || async {
            let ids: BTreeSet<String> = rx
                .requests()
                .into_iter()
                .skip(first_down)
                .filter(|r| r.answered == Some(ur::Answered::Status(503)))
                .filter_map(|r| r.batch_id())
                .collect();
            (ids.len() >= 2).then_some(ids)
        },
    )
    .await;
    let ids_before: BTreeSet<String> = rx.requests().iter().filter_map(|r| r.batch_id()).collect();
    let undelivered_bodies: BTreeMap<String, Vec<u8>> = rx
        .requests()
        .into_iter()
        .filter(|r| r.answered == Some(ur::Answered::Status(503)) && r.batch_id().is_some())
        .map(|r| (r.batch_id().unwrap(), r.body))
        .collect();
    note(format!(
        "the two undelivered batches: {refused:?}; every batch id the receiver heard of before the backup: {ids_before:?}"
    ));

    // The backup, with the two batches undelivered.
    let keep = fx.cluster.tmp.path().to_path_buf();
    let backup = keep.join("usage-backlog.nca");
    let leader = fx.leader().await;
    nabedra_container_apps::cluster::backup(fx.cluster.nodes[leader].cluster(), &backup)
        .await
        .expect("backup");
    let authority = support::cluster::restore_authority(
        fx.cluster.nodes[leader].cluster(),
        keep.join("usage-authority.json"),
    )
    .await;
    {
        let bytes = std::fs::read(&backup).unwrap();
        let content = support::backup_file::content(&bytes);
        let copy = keep.join("backup-content.db");
        std::fs::write(&copy, content).unwrap();
        let k = counts(&copy).expect("read the backup's usage tables");
        note(format!(
            "the backup file ({} bytes) holds: {k:?}",
            bytes.len()
        ));
        o.check(
            k.outbox == 2 && k.days > 0,
            format!(
                "the backup was taken while two batches were undelivered (usage_outbox {} rows {:?}, usage_days {} rows, series {:?})",
                k.outbox, k.outbox_seqs, k.days, k.series
            ),
        );
    }

    // `cluster.usage.remove()`: DELETE /v3/usage-webhook with the two batches undelivered.
    rx.answer(200);
    let removed = admin.delete("/v3/usage-webhook").await;
    note(format!("DELETE /v3/usage-webhook: {removed:?}"));
    o.check(
        removed.as_ref().is_ok_and(|v| v["removed"] == true),
        format!("DELETE /v3/usage-webhook answers removed true {removed:?}"),
    );
    let emptied = wait_until(
        Duration::from_secs(30),
        "usage_outbox empty on the controllers",
        || async {
            let mut v = Vec::new();
            for c in 0..3 {
                let k = counts(&fx.state_db(c))?;
                if k.outbox != 0 {
                    return None;
                }
                v.push(k);
            }
            Some(v)
        },
    )
    .await;
    note(format!(
        "after the removal: usage tables on controllers {emptied:?}"
    ));
    o.check(
        emptied.iter().all(|k| k.outbox == 0),
        format!(
            "after cluster.usage.remove() usage_outbox is empty on every controller (outbox {:?}, usage_days {:?}, usage_key {:?}, usage_webhook {:?})",
            emptied.iter().map(|k| k.outbox).collect::<Vec<_>>(),
            emptied.iter().map(|k| k.days).collect::<Vec<_>>(),
            emptied.iter().map(|k| k.keys).collect::<Vec<_>>(),
            emptied.iter().map(|k| k.webhook).collect::<Vec<_>>()
        ),
    );
    let after_status = admin.get("/v3/usage-webhook").await;
    o.check(
        after_status.is_err(),
        format!("GET /v3/usage-webhook after the removal is refused {after_status:?}"),
    );
    // Nothing more is sent: four windows, receiver answering 200.
    tokio::time::sleep(Duration::from_secs(3)).await;
    let baseline = rx.count();
    tokio::time::sleep(Duration::from_secs(45)).await;
    let more = rx.count() - baseline;
    o.check(
        more == 0,
        format!(
            "nothing more is sent after the removal: {more} request(s) in the 45 s after the first 3 s (baseline {baseline}); tables still empty: {:?}",
            (0..3)
                .map(|c| counts(&fx.state_db(c)).map(|k| (k.outbox, k.days, k.keys)))
                .collect::<Vec<_>>()
        ),
    );

    // The backup, restored into a new cluster (the source is stopped first: same identity).
    fx.cluster.shutdown_all().await;
    let n_before = rx.count();
    let mut r = Cluster::new(243).await;
    r.tweak = Some(restored_cfg);
    r.add_node(NodeOpts::default()).await;
    r.start(0).await;
    let restore_started = now_ms();
    let res = init(
        r.nodes[0].node.as_ref().unwrap(),
        InitOptions {
            name: "usage-backlog-restored".into(),
            advertise: r.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: Some(backup.clone()),
            restore_authority: Some(authority),
            admin_sans: Vec::new(),
            reserve: Default::default(),
        },
    )
    .await
    .expect("restore into node 0");
    let restored_at = now_ms();
    let right_after = counts(&r.nodes[0].cfg.state_db());
    note(format!(
        "right after the restore (before the node restarts): usage tables {right_after:?}"
    ));
    r.nodes[0].machine = Some(res.machine);
    r.admin_token = Some(res.api_key.clone());
    r.init_result = Some(res);
    r.kill(0).await;
    r.start(0).await;
    wait_serving_v3(&r, 0, true).await;
    let serving = counts(&r.nodes[0].cfg.state_db());
    let serving_rows = day_rows(&r.nodes[0].cfg.state_db());
    note(format!(
        "restored node serving {} ms after the restore: usage tables {serving:?}",
        now_ms() - restored_at
    ));
    let rf = Fx {
        cluster: r,
        _slot: None,
        midnight: None,
    };
    let radmin = rf.api().await;
    let rstatus = radmin.get("/v3/usage-webhook").await;
    note(format!(
        "restored cluster: GET /v3/usage-webhook {rstatus:?}"
    ));
    let empty_ok = |k: &Option<Counts>| k.as_ref().is_some_and(|k| k.outbox == 0 && k.days == 0);
    // Right after the restore both tables are empty. Once the node serves, the restored cluster
    // has begun to meter on its own (a seal needs not have run yet), so a `usage_days` row may
    // exist; what the record excludes is the backup's rows, so every row there must be younger
    // than the restore and none may be of an app of the earlier cluster.
    let earlier_apps = [a, b, "bk-late"];
    o.check(
        empty_ok(&right_after)
            && serving.as_ref().is_some_and(|k| k.outbox == 0)
            && serving_rows.as_ref().is_some_and(|rows| {
                rows.iter()
                    .all(|(_, res, at)| !earlier_apps.contains(&res.as_str()) && *at >= restore_started)
            }),
        format!(
            "the restored cluster's usage_outbox and usage_days are empty after the restore, and none of the backup's rows is there once it serves (right after: {:?}; serving: {:?}, first seal at {:?}; usage_days rows at serving (kind, resource, updated_at minus the restore's start): {:?})",
            right_after.as_ref().map(|k| (k.outbox, k.days, k.keys)),
            serving.as_ref().map(|k| (k.outbox, k.days, k.keys)),
            serving.as_ref().and_then(|k| k.sealed_at),
            serving_rows.as_ref().map(|rows| rows
                .iter()
                .map(|(kind, res, at)| (kind.clone(), res.clone(), *at - restore_started))
                .collect::<Vec<_>>())
        ),
    );
    o.check(
        before[0]
            .series
            .zip(right_after.as_ref().and_then(|k| k.series))
            .is_some_and(|(a, b)| b.0 == a.0 + 1),
        format!(
            "the batch id series of the restored cluster is one above the earlier cluster's (source (series, next seq) {:?}, restored {:?})",
            before[0].series,
            right_after.as_ref().and_then(|k| k.series)
        ),
    );
    // Give the restored node a size and an app, so that it has something to report.
    let rspec = Spec::exact(8., 8 * 1024, 100);
    rf.inject(0, &rspec).await;
    rf.wait_applied(0, &rspec).await;
    rf.deploy(vec![app(
        "bk-after",
        250,
        64 * MIB,
        json!({"env": "backup"}),
    )])
    .await;
    let first = wait_until(
        Duration::from_secs(150),
        "a batch sent by the restored cluster",
        || async { rx.requests().into_iter().find(|q| q.n > n_before) },
    )
    .await;
    let first_id = first.batch_id().unwrap_or_default();
    note(format!(
        "the restored cluster's first request ({}): batch {first_id}, answered {:?}, {} s after the restore",
        first.n,
        first.answered,
        (first.at_ms - restored_at) as f64 / 1000.0
    ));
    // A few more windows.
    tokio::time::sleep(Duration::from_secs(40)).await;
    let after: Vec<ur::Received> = rx
        .requests()
        .into_iter()
        .filter(|q| q.n > n_before)
        .collect();
    let after_ids: BTreeSet<String> = after.iter().filter_map(|q| q.batch_id()).collect();
    let old_ids: BTreeSet<&String> = undelivered_bodies.keys().collect();
    let resent: Vec<&String> = after_ids.iter().filter(|i| old_ids.contains(i)).collect();
    let resent_bodies: Vec<usize> = after
        .iter()
        .filter(|q| undelivered_bodies.values().any(|b| *b == q.body))
        .map(|q| q.n)
        .collect();
    let reused: Vec<&String> = after_ids
        .iter()
        .filter(|i| ids_before.contains(*i))
        .collect();
    o.check(
        !after_ids.is_empty() && resent.is_empty() && resent_bodies.is_empty(),
        format!(
            "the restored cluster sends neither undelivered batch: {} requests, batch ids {after_ids:?}; undelivered ids {:?}; resent ids {resent:?}; requests with an old body {resent_bodies:?}",
            after.len(),
            undelivered_bodies.keys().collect::<Vec<_>>()
        ),
    );
    o.check(
        !first_id.is_empty() && !ids_before.contains(&first_id) && reused.is_empty(),
        format!(
            "the first batch the restored cluster sends has an id the earlier cluster never sent: {first_id}; none of the {} ids it sent is among the {} the receiver heard of before ({reused:?})",
            after_ids.len(),
            ids_before.len()
        ),
    );
    let restored_batches = ur::unique_batches(&after).unwrap();
    let early: Vec<String> = restored_batches
        .iter()
        .flat_map(|b| &b.records)
        .filter(|r| r.start < restore_started)
        .map(|r| {
            format!(
                "{} {} start {}",
                r.kind,
                r.resource_id,
                r.start - restore_started
            )
        })
        .collect();
    o.check(
        early.is_empty() && !restored_batches.is_empty(),
        format!(
            "no record of the restored cluster covers time before the restore (metering starts at the restore): {} records, {early:?}",
            restored_batches.iter().map(|b| b.records.len()).sum::<usize>()
        ),
    );
    let unsigned: Vec<usize> = after
        .iter()
        .filter(|q| q.verifies(SECRET, 3_600_000).is_err())
        .map(|q| q.n)
        .collect();
    note(format!(
        "restored cluster's requests whose signature does not verify under the original secret: {unsigned:?}"
    ));
    o.finish();
}
