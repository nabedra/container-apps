//! Helpers of the app-deploy tests (`v2_deploy.rs`, `v2_deploy_validation.rs`): what is
//! deployed through `/v2/apps` and how a test looks at the result. Built on [`super::v2`].
//!
//! # What a test can observe at the 1.1.0 base commit
//!
//! - Committed state: `GET /v2/apps`, `/v2/apps/{id}`, `/history`, `/v2/cluster/status`
//!   (`revision`), `/v2/deployments/{id}` and `/v2/events`.
//! - Runtime: the fake Docker of the cluster ([`FakeWorld`]): [`pods`] are the running
//!   containers of an app (`nca.alloc` label `<app>/main/<ordinal>`, `nca.generation` label,
//!   pinned image, env), [`creates`] counts every container ever created.
//! - Not available yet: `/v2/apps/{id}/status` and `/pods` answer `503` (the runtime package is
//!   not merged) and a pod never becomes `ready` on the fake runtime (readiness is a real
//!   network probe). A test that needs `ready` is marked `#[ignore = "needs the probe hook"]`.
//!
//! # Test ids
//!
//! `Cluster::new(id)` keeps address ranges apart (127.<id>.x.y). The deploy area owns 50-59;
//! there are more tests than ids, so [`tid`] spreads them over the ten ids. Two clusters of one
//! id differ in their port, which `Cluster::new` picks free on every address it uses, so they
//! can run side by side.

#![allow(dead_code)]

use super::cluster::{Cluster, LONG, NodeOpts};
use super::fakes::{FakeContainer, FakeWorld, Op};
use super::v2::*;
use super::wait_for;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

pub const MIB: u64 = 1 << 20;
/// The normalized spelling of `shop/web:1`: the key of the fake registry and of
/// `resolved_images` (v2.md §8.3).
pub const WEB: &str = "docker.io/shop/web:1";

/// Test id `n` (any number) folded into the deploy range 50-59.
pub fn tid(n: u8) -> u8 {
    50 + n % 10
}

/// A small app: image `shop/web:1`, cpu 0.05, memory 16 MiB, `scale` 1.
pub fn small(id: &str) -> AppJson {
    app_json(id).image("shop/web:1").cpu(0.05).memory(16 * MIB)
}

/// The 64-hex digest `n` (stable, distinct per `n`).
pub fn digest(n: u8) -> String {
    format!("sha256:{}", format!("{n:02x}").repeat(32))
}

/// `repo@sha256:..` as the product pins `repo:tag` at `digest`.
pub fn pinned(repo: &str, digest: &str) -> String {
    format!("{repo}@{digest}")
}

// ───────────────────────────── clusters ─────────────────────────────

/// One initialised controller and its admin client over TLS.
pub async fn one(test_id: u8) -> (Cluster, V2) {
    let c = single_node(test_id).await;
    let v2 = V2::node_tls(&c, 0, Some(&admin_credential(&c)));
    (c, v2)
}

/// Three controllers (voters) and one admin client per node, in node order.
pub async fn three(test_id: u8) -> (Cluster, Vec<V2>) {
    let mut c = Cluster::new(test_id).await;
    for _ in 0..3 {
        c.add_node(NodeOpts::default()).await;
    }
    c.init(0).await;
    c.join(1).await;
    c.join(2).await;
    c.wait_voters(3).await;
    let admin = admin_credential(&c);
    let clients = (0..3).map(|i| V2::node_tls(&c, i, Some(&admin))).collect();
    (c, clients)
}

// ───────────────────────────── answers ─────────────────────────────

/// `revision` of a deployment answer.
#[track_caller]
pub fn rev(d: &Value) -> u64 {
    d["revision"]
        .as_u64()
        .unwrap_or_else(|| panic!("no numeric revision in {d}"))
}

/// `action` of a deployment answer.
pub fn action(d: &Value) -> &str {
    d["action"].as_str().unwrap_or("")
}

/// `id` of a deployment answer.
#[track_caller]
pub fn dep_id(d: &Value) -> String {
    d["id"]
        .as_str()
        .unwrap_or_else(|| panic!("no deployment id in {d}"))
        .to_string()
}

/// The changes of a deployment answer.
pub fn changes(d: &Value) -> Vec<Value> {
    d["changes"].as_array().cloned().unwrap_or_default()
}

