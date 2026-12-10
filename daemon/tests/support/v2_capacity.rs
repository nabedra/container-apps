//! Helpers of the capacity tests (`v2_capacity.rs`): `capacity.needed`, `machine.idle` and the
//! bootstrap script of `machines.invite` (plan `cluster/machines/autoscaling.md`, v2.md §11.4,
//! §12.2). Test ids 98-103 (DECISIONS 19). Included by the test file with
//! `#[path = "support/v2_capacity.rs"] mod cap;` next to `#[path = "support/v2_machines.rs"]
//! mod mach;`, whose `Fleet` it reuses (machines of set sizes, workers joined by invite,
//! `bounce`).
//!
//! # Time
//!
//! The daemon runs on the real clock, so the timings are shortened through `NodeConfig`
//! (`capacity_grace`, `capacity_repeat`, `idle_after`) and measured against the events'
//! `timestamp` (commit time, Unix ms) and the payloads' ISO-8601 strings. [`fleet`] builds a
//! cluster of three small controllers and the given workers; while it builds, the idle clock
//! is set to ten minutes through the daemon's own `SetClusterConfig` (the committed setting
//! the plan calls "daemon configuration, persisted in Raft") so no machine reports idle before
//! the fixture is complete, and [`Timing`] is applied once the fixture stands.
//!
//! # Lanes
//!
//! Six lanes, test ids 98..=103: a lane is a mutex, so two clusters never share an address
//! range, and at most four clusters run at a time (quiet machine, DECISIONS 23).

#![allow(dead_code)]

use crate::mach::{self, Fleet, Spec};
use crate::support::cluster::{LONG, NodeOpts, SHORT};
use crate::support::v2::*;
use crate::support::wait_until;
use base64::Engine;
use base64::engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD};
use nabedra_container_apps::cluster::keys;
use nabedra_container_apps::types::{Command, FactsReport, MachineFacts, ReserveRequest};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Test id of lane 0 (DECISIONS 19: capacity 98-103).
pub const FIRST_ID: u8 = 98;
pub const LANES: usize = 6;

/// Wall clock in Unix ms (the clock the daemon stamps events with).
pub fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("clock")
        .as_millis() as i64
}

// ───────────────────────────── timings and fleets ─────────────────────────────

/// The three daemon timings of the plan (`capacity_grace`, `capacity_repeat`, `idle_after`).
#[derive(Clone, Copy, Debug)]
pub struct Timing {
    pub grace: Duration,
    pub repeat: Duration,
    pub idle: Duration,
}

/// The shortened timings most tests use: grace 3 s, repeat 9 s, idle 4 s.
pub const T: Timing = Timing {
    grace: Duration::from_secs(3),
    repeat: Duration::from_secs(9),
    idle: Duration::from_secs(4),
};

/// A controller: too small for any pod of these tests, so it never absorbs a shortage.
pub fn ctl() -> Spec {
    Spec::exact(0.25, 256, 10)
}

/// A worker of `cpu` cores, 4 GiB memory and 100 GiB disk.
pub fn worker(cpu: f64) -> Spec {
    Spec::exact(cpu, 4096, 100)
}

/// A pod-sized app without a port (its pods are `ready` on the fake runtime).
pub fn pod(id: &str, cpu: f64, memory_mib: u64) -> AppJson {
    mach::svc(id, cpu, memory_mib)
}

/// Proposes `SetClusterConfig` through the leader (what an operator's configuration change
/// is: a committed Raft entry), retrying while there is no leader.
pub async fn set_config(f: &Fleet, key: &str, value_ms: u64) {
    let key = key.to_string();
    wait_until(LONG, &format!("commit setting {key}"), || {
        let key = key.clone();
        async move {
            let l = f.c.leader().await;
            let raft = f.c.nodes[l].cluster().raft.as_ref()?;
            let r = raft
                .propose(
                    Command::SetClusterConfig {
                        key,
                        value: json!(value_ms),
                    },
                    None,
                )
                .await
                .ok()?;
            r.ok().map(|_| ())
        }
    })
    .await;
}

