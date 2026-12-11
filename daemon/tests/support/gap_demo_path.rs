//! Helpers of `gap_demo_path.rs`: the in-process tests of the beta-blocker records of the demo
//! path (cluster bootstrap and enrolment, status, machine reconciliation, accounting). Included
//! by that file with `#[path = "support/gap_demo_path.rs"] mod gap;` next to `mod mach;`
//! (`support/v2_machines.rs`, whose [`Fleet`] these tests build on) and `mod mem;`.
//!
//! # Test ids
//!
//! Address ranges 200-207 are the eight lanes of [`mach::lane`] (set with [`use_ids`]). A test
//! takes a lane, so at most four clusters run at once and two never share a range. Another test
//! file with its own ids may run beside this one: the harness picks a free port for every
//! cluster.
//!
//! # What a "role" is here
//!
//! Every daemon answers `GET /v2/local/status` on its own Unix socket, workers included. Its
//! `role` is `voter`, `standby` or `member` (a worker, or a controller outside the Raft group).
//! The tests read the membership from there (each machine's own belief) and compare it with
//! `GET /v2/cluster/status` and `GET /v2/machines` (`raft_role`) as a voter reports them.

#![allow(dead_code)]

use crate::mach::{self, Fleet};
use crate::support::fakes::{FakeWorld, Op};
use crate::support::v2::*;
use crate::support::wait_until;
use nabedra_container_apps::cluster::JoinOptions;
use nabedra_container_apps::types::{MachineId, ReserveRequest};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

pub const FIRST_ID: u8 = 200;
pub const MIB: u64 = 1 << 20;
pub const GIB: u64 = 1 << 30;

// ───────────────────────────── NCA_FULL (decision 58c) ─────────────────────────────

/// True when the environment variable `NCA_FULL` is `1`: every seeded or repeated test then
/// runs the count its record states; without it a test runs its smaller default count.
pub fn full() -> bool {
    std::env::var("NCA_FULL").is_ok_and(|v| v == "1")
}

/// `default` normally, `record` under `NCA_FULL=1`.
pub fn count(default: usize, record: usize) -> usize {
    if full() { record } else { default }
}

/// The seeds of one part of a seeded test that is split into `parts` parts so each part runs
/// under about 25 minutes (`part` counts from 0). Under `NCA_FULL=1` the record's `total` seeds
/// are divided evenly; without it part 0 runs `default` seeds and the other parts run none (they
/// report that they were not run: the campaign runs them with `NCA_FULL=1`).
pub fn part_range(default: u64, total: u64, parts: u64, part: u64) -> std::ops::Range<u64> {
    if !full() {
        return if part == 0 { 0..default } else { 0..0 };
    }
    let chunk = total.div_ceil(parts);
    let start = (part * chunk).min(total);
    start..(start + chunk).min(total)
}

/// Prints why a part ran no seed.
pub fn not_run(name: &str) {
    eprintln!("{name}: NOT RUN (the default run covers part 0 only; set NCA_FULL=1 for this part)");
}

/// Gives lane `n` the test id `200 + n`. Call it before the first lane is taken.
pub fn use_ids() {
    mach::set_first_id(FIRST_ID);
}

/// A fleet of `nodes` nodes (none enrolled but node 0, which ran `nca init`) in lane `lane_no`;
/// real host sizes, the default reservation.
pub async fn fleet(lane_no: usize, nodes: usize) -> Fleet {
    use_ids();
    let mut f = Fleet::empty(lane_no, nodes, false).await;
    f.init0(ReserveRequest::default()).await;
    f
}

/// A fleet of exactly sized machines: the first `controllers` are controllers.
pub async fn sized_fleet(lane_no: usize, specs: Vec<mach::Spec>, controllers: usize) -> Fleet {
    use_ids();
    Fleet::exact(lane_no, specs, controllers).await
}

// ───────────────────────────── joining ─────────────────────────────

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Role {
    Controller,
    Worker,
}

impl Role {
    /// The `role` of `POST /v2/machines:invite`.
    pub fn invite(self) -> &'static str {
        match self {
            Role::Controller => "controller",
            Role::Worker => "worker",
        }
    }
}

