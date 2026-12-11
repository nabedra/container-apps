//! Helpers of the membership and lifecycle tests (`v2_membership.rs`): machine leave, the
//! leadership hand-over of a leaving leader, `app.*` lifecycle events of stop and start,
//! joins with a token that is not valid for the cluster, machine events after an outage and
//! crash-loop accounting. Included by that file with
//! `#[path = "support/v2_membership.rs"] mod mem;` next to `mod mach;` (`support/v2_machines.rs`,
//! whose [`Fleet`] these tests build on).
//!
//! # Test ids
//!
//! Address ranges 160-167 are the eight lanes of [`mach::lane`] (set with
//! [`mach::set_first_id`]); 168 and 169 are the second cluster of the foreign-token test. A test
//! takes a lane, so at most four clusters run at once and two never share a range.
//!
//! # Surviving nodes
//!
//! `Fleet::api()` answers with the first controller that is up. A machine that left keeps its
//! `Node` object (its daemon stops or idles), so these tests always name the node they ask
//! (`f.v2(i)`) and pick it among the machines that stay.

#![allow(dead_code)]

use crate::mach::{self, Fleet};
use crate::support::cluster::{Cluster, LONG, NodeOpts, SHORT};
use crate::support::v2::*;
use crate::support::wait_until;
use nabedra_container_apps::NodeConfig;
use nabedra_container_apps::types::ReserveRequest;
use serde_json::{Value, json};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

/// The id of lane 0.
pub const FIRST_ID: u8 = 160;
/// Ids of the second cluster (foreign-token tests).
pub const OTHER_ID: u8 = 168;

/// Never lets two minutes pass in a wait: everything here converges in seconds.
pub const WAIT: Duration = LONG;

// ───────────────────────────── fleets ─────────────────────────────

/// Applied to the node configuration of a fleet before its nodes start.
pub type Tweak = fn(&mut NodeConfig);

/// `controllers` controllers (node 0 is the `nca init` machine; with three or more machines the
/// first three are voters and the next two standbys) and `workers` workers, in `lane_no`.
/// Everything is enrolled and serving when it returns. `tweak` is applied to every node first.
pub async fn fleet(
    lane_no: usize,
    controllers: usize,
    workers: usize,
    tweak: Option<Tweak>,
) -> Fleet {
    fleet_with_spare(lane_no, controllers, workers, 0, tweak).await
}

/// Like [`fleet`], with `spare` more nodes created and not enrolled (a host that will join
/// later; node `controllers + workers` is the first of them).
pub async fn fleet_with_spare(
    lane_no: usize,
    controllers: usize,
    workers: usize,
    spare: usize,
    tweak: Option<Tweak>,
) -> Fleet {
    mach::set_first_id(FIRST_ID);
    let mut f = Fleet::empty(lane_no, controllers + workers + spare, false).await;
    if let Some(t) = tweak {
        for n in &mut f.c.nodes {
            t(&mut n.cfg);
        }
    }
    f.init0(ReserveRequest::default()).await;
    for i in 1..controllers {
        f.join_controller(i, ReserveRequest::default()).await;
    }
    if controllers >= 3 {
        f.c.wait_voters(3).await;
    }
    for i in controllers..controllers + workers {
        f.join_worker(i, ReserveRequest::default()).await;
    }
    f
}

/// A cluster of its own (`test_id`): node 0 initialised, node 1 created, not enrolled (the host
/// a join token is tried on). Returns it with the admin key.
pub async fn two_node_cluster(test_id: u8) -> (Cluster, String) {
    let mut c = Cluster::new(test_id).await;
    c.add_node(NodeOpts::default()).await;
    c.add_node(NodeOpts::default()).await;
    c.init(0).await;
    let key = admin_credential(&c);
    (c, key)
}

/// Waits until `n` machines are standbys (`raft_role: "learner"`), as seen by node `via`.
pub async fn wait_learners(f: &Fleet, via: usize, n: usize) {
    let api = f.v2(via);
    wait_until(WAIT, &format!("{n} standby controller(s)"), || {
        let api = api.clone();
        async move {
            let ms = api.list_all("/v2/machines", &[]).await;
            let learners = ms
                .iter()
                .filter(|m| m["raft_role"] == json!("learner"))
                .count();
            (learners == n).then_some(())
        }
    })
    .await;
}

