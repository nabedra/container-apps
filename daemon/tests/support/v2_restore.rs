//! Helpers of the backup and restore tests (`v2_restore.rs`, DECISIONS 19: restore tests use
//! the ids 132-137). Included by the test file with `#[path = "support/v2_restore.rs"] mod rh;`.
//!
//! # The zoo
//!
//! Most restore tests need the same rich source cluster: three small controllers, a worker with
//! the room, a worker with no room at all (it idles), apps with several revisions, secrets, a
//! registry login, a price sheet, crons (one run held in flight, one interval cron), handlers
//! (one delivery held in flight), an externally provisioned volume, usage rows, tokens of
//! every scope, a running drain and a shortage. [`zoo`] builds it ONCE for the whole test
//! binary (a `OnceCell`), takes a backup and a restore authority from it, writes down what the
//! live cluster said just before ([`Expect`]) and what the backup file itself holds, then shuts
//! it down. Every test that restores restores that same backup into its own cluster
//! ([`restore`]). Facts that are about the backup (the open shortage, the running drain, the idle
//! episodes, the idempotency receipts, the in-flight runs) are read from the backup file, not
//! from the live cluster, so nothing races the clock.
//!
//! Steps that depend on timing the product owns (a drain staying open, an idle episode, usage
//! reaching the leader, a volume request) are best effort: the fixture records what it got and
//! a test whose subject is missing fails with a message that says the fixture lacked it,
//! never silently passes.
//!
//! # Limits
//!
//! At most four clusters of this file run at once (DECISIONS 23). The usage inbox of the daemon
//! is process-wide and keyed by the leader's machine id; two restored clusters share machine
//! ids, so the tests only ever compare usage rows as lower bounds.

#![allow(dead_code)]

use crate::support::cluster::{Cluster, LONG, NodeOpts};
use crate::support::db;
use crate::support::fakes::FakeWorld;
use crate::support::v2::*;
use futures_util::FutureExt;
use nabedra_container_apps::NodeConfig;
use nabedra_container_apps::cluster::{InitOptions, InitResult, RestoreAuthorityInput, keys};
use nabedra_container_apps::types::{FactsReport, MachineFacts, Reserve, now_ms};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::future::Future;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};
use tokio::sync::{OnceCell, Semaphore, SemaphorePermit};

pub const MIB: u64 = 1 << 20;
pub const GIB: u64 = 1 << 30;

/// Test id of the zoo's source cluster (DECISIONS 19: 132-137).
pub const ZOO_ID: u8 = 132;

pub fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}
pub fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
}

static RUNNING: Semaphore = Semaphore::const_new(4);

/// The right to run one cluster-heavy test now (four at a time). A test that needs the zoo asks
/// for the zoo FIRST and takes its permit after.
pub async fn permit() -> SemaphorePermit<'static> {
    RUNNING.acquire().await.expect("semaphore")
}

/// Polls `f` until it answers `Some` or `limit` passes (then `None`): a step that may miss.
pub async fn try_until<T, F, Fut>(limit: Duration, mut f: F) -> Option<T>
where
    F: FnMut() -> Fut,
    Fut: Future<Output = Option<T>>,
{
    let start = Instant::now();
    loop {
        if let Some(v) = f().await {
            return Some(v);
        }
        if start.elapsed() > limit {
            return None;
        }
        tokio::time::sleep(ms(100)).await;
    }
}

/// Timers of every cluster of this file: usage reaches the leader every second, a pending
/// pod opens a shortage after 2 s, a machine idles after 3 s; volume timers never fire.
pub fn tweak(c: &mut NodeConfig) {
    c.usage_settle = ms(1_000);
    c.capacity_grace = ms(2_000);
    c.idle_after = ms(3_000);
    c.volume_repeat = secs(600);
    c.volume_idle_detach = secs(600);
    c.volume_force_detach = secs(600);
}

/// A machine with no room at all (so it idles).
pub fn hidden() -> Reserve {
    Reserve {
        cpu_milli: Some(1 << 40),
        memory_bytes: Some(1 << 60),
        disk_bytes: Some(1 << 60),
    }
}

pub const HOST: &str = "registry.example.test";
pub const REG_USER: &str = "restore-bot";
pub const REG_PASS: &str = "reg-pass-91c4e7d2";
pub const SECRET: &str = "db-password";
pub const SECRET_V1: &str = "zoo-secret-value-v1-7f3a9c";
pub const SECRET_V2: &str = "zoo-secret-value-v2-b81d04";
pub const SECRET_OTHER: &str = "zoo-api-token-3c9e51";

/// The programs in the fixture images, and the private registry, in `w`'s fake Docker.
pub fn scripts(w: &FakeWorld) {
    w.require_login(HOST, REG_USER, REG_PASS);
    w.exit_after("fixture/hnd-auto", 0, ms(150));
    w.exit_after("fixture/hnd-held", 0, secs(3600));
    w.exit_after("fixture/vh", 0, ms(300));
    w.exit_after("fixture/cron-done", 0, ms(150));
}

// ───────────────────────────── declarations ─────────────────────────────

