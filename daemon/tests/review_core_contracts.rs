//! Hosted public API contracts for errors, enrollment admission and write replay.

mod support;

use axum::http::{Request, header};
use bytes::Bytes;
use http_body_util::Full;
use nabedra_container_apps::{
    ErrorCode,
    api::http::{collect, send},
    auth::JoinToken,
    cluster::{JoinRequest, JoinResponse, machine_info},
    types::{Blueprint, MachineInfo},
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::net::{Ipv4Addr, SocketAddr};
use std::sync::Arc;
use std::time::{Duration, Instant};
use support::*;
use tokio::sync::Barrier;

async fn three_voters(test_id: u8) -> Cluster {
    let mut cluster = Cluster::new(test_id).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for index in 1..3 {
        cluster.join(index).await;
    }
    cluster.wait_voters(3).await;
    cluster
}

async fn applied_everywhere(cluster: &Cluster) {
    for node in &cluster.nodes {
        node.cluster()
            .raft
            .as_ref()
            .unwrap()
            .read_barrier()
            .await
            .unwrap();
    }
}

struct Failure {
    name: &'static str,
    status: u16,
    method: &'static str,
    path: &'static str,
    request: Option<Value>,
    if_match: Option<&'static str>,
    bearer: Option<&'static str>,
}

async fn error_exchange(
    addr: SocketAddr,
    tls: &Arc<rustls::ClientConfig>,
    failure: &Failure,
    admin: &str,
    reader: &str,
) -> (u16, Value) {
    let mut req = Request::builder()
        .method(failure.method)
        .uri(failure.path)
        .header(header::HOST, "localhost")
        .header(header::CONTENT_TYPE, "application/json");
    if let Some(token) = failure.bearer {
        let value = if token == "reader" { reader } else { admin };
        req = req.header(header::AUTHORIZATION, format!("Bearer {value}"));
    }
    if let Some(version) = failure.if_match {
        req = req.header(header::IF_MATCH, version);
    }
    let content = failure
        .request
        .as_ref()
        .map(Value::to_string)
        .unwrap_or_default();
    let response = send(
        addr,
        Some((tls.clone(), "localhost".try_into().unwrap())),
        req.body(Full::new(Bytes::from(content))).unwrap(),
        LONG,
    )
    .await
    .unwrap();
    assert_eq!(response.headers()[header::CONTENT_TYPE], "application/json");
    let (status, body) = collect(response, LONG).await.unwrap();
    (status.as_u16(), serde_json::from_slice(&body).unwrap())
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor020_five_tls_error_shapes_agree_on_all_voters() {
    let mut cluster = three_voters(51).await;
    let lead = cluster.leader().await;
    let admin = cluster.admin_of(lead);
    let admin_bearer = cluster.admin_token.as_ref().unwrap();
    let (_, reader_bearer) = admin.create_token("read", Some("10m"), None).await.unwrap();
    let blueprint = Blueprint {
        apps: vec![app(
            "error-review",
            &[("web", "test/web:1", 0, 0.1, "16Mi")],
        )],
        ..Default::default()
    };
    admin.apply(&blueprint, None, None).await.unwrap();
    applied_everywhere(&cluster).await;
    let cases = [
        Failure {
            name: "unauthenticated",
            status: 401,
            method: "GET",
            path: "/v1/status",
            request: None,
            if_match: None,
            bearer: None,
        },
        Failure {
            name: "forbidden",
            status: 403,
            method: "POST",
            path: "/v1/apps",
            request: Some(json!({"name":"blocked"})),
            if_match: None,
            bearer: Some("reader"),
        },
        Failure {
            name: "not_found",
            status: 404,
            method: "GET",
            path: "/v1/apps/missing",
            request: None,
            if_match: None,
            bearer: Some("admin"),
        },
        Failure {
            name: "conflict",
            status: 409,
            method: "PUT",
            path: "/v1/apps/error-review/pods/web",
            request: Some(json!({"name":"web","image":"test/web:2","replicas":0})),
            if_match: Some("0"),
            bearer: Some("admin"),
        },
        Failure {
            name: "invalid",
            status: 400,
            method: "POST",
            path: "/v1/apps/error-review/pods",
            request: Some(json!({"name":"Upper","image":"test/web:1","replicas":0})),
            if_match: None,
            bearer: Some("admin"),
        },
    ];
    let tls = tls::client_config(None);
    let mut request_ids = BTreeSet::new();
    for seed in 0..20 {
        let mut rng = Rng::new(seed);
        let rotation = rng.below(cases.len() as u64) as usize;
        let follower = (lead + 1 + rng.below(2) as usize) % 3;
        let mut messages = BTreeMap::new();
        for pair in 0..100 {
            let ingress = if pair % 2 == 0 { lead } else { follower };
            for index in 0..cases.len() {
                let expected = &cases[(index + rotation) % cases.len()];
                let (status, body) = error_exchange(
                    cluster.nodes[ingress].listen(),
                    &tls,
                    expected,
                    admin_bearer,
                    &reader_bearer,
                )
                .await;
                assert_eq!(status, expected.status, "COR-020 {}", expected.name);
                assert_eq!(body.as_object().unwrap().len(), 1);
                let error = body["error"].as_object().unwrap();
                assert_eq!(error.len(), 3);
                assert_eq!(error["code"], expected.name);
                let message = error["message"].as_str().unwrap();
                assert!(!message.is_empty());
                assert!(request_ids.insert(error["request_id"].as_str().unwrap().to_string()));
                let previous = messages
                    .entry(expected.name)
                    .or_insert_with(|| message.to_string());
                assert_eq!(
                    previous, message,
                    "COR-020 leader and follower messages differ"
                );
            }
        }
        eprintln!("COR-020 seed={seed} leader={lead} follower={follower} five_codes=500");
    }
    assert_eq!(request_ids.len(), 10_000);
    cluster.shutdown_all().await;
}

fn join_info(base: &MachineInfo, seed: u64, group: u8, slot: u8) -> MachineInfo {
    let mut info = base.clone();
    let ip = Ipv4Addr::new(127, 88 + group, (seed + 1) as u8, slot + 1);
    info.hostname = format!("fixture-{seed}-{group}-{slot}");
    info.advertise = SocketAddr::new(ip.into(), 7400);
    info.addresses = vec![ip.into()];
    info
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con001_concurrent_joins_spend_only_committed_uses() {
    let mut cluster = three_voters(52).await;
    let lead = cluster.leader().await;
    let admin = cluster.admin_of(lead);
    let base = machine_info(&cluster.nodes[lead].cfg, cluster.nodes[lead].advertise());
    let mut unique_blocks = BTreeSet::new();
    for seed in 0..100 {
        let mut rng = Rng::new(seed);
        let shift = rng.below(3) as usize;
        for (limit, competitors) in [(2, 6), (1, 5)] {
            let (id, encoded) = admin
                .create_token("join", Some("10m"), Some(limit))
                .await
                .unwrap();
            let token = JoinToken::decode(&encoded).unwrap();
            applied_everywhere(&cluster).await;
            let barrier = Arc::new(Barrier::new(competitors + 1));
            let mut candidates = Vec::new();
            for slot in 0..competitors {
                let voter = (slot + shift) % 3;
                let endpoint = Admin::tls(cluster.nodes[voter].listen(), Some(&token.bearer));
                let request = JoinRequest {
                    install_id: uuid::Uuid::from_u128(
                        (seed as u128 + 1) << 32 | (limit as u128) << 16 | slot as u128,
                    ),
                    info: join_info(&base, seed, limit as u8, slot as u8),
                    csr_pem: support::cluster::join_csr(),
                };
                let body = serde_json::to_value(&request).unwrap();
                let barrier = barrier.clone();
                let attempt = tokio::spawn(async move {
                    barrier.wait().await;
                    let sent = Instant::now();
                    let answer = endpoint
                        .client
                        .request::<JoinResponse>("POST", "/v1/join", Some(&body), &[])
                        .await;
                    (sent, answer)
                });
                candidates.push((request, attempt));
            }
            barrier.wait().await;
            let mut sent = Vec::new();
            let mut successes = Vec::new();
            let mut denied = Vec::new();
            for (request, attempt) in candidates {
                let (time, answer) = attempt.await.unwrap();
                sent.push(time);
                match answer {
                    Ok(joined) => successes.push((request, joined)),
                    Err(error) => {
                        assert_ne!(
                            error.code,
                            ErrorCode::UnknownOutcome,
                            "ambiguous enrollment"
                        );
                        denied.push(request.install_id);
                    }
                }
            }
            let spread = sent
                .iter()
                .max()
                .unwrap()
                .duration_since(*sent.iter().min().unwrap());
            assert!(
                spread <= Duration::from_millis(5),
                "join fixture release span {spread:?}"
            );
            assert_eq!(successes.len(), limit as usize, "CON-001 seed {seed}");
            let state = cluster.nodes[lead].cluster().group_state().unwrap();
            for id in denied {
                assert!(state.machine_by_install_id(id).unwrap().is_none());
            }
            for (request, reply) in successes {
                assert!(unique_blocks.insert(reply.block));
                let stored = state
                    .machine_by_install_id(request.install_id)
                    .unwrap()
                    .unwrap();
                assert_eq!(stored.block, reply.block);
                let replay =
                    Admin::tls(cluster.nodes[(lead + 1) % 3].listen(), Some(&token.bearer));
                let body = serde_json::to_value(request).unwrap();
                let prior: JoinResponse = replay
                    .client
                    .request("POST", "/v1/join", Some(&body), &[])
                    .await
                    .unwrap();
                assert_eq!((prior.machine, prior.block), (reply.machine, reply.block));
            }
            let remaining = admin.get(&format!("/v1/tokens/{id}")).await.unwrap();
            assert_eq!(remaining["uses_left"], 0);
            eprintln!(
                "CON-001 seed={seed} limit={limit} contenders={competitors} release_us={}",
                spread.as_micros()
            );
        }
    }
    assert_eq!(unique_blocks.len(), 300);
    cluster.shutdown_all().await;
}