/// `(leader id, voter ids)` of `GET /v2/cluster/status` on node `via`; `None` while it does not
/// answer or names no leader.
pub async fn status_of(api: &V2) -> Option<(Option<String>, Vec<String>)> {
    let r = api.cluster_status().await;
    if r.status != 200 {
        return None;
    }
    let leader = r.json["leader_id"].as_str().map(str::to_string);
    let mut voters: Vec<String> = r.json["voter_ids"]
        .as_array()
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    voters.sort();
    Some((leader, voters))
}

/// Index of the node that leads, as node `via` reports it.
pub async fn leader_idx(f: &Fleet, via: usize) -> usize {
    let api = f.v2(via);
    wait_until(WAIT, "a leader is reported", || {
        let api = api.clone();
        async move {
            let (leader, _) = status_of(&api).await?;
            f.idx_of(&leader?)
        }
    })
    .await
}

/// The voters (node indexes), sorted, as node `via` reports them.
pub async fn voter_idxs(f: &Fleet, via: usize) -> Vec<usize> {
    let (_, voters) = status_of(&f.v2(via)).await.expect("cluster status");
    let mut v: Vec<usize> = voters.iter().filter_map(|id| f.idx_of(id)).collect();
    v.sort();
    v
}

// ───────────────────────────── apps ─────────────────────────────

/// A machine record's answer to "can it take a pod yet": `active`, heard from by the
/// controllers (`last_seen` set) and with CPU and memory still available.
fn can_take_a_pod(m: &Value) -> bool {
    let room = |k: &str| m["resources"]["available"][k].as_f64().unwrap_or(0.0) > 0.0;
    m["status"] == json!("active") && !m["last_seen"].is_null() && room("cpu") && room("memory")
}

/// Waits until node `i` reads `active`, has `last_seen` set and has CPU and memory available (a
/// freshly joined worker is not eligible before that, so a test that needs a pod on it deploys
/// after this); returns how long it took from the call.
pub async fn wait_can_take_a_pod(f: &Fleet, i: usize) -> Duration {
    let (api, id) = (f.v2(0), f.id(i));
    let t = Instant::now();
    wait_until(WAIT, &format!("node {i} ({id}) can take a pod"), || {
        let (api, id) = (api.clone(), id.clone());
        async move {
            let r = api.get(&format!("/v2/machines/{id}")).await;
            (r.status == 200 && can_take_a_pod(&r.json)).then_some(())
        }
    })
    .await;
    t.elapsed()
}