/// A pod-sized app without a port (its pods become ready on the fake runtime).
pub fn tiny(id: &str) -> AppJson {
    let mut a = app_json(id).cpu(0.05).memory(32 * MIB);
    a.0["pod_spec"]
        .as_object_mut()
        .expect("pod_spec")
        .remove("port");
    a
}

/// A handler-only app with one handler.
pub fn handler_app(id: &str, event: &str, image: &str) -> Value {
    json!({"id": id, "handlers": [{
        "event": event,
        "pod_spec": {"image": image, "cpu": 0.05, "memory": 32 * MIB},
        "timeout": 300000}]})
}

/// A cron (`schedule` `None`: manual only).
pub fn cron(id: &str, image: &str, schedule: Option<&str>, retries: u32) -> Value {
    json!({"cron_id": id,
        "pod_spec": {"image": image, "cpu": 0.05, "memory": 32 * MIB},
        "schedule": schedule, "timezone": "UTC", "app_id": null,
        "retries": retries, "timeout": null, "labels": {}})
}

// ───────────────────────────── small readers ─────────────────────────────

pub fn mid(c: &Cluster, i: usize) -> String {
    c.nodes[i].id().to_string()
}

/// A TLS client of node `i` holding `key`.
pub fn client(c: &Cluster, i: usize, key: &str) -> V2 {
    V2::node_tls(c, i, Some(key))
}

/// The JSON of a successful answer, `None` otherwise (a fixture step that may miss).
pub fn soft(r: Resp) -> Option<Value> {
    r.is_success().then_some(r.json)
}

/// The items of the first page of a list (up to 1000), empty when the call fails.
pub async fn list_soft(api: &V2, path: &str) -> Vec<Value> {
    let r = api.call("GET", path).query("limit", "1000").send().await;
    if r.is_success() {
        r.items()
    } else {
        Vec::new()
    }
}

/// Rows of one query on a database file; a failed query is a panic with the SQL.
pub fn rows(path: &Path, sql: &str) -> Vec<Vec<String>> {
    db::rows(path, sql)
        .unwrap_or_else(|e| panic!("{sql} on {}: {e}", path.display()))
        .into_iter()
        .map(|r| {
            r.into_iter()
                .map(|c| {
                    // `db::rows` renders text as `'text'`.
                    match c.strip_prefix('\'').and_then(|s| s.strip_suffix('\'')) {
                        Some(inner) => inner.to_string(),
                        None => c,
                    }
                })
                .collect()
        })
        .collect()
}

pub fn count(path: &Path, sql: &str) -> i64 {
    rows(path, sql)[0][0].parse().expect("a count")
}

/// The first column of every row.
pub fn col(path: &Path, sql: &str) -> Vec<String> {
    rows(path, sql).into_iter().map(|r| r[0].clone()).collect()
}

/// SQL text of a quoted string literal.
pub fn lit(s: &str) -> String {
    format!("'{}'", s.replace('\'', "''"))
}

/// `('a','b')` for an `IN` list; `('')` when empty.
pub fn in_list(v: &[String]) -> String {
    if v.is_empty() {
        return "('')".into();
    }
    format!(
        "({})",
        v.iter().map(|s| lit(s)).collect::<Vec<_>>().join(",")
    )
}

/// The id of every machine and its status.
pub async fn machine_statuses(api: &V2) -> BTreeMap<String, String> {
    list_soft(api, "/v2/machines")
        .await
        .into_iter()
        .map(|m| {
            (
                m["id"].as_str().unwrap_or("?").to_string(),
                m["status"].as_str().unwrap_or("?").to_string(),
            )
        })
        .collect()
}

/// A machine's status, `None` when it is not listed (404).
pub async fn machine_status(api: &V2, id: &str) -> Option<String> {
    let r = api.get(&format!("/v2/machines/{}", enc(id))).await;
    if r.status == 404 {
        return None;
    }
    Some(r.json["status"].as_str().unwrap_or("?").to_string())
}

/// The node that leads, by the cluster status `leader_id` (waits for one).
pub async fn leader(c: &Cluster, api: &V2) -> usize {
    try_until(LONG, || async {
        let r = api.cluster_status().await;
        if r.status != 200 {
            return None;
        }
        let id = r.json["leader_id"].as_str()?.to_string();
        (0..c.nodes.len())
            .find(|i| c.nodes[*i].up() && c.nodes[*i].machine.is_some() && mid(c, *i) == id)
    })
    .await
    .expect("a leader is known")
}

/// Waits until `id` shows `status`.
pub async fn wait_status(api: &V2, id: &str, status: &str, limit: Duration) {
    let got = try_until(limit, || async {
        (machine_status(api, id).await.as_deref() == Some(status)).then_some(())
    })
    .await;
    assert!(
        got.is_some(),
        "machine {id} never became {status}; it is {:?}",
        machine_status(api, id).await
    );
}

/// `YYYY-MM-DD` (UTC) of a wall-clock time.
pub fn day_of(ms: i64) -> String {
    chrono::DateTime::from_timestamp_millis(ms)
        .expect("a representable time")
        .format("%Y-%m-%d")
        .to_string()
}