/// Applies `t` as the committed timings.
pub async fn apply_timing(f: &Fleet, t: Timing) {
    set_config(f, "capacity_grace", t.grace.as_millis() as u64).await;
    set_config(f, "capacity_repeat", t.repeat.as_millis() as u64).await;
    set_config(f, "idle_after", t.idle.as_millis() as u64).await;
}

/// A cluster: three controllers (voters) and `workers`, every node exactly its [`Spec`];
/// `t` is in force when this returns. No idle event can have been emitted during the build.
pub async fn fleet(lane_no: usize, workers: Vec<Spec>, t: Timing) -> Fleet {
    fleet_with(lane_no, workers, t, true).await
}

/// Starts the idle clock (commits `idle_after` = `t.idle`); [`fleet_with`] with
/// `release_idle == false` leaves it at ten minutes so a test can change the fixture first.
pub async fn release_idle(f: &Fleet, t: Timing) {
    set_config(f, "idle_after", t.idle.as_millis() as u64).await;
}

/// [`fleet`], optionally leaving the idle clock stopped (see [`release_idle`]).
pub async fn fleet_with(lane_no: usize, workers: Vec<Spec>, t: Timing, release: bool) -> Fleet {
    assert!(lane_no < LANES, "lane {lane_no}: capacity has ids 98-103");
    mach::set_first_id(FIRST_ID);
    let mut specs = vec![ctl(); 3];
    specs.extend(workers);
    let mut f = Fleet::empty(lane_no, specs.len(), true).await;
    for n in f.c.nodes.iter_mut() {
        // The node default is what the first leader commits; the tick periods follow it.
        n.cfg.capacity_grace = t.grace;
        n.cfg.capacity_repeat = t.repeat;
        n.cfg.idle_after = t.idle;
    }
    f.init0(ReserveRequest::default()).await;
    f.join_controller(1, ReserveRequest::default()).await;
    f.join_controller(2, ReserveRequest::default()).await;
    f.c.wait_voters(3).await;
    // Nothing may report idle while the fixture is built.
    set_config(&f, "idle_after", 600_000).await;
    for i in 3..specs.len() {
        f.join_worker(i, ReserveRequest::default()).await;
    }
    f.inject_all(&specs, 0).await;
    if release {
        release_idle(&f, t).await;
    }
    f
}

/// Makes node `i` report `spec` with this cloud identity, and waits until it is committed.
pub async fn inject_cloud(
    f: &Fleet,
    i: usize,
    spec: &Spec,
    instance_id: &str,
    instance_type: &str,
) {
    f.wait_measured(i).await;
    let mut report: FactsReport = spec.report();
    report.facts = MachineFacts {
        cloud: Some("aws".into()),
        instance_id: Some(instance_id.into()),
        instance_type: Some(instance_type.into()),
        ..report.facts
    };
    f.c.nodes[i]
        .node
        .as_ref()
        .expect("node is up")
        .local
        .put(keys::FACTS, &serde_json::to_vec(&report).unwrap())
        .expect("write facts");
    f.wait_applied(i, spec).await;
}

/// A new worker joins with `token` (an invite's value), takes `spec` and, when given, this
/// cloud identity. Returns its node index.
pub async fn join_by_invite(
    f: &mut Fleet,
    spec: Spec,
    token: &str,
    cloud: Option<(&str, &str)>,
) -> usize {
    let idx = f.c.add_node(NodeOpts::default()).await;
    f.c.nodes[idx].cfg.reserve = mach::hidden();
    f.join_token(idx, token, ReserveRequest::default()).await;
    match cloud {
        Some((id, kind)) => inject_cloud(f, idx, &spec, id, kind).await,
        None => f.inject_all(std::slice::from_ref(&spec), idx).await,
    }
    idx
}

// ───────────────────────────── invites ─────────────────────────────