/// Every key of every `diff` of the answer's changes.
pub fn diff_keys(d: &Value) -> Vec<String> {
    changes(d)
        .iter()
        .flat_map(|c| {
            c["diff"]
                .as_object()
                .map(|o| o.keys().cloned().collect::<Vec<_>>())
                .unwrap_or_default()
        })
        .collect()
}

/// Whether some change of the answer is flagged `requires_rollout`.
pub fn rolls_out(d: &Value) -> bool {
    changes(d)
        .iter()
        .any(|c| c["requires_rollout"] == json!(true))
}

/// The status of the deployment `d` (`GET /v2/deployments/{id}`).
pub async fn dep_status(v2: &V2, d: &Value) -> Value {
    v2.deployment_status(&dep_id(d)).await.ok()
}

/// The generation the deployment `d` committed for its first app.
pub async fn generation(v2: &V2, d: &Value) -> u64 {
    let s = dep_status(v2, d).await;
    s["apps"][0]["generation"]
        .as_u64()
        .unwrap_or_else(|| panic!("no generation in {s}"))
}

/// The state of the deployment `d`.
pub async fn dep_state(v2: &V2, d: &Value) -> String {
    dep_status(v2, d).await["state"]
        .as_str()
        .unwrap_or("")
        .to_string()
}

/// Every revision of an app, newest first.
pub async fn history(v2: &V2, id: &str) -> Vec<Value> {
    v2.list_all(&format!("/v2/apps/{}/history", enc(id)), &[])
        .await
}

/// `PUT /v2/secrets/{name}`.
pub async fn set_secret(v2: &V2, name: &str, value: &str) {
    v2.put(
        &format!("/v2/secrets/{}", enc(name)),
        json!({ "value": value }),
    )
    .await
    .ok();
}

/// `POST /v2/apps/{id}:rollback`.
pub async fn rollback(v2: &V2, id: &str, revision: u64) -> Resp {
    v2.post(
        &format!("/v2/apps/{}:rollback", enc(id)),
        json!({ "revision": revision }),
    )
    .await
}

/// `PUT /v2/apps/{id}?refresh_images=true`.
pub async fn deploy_refresh(v2: &V2, app: impl Into<Value>) -> Resp {
    let app: Value = app.into();
    let id = app["id"].as_str().expect("app id").to_string();
    v2.call("PUT", &format!("/v2/apps/{}", enc(&id)))
        .query("refresh_images", "true")
        .json(app)
        .send()
        .await
}

/// `PUT /v2/apps/{id}` with an explicit `Idempotency-Key`.
pub async fn deploy_keyed(v2: &V2, app: impl Into<Value>, key: &str) -> Resp {
    let app: Value = app.into();
    let id = app["id"].as_str().expect("app id").to_string();
    v2.call("PUT", &format!("/v2/apps/{}", enc(&id)))
        .key(key)
        .json(app)
        .send()
        .await
}

/// `PUT /v2/apps/{id}` with `If-Match: <revision>`.
pub async fn deploy_if_match(v2: &V2, app: impl Into<Value>, revision: u64) -> Resp {
    let app: Value = app.into();
    let id = app["id"].as_str().expect("app id").to_string();
    v2.call("PUT", &format!("/v2/apps/{}", enc(&id)))
        .if_match(revision)
        .json(app)
        .send()
        .await
}

// ───────────────────────────── state dump ─────────────────────────────

/// What "nothing was committed" means: the cluster revision, every app and its history, and
/// the ids of every `app.*` event.
#[derive(Clone, Debug, PartialEq)]
pub struct Dump {
    pub revision: u64,
    pub apps: Vec<Value>,
    pub histories: BTreeMap<String, Vec<Value>>,
    pub app_events: Vec<u64>,
}

pub async fn dump(v2: &V2) -> Dump {
    let revision = v2.revision().await;
    let apps = v2.list_apps().await;
    let mut histories = BTreeMap::new();
    for a in &apps {
        let id = a["id"].as_str().expect("app id").to_string();
        let h = history(v2, &id).await;
        histories.insert(id, h);
    }
    let app_events = v2
        .events_after(0, &["app.*"])
        .await
        .iter()
        .map(|e| e["id"].as_u64().expect("event id"))
        .collect();
    Dump {
        revision,
        apps,
        histories,
        app_events,
    }
}

// ───────────────────────────── the fake runtime ─────────────────────────────