/// A usage query range that holds today whatever the clock does meanwhile.
pub fn usage_range() -> (String, String) {
    (day_of(now_ms() - 86_400_000), day_of(now_ms() + 86_400_000))
}

pub async fn usage_rows(api: &V2) -> Vec<Value> {
    let (s, e) = usage_range();
    let r = api
        .call("GET", "/v2/usage")
        .queries(&[
            ("start", s.as_str()),
            ("end", e.as_str()),
            ("group_by", "app_id"),
            ("limit", "1000"),
        ])
        .send()
        .await;
    if r.is_success() {
        r.items()
    } else {
        Vec::new()
    }
}

/// `pod_ms` of every usage row by app id.
pub fn pod_ms_by_app(rows: &[Value]) -> BTreeMap<String, i64> {
    rows.iter()
        .filter_map(|r| {
            Some((
                r["group"]["app_id"].as_str()?.to_string(),
                r["pod_ms"].as_i64()?,
            ))
        })
        .collect()
}

/// The containers whose image contains `needle`, oldest first: id, running, environment.
pub fn container_envs(
    w: &FakeWorld,
    needle: &str,
) -> Vec<(String, bool, BTreeMap<String, String>)> {
    let mut v: Vec<_> = w
        .containers()
        .into_iter()
        .filter(|c| c.spec.image.0.contains(needle))
        .map(|c| (c.id.clone(), c.running(), c.spec.env.clone()))
        .collect();
    v.sort_by_key(|(id, _, _)| id.rsplit('-').next().and_then(|x| x.parse::<u64>().ok()));
    v
}

/// A directory's regular files as `relative path -> size`, recursively. Database sidecars
/// (`-wal`, `-shm`, `-journal`) are left out.
pub fn tree(dir: &Path) -> BTreeMap<String, u64> {
    fn walk(base: &Path, dir: &Path, out: &mut BTreeMap<String, u64>) {
        let Ok(rd) = std::fs::read_dir(dir) else {
            return;
        };
        for e in rd.flatten() {
            let p = e.path();
            let rel = p.strip_prefix(base).unwrap().to_string_lossy().to_string();
            let Ok(meta) = e.metadata() else { continue };
            if meta.is_dir() {
                walk(base, &p, out);
            } else if meta.is_file()
                && !(rel.ends_with("-wal") || rel.ends_with("-shm") || rel.ends_with("-journal"))
            {
                out.insert(rel, meta.len());
            }
        }
    }
    let mut out = BTreeMap::new();
    walk(dir, dir, &mut out);
    out
}

/// The file names of [`tree`].
pub fn names(dir: &Path) -> BTreeSet<String> {
    tree(dir).into_keys().collect()
}

/// A logical copy of a database (every table, every row), for "writes nothing" checks that
/// must not depend on how SQLite lays the file out.
pub fn contents(path: &Path) -> BTreeMap<String, Vec<String>> {
    db::dump(path).unwrap_or_else(|e| panic!("dump {}: {e}", path.display()))
}

/// SHA-256 (hex) of a file's bytes.
pub fn sha(path: &Path) -> String {
    nabedra_container_apps::auth::fingerprint_der(
        &std::fs::read(path).unwrap_or_else(|e| panic!("read {}: {e}", path.display())),
    )
}

/// Whether `haystack` holds `needle`.
pub fn holds(haystack: &[u8], needle: &[u8]) -> bool {
    !needle.is_empty() && haystack.windows(needle.len()).any(|w| w == needle)
}

// ───────────────────────────── what the zoo says ─────────────────────────────

/// A volume the zoo provisioned through the volume handler.
#[derive(Clone, Debug)]
pub struct VolumeFact {
    pub volume_id: String,
    pub external_id: String,
}

/// What the live source cluster said just before its backup, and what the backup holds.
#[derive(Clone, Debug, Default)]
pub struct Expect {
    pub cluster_id: String,
    pub revision: u64,
    pub apps: Vec<Value>,
    pub histories: BTreeMap<String, Vec<Value>>,
    pub crons: Vec<Value>,
    pub secrets: Vec<Value>,
    pub registries: Vec<Value>,
    pub prices: Value,
    /// Every deployment id the zoo was given and its revision.
    pub deployments: Vec<(String, u64)>,
    pub usage: BTreeMap<String, i64>,
    pub admin_key: String,
    pub read_key: String,
    pub infra_key: String,
    pub revoked_key: String,
    pub worker_join: String,
    pub controller_join: String,
    pub old_token_ids: Vec<String>,
    pub old_machines: Vec<String>,
    pub idem_key: String,
    pub idem_revision: u64,
    pub volume: Option<VolumeFact>,
    pub ledger_machine: Option<String>,
    /// The cron run held in flight (running at the backup).
    pub held_run: Option<String>,
    /// The handler event held in flight (`hh`): its event id and its run's key.
    pub held_event: Option<u64>,
    pub held_key: Option<String>,
    pub t_backup_ms: i64,
    pub drained: Option<String>,
    // ── from the backup file ──
    pub open_shortages: Vec<String>,
    pub running_drains: Vec<String>,
    pub idle_machines: Vec<String>,
    pub idempotency_rows: i64,
    pub token_rows: i64,
    pub config_rows: Vec<Vec<String>>,
    pub cron_states: Vec<Vec<String>>,
    pub events: Vec<(u64, String)>,
    pub runs: Vec<Vec<String>>,
    pub deliveries: Vec<Vec<String>>,
    pub volumes: Vec<Vec<String>>,
    pub secret_rows: Vec<Vec<String>>,
    /// Things that must not be found anywhere in a backup.
    pub needles: Vec<(String, Vec<u8>)>,
}