/// `nca join` of node `idx` with `token`, through node `via` (else the first enrolled node), with
/// or without `--ingress`; then the restart into the enrolled state and the wait until the
/// machine is joined and reachable. The same steps as `support::v2_auth::enrol`, with the
/// `--ingress` flag and the choice of the peer.
pub async fn join_with_token(
    f: &mut Fleet,
    idx: usize,
    token: &str,
    ingress: bool,
    via: Option<usize>,
) -> MachineId {
    if !f.c.nodes[idx].up() {
        f.c.start(idx).await;
    }
    let peer = via.unwrap_or_else(|| f.c.any_up_except(idx));
    let opts = JoinOptions {
        peer: f.c.nodes[peer].advertise(),
        token: token.to_string(),
        cell: None,
        advertise: f.c.nodes[idx].cfg.advertise,
        ingress,
        admin_sans: Vec::new(),
        reserve: ReserveRequest::default(),
    };
    let id = nabedra_container_apps::cluster::join(f.c.nodes[idx].node.as_ref().expect("up"), opts)
        .await
        .unwrap_or_else(|e| panic!("join node {idx}: {e}"));
    f.c.nodes[idx].machine = Some(id);
    f.bounce(idx).await;
    f.c.wait_joined(id).await;
    id
}

/// An invite of `role` issued through node 0's socket (admin) and the join of node `idx` with it.
pub async fn join(
    f: &mut Fleet,
    idx: usize,
    role: Role,
    ingress: bool,
    via: Option<usize>,
) -> MachineId {
    let admin = V2::node_local(&f.c, 0);
    let invite = admin
        .invite(role.invite(), None, Some(600_000), Some(1))
        .await;
    let id = join_with_token(f, idx, &invite.value, ingress, via).await;
    if role == Role::Controller && idx == f.controllers {
        f.controllers = idx + 1;
    }
    id
}

// ───────────────────────────── membership as the machines see it ─────────────────────────────

/// `GET /v2/local/status` of node `i` when it is up and initialised.
pub async fn local_status(f: &Fleet, i: usize) -> Option<Value> {
    if !f.c.nodes[i].up() {
        return None;
    }
    let r = V2::node_local(&f.c, i).get("/v2/local/status").await;
    (r.status == 200 && r.json["initialised"] == json!(true)).then_some(r.json)
}

/// What the machines say about the Raft group.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Roles {
    pub voters: BTreeSet<usize>,
    pub standbys: BTreeSet<usize>,
    pub members: BTreeSet<usize>,
    /// The nodes whose own status names themselves leader.
    pub self_leaders: Vec<usize>,
}

/// The role every node of `nodes` reports about itself.
pub async fn roles_of(f: &Fleet, nodes: &[usize]) -> Roles {
    let mut r = Roles::default();
    for &i in nodes {
        let Some(s) = local_status(f, i).await else {
            continue;
        };
        match s["role"].as_str() {
            Some("voter") => {
                r.voters.insert(i);
            }
            Some("standby") => {
                r.standbys.insert(i);
            }
            _ => {
                r.members.insert(i);
            }
        }
        if !s["leader"].is_null() && s["leader"] == s["machine"] {
            r.self_leaders.push(i);
        }
    }
    r
}

/// The replication bounds of COO-012: at most three voters, at most two standbys, and no worker
/// among them. `None` when they hold. (Used on live observations and, as the negative control of
/// the oracle, on states that break them.)
pub fn bound_violation(r: &Roles, workers: &BTreeSet<usize>) -> Option<String> {
    if r.voters.len() > 3 {
        return Some(format!("{} voters: {:?}", r.voters.len(), r.voters));
    }
    if r.standbys.len() > 2 {
        return Some(format!("{} standbys: {:?}", r.standbys.len(), r.standbys));
    }
    for w in workers {
        if r.voters.contains(w) || r.standbys.contains(w) {
            return Some(format!("worker node {w} holds replicated state: {r:?}"));
        }
    }
    None
}

// ───────────────────────────── lists and counts ─────────────────────────────

/// `GET /v2/cluster/status` of node `i`, when it answers 200.
pub async fn status_json(f: &Fleet, i: usize) -> Option<Value> {
    let r = f.v2(i).cluster_status().await;
    (r.status == 200).then_some(r.json)
}

/// Every pod of every app, as `GET /v2/apps/{id}/pods` lists them through `api`.
pub async fn all_pods(api: &V2) -> Vec<Value> {
    let mut out = Vec::new();
    for app in api.list_apps().await {
        let id = app["id"].as_str().expect("app id").to_string();
        out.extend(api.pods(&id).await);
    }
    out
}

/// The sorted machine ids `GET /v2/machines` lists through `api`.
pub async fn machine_ids(api: &V2) -> Vec<String> {
    let mut v: Vec<String> = api
        .list_all("/v2/machines", &[])
        .await
        .iter()
        .filter_map(|m| m["id"].as_str().map(str::to_string))
        .collect();
    v.sort();
    v
}

// ───────────────────────────── COR-066: containers against the committed rows ─────────────────────────────

/// One committed allocation: (instance, machine id, generation, allocated_at).
pub type Key = (String, String, u64, u64);