impl V2 {
    /// `POST /v2/machines:invite` (v2.md §11.4) with these fields; confirmed when `confirm`.
    pub async fn invite_with(
        &self,
        role: &str,
        labels: Option<Value>,
        expires_ms: u64,
        max_uses: u32,
        confirm: bool,
    ) -> Issued {
        // An election (no leader yet) answers 503; a handler would retry.
        let start = Instant::now();
        let r = loop {
            let r = self
                .post(
                    "/v2/machines:invite",
                    json!({"role": role, "labels": labels, "expires_in": expires_ms, "max_uses": max_uses}),
                )
                .await;
            if r.status != 503 || start.elapsed() > Duration::from_secs(30) {
                break r;
            }
            tokio::time::sleep(Duration::from_millis(300)).await;
        };
        assert_eq!(r.status, 201, "invite: {}", r.summary());
        let t = r.json;
        let id = t["id"].as_str().expect("token id").to_string();
        let value = t["value"].as_str().expect("token value").to_string();
        if confirm {
            self.confirm_token(&id).await.ok();
        }
        Issued {
            id,
            scope: t["scope"].as_str().unwrap_or("").to_string(),
            value,
            json: t,
        }
    }
}

// ───────────────────────────── events ─────────────────────────────

/// Every `capacity.needed` event, ascending.
pub async fn needed(api: &V2) -> Vec<Value> {
    api.events_after(0, &["capacity.needed"]).await
}

/// Every `machine.idle` event, ascending.
pub async fn idle_events(api: &V2) -> Vec<Value> {
    api.events_after(0, &["machine.idle"]).await
}

/// `machine.idle` events of one machine.
pub async fn idle_of(api: &V2, machine_id: &str) -> Vec<Value> {
    idle_events(api)
        .await
        .into_iter()
        .filter(|e| e["data"]["machine_id"] == json!(machine_id))
        .collect()
}

/// One page (up to 1000) of the events of `types`, ascending; `None` while the node cannot
/// answer (an election, no quorum for a read).
pub async fn events_try(api: &V2, types: &[&str]) -> Option<Vec<Value>> {
    let types = types.join(",");
    let mut q: Vec<(&str, &str)> = vec![("cursor", "0"), ("limit", "1000")];
    if !types.is_empty() {
        q.push(("types", &types));
    }
    let r = api.call("GET", "/v2/events").queries(&q).send().await;
    r.is_success().then(|| r.items())
}

/// Waits until at least `n` events of `ty` exist and returns them.
pub async fn wait_events(api: &V2, ty: &str, n: usize, secs: u64, what: &str) -> Vec<Value> {
    wait_until(Duration::from_secs(secs), what, || {
        let api = api.clone();
        let ty = ty.to_string();
        async move {
            let e = events_try(&api, &[&ty]).await?;
            (e.len() >= n).then_some(e)
        }
    })
    .await
}