pub struct Zoo {
    pub backup: Vec<u8>,
    pub authority: Vec<u8>,
    pub e: Expect,
}

static ZOO: OnceCell<Result<Zoo, String>> = OnceCell::const_new();

/// The zoo, built by the first caller (the others wait). A failed build fails every test that
/// needs it, with the build's own panic message.
pub async fn zoo() -> &'static Zoo {
    let r = ZOO
        .get_or_init(|| async {
            let _p = permit().await;
            match std::panic::AssertUnwindSafe(build_zoo())
                .catch_unwind()
                .await
            {
                Ok(z) => Ok(z),
                Err(p) => {
                    let msg = p
                        .downcast_ref::<String>()
                        .cloned()
                        .or_else(|| p.downcast_ref::<&str>().map(|s| s.to_string()))
                        .unwrap_or_else(|| "a panic".into());
                    Err(format!(
                        "the zoo (source cluster) could not be built: {msg}"
                    ))
                }
            }
        })
        .await;
    match r {
        Ok(z) => z,
        Err(e) => panic!("{e}"),
    }
}

pub fn pem_needle(pem: &[u8]) -> Vec<u8> {
    // The first line of the base64 body: long enough to be unique, short enough to survive a
    // different line wrapping.
    let text = String::from_utf8_lossy(pem).to_string();
    text.lines()
        .find(|l| !l.starts_with("-----") && l.len() >= 32)
        .unwrap_or("no-pem-line")
        .trim()
        .as_bytes()
        .to_vec()
}

/// The secret part of an `nca_v1.<meta>.<secret>` key.
pub fn key_secret(key: &str) -> String {
    key.rsplit('.').next().unwrap_or(key).to_string()
}

/// Makes node `i` report `f(measured)` as its facts (what `Fleet::inject` does).
pub async fn inject(c: &Cluster, i: usize, f: impl Fn(&mut FactsReport)) {
    let local = &c.nodes[i].node.as_ref().expect("node is up").local;
    let mut report = try_until(LONG, || async {
        let raw = local.get(keys::FACTS).ok()??;
        serde_json::from_slice::<FactsReport>(&raw).ok()
    })
    .await
    .unwrap_or_else(|| panic!("node {i} never measured its facts"));
    f(&mut report);
    local
        .put(keys::FACTS, &serde_json::to_vec(&report).unwrap())
        .expect("write facts");
}

/// A controller of the zoo: 0.25 cores, 256 MiB, 10 GiB, nothing held back.
pub fn small_controller(i: usize) -> impl Fn(&mut FactsReport) {
    move |r: &mut FactsReport| {
        r.facts = MachineFacts {
            cpu_milli: Some(250),
            memory_bytes: Some(256 * MIB),
            disk_bytes: Some(10 * GIB),
            arch: Some("amd64".into()),
            cloud: Some("aws".into()),
            zone: Some("zone-a".into()),
            instance_id: Some(format!("i-zoo-{i}")),
            instance_type: None,
        };
        r.reserve = Reserve {
            cpu_milli: Some(0),
            memory_bytes: Some(0),
            disk_bytes: Some(0),
        };
    }
}

