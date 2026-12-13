//! Cluster start-up and credentials on the v3 API only, for tests that run on a base whose
//! daemon refuses every `/v2` path ("admin API v2 is retired; use v3").
//!
//! The v2-era [`Cluster::init`], [`Cluster::join`], [`Cluster::wait_serving`] and
//! [`Cluster::join_token`] go through `/v2/...`, so they cannot be used on this base. These
//! functions do the same work the way the other v3 tests do (`v3_placement.rs`,
//! `v3_scale_meter.rs`): `cluster::init`, a restart into the enrolled state, `POST
//! /v3/machines:invite` plus `:confirm`, `cluster::join`, and `GET /v3/local/status`. The old
//! helpers are left as they are.

use super::{Admin, Cluster, LONG, NodeOpts, wait_until};
use nabedra_container_apps::cluster::{InitOptions, init};
use serde_json::{Value, json};

/// Waits until node `idx` answers `GET /v3/local/status` on its Unix socket as initialised and,
/// when `voter` is set, with a known leader.
pub async fn wait_serving_v3(cluster: &Cluster, idx: usize, voter: bool) {
    let admin = cluster.nodes[idx].admin();
    wait_until(LONG, &format!("node {idx} serves /v3/local/status"), || {
        let admin = admin.clone();
        async move {
            let s = admin.get("/v3/local/status").await.ok()?;
            (s["initialised"] == true && (!voter || !s["leader"].is_null())).then_some(())
        }
    })
    .await;
}

/// `POST /v3/tokens` for `scope` (`read`, `deploy`, `infrastructure`, ...) and its
/// confirmation; returns the credential.
pub async fn scoped_credential_v3(cluster: &Cluster, idx: usize, scope: &str) -> String {
    credential_v3(cluster, idx, json!({"scope": scope})).await
}

/// Like [`scoped_credential_v3`] with the whole `POST /v3/tokens` body given (a `deploy` token
/// needs `"workloads": ["app/<id>", ...]`).
pub async fn credential_v3(cluster: &Cluster, idx: usize, body: Value) -> String {
    let admin: Admin = cluster.admin_of(idx);
    let token = admin
        .post("/v3/tokens", body.clone())
        .await
        .unwrap_or_else(|e| panic!("create token {body}: {e}"));
    confirm_v3(&admin, &token).await;
    token["value"].as_str().expect("token value").to_string()
}

/// `POST /v3/machines:invite` for `role` (`controller` or `worker`) and its confirmation;
/// returns the join token `ncaj_...`.
pub async fn invite_v3(cluster: &Cluster, idx: usize, role: &str) -> String {
    let admin: Admin = cluster.admin_of(idx);
    let invite = admin
        .post("/v3/machines:invite", json!({"role": role}))
        .await
        .unwrap_or_else(|e| panic!("invite a {role}: {e}"));
    confirm_v3(&admin, &invite).await;
    invite["value"].as_str().expect("invite value").to_string()
}

async fn confirm_v3(admin: &Admin, token: &Value) {
    admin
        .post(
            &format!("/v3/tokens/{}:confirm", token["id"].as_str().unwrap()),
            json!({}),
        )
        .await
        .unwrap_or_else(|e| panic!("confirm token: {e}"));
}

/// A cluster of `ingress.len()` controllers; `ingress[i]` marks node `i` as an
/// ingress machine. Node 0 is initialised, the others join through it, every node is restarted
/// into its enrolled state, and the call returns once the Raft group has its voters (see below).
pub async fn start_cluster_v3(test_id: u8, ingress: &[bool]) -> Cluster {
    let mut cluster = Cluster::new(test_id).await;
    for &flag in ingress {
        cluster
            .add_node(NodeOpts {
                ingress: flag,
                ..Default::default()
            })
            .await;
    }
    cluster.start(0).await;
    let initialised = init(
        cluster.nodes[0].node.as_ref().unwrap(),
        InitOptions {
            name: format!("certificates-{test_id}"),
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
    for node in 1..ingress.len() {
        let token = invite_v3(&cluster, 0, "controller").await;
        cluster
            .try_join(node, 0, &token)
            .await
            .unwrap_or_else(|e| panic!("join node {node}: {e}"));
        cluster.kill(node).await;
        cluster.start(node).await;
        wait_serving_v3(&cluster, node, true).await;
    }
    // The Raft group has three voters once three controllers are enrolled and one before that
    // (`cluster::decide_after`: `target = if enrolled >= 3 { 3 } else { 1 }`); the other
    // controllers are standbys.
    let want = if ingress.len() >= 3 { 3 } else { 1 };
    wait_until(LONG, &format!("{want} voting controllers"), || async {
        let leader = cluster.nodes.iter().find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(raft)
        })?;
        (leader.membership().voters.len() == want).then_some(())
    })
    .await;
    cluster
}