/// Every allocation row of the `state.db` at `path`.
pub fn rows_of(path: &Path) -> BTreeSet<Key> {
    let Ok(c) = crate::support::db::open(path) else {
        return BTreeSet::new();
    };
    let Ok(mut st) =
        c.prepare("SELECT instance, machine, generation, allocated_at FROM allocation")
    else {
        return BTreeSet::new();
    };
    let Ok(rows) = st.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, i64>(2)? as u64,
            r.get::<_, i64>(3)? as u64,
        ))
    }) else {
        return BTreeSet::new();
    };
    rows.filter_map(Result::ok).collect()
}

/// The rows of every database of `dbs`, merged.
pub fn union_rows(dbs: &[PathBuf]) -> BTreeSet<Key> {
    dbs.iter().flat_map(|p| rows_of(p)).collect()
}

/// The running containers that carry the allocation labels, as [`Key`]s with the node index
/// they run on.
pub fn running_keys(world: &FakeWorld, machine_ids: &[String]) -> Vec<(usize, Key)> {
    world
        .running()
        .into_iter()
        .filter_map(|c| {
            let alloc = c.alloc()?;
            let generation = c.generation()?;
            let at: u64 = c
                .spec
                .labels
                .get(nabedra_container_apps::types::labels::ALLOCATED_AT)?
                .parse()
                .ok()?;
            Some((
                c.machine,
                (alloc, machine_ids.get(c.machine)?.clone(), generation, at),
            ))
        })
        .collect()
}

/// The containers that run for an allocation neither database listed before nor after the
/// containers were read (a start for an allocation its view does not list), and the
/// allocations that have two running containers on one machine (same slot and generation).
/// A start for a row that was committed after the first read has its row in the second read,
/// and a row deleted after its container is gone is in the first one: only an allocation that
/// was never listed is reported.
pub fn judge(
    running: &[(usize, Key)],
    before: &BTreeSet<Key>,
    after: &BTreeSet<Key>,
) -> (Vec<String>, Vec<String>) {
    let mut unlisted = Vec::new();
    let mut counts: BTreeMap<(usize, String, u64), usize> = BTreeMap::new();
    for (node, key) in running {
        if !before.contains(key) && !after.contains(key) {
            unlisted.push(format!("node {node}: {key:?}"));
        }
        *counts.entry((*node, key.0.clone(), key.2)).or_default() += 1;
    }
    let doubles = counts
        .into_iter()
        .filter(|(_, n)| *n > 1)
        .map(|(k, n)| format!("{n} running containers for {k:?}"))
        .collect();
    (unlisted, doubles)
}

/// What a [`Sampler`] saw.
#[derive(Debug, Default)]
pub struct SamplerReport {
    pub samples: u64,
    pub max_running: usize,
    pub unlisted: Vec<String>,
    pub doubles: Vec<String>,
}

/// Compares the running containers with the committed allocation rows every 25 ms.
pub struct Sampler {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<SamplerReport>,
}

impl Sampler {
    pub fn start(world: Arc<FakeWorld>, dbs: Vec<PathBuf>, machine_ids: Vec<String>) -> Sampler {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let task = tokio::spawn(async move {
            let mut report = SamplerReport::default();
            while !flag.load(Ordering::Relaxed) {
                let d1 = dbs.clone();
                let before = tokio::task::spawn_blocking(move || union_rows(&d1))
                    .await
                    .unwrap_or_default();
                let running = running_keys(&world, &machine_ids);
                let d2 = dbs.clone();
                let after = tokio::task::spawn_blocking(move || union_rows(&d2))
                    .await
                    .unwrap_or_default();
                let (unlisted, doubles) = judge(&running, &before, &after);
                report.samples += 1;
                report.max_running = report.max_running.max(running.len());
                report.unlisted.extend(unlisted);
                report.doubles.extend(doubles);
                tokio::time::sleep(Duration::from_millis(25)).await;
            }
            report
        });
        Sampler { stop, task }
    }

    pub async fn finish(self) -> SamplerReport {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("sampler task")
    }
}

/// How many times a runtime started a labelled container so far.
pub fn starts(world: &FakeWorld) -> usize {
    world
        .calls()
        .iter()
        .filter(|c| c.op == Op::Start && c.alloc.is_some())
        .count()
}

// ───────────────────────────── RES-006: accounting ─────────────────────────────

/// The request of one app's pod: (millicores, bytes).
pub type Request = (i64, i64);

/// Sum of the `cpu_milli` and `memory_bytes` of the allocation rows of one machine, from the
/// `state.db` at `path`.
pub fn row_sums(path: &Path, machine: &str) -> (i64, i64, usize) {
    let Ok(c) = crate::support::db::open(path) else {
        return (-1, -1, 0);
    };
    c.query_row(
        "SELECT COALESCE(SUM(cpu_milli), 0), COALESCE(SUM(memory_bytes), 0), COUNT(*) \
         FROM allocation WHERE machine = ?1",
        [machine],
        |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, i64>(2)? as usize,
            ))
        },
    )
    .unwrap_or((-1, -1, 0))
}