async fn build_zoo() -> Zoo {
    let mut c = Cluster::new(ZOO_ID).await;
    c.tweak = Some(tweak);
    let fake = c.tmp.path().join("fake-disks");
    for _ in 0..5 {
        let i = c.add_node(NodeOpts::default()).await;
        c.nodes[i].cfg.fake_block_devices = Some(fake.clone());
    }
    c.nodes[4].cfg.reserve = hidden();
    scripts(&c.world);

    // ── the cluster: three controllers, a worker and a worker with no room ──
    let init = c
        .init_with(
            0,
            InitOptions {
                name: "zoo".into(),
                advertise: c.nodes[0].advertise(),
                pod_cidr: "100.64.0.0/10".parse().unwrap(),
                machine_prefix: 24,
                restore: None,
                restore_authority: None,
                admin_sans: vec!["admin.zoo.test".into()],
                reserve: Default::default(),
            },
        )
        .await;
    c.join(1).await;
    c.join(2).await;
    c.wait_voters(3).await;
    c.join_as(3, "join").await;
    c.join_as(4, "join").await;
    let admin = admin_credential(&c);
    let api = client(&c, 0, &admin);
    let mut e = Expect {
        cluster_id: init.cluster_id.to_string(),
        admin_key: admin.clone(),
        ..Default::default()
    };
    for i in 0..5 {
        e.old_machines.push(mid(&c, i));
    }

    // ── sizes: small controllers, so a 0.5 core pod runs on the worker; every machine is an
    //    instance of the fake cloud, so a persistent volume is an external disk ──
    for i in 0..3 {
        inject(&c, i, small_controller(i)).await;
    }
    inject(&c, 3, |r| {
        r.facts.cloud = Some("aws".into());
        r.facts.zone = Some("zone-a".into());
        r.facts.instance_id = Some("i-zoo-3".into());
    })
    .await;
    inject(&c, 4, |r| {
        r.facts.cloud = Some("aws".into());
        r.facts.zone = Some("zone-a".into());
        r.facts.instance_id = Some("i-zoo-4".into());
    })
    .await;
    for i in 0..5 {
        let id = mid(&c, i);
        try_until(LONG, || async {
            let m = api.get(&format!("/v2/machines/{}", enc(&id))).await;
            (m.status == 200 && m.json["instance_id"] == json!(format!("i-zoo-{i}"))).then_some(())
        })
        .await
        .unwrap_or_else(|| panic!("machine {id} never showed its injected instance id"));
    }

    // ── credentials of every scope, one revoked ──
    let infra = api.create_token("infrastructure", None, None).await;
    let read = api.create_token("read", None, None).await;
    let revoked = api.create_token("read", None, None).await;
    api.delete(&format!("/v2/tokens/{}", enc(&revoked.id)))
        .await
        .ok();
    let wj = api
        .create_token("join-as-worker", Some(3_600_000), Some(5))
        .await;
    let cj = api
        .create_token("join-as-controller", Some(3_600_000), Some(5))
        .await;
    e.infra_key = infra.value.clone();
    e.read_key = read.value.clone();
    e.revoked_key = revoked.value.clone();
    e.worker_join = wj.value.clone();
    e.controller_join = cj.value.clone();
    e.old_token_ids = vec![
        infra.id.clone(),
        read.id.clone(),
        revoked.id.clone(),
        wj.id.clone(),
        cj.id.clone(),
    ];

    // ── secrets, a registry login and a price sheet ──
    api.put(
        &format!("/v2/secrets/{SECRET}"),
        json!({ "value": SECRET_V1 }),
    )
    .await
    .ok();
    api.put("/v2/secrets/api-token", json!({"value": SECRET_OTHER}))
        .await
        .ok();
    api.put(
        &format!("/v2/registries/{HOST}"),
        json!({"username": REG_USER, "password": REG_PASS}),
    )
    .await
    .ok();
    api.put(
        "/v2/prices",
        json!({"currency": "USD", "basis": "reserved", "rules": [
            {"match": {}, "cpu_core_hour": "0.04", "memory_gib_hour": "0.005",
             "disk_gib_month": "0.10"}]}),
    )
    .await
    .ok();

    // ── handlers first, so their deliveries have history ──
    let mut deploys: Vec<Value> = Vec::new();
    deploys.push(
        api.deploy(handler_app("hd", "app.created", "fixture/hnd-auto:1"))
            .await
            .ok(),
    );
    deploys.push(
        api.deploy(handler_app("vh", "volume.*", "fixture/vh:1"))
            .await
            .ok(),
    );

    // ── web: three revisions, the secret rotated once ──
    let d = api
        .deploy(tiny("web").env_secret("DB_PASSWORD", SECRET).scale(1))
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    deploys.push(d);
    let d = api
        .deploy(
            tiny("web")
                .env_secret("DB_PASSWORD", SECRET)
                .scale(2)
                .label("tier", "front"),
        )
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    deploys.push(d);
    api.post(
        &format!("/v2/secrets/{SECRET}:rotate"),
        json!({ "value": SECRET_V2 }),
    )
    .await
    .ok();
    let d = api
        .deploy(
            tiny("web")
                .image("fixture/web:2")
                .env_secret("DB_PASSWORD", SECRET)
                .scale(2)
                .label("tier", "front"),
        )
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(120)).await;
    deploys.push(d);

    // ── more apps ──
    e.idem_key = "zoo-idempotency-key-0001".into();
    let r = api
        .call("PUT", "/v2/apps/idem")
        .json(tiny("idem").scale(1).build())
        .key(&e.idem_key)
        .send()
        .await
        .ok();
    e.idem_revision = r["revision"].as_u64().unwrap_or(0);
    deploys.push(r);
    for app in [
        tiny("api")
            .scale(1)
            .route("api.zoo.example.com", "/")
            .label("team", "zoo"),
        tiny("priv").image(&format!("{HOST}/team/priv:1")).scale(1),
        tiny("ev").scale(1),
        // A pod no machine can ever hold: a shortage opens.
        tiny("huge").cpu(500.0).scale(1),
        // A persistent volume: external, because the cluster has a volume handler.
        tiny("ledger").scale(1).set(
            "volumes",
            json!({"/data": {"name": "ledger", "type": "persistent",
                             "size": GIB, "retain": true}}),
        ),
    ] {
        if let Some(d) = soft(api.deploy(app).await) {
            deploys.push(d);
        }
    }
    for d in &deploys {
        if let (Some(id), Some(rev)) = (d["id"].as_str(), d["revision"].as_u64()) {
            e.deployments.push((id.to_string(), rev));
        }
    }

    // ── crons: a yearly one, an interval one, a paused one, a finished manual run, a held one ──
    for (id, image, schedule, retries) in [
        ("nightly", "fixture/cron-done:1", Some("0 0 1 1 *"), 0),
        ("ticker", "fixture/cron-done:1", Some("1m"), 0),
        ("paused-cron", "fixture/cron-done:1", Some("0 0 1 1 *"), 0),
        ("done", "fixture/cron-done:1", None, 0),
        ("held", "fixture/cron-held:1", None, 2),
    ] {
        api.put(
            &format!("/v2/crons/{id}"),
            cron(id, image, schedule, retries),
        )
        .await
        .ok();
    }
    api.post("/v2/crons/paused-cron:pause", json!({}))
        .await
        .ok();
    let done_id = soft(api.post("/v2/crons/done/runs", json!({})).await)
        .and_then(|r| r["id"].as_str().map(str::to_string));
    if let Some(done_id) = done_id {
        try_until(secs(30), || async {
            let r = api.get(&format!("/v2/runs/{}", enc(&done_id))).await;
            (r.status == 200 && r.json["state"] == "succeeded").then_some(())
        })
        .await;
    }
    // ── the volume: the test plays the cloud and answers `volume.create` and `volume.attach` ──
    let infra_api = client(&c, 0, &infra.value);
    if let Some(vid) = try_until(secs(40), || async {
        api.events_after(0, &["volume.create"])
            .await
            .iter()
            .find(|ev| ev["data"]["app_id"] == "ledger")
            .and_then(|ev| ev["data"]["volume_id"].as_str().map(str::to_string))
    })
    .await
    {
        let ready = |ext: &str| json!({"external_id": ext, "nfs": null, "device": null});
        let r = infra_api
            .post(
                &format!("/v2/volumes/{}:ready", enc(&vid)),
                ready("vol-zoo-1"),
            )
            .await;
        if r.status == 200 {
            // The attach, when the pod is placed.
            try_until(secs(40), || async {
                let attach = api
                    .events_after(0, &["volume.attach"])
                    .await
                    .into_iter()
                    .any(|ev| ev["data"]["volume_id"] == json!(vid));
                attach.then_some(())
            })
            .await;
            infra_api
                .post(
                    &format!("/v2/volumes/{}:ready", enc(&vid)),
                    ready("vol-zoo-1"),
                )
                .await;
            try_until(secs(30), || async {
                let s = api.get("/v2/apps/ledger/volumes/ledger/status").await;
                s.items()
                    .iter()
                    .any(|v| v["state"] == "available")
                    .then_some(())
            })
            .await;
            e.volume = Some(VolumeFact {
                volume_id: vid,
                external_id: "vol-zoo-1".into(),
            });
            e.ledger_machine = api
                .pods("ledger")
                .await
                .first()
                .and_then(|p| p["machine_id"].as_str().map(str::to_string));
        }
    }

    // ── usage: wait until the leader holds rows of `web` ──
    try_until(secs(30), || async {
        let rows = usage_rows(&api).await;
        (pod_ms_by_app(&rows).get("web").copied().unwrap_or(0) > 0).then_some(())
    })
    .await;

    // ── a delivery held in flight ──
    api.deploy(handler_app("hh", "app.updated", "fixture/hnd-held:1"))
        .await
        .ok();
    try_until(secs(40), || async {
        let d = list_soft(&api, "/v2/apps/hd/deliveries").await;
        (!d.is_empty() && d.iter().all(|x| x["state"] == "delivered")).then_some(())
    })
    .await;
    api.deploy(tiny("ev").scale(1).label("bump", "1"))
        .await
        .ok();
    if let Some((key, ev)) = try_until(secs(40), || async {
        container_envs(&c.world, "fixture/hnd-held")
            .into_iter()
            .find(|(_, running, env)| *running && env.contains_key("NCA_EVENT"))
            .map(|(_, _, env)| {
                let ev: Value = serde_json::from_str(&env["NCA_EVENT"]).unwrap_or(Value::Null);
                (env["NCA_API_KEY"].clone(), ev["id"].as_u64())
            })
    })
    .await
    {
        e.held_key = Some(key);
        e.held_event = ev;
    }

    // ── a drain of the machine that holds the volume: the detach is never answered, so the
    //    drain stays `running`. The held cron run starts afterwards, on another machine. ──
    if let Some(m) = e.ledger_machine.clone() {
        let r = api
            .post(
                &format!("/v2/machines/{}:drain", enc(&m)),
                json!({"timeout": 600_000}),
            )
            .await;
        if r.status == 202 || r.status == 200 {
            e.drained = Some(m);
        }
    }

    // ── a cron run held in flight ──
    let held_id = soft(api.post("/v2/crons/held/runs", json!({})).await)
        .and_then(|r| r["id"].as_str().map(str::to_string));
    if let Some(held_id) = held_id {
        e.held_run = try_until(secs(40), || async {
            let r = api.get(&format!("/v2/runs/{}", enc(&held_id))).await;
            (r.status == 200 && r.json["state"] == "running").then(|| held_id.clone())
        })
        .await;
    }

    tokio::time::sleep(secs(6)).await;

    // ── what the live cluster says, right before the backup ──
    e.revision = api.revision().await;
    e.apps = api.list_apps().await;
    for a in &e.apps {
        let id = a["id"].as_str().unwrap().to_string();
        e.histories.insert(
            id.clone(),
            api.list_all(&format!("/v2/apps/{}/history", enc(&id)), &[])
                .await,
        );
    }
    e.crons = list_soft(&api, "/v2/crons").await;
    e.secrets = list_soft(&api, "/v2/secrets").await;
    e.registries = list_soft(&api, "/v2/registries").await;
    e.prices = api.get("/v2/prices").await.json;
    e.usage = pod_ms_by_app(&usage_rows(&api).await);

    // ── the backup, through the local endpoint of the leader, and the restore authority ──
    let lead = leader(&c, &api).await;
    let path = c.tmp.path().join("zoo.backup");
    e.t_backup_ms = now_ms();
    V2::node_local(&c, lead)
        .post("/v2/local/backup", json!({ "path": path }))
        .await
        .ok();
    let authority = crate::support::cluster::restore_authority(
        c.nodes[lead].cluster(),
        c.tmp.path().join("zoo-authority.json"),
    )
    .await;
    let backup = std::fs::read(&path).expect("read the backup");
    let authority_bytes = std::fs::read(&authority.file).expect("read the authority");

    // ── what the backup holds (the file is the truth) ──
    e.open_shortages = col(&path, "SELECT id FROM shortage WHERE closed_at IS NULL");
    e.running_drains = col(
        &path,
        "SELECT machine FROM drain_episode WHERE state = 'running'",
    );
    e.idle_machines = col(&path, "SELECT machine FROM machine_idle_episode");
    e.idempotency_rows = count(&path, "SELECT COUNT(*) FROM idempotency");
    e.token_rows = count(&path, "SELECT COUNT(*) FROM token");
    e.config_rows = rows(&path, "SELECT key, value FROM cluster_config ORDER BY key");
    e.cron_states = rows(
        &path,
        "SELECT cron, paused, cursor FROM cron_state ORDER BY cron",
    );
    e.events = rows(&path, "SELECT seq, type FROM event ORDER BY seq")
        .into_iter()
        .map(|r| (r[0].parse().unwrap(), r[1].clone()))
        .collect();
    e.runs = rows(
        &path,
        "SELECT id, cron_id, state, attempt, COALESCE(message, '') FROM cron_run ORDER BY id",
    );
    e.deliveries = rows(
        &path,
        "SELECT run, app, event_seq, state FROM handler_delivery ORDER BY run",
    );
    e.volumes = rows(
        &path,
        "SELECT volume_id, app, name, external_id, retained, state FROM volume_v2 ORDER BY volume_id",
    );
    e.secret_rows = rows(&path, "SELECT name, version FROM secret ORDER BY name");

    // ── what must never be in a backup ──
    let local = &c.nodes[0].node.as_ref().expect("node 0 is up").local;
    let ca_key = local.get(keys::CA_KEY).ok().flatten().unwrap_or_default();
    let worker_ca_key = local
        .get(keys::WORKER_CA_KEY)
        .ok()
        .flatten()
        .unwrap_or_default();
    e.needles
        .push(("the control CA signing key".into(), pem_needle(&ca_key)));
    e.needles.push((
        "the worker CA signing key".into(),
        pem_needle(&worker_ca_key),
    ));
    for (what, key) in [
        ("the admin key", e.admin_key.clone()),
        ("a read key", e.read_key.clone()),
        ("an infrastructure key", e.infra_key.clone()),
        ("a revoked key", e.revoked_key.clone()),
        ("a join-as-worker token", e.worker_join.clone()),
        ("a join-as-controller token", e.controller_join.clone()),
    ] {
        e.needles.push((what.into(), key.as_bytes().to_vec()));
        let tail = key_secret(&key);
        if tail.len() >= 16 && tail != key {
            e.needles
                .push((format!("the secret part of {what}"), tail.into_bytes()));
        }
    }
    if let Some(k) = &e.held_key {
        e.needles
            .push(("a per-run handler key".into(), k.as_bytes().to_vec()));
    }
    for (what, value) in [
        ("a secret value (v1)", SECRET_V1),
        ("a secret value (v2)", SECRET_V2),
        ("another secret value", SECRET_OTHER),
        ("a registry password", REG_PASS),
    ] {
        e.needles.push((what.into(), value.as_bytes().to_vec()));
    }

    c.shutdown_all().await;
    Zoo {
        backup,
        authority: authority_bytes,
        e,
    }
}