/// Asserts the number of events of `ty` stays exactly `n` for `hold`, sampling every 250 ms.
/// A sample the node cannot answer is skipped.
pub async fn stays_at(api: &V2, ty: &str, n: usize, hold: Duration, what: &str) {
    let start = Instant::now();
    loop {
        if let Some(e) = events_try(api, &[ty]).await {
            assert_eq!(
                e.len(),
                n,
                "{what}: the number of {ty} events changed after {:?}: {:?}",
                start.elapsed(),
                brief(&e)
            );
        }
        if start.elapsed() >= hold {
            return;
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

/// An ISO-8601 UTC string with second precision and a `Z` (`2026-12-09T10:14:03Z`) as Unix
/// ms; panics on any other form (the wire form of `pending_since` and `idle_since`).
#[track_caller]
pub fn iso_ms(s: &str) -> i64 {
    assert!(
        s.len() == 20 && s.ends_with('Z') && s.as_bytes()[10] == b'T',
        "not an ISO-8601 UTC string with second precision: {s:?}"
    );
    chrono::DateTime::parse_from_rfc3339(s)
        .unwrap_or_else(|e| panic!("bad ISO-8601 {s:?}: {e}"))
        .timestamp_millis()
}

/// `iso_ms` of a payload field.
#[track_caller]
pub fn field_ms(v: &Value, key: &str) -> i64 {
    iso_ms(
        v[key]
            .as_str()
            .unwrap_or_else(|| panic!("{key} is not a string in {v}")),
    )
}

/// The sorted keys of a JSON object.
pub fn keys_of(v: &Value) -> Vec<String> {
    let mut k: Vec<String> = v
        .as_object()
        .unwrap_or_else(|| panic!("not an object: {v}"))
        .keys()
        .cloned()
        .collect();
    k.sort();
    k
}

/// The documented `data` keys of `capacity.needed` (v2.md §12.2), sorted.
pub fn needed_keys() -> Vec<String> {
    [
        "architectures",
        "joining",
        "largest_pod",
        "machines",
        "pending_pods",
        "pending_since",
        "preferred_zone",
        "requested",
        "required_zone",
        "shortage_id",
    ]
    .map(String::from)
    .to_vec()
}

/// The documented `data` keys of `machine.idle` (v2.md §12.2), sorted.
pub fn idle_keys() -> Vec<String> {
    [
        "idle_since",
        "instance_id",
        "instance_type",
        "labels",
        "machine_id",
        "machines",
        "pods",
        "zone",
    ]
    .map(String::from)
    .to_vec()
}

/// The `shortage_id` of an event.
pub fn sid(e: &Value) -> String {
    e["data"]["shortage_id"]
        .as_str()
        .unwrap_or_else(|| panic!("no shortage_id in {e}"))
        .to_string()
}

/// One line per event for assertion messages.
pub fn brief(events: &[Value]) -> Vec<String> {
    events
        .iter()
        .map(|e| format!("#{} {} {}", e["id"], e["type"], e["data"]))
        .collect()
}

// ───────────────────────────── machines and pods ─────────────────────────────

/// `GET /v2/machines/{id}`.
pub async fn machine(api: &V2, id: &str) -> Resp {
    api.get(&format!("/v2/machines/{id}")).await
}

/// `Machine.idle_since` (Unix ms) of a machine, `None` when null.
pub async fn idle_since(api: &V2, id: &str) -> Option<i64> {
    machine(api, id).await.ok()["idle_since"].as_i64()
}

/// Ids of the machines whose `idle_since` is set.
pub async fn idle_machines(api: &V2) -> BTreeSet<String> {
    api.list_all("/v2/machines", &[])
        .await
        .into_iter()
        .filter(|m| !m["idle_since"].is_null())
        .map(|m| m["id"].as_str().unwrap().to_string())
        .collect()
}

/// Waits until exactly `want` machines have `idle_since` set (any `secs` limit) and returns
/// them.
pub async fn wait_idle_set(api: &V2, want: usize, secs: u64, what: &str) -> BTreeSet<String> {
    wait_until(Duration::from_secs(secs), what, || {
        let api = api.clone();
        async move {
            let s = idle_machines(&api).await;
            (s.len() == want).then_some(s)
        }
    })
    .await
}

/// Asserts the set of machines with `idle_since` equals `want` for `hold`.
pub async fn idle_set_stays(api: &V2, want: &BTreeSet<String>, hold: Duration, what: &str) {
    let start = Instant::now();
    loop {
        let s = idle_machines(api).await;
        assert_eq!(
            &s,
            want,
            "{what}: idle set changed after {:?}",
            start.elapsed()
        );
        if start.elapsed() >= hold {
            return;
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

/// (running, pending) pods of `app` from its status.
pub async fn app_counts(api: &V2, app: &str) -> (u64, u64) {
    let s = api.app_status(app).await.ok();
    (
        s["running_pods"].as_u64().unwrap_or(0),
        s["pending_pods"].as_u64().unwrap_or(0),
    )
}

/// Waits until `app` has `(running, pending)` pods.
pub async fn wait_counts(api: &V2, app: &str, want: (u64, u64), secs: u64) {
    wait_until(
        Duration::from_secs(secs),
        &format!("{app}: {want:?} (running, pending) pods"),
        || {
            let api = api.clone();
            let app = app.to_string();
            async move { (app_counts(&api, &app).await == want).then_some(()) }
        },
    )
    .await;
}

/// `PUT` an app and wait until `(running, pending)` is `want`.
pub async fn deploy_and_wait(api: &V2, app: impl Into<Value>, want: (u64, u64)) {
    let app: Value = app.into();
    let id = app["id"].as_str().unwrap().to_string();
    api.deploy(app).await.ok();
    wait_counts(api, &id, want, 60).await;
}

/// A manual-only cron of `cpu` cores (v2.md §7.3) with an image of its own.
pub fn cron_json(id: &str, cpu: f64, memory_mib: u64) -> Value {
    json!({
        "cron_id": id,
        "pod_spec": {"image": format!("fixture/{id}:1"), "cpu": cpu, "memory": memory_mib * 1024 * 1024},
        "schedule": null,
        "timezone": "UTC",
        "app_id": null,
        "retries": 0,
        "timeout": null,
        "labels": {}
    })
}

// ───────────────────────────── secret scanning ─────────────────────────────

/// The strings of a join token that must never appear outside its issuance answer: the whole
/// value, the base64 payload and the bearer secret inside it.
pub fn secret_parts(token: &str) -> Vec<String> {
    let mut out = vec![token.to_string()];
    if let Some(payload) = token.strip_prefix("ncaj_") {
        out.push(payload.to_string());
        let raw = URL_SAFE_NO_PAD
            .decode(payload)
            .or_else(|_| STANDARD.decode(payload))
            .unwrap_or_default();
        if let Ok(v) = serde_json::from_slice::<Value>(&raw)
            && let Some(b) = v["bearer"].as_str()
        {
            out.push(b.to_string());
        }
    }
    out
}

/// Names of the haystacks that contain any of the `needles` (empty needles are ignored).
pub fn scan(haystacks: &[(String, String)], needles: &[String]) -> Vec<String> {
    haystacks
        .iter()
        .filter(|(_, text)| {
            needles
                .iter()
                .any(|n| !n.is_empty() && text.contains(n.as_str()))
        })
        .map(|(name, _)| name.clone())
        .collect()
}

/// Everything an operator can read about the cluster, as (name, text): all events, the token
/// list, machines, apps, cluster status and info. The text is the raw answer.
pub async fn everything_readable(api: &V2) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for (name, path) in [
        ("tokens", "/v2/tokens"),
        ("machines", "/v2/machines"),
        ("apps", "/v2/apps"),
        ("crons", "/v2/crons"),
        ("cluster status", "/v2/cluster/status"),
        ("cluster resources", "/v2/cluster/resources"),
        ("info", "/v2/info"),
    ] {
        let r = api.get(path).await;
        out.push((format!("{name} ({})", r.status), r.text()));
    }
    let events = api.events_after(0, &[]).await;
    for e in &events {
        out.push((format!("event #{} {}", e["id"], e["type"]), e.to_string()));
    }
    out
}

// ───────────────────────────── the bootstrap sandbox ─────────────────────────────

/// A loopback file server: `GET /<path>` answers a registered body, else 404. Records every
/// request line.
pub struct FileServer {
    pub addr: SocketAddr,
    files: Arc<Mutex<BTreeMap<String, Vec<u8>>>>,
    hits: Arc<Mutex<Vec<String>>>,
    task: tokio::task::JoinHandle<()>,
}

impl FileServer {
    pub async fn start() -> FileServer {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind file server");
        let addr = listener.local_addr().unwrap();
        let files: Arc<Mutex<BTreeMap<String, Vec<u8>>>> = Arc::default();
        let hits: Arc<Mutex<Vec<String>>> = Arc::default();
        let (f2, h2) = (files.clone(), hits.clone());
        let task = tokio::spawn(async move {
            loop {
                let Ok((mut s, _)) = listener.accept().await else {
                    return;
                };
                let (files, hits) = (f2.clone(), h2.clone());
                tokio::spawn(async move {
                    let mut buf = Vec::new();
                    let mut chunk = [0u8; 2048];
                    while !buf.windows(4).any(|w| w == b"\r\n\r\n") {
                        match s.read(&mut chunk).await {
                            Ok(0) | Err(_) => return,
                            Ok(n) => buf.extend_from_slice(&chunk[..n]),
                        }
                    }
                    let text = String::from_utf8_lossy(&buf).to_string();
                    let first = text.lines().next().unwrap_or("").to_string();
                    hits.lock().unwrap().push(first.clone());
                    let path = first.split_whitespace().nth(1).unwrap_or("/").to_string();
                    let body = files.lock().unwrap().get(&path).cloned();
                    let resp = match body {
                        Some(b) => {
                            let mut r = format!(
                                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                                b.len()
                            )
                            .into_bytes();
                            r.extend(b);
                            r
                        }
                        None => b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                            .to_vec(),
                    };
                    let _ = s.write_all(&resp).await;
                });
            }
        });
        FileServer {
            addr,
            files,
            hits,
            task,
        }
    }

    pub fn url(&self) -> String {
        format!("http://{}", self.addr)
    }
    pub fn put(&self, path: &str, body: Vec<u8>) {
        self.files.lock().unwrap().insert(path.to_string(), body);
    }
    pub fn remove(&self, path: &str) {
        self.files.lock().unwrap().remove(path);
    }
    /// The request lines received so far.
    pub fn hits(&self) -> Vec<String> {
        self.hits.lock().unwrap().clone()
    }
}

impl Drop for FileServer {
    fn drop(&mut self) {
        self.task.abort();
    }
}

/// The stub `nca` the file server serves (and a "present" sandbox has): it appends its
/// arguments to `$NCA_LOG` and keeps the standard input of `join` in `$NCA_STDIN`. `tag`
/// makes the amd64 and arm64 files differ.
pub fn stub_nca(tag: &str) -> Vec<u8> {
    format!(
        "#!/bin/sh\n# stub nca ({tag})\necho \"nca $*\" >> \"$NCA_LOG\"\ncase \"$1\" in join) cat > \"$NCA_STDIN\" ;; esac\nexit 0\n"
    )
    .into_bytes()
}

/// `SHA256SUMS` lines for `(name, bytes)` in the `sha256sum` text form.
pub fn sums(files: &[(&str, &[u8])]) -> Vec<u8> {
    files
        .iter()
        .map(|(n, b)| format!("{}  {n}\n", sha256_hex(b)))
        .collect::<String>()
        .into_bytes()
}

pub fn sha256_hex(bytes: &[u8]) -> String {
    hex::encode(ring::digest::digest(&ring::digest::SHA256, bytes).as_ref())
}

/// The outcome of one run of a bootstrap script in the sandbox.
#[derive(Debug)]
pub struct Run {
    pub code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
}

/// A directory with a `PATH` of its own: symlinks to the few host tools the script needs
/// (`awk`, `curl`, `mktemp`, `rm`, `sha256sum`, `cat`, `cp`, `chmod`), a stub `install` that
/// only copies into the sandbox, a stub `uname` when asked, and a stub `nca` when the host is
/// to "have" one. Nothing outside the directory is written, and the only network is the
/// loopback file server.
pub struct Sandbox {
    pub root: tempfile::TempDir,
    pub bin: PathBuf,
    pub log: PathBuf,
    pub stdin: PathBuf,
}

fn which(tool: &str) -> PathBuf {
    let path = std::env::var_os("PATH").unwrap_or_default();
    std::env::split_paths(&path)
        .map(|d| d.join(tool))
        .find(|p| p.is_file())
        .unwrap_or_else(|| panic!("the host has no `{tool}` (the bootstrap test needs it)"))
}

impl Sandbox {
    /// `uname_m`: what `uname -m` prints in the sandbox (`None`: the real one).
    pub fn new(has_nca: bool, uname_m: Option<&str>) -> Sandbox {
        use std::os::unix::fs::{PermissionsExt, symlink};
        let root = tempfile::Builder::new()
            .prefix("nca-bootstrap-")
            .tempdir()
            .expect("sandbox dir");
        let bin = root.path().join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        std::fs::create_dir_all(root.path().join("tmp")).unwrap();
        for tool in [
            "awk",
            "curl",
            "mktemp",
            "rm",
            "sha256sum",
            "cat",
            "cp",
            "chmod",
        ] {
            symlink(which(tool), bin.join(tool)).unwrap();
        }
        let put = |name: &str, body: &str| {
            let p = bin.join(name);
            std::fs::write(&p, body).unwrap();
            std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o755)).unwrap();
        };
        // `install -m 0755 SRC DEST`: keep SRC in the sandbox, never write DEST.
        put(
            "install",
            "#!/bin/sh\nfor a; do src=$dst; dst=$a; done\necho \"install $*\" >> \"$NCA_LOG\"\ncp \"$src\" \"$NCA_SANDBOX_BIN/nca\" && chmod 0755 \"$NCA_SANDBOX_BIN/nca\"\n",
        );
        match uname_m {
            Some(m) => put(
                "uname",
                &format!("#!/bin/sh\nif [ \"$1\" = \"-m\" ]; then echo {m}; else echo Linux; fi\n"),
            ),
            None => symlink(which("uname"), bin.join("uname")).unwrap(),
        }
        if has_nca {
            std::fs::write(bin.join("nca"), stub_nca("present")).unwrap();
            std::fs::set_permissions(bin.join("nca"), std::fs::Permissions::from_mode(0o755))
                .unwrap();
        }
        let log = root.path().join("log");
        let stdin = root.path().join("stdin");
        Sandbox {
            root,
            bin,
            log,
            stdin,
        }
    }

    /// Runs `script` with `/bin/sh` and the sandbox environment. `install_url`: the value of
    /// `NCA_INSTALL_URL` (`None`: unset).
    pub fn run(&self, script: &str, install_url: Option<&str>) -> Run {
        let path = self.root.path().join("bootstrap.sh");
        std::fs::write(&path, script).unwrap();
        let mut cmd = std::process::Command::new("/bin/sh");
        cmd.arg(&path)
            .env_clear()
            .env("PATH", &self.bin)
            .env("HOME", self.root.path())
            .env("TMPDIR", self.root.path().join("tmp"))
            .env("NCA_LOG", &self.log)
            .env("NCA_STDIN", &self.stdin)
            .env("NCA_SANDBOX_BIN", &self.bin)
            .stdin(std::process::Stdio::null());
        if let Some(u) = install_url {
            cmd.env("NCA_INSTALL_URL", u);
        }
        let out = cmd.output().expect("run /bin/sh");
        Run {
            code: out.status.code(),
            stdout: String::from_utf8_lossy(&out.stdout).into_owned(),
            stderr: String::from_utf8_lossy(&out.stderr).into_owned(),
        }
    }

    /// What the stubs logged (`install ...`, `nca ...`), one line per call.
    pub fn log(&self) -> String {
        std::fs::read_to_string(&self.log).unwrap_or_default()
    }
    /// The standard input the stub `nca join` read.
    pub fn joined_stdin(&self) -> Option<String> {
        std::fs::read_to_string(&self.stdin).ok()
    }
    /// Whether the sandbox now has an `nca` (installed by the script or present from the start).
    pub fn has_nca(&self) -> bool {
        self.bin.join("nca").is_file()
    }
}

// ───────────────────────────── the scripts of one cluster ─────────────────────────────

/// The answers of two invites of a one-node cluster, taken once per test process.
#[derive(Clone, Debug)]
pub struct Scripts {
    pub cluster_id: String,
    pub peer: String,
    pub worker_script: String,
    pub worker_token: String,
    pub worker_json: Value,
    pub controller_script: String,
    pub controller_token: String,
    pub admin_key: String,
    pub readable: Vec<(String, String)>,
    pub version: String,
}

static SCRIPTS: tokio::sync::OnceCell<Scripts> = tokio::sync::OnceCell::const_new();

/// Issues a worker and a controller invite on a one-node cluster (once per process) and reads
/// back everything readable.
pub async fn scripts() -> Scripts {
    SCRIPTS
        .get_or_init(|| async {
            mach::set_first_id(FIRST_ID);
            let (guard, id) = mach::lane(LANES - 1).await;
            let mut c = single_node(id).await;
            let admin = admin_credential(&c);
            let api = V2::node_tls(&c, 0, Some(&admin));
            let w = api
                .invite_with("worker", Some(json!({"tier": "spot"})), 600_000, 2, true)
                .await;
            let k = api.invite_with("controller", None, 600_000, 1, true).await;
            let status = api.cluster_status().await.ok();
            let info = api.get("/v2/info").await.ok();
            let readable = everything_readable(&api).await;
            let peer = c.nodes[0].advertise().to_string();
            c.shutdown_all().await;
            drop(guard);
            Scripts {
                cluster_id: status["id"].as_str().unwrap_or_default().to_string(),
                peer,
                worker_script: w.json["bootstrap"].as_str().unwrap_or_default().to_string(),
                worker_token: w.value.clone(),
                worker_json: w.json.clone(),
                controller_script: k.json["bootstrap"].as_str().unwrap_or_default().to_string(),
                controller_token: k.value.clone(),
                admin_key: admin,
                readable,
                version: info["daemon_version"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string(),
            }
        })
        .await
        .clone()
}

/// Timeout for a whole cluster to settle after a join.
pub const SETTLE: Duration = SHORT;