/// Compares the cluster-wide allocation with what the declarations ask for: `expected` is the
/// sum of the requests of the pods that should exist, `actual` what the machines report
/// allocated. An empty string when they are equal.
pub fn leak(expected: (i64, i64), actual: (i64, i64)) -> String {
    if expected == actual {
        String::new()
    } else {
        format!(
            "expected {} mCPU and {} bytes allocated in all, the machines report {} mCPU and {} bytes",
            expected.0, expected.1, actual.0, actual.1
        )
    }
}

/// `allocated` of node `i` (millicores, bytes, disk bytes) as `GET /v2/machines/{id}` reports it
/// through `api`.
pub async fn allocated(api: &V2, id: &str) -> Option<(i64, i64, i64)> {
    let r = api.get(&format!("/v2/machines/{id}")).await;
    if r.status != 200 {
        return None;
    }
    Some(mach::q(&r.json["resources"]["allocated"]))
}

// ───────────────────────────── waiting ─────────────────────────────

/// Polls `cond` (an empty string means "holds") until it holds; panics with the last reason.
pub async fn settle<F, Fut>(secs: u64, what: &str, mut cond: F)
where
    F: FnMut() -> Fut,
    Fut: std::future::Future<Output = String>,
{
    let start = Instant::now();
    loop {
        let why = cond().await;
        if why.is_empty() {
            return;
        }
        if start.elapsed() > Duration::from_secs(secs) {
            panic!("not within {secs} s: {what}: {why}");
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// Fisher-Yates with the seeded generator.
pub fn shuffle<T>(v: &mut [T], rng: &mut crate::support::Rng) {
    for i in (1..v.len()).rev() {
        let j = rng.below(i as u64 + 1) as usize;
        v.swap(i, j);
    }
}

// ───────────────────────────── EDGE-001 and friends ─────────────────────────────

/// Awaits one API call and asserts it succeeded within 2 s (EDGE-001: no command waits for a
/// second machine, none answers `unavailable`).
pub async fn quick(what: &str, fut: impl std::future::Future<Output = Resp>) -> Resp {
    let t = Instant::now();
    let r = fut.await;
    let took = t.elapsed();
    assert!(
        r.is_success(),
        "{what}: not a success ({:?}): {}",
        r.error().map(|e| e.code),
        r.summary()
    );
    assert!(took < Duration::from_secs(2), "{what} took {took:?}");
    r
}

/// A `Cron` declaration: image `fixture/<id>:1`, 0.05 cores, 16 MiB; `schedule` an interval
/// (`"1m"`), or `None` for a cron that only runs when triggered.
pub fn cron(id: &str, schedule: Option<&str>) -> Value {
    json!({
        "cron_id": id,
        "pod_spec": {"image": format!("fixture/{id}:1"), "cpu": 0.05, "memory": 16 * MIB},
        "schedule": schedule,
    })
}

/// `machine.block` of `machine` in the `state.db` at `path`.
pub fn block_of(path: &Path, machine: &str) -> Option<String> {
    let c = crate::support::db::open(path).ok()?;
    c.query_row("SELECT block FROM machine WHERE id = ?1", [machine], |r| {
        r.get::<_, Option<String>>(0)
    })
    .ok()
    .flatten()
}

/// (machine rows, machine rows that hold an address block) of the `state.db` at `path`.
pub fn machine_rows(path: &Path) -> (i64, i64) {
    let Ok(c) = crate::support::db::open(path) else {
        return (-1, -1);
    };
    c.query_row("SELECT COUNT(*), COUNT(block) FROM machine", [], |r| {
        Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?))
    })
    .unwrap_or((-1, -1))
}

/// What the host's architecture is called in `Machine.architecture`.
pub fn host_arch() -> &'static str {
    match std::env::consts::ARCH {
        "x86_64" => "amd64",
        "aarch64" => "arm64",
        other => other,
    }
}

/// Byte strings under which a secret may leak: the whole value and, for a PEM private key, its
/// first two body lines. Those two hold the private scalar (and the fixed header); the later lines
/// of an EC key repeat the public point, which the public certificates carry too (a scan that used
/// them matched `worker_ca.pem`: a false positive of this test's first run).
pub fn needles_of(label: &str, secret: &[u8]) -> Vec<(String, Vec<u8>)> {
    let mut out = vec![(format!("{label} (whole)"), secret.to_vec())];
    let text = String::from_utf8_lossy(secret).to_string();
    let body = text.lines().filter(|l| !l.starts_with("-----"));
    for (i, line) in body.take(2).enumerate() {
        if line.len() >= 32 {
            out.push((format!("{label} (line {i})"), line.as_bytes().to_vec()));
        }
    }
    out
}