// ───────────────────────────── restoring ─────────────────────────────

/// A cluster restored from a backup.
pub struct Restored {
    pub c: Cluster,
    pub key: String,
    pub init: InitResult,
    /// Just before `init` ran.
    pub t_start: i64,
    pub old: Expect,
}

impl Restored {
    pub fn api(&self, node: usize) -> V2 {
        client(&self.c, node, &self.key)
    }
    pub fn state_db(&self, node: usize) -> PathBuf {
        self.c.nodes[node].cfg.state_db()
    }
}

/// Writes `backup` and `authority` into the cluster's temp dir and returns the options of
/// `nca init --restore` for node `idx`.
pub fn restore_options(c: &Cluster, idx: usize, backup: &[u8], authority: &[u8]) -> InitOptions {
    let b = c.tmp.path().join(format!("input-{idx}.backup"));
    let a = c.tmp.path().join(format!("input-{idx}-authority.json"));
    let _ = std::fs::remove_file(&b);
    let _ = std::fs::remove_file(&a);
    std::fs::write(&b, backup).expect("write the backup");
    std::fs::write(&a, authority).expect("write the authority");
    InitOptions {
        name: format!("t{}", c.test_id),
        advertise: c.nodes[idx].advertise(),
        pod_cidr: "100.64.0.0/10".parse().unwrap(),
        machine_prefix: 24,
        restore: Some(b),
        restore_authority: Some(RestoreAuthorityInput {
            file: a,
            sha256: nabedra_container_apps::auth::fingerprint_der(authority),
        }),
        admin_sans: Vec::new(),
        reserve: Default::default(),
    }
}