/// The running containers of an app (its `main` pod), by ordinal.
pub fn pods(world: &FakeWorld, app: &str) -> Vec<FakeContainer> {
    let mut v = world.running_of(&format!("{app}/main/"));
    v.sort_by(|a, b| a.alloc().cmp(&b.alloc()).then(a.id.cmp(&b.id)));
    v
}

/// Container ids of [`pods`].
pub fn pod_ids(world: &FakeWorld, app: &str) -> BTreeSet<String> {
    pods(world, app).into_iter().map(|c| c.id).collect()
}

/// The running containers of an app at generation `g`.
pub fn pods_at(world: &FakeWorld, app: &str, g: u64) -> Vec<FakeContainer> {
    pods(world, app)
        .into_iter()
        .filter(|c| c.generation() == Some(g))
        .collect()
}

/// Containers ever created (running or not).
pub fn creates(world: &FakeWorld) -> usize {
    world.calls().iter().filter(|c| c.op == Op::Create).count()
}

/// Containers of `app` ever created.
pub fn creates_of(world: &FakeWorld, app: &str) -> usize {
    let prefix = format!("{app}/main/");
    world
        .calls()
        .iter()
        .filter(|c| {
            c.op == Op::Create && c.alloc.as_deref().is_some_and(|a| a.starts_with(&prefix))
        })
        .count()
}

/// Containers of `app` that still exist in the fake Docker (running or not, not removed).
pub fn live_of(world: &FakeWorld, app: &str) -> Vec<FakeContainer> {
    let prefix = format!("{app}/main/");
    world
        .live_containers()
        .into_iter()
        .filter(|c| c.alloc().is_some_and(|a| a.starts_with(&prefix)))
        .collect()
}

/// Waits until exactly `n` containers of `app` run.
pub async fn wait_pods(world: &FakeWorld, app: &str, n: usize) {
    wait_for(LONG, &format!("{n} running pods of {app}"), || async move {
        pods(world, app).len() == n
    })
    .await;
}

/// Waits until at least `n` containers of `app` run at generation `g`.
pub async fn wait_pods_at(world: &FakeWorld, app: &str, g: u64, n: usize) {
    wait_for(
        LONG,
        &format!("{n} running pods of {app} at generation {g}"),
        || async move { pods_at(world, app, g).len() >= n },
    )
    .await;
}

/// Waits until no container of `app` exists any more.
pub async fn wait_gone(world: &FakeWorld, app: &str) {
    wait_for(LONG, &format!("no container of {app}"), || async move {
        live_of(world, app).is_empty()
    })
    .await;
}

/// A window in which an unwanted reaction (a restart, a new container) would have shown up:
/// ten reconcile intervals of the test configuration.
pub async fn settle() {
    tokio::time::sleep(Duration::from_millis(1_500)).await;
}

// ───────────────────────────── more helpers ─────────────────────────────

/// A declaration with `scale` 0: committed state only, no container ever.
pub fn cold(id: &str) -> Value {
    small(id).scale(0).build()
}

/// A handler on an event nothing raises in these tests (no handler pod ever runs).
pub fn hdl(image: &str) -> Value {
    json!({"event": "capacity.needed", "pod_spec": {"image": image, "cpu": 0.05, "memory": 16 * MIB}})
}

/// `method path` with an explicit `Idempotency-Key` (deploy, remove, rollback, restart).
pub async fn keyed(v2: &V2, method: &str, path: &str, body: Option<Value>, key: &str) -> Resp {
    let mut call = v2.call(method, path).key(key);
    if let Some(b) = body {
        call = call.json(b);
    }
    call.send().await
}

/// The highest generation among the live containers of `app` (0 when there is none).
pub fn max_gen(world: &FakeWorld, app: &str) -> u64 {
    live_of(world, app)
        .iter()
        .filter_map(|c| c.generation())
        .max()
        .unwrap_or(0)
}

/// Runs `f(0..n)` at the same time (each on its own task) and returns the answers in index
/// order.
pub async fn concurrently<F, Fut>(n: usize, f: F) -> Vec<Resp>
where
    F: Fn(usize) -> Fut,
    Fut: std::future::Future<Output = Resp> + Send + 'static,
{
    let mut set = tokio::task::JoinSet::new();
    for i in 0..n {
        let fut = f(i);
        set.spawn(async move { (i, fut.await) });
    }
    let mut out = Vec::new();
    while let Some(r) = set.join_next().await {
        out.push(r.expect("a request task panicked"));
    }
    out.sort_by_key(|(i, _)| *i);
    out.into_iter().map(|(_, r)| r).collect()
}