/// Waits until a pod of `app` is placed on machine `machine` (any status); returns how long it
/// took from the call. On a timeout it panics with what the placement shows: the pods of the
/// app (the pending entry's message among them) and the machine's own record.
pub async fn wait_pod_placed_on(api: &V2, app: &str, machine: &str, secs: u64) -> Duration {
    let t = Instant::now();
    loop {
        let pods = api.pods(app).await;
        if pods.iter().any(|p| p["machine_id"] == json!(machine)) {
            return t.elapsed();
        }
        if t.elapsed() > Duration::from_secs(secs) {
            let rec = api.get(&format!("/v2/machines/{machine}")).await;
            let listing: Vec<String> = pods
                .iter()
                .map(|p| {
                    format!(
                        "{} on {} {} msg={}",
                        p["id"], p["machine_id"], p["status"], p["message"]
                    )
                })
                .collect();
            panic!(
                "no pod of {app} was placed on {machine} within {secs} s (the machine record: {}); pods: {listing:#?}",
                rec.json
            );
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// Waits until app `id` has `ready` ready pods, none pending, and it is not stopped.
pub async fn wait_app_ready(api: &V2, id: &str, ready: u64) -> Value {
    wait_until(WAIT, &format!("app {id} has {ready} ready pods"), || {
        let api = api.clone();
        async move {
            let r = api.app_status(id).await;
            if r.status != 200 {
                return None;
            }
            let s = r.json;
            (s["ready_pods"].as_u64() == Some(ready)
                && s["pending_pods"].as_u64() == Some(0)
                && s["stopped"] == json!(false))
            .then_some(s)
        }
    })
    .await
}

/// Waits until app `id` is stopped and no pod of it runs (`AppStatus`).
pub async fn wait_app_stopped(api: &V2, id: &str) -> Value {
    wait_until(WAIT, &format!("app {id} is stopped"), || {
        let api = api.clone();
        async move {
            let r = api.app_status(id).await;
            if r.status != 200 {
                return None;
            }
            let s = r.json;
            (s["stopped"] == json!(true) && s["running_pods"].as_u64() == Some(0)).then_some(s)
        }
    })
    .await
}

// ───────────────────────────── events ─────────────────────────────

/// Id of the newest event the cluster holds now (0 when none), the cursor "from here on".
pub async fn cursor(api: &V2) -> u64 {
    api.events_after(0, &[])
        .await
        .iter()
        .filter_map(|e| e["id"].as_u64())
        .max()
        .unwrap_or(0)
}

/// Events after `cursor` of these types (`prefix.*` allowed), oldest first.
pub async fn events(api: &V2, cursor: u64, types: &[&str]) -> Vec<Value> {
    api.events_after(cursor, types).await
}

/// The machine an event is about (envelope, else `data.machine_id`).
pub fn machine_of(e: &Value) -> Option<&str> {
    e["machine_id"]
        .as_str()
        .or_else(|| e["data"]["machine_id"].as_str())
}

/// The app an event is about.
pub fn app_of(e: &Value) -> Option<&str> {
    e["app_id"]
        .as_str()
        .or_else(|| e["data"]["app_id"].as_str())
}

/// The types of the events about `app`, in order.
pub fn app_types(es: &[Value], app: &str) -> Vec<String> {
    es.iter()
        .filter(|e| app_of(e) == Some(app))
        .filter_map(|e| e["type"].as_str().map(str::to_string))
        .collect()
}

/// The events of `kind` about `machine`.
pub fn machine_events<'a>(es: &'a [Value], kind: &str, machine: &str) -> Vec<&'a Value> {
    es.iter()
        .filter(|e| e["type"] == json!(kind) && machine_of(e) == Some(machine))
        .collect()
}

/// Lets `quiet` pass and returns the events of `types` after `cursor`: the way to show that
/// nothing more arrives. Asserts the list did not change over the quiet time.
pub async fn events_after_quiet(
    api: &V2,
    cursor: u64,
    types: &[&str],
    quiet: Duration,
) -> Vec<Value> {
    let before = events(api, cursor, types).await;
    tokio::time::sleep(quiet).await;
    let after = events(api, cursor, types).await;
    assert_eq!(
        before.iter().map(|e| e["id"].clone()).collect::<Vec<_>>(),
        after.iter().map(|e| e["id"].clone()).collect::<Vec<_>>(),
        "events kept arriving during {quiet:?}: {after:#?}"
    );
    after
}

/// Waits until at least one event of `kind` about `app` exists after `cursor`.
pub async fn wait_app_event(api: &V2, cursor: u64, kind: &str, app: &str) -> Value {
    wait_until(WAIT, &format!("{kind} about app {app}"), || {
        let api = api.clone();
        async move {
            events(&api, cursor, &[kind])
                .await
                .into_iter()
                .find(|e| app_of(e) == Some(app))
        }
    })
    .await
}

// ───────────────────────────── machines ─────────────────────────────

/// `GET /v2/machines/{id}` status code on node `via`.
pub async fn machine_status_code(api: &V2, id: &str) -> u16 {
    api.get(&format!("/v2/machines/{id}")).await.status
}

/// The ids of the machines `GET /v2/machines` lists on node `via`.
pub async fn listed(api: &V2) -> Vec<String> {
    api.list_all("/v2/machines", &[])
        .await
        .iter()
        .filter_map(|m| m["id"].as_str().map(str::to_string))
        .collect()
}

/// Waits until machine `id` is no longer listed and `GET` answers `404`, as node `via` sees it.
pub async fn wait_machine_gone(api: &V2, id: &str) {
    wait_until(WAIT, &format!("machine {id} is removed"), || {
        let api = api.clone();
        async move {
            let gone = machine_status_code(&api, id).await == 404
                && !listed(&api).await.contains(&id.to_string());
            gone.then_some(())
        }
    })
    .await;
}

/// `POST /v2/local/leave` on node `idx`'s own socket.
pub async fn leave(f: &Fleet, idx: usize) -> Resp {
    V2::node_local(&f.c, idx)
        .post("/v2/local/leave", json!({}))
        .await
}

/// What the daemon of node `idx` answers on its socket now: `None` when nothing listens (the
/// daemon stopped), else the status of `GET /v2/local/status`.
pub async fn local_answer(f: &Fleet, idx: usize) -> Option<(u16, Value)> {
    let path = f.c.nodes[idx].cfg.socket_path.clone();
    if tokio::net::UnixStream::connect(&path).await.is_err() {
        return None;
    }
    let r = V2::local(path).get("/v2/local/status").await;
    Some((r.status, r.json))
}

/// What the supervisor does for a machine that left (DECISIONS 36): waits until the daemon of
/// node `idx` has stopped itself (`Lifecycle::Gone`, every container removed), then starts it
/// again from its data directory, where it comes up as a machine that left and serves its Unix
/// socket only. The harness forgets the node's machine id (it has none now).
pub async fn restart_after_leave(f: &mut Fleet, idx: usize) {
    let lifecycle = {
        let node = f.c.nodes[idx].node.as_mut().expect("the node is up");
        tokio::time::timeout(Duration::from_secs(60), node.wait_lifecycle()).await
    };
    assert!(
        matches!(lifecycle, Ok(nabedra_container_apps::Lifecycle::Gone)),
        "the daemon of node {idx}, whose machine left, did not stop itself within 60 s: {lifecycle:?}"
    );
    f.c.kill(idx).await;
    f.c.nodes[idx].machine = None;
    f.c.start(idx).await;
}

// ───────────────────────────── a writer and a leadership timeline ─────────────────────────────

/// One write attempt of a [`Writer`].
#[derive(Clone, Debug)]
pub struct Write {
    pub started: Instant,
    pub finished: Instant,
    pub status: u16,
    /// The answer's body, for a write that failed (else empty).
    pub note: String,
}

/// What a [`Writer`] saw.
#[derive(Clone, Debug)]
pub struct WriteStats {
    pub writes: Vec<Write>,
    /// Longest time between the end of one accepted write and the end of the next accepted one.
    pub max_gap: Duration,
    /// Longest run of consecutive failed writes, from the start of the first failed one to the
    /// end of the next accepted one.
    pub longest_failure_window: Duration,
    pub failed: usize,
}

/// Writes one secret over and over (`PUT /v2/secrets/{name}`) through one node, every `pace`.
pub struct Writer {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<Vec<Write>>,
}

impl Writer {
    pub fn start(api: V2, name: &str, pace: Duration) -> Writer {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let path = format!("/v2/secrets/{name}");
        let task = tokio::spawn(async move {
            let mut out = Vec::new();
            let mut n = 0u64;
            while !flag.load(Ordering::Relaxed) {
                n += 1;
                let started = Instant::now();
                let r = api.put(&path, json!({"value": format!("v{n}")})).await;
                out.push(Write {
                    started,
                    finished: Instant::now(),
                    status: r.status,
                    note: if r.status == 200 {
                        String::new()
                    } else {
                        r.text().chars().take(300).collect()
                    },
                });
                tokio::time::sleep(pace).await;
            }
            out
        });
        Writer { stop, task }
    }

    pub async fn finish(self) -> WriteStats {
        self.stop.store(true, Ordering::Relaxed);
        let writes = self.task.await.expect("writer task");
        let ok: Vec<&Write> = writes.iter().filter(|w| w.status == 200).collect();
        let max_gap = ok
            .windows(2)
            .map(|p| p[1].finished.duration_since(p[0].finished))
            .max()
            .unwrap_or_default();
        let mut longest = Duration::ZERO;
        let mut failing_since: Option<Instant> = None;
        for w in &writes {
            if w.status == 200 {
                if let Some(s) = failing_since.take() {
                    longest = longest.max(w.finished.duration_since(s));
                }
            } else if failing_since.is_none() {
                failing_since = Some(w.started);
            }
        }
        let failed = writes.iter().filter(|w| w.status != 200).count();
        WriteStats {
            writes,
            max_gap,
            longest_failure_window: longest,
            failed,
        }
    }
}

impl WriteStats {
    /// The failed writes as `"<offset from start> +<took>: <status> <body>"` lines.
    pub fn failures(&self) -> Vec<String> {
        let Some(first) = self.writes.first() else {
            return Vec::new();
        };
        self.writes
            .iter()
            .filter(|w| w.status != 200)
            .map(|w| {
                format!(
                    "{:?} +{:?}: {} {}",
                    w.started.duration_since(first.started),
                    w.finished.duration_since(w.started),
                    w.status,
                    w.note
                )
            })
            .collect()
    }
}

/// One sample of the leadership timeline.
#[derive(Clone, Debug)]
pub struct Sample {
    pub at: Instant,
    /// `None`: the node did not answer or named no leader.
    pub leader: Option<String>,
    pub voters: Vec<String>,
}

/// Samples `GET /v2/cluster/status` on one node every `every`.
pub struct Timeline {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<Vec<Sample>>,
}

impl Timeline {
    pub fn start(api: V2, every: Duration) -> Timeline {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let task = tokio::spawn(async move {
            let mut out = Vec::new();
            while !flag.load(Ordering::Relaxed) {
                let (leader, voters) = status_of(&api).await.unwrap_or((None, Vec::new()));
                out.push(Sample {
                    at: Instant::now(),
                    leader,
                    voters,
                });
                tokio::time::sleep(every).await;
            }
            out
        });
        Timeline { stop, task }
    }

    pub async fn finish(self) -> Vec<Sample> {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("timeline task")
    }
}

/// The status of one machine, sampled every 100 ms through one node.
pub struct StatusWatch {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<Vec<String>>,
}

impl StatusWatch {
    pub fn start(api: V2, id: String) -> StatusWatch {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let task = tokio::spawn(async move {
            let mut out = Vec::new();
            while !flag.load(Ordering::Relaxed) {
                let r = api.get(&format!("/v2/machines/{id}")).await;
                out.push(match r.json["status"].as_str() {
                    Some(s) if r.status == 200 => s.to_string(),
                    _ => format!("http {}", r.status),
                });
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            out
        });
        StatusWatch { stop, task }
    }

    pub async fn finish(self) -> Vec<String> {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("status watch task")
    }
}

/// Takes lane `n` of [`mach::lane`] with this file's ids.
pub async fn lane(n: usize) -> (mach::LaneGuard, u8) {
    mach::set_first_id(FIRST_ID);
    mach::lane(n).await
}

/// Short wait used between polls of things that settle in a second or two.
pub const SETTLE: Duration = SHORT;

// ───────────────────────────── a counter stream (exactly-once writes) ─────────────────────────────

/// One `rotate` of a [`Counter`] stream. `status` 0: the connection failed (the client helper
/// panicked: nothing listens, or the handshake or the read broke).
#[derive(Clone, Debug)]
pub struct Rot {
    pub started: Instant,
    pub finished: Instant,
    pub status: u16,
    /// The version the answer carried (a `200` only).
    pub version: Option<u64>,
    /// The error code of a failed answer (`unavailable`, `unknown_outcome`, ...).
    pub code: String,
}

impl Rot {
    pub fn took(&self) -> Duration {
        self.finished.duration_since(self.started)
    }
}

/// A stream of writes to one secret through one node: `POST /v2/secrets/{name}:rotate`, which is
/// always version + 1, so the final version counts the writes that took effect, and each
/// acknowledged answer carries the version its write made. The secret must exist (version 1)
/// before [`Counter::start`]. Every call runs in a task of its own, so a node that is down shows
/// as status 0 and does not stop the test.
pub struct Counter {
    pub name: String,
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<Vec<Rot>>,
}

impl Counter {
    pub fn start(api: V2, name: &str, pace: Duration) -> Counter {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let path = format!("/v2/secrets/{name}:rotate");
        let tag = name.to_string();
        let task = tokio::spawn(async move {
            let mut out = Vec::new();
            let mut n = 0u64;
            while !flag.load(Ordering::Relaxed) {
                n += 1;
                let started = Instant::now();
                let (api, path, value) = (api.clone(), path.clone(), format!("{tag}-{n}"));
                let call =
                    tokio::spawn(async move { api.post(&path, json!({"value": value})).await });
                let (status, version, code) = match call.await {
                    Ok(r) => (
                        r.status,
                        r.json["version"].as_u64().filter(|_| r.status == 200),
                        r.json["error"]["code"].as_str().unwrap_or("").to_string(),
                    ),
                    Err(_) => (0, None, "connection".to_string()),
                };
                out.push(Rot {
                    started,
                    finished: Instant::now(),
                    status,
                    version,
                    code,
                });
                tokio::time::sleep(pace).await;
            }
            out
        });
        Counter {
            name: name.to_string(),
            stop,
            task,
        }
    }

    pub async fn finish(self) -> Vec<Rot> {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("counter task")
    }
}

/// The longest time between the ends of two accepted writes of `rots` (up to the first write
/// that found no listener, if `until_refused`: after that the node is gone).
pub fn longest_gap(rots: &[Rot], until_refused: bool) -> Duration {
    let end = if until_refused {
        rots.iter()
            .position(|r| r.status == 0)
            .unwrap_or(rots.len())
    } else {
        rots.len()
    };
    let ok: Vec<&Rot> = rots[..end].iter().filter(|r| r.status == 200).collect();
    ok.windows(2)
        .map(|p| p[1].finished.duration_since(p[0].finished))
        .max()
        .unwrap_or_default()
}

/// What is wrong with a stream whose secret ended at version `final_version` (it was 1 when the
/// stream started): an acknowledged write must carry a version above the one before it (so none
/// was applied twice or lost), at most `final_version`; the final version counts exactly the
/// acknowledged writes plus those that may have taken effect without an answer (`504
/// unknown_outcome` and a refused connection read as ambiguous; a `503 unavailable` was never
/// proposed, COO-004). Failed writes must have been answered within `fast` and carry one of those
/// statuses. Empty when all is well.
pub fn judge_counter(rots: &[Rot], final_version: u64, fast: Duration) -> Vec<String> {
    let mut bad = Vec::new();
    let mut last = 1u64;
    let mut acked = 0u64;
    let mut ambiguous = 0u64;
    for r in rots {
        match r.status {
            200 => {
                acked += 1;
                match r.version {
                    Some(v) if v > last && v <= final_version => last = v,
                    other => bad.push(format!(
                        "an acknowledged write carries version {other:?} after {last} (final {final_version})"
                    )),
                }
            }
            503 => {}
            504 | 0 => ambiguous += 1,
            s => bad.push(format!("a write was answered {s} ({})", r.code)),
        }
        if r.status != 200 && r.took() > fast {
            bad.push(format!(
                "a failed write ({} {}) was answered only after {:?}, not within {fast:?}",
                r.status,
                r.code,
                r.took()
            ));
        }
    }
    if final_version < 1 + acked {
        bad.push(format!(
            "{acked} writes were acknowledged but the secret is at version {final_version}: one was lost"
        ));
    }
    if final_version > 1 + acked + ambiguous {
        bad.push(format!(
            "{acked} acknowledged and {ambiguous} unknown writes, but the secret is at version {final_version}: one took effect twice or without being sent"
        ));
    }
    bad
}

/// A fleet of `specs` (exact sizes, see [`mach::Spec`]) in lane `lane_no` with this file's ids:
/// the first `controllers` are controllers.
pub async fn sized_fleet(lane_no: usize, specs: Vec<mach::Spec>, controllers: usize) -> Fleet {
    mach::set_first_id(FIRST_ID);
    Fleet::exact(lane_no, specs, controllers).await
}