/// Restores the zoo into a new cluster of `nodes` nodes under test id `id`; only node 0 is
/// initialised. `setup` runs on the fake Docker before the daemon starts.
pub async fn restore_with(
    zoo: &Zoo,
    id: u8,
    nodes: usize,
    setup: impl FnOnce(&FakeWorld),
) -> Restored {
    let mut c = Cluster::new(id).await;
    c.tweak = Some(tweak);
    for _ in 0..nodes {
        c.add_node(NodeOpts::default()).await;
    }
    scripts(&c.world);
    setup(&c.world);
    let opts = restore_options(&c, 0, &zoo.backup, &zoo.authority);
    let t_start = now_ms();
    let init = c.init_with(0, opts).await;
    Restored {
        key: init.api_key.clone(),
        c,
        init,
        t_start,
        old: zoo.e.clone(),
    }
}

pub async fn restore(zoo: &Zoo, id: u8, nodes: usize) -> Restored {
    restore_with(zoo, id, nodes, |_| {}).await
}

// ───────────────────────────── a tiny source ─────────────────────────────

/// A one-node cluster with one app, its backup and its restore authority, for the tests that
/// are about the file and not about a rich state.
pub struct Tiny {
    pub backup: Vec<u8>,
    pub authority: Vec<u8>,
    pub cluster_id: String,
    pub key: String,
    pub revision: u64,
}

pub async fn tiny_source(id: u8) -> Tiny {
    let mut c = Cluster::new(id).await;
    c.tweak = Some(tweak);
    c.add_node(NodeOpts::default()).await;
    scripts(&c.world);
    let init = c.init(0).await;
    let key = admin_credential(&c);
    let api = client(&c, 0, &key);
    api.put(
        "/v2/secrets/tiny-secret",
        json!({"value": "tiny-secret-value-5d2c"}),
    )
    .await
    .ok();
    let d = api.deploy(tiny("tiny").scale(1)).await.ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let revision = api.revision().await;
    let path = c.tmp.path().join("tiny.backup");
    V2::node_local(&c, 0)
        .post("/v2/local/backup", json!({ "path": path }))
        .await
        .ok();
    let authority = crate::support::cluster::restore_authority(
        c.nodes[0].cluster(),
        c.tmp.path().join("tiny-authority.json"),
    )
    .await;
    let t = Tiny {
        backup: std::fs::read(&path).expect("read the backup"),
        authority: std::fs::read(&authority.file).expect("read the authority"),
        cluster_id: init.cluster_id.to_string(),
        key,
        revision,
    };
    c.shutdown_all().await;
    t
}

/// A node that is not enrolled, started, with nothing under its data directory but what a
/// fresh daemon writes: stops node `idx`, wipes its data directory, starts it again.
pub async fn wipe_and_start(c: &mut Cluster, idx: usize) {
    c.kill(idx).await;
    let dir = c.nodes[idx].cfg.data_dir.clone();
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("recreate the data dir");
    c.nodes[idx].machine = None;
    c.start(idx).await;
}

/// `nca init --restore` of `backup` on node `idx`, without the harness's panic on a refusal:
/// the error text, or the result.
pub async fn try_restore(
    c: &Cluster,
    idx: usize,
    backup: &[u8],
    authority: &[u8],
) -> Result<InitResult, String> {
    let opts = restore_options(c, idx, backup, authority);
    try_init(c, idx, opts).await
}

pub async fn try_init(c: &Cluster, idx: usize, opts: InitOptions) -> Result<InitResult, String> {
    let node = c.nodes[idx].node.as_ref().expect("node is up");
    nabedra_container_apps::cluster::init(node, opts)
        .await
        .map_err(|e| e.to_string())
}

/// A tiny xorshift generator: seeded offsets for the damaged-backup tests.
pub struct Seeded(pub u64);

impl Seeded {
    pub fn next(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        self.0 = x;
        x
    }
}

/// Twenty distinct seeded offsets in `1..len`.
pub fn offsets(seed: u64, len: usize) -> Vec<usize> {
    let mut rng = Seeded(seed);
    let mut out = BTreeSet::new();
    while out.len() < 20 {
        out.insert(1 + (rng.next() as usize) % (len - 1));
    }
    out.into_iter().collect()
}
