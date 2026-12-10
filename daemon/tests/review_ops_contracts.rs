//! Hosted checks through normal enrollment, HTTPS and placement paths.

mod support;

use nabedra_container_apps::{
    ErrorCode, NodeConfig, auth::JoinToken, cluster::JoinRequest, types::*,
};
use serde_json::json;
use std::process::Command;
use std::time::Duration;
use support::*;
use tokio::time::Instant;

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn join_credentials_are_recognized_but_restricted() {
    let paths = [
        "/v1/status",
        "/v1/apps",
        "/v1/blueprint",
        "/v1/blueprint/history",
        "/v1/machines",
        "/v1/events",
        "/v1/resources",
        "/v1/metrics",
        "/v1/secrets",
        "/v1/backup",
    ];
    for seed in 0..20 {
        let mut cluster = Cluster::new(150 + seed).await;
        for _ in 0..4 {
            cluster.add_node(NodeOpts::default()).await;
        }
        cluster.init(0).await;
        cluster.join(1).await;
        cluster.join(2).await;
        cluster.wait_voters(3).await;
        let voter = cluster.admin_of(0);
        let (join_id, join) = voter
            .create_token("join", Some("1h"), Some(1))
            .await
            .unwrap();
        let (expired_id, expired) = voter.create_token("join", Some("1ms"), None).await.unwrap();
        let expiry = voter
            .get(&format!("/v1/tokens/{expired_id}"))
            .await
            .unwrap();
        let expires_at = expiry["expires_at"].as_i64().unwrap();
        wait_for(
            LONG,
            &format!("SEC-031 seed {seed}, the expired fixture has passed its stamped expiry"),
            || async { now_ms() >= expires_at },
        )
        .await;
        let (revoked_id, revoked) = voter.create_token("join", Some("1h"), None).await.unwrap();
        for (index, node) in cluster.nodes[..3].iter().enumerate() {
            let client = Admin::tls(node.listen(), Some(&revoked));
            wait_for(
                LONG,
                &format!("SEC-031 seed {seed}, voter {index}, join envelope visible before revoke"),
                || async { code(&client.get("/v1/status").await) == Some(ErrorCode::Forbidden) },
            )
            .await;
        }
        // Start before sending DELETE so the deadline also bounds the interval from commit.
        let revoke_requested = Instant::now();
        voter.revoke_token(&revoked_id).await.unwrap();
        let revoke_returned = Instant::now();
        let deadline = revoke_requested + Duration::from_secs(5);
        let answering = Admin::tls(cluster.nodes[0].listen(), Some(&revoked));
        assert_eq!(
            code(&answering.get("/v1/status").await),
            Some(ErrorCode::Unauthenticated),
            "SEC-031 seed {seed}, answering voter 0, revoked join envelope"
        );
        // SEC-029 permits up to five seconds for other endpoints to observe the revoke.
        let checks = cluster.nodes[1..3].iter().enumerate().map(|(index, node)| {
            let client = Admin::tls(node.listen(), Some(&revoked));
            async move {
                tokio::time::timeout_at(deadline, async {
                    loop {
                        let response = client.get("/v1/status").await;
                        match code(&response) {
                            Some(ErrorCode::Unauthenticated) => {
                                let observed = Instant::now();
                                assert!(
                                    observed <= deadline,
                                    "SEC-031 seed {seed}, voter {}, revoked join envelope: 401 arrived after 5s",
                                    index + 1
                                );
                                break observed;
                            }
                            Some(ErrorCode::Forbidden) => {
                                tokio::time::sleep(Duration::from_millis(50)).await;
                            }
                            other => panic!(
                                "SEC-031 seed {seed}, voter {}, revoked join envelope: unexpected {other:?}",
                                index + 1
                            ),
                        }
                    }
                })
                .await
                .unwrap_or_else(|_| {
                    panic!(
                        "SEC-031 seed {seed}, voter {}, revoked join envelope: no 401 within 5s",
                        index + 1
                    )
                })
            }
        });
        let last_observed = futures_util::future::join_all(checks)
            .await
            .into_iter()
            .max()
            .expect("both remote voters observed revocation");
        println!(
            "SEC-031 seed={seed} remote_revocations_observed_ms={} revoke_request_to_remote_ms={}",
            (last_observed - revoke_returned).as_millis(),
            (last_observed - revoke_requested).as_millis()
        );
        let (_, admin_bearer) = voter.create_token("admin", None, None).await.unwrap();
        let (_, read) = voter.create_token("read", None, None).await.unwrap();
        let mut restricted_envelope = JoinToken::decode(&join).unwrap();
        restricted_envelope.bearer = admin_bearer.clone();
        let wrong_scope = restricted_envelope.encode();
        let mut rng = Rng::new(seed as u64);
        let start = rng.below(paths.len() as u64) as usize;
        for (index, node) in cluster.nodes[..3].iter().enumerate() {
            let join_client = Admin::tls(node.listen(), Some(&join));
            for path in paths.iter().cycle().skip(start).take(paths.len()) {
                assert_eq!(
                    code(&join_client.get(path).await),
                    Some(ErrorCode::Forbidden),
                    "seed {seed}, voter {index}, route {path}"
                );
            }
            for (case, invalid) in [
                ("expired join envelope", &expired),
                ("wrapped admin", &wrong_scope),
            ] {
                let client = Admin::tls(node.listen(), Some(invalid));
                assert_eq!(
                    code(&client.get("/v1/status").await),
                    Some(ErrorCode::Unauthenticated),
                    "SEC-031 seed {seed}, voter {index}, {case}"
                );
            }
            let join_request = JoinRequest {
                install_id: uuid::Uuid::new_v4(),
                info: nabedra_container_apps::cluster::machine_info(&node.cfg, node.advertise()),
                csr_pem: support::cluster::join_csr(),
            };
            for ordinary in [&admin_bearer, &read] {
                let client = Admin::tls(node.listen(), Some(ordinary));
                let request = serde_json::to_value(&join_request).unwrap();
                assert_eq!(
                    code(&client.post("/v1/join", request).await),
                    Some(ErrorCode::Forbidden)
                );
            }
        }
        let info = voter.get(&format!("/v1/tokens/{join_id}")).await.unwrap();
        assert_eq!(info["uses_left"], 1);
        assert_eq!(voter.machines().await.unwrap().len(), 3);
        let actual = cluster.try_join(3, 0, &join).await.unwrap();
        cluster.restart(3).await;
        cluster.wait_joined(actual).await;
        println!(
            "SEC-031 seed={seed} ordinary_joins_denied=6 join_routes_denied=30 token_use_retained_then_enrolled=true"
        );
        cluster.shutdown_all().await;
    }
}

fn filesystem_bytes(directory: &std::path::Path) -> u64 {
    let output = Command::new("stat")
        .args(["-f", "-c", "%S %b"])
        .arg(directory)
        .output()
        .expect("run host stat");
    assert!(output.status.success());
    std::str::from_utf8(&output.stdout)
        .unwrap()
        .split_whitespace()
        .map(|column| column.parse::<u64>().unwrap())
        .product()
}

fn pinned_app(name: &str, cpu: f64, memory: &str) -> App {
    let mut resource = app(name, &[("single", "review/capacity:1", 1, cpu, memory)]);
    resource.placement.selector = Some(MachineSelector {
        labels: [("capacity-fixture".into(), "true".into())].into(),
        architecture: None,
    });
    resource
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fresh_machines_publish_and_enforce_host_capacity() {
    let mut cluster = Cluster::new(173).await;
    // `capacity.needed` follows a shortage after a grace period (30 s by default).
    cluster.tweak = Some(|cfg: &mut NodeConfig| cfg.capacity_grace = Duration::from_secs(1));
    cluster
        .add_node(NodeOpts {
            labels: [("capacity-fixture".into(), "true".into())].into(),
            ..Default::default()
        })
        .await;
    for _ in 1..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let admin = cluster.admin_of(0);
    for node in &cluster.nodes {
        let record = admin.machine(node.id()).await.unwrap();
        let measured = filesystem_bytes(&node.cfg.data_dir);
        assert!(measured > 0);
        assert_eq!(record.info.capacity.disk_bytes, measured);
        assert_eq!(
            record.info.allocatable.disk_bytes,
            measured - measured.div_ceil(10),
            "RES-003 filesystem reservation"
        );
        // 1.1.0 system reservation (plans/1.1.0/cluster/machines.md): 0.25 cores, 512Mi plus
        // 5% of memory, 10% of disk (above).
        assert_eq!(
            record.info.allocatable.cpu_milli,
            record.info.capacity.cpu_milli - 250
        );
        assert_eq!(
            record.info.allocatable.memory_bytes,
            record.info.capacity.memory_bytes
                - ((512 << 20) + record.info.capacity.memory_bytes / 20)
        );
        println!(
            "RES-003 machine={} capacity_disk_bytes={measured} allocatable_disk_bytes={}",
            node.id(),
            record.info.allocatable.disk_bytes
        );
    }
    let target = admin.machine(cluster.nodes[0].id()).await.unwrap();
    let capacity = target.info.allocatable;
    let cases = [
        (
            "cpu",
            capacity.cpu_milli as f64 / 1000.0,
            "4Mi".to_owned(),
            0.001,
            "4Mi",
        ),
        (
            "memory",
            0.001,
            capacity.memory_bytes.to_string(),
            0.001,
            "1Mi",
        ),
    ];
    for (name, cpu, memory, extra_cpu, extra_memory) in cases {
        let full = format!("{name}-full");
        let extra = format!("{name}-extra");
        let revision = admin
            .apply(
                &Blueprint {
                    apps: vec![pinned_app(&full, cpu, &memory)],
                    ..Default::default()
                },
                None,
                None,
            )
            .await
            .unwrap();
        wait_for(LONG, "exact fill scheduled", || async {
            admin
                .ready_instances(&full, "single")
                .await
                .is_ok_and(|ready| ready.len() == 1 && ready[0].machine == Some(target.id))
        })
        .await;
        let more = pinned_app(&extra, extra_cpu, extra_memory);
        admin
            .post("/v1/apps", serde_json::to_value(more).unwrap())
            .await
            .unwrap();
        wait_for(
            LONG,
            "extra allocation becomes a recorded shortage",
            || async {
                // `capacity.needed` (1.1.0) names no app: it carries what the pending pods
                // request, which differs between the two cases by memory.
                admin
                    .events(0, &["capacity.needed"])
                    .await
                    .is_ok_and(|events| {
                        events.iter().any(|event| {
                            event.data["pending_pods"] == 1
                                && event.data["requested"]["memory"] == extra_memory
                                && event.data["requested"]["cpu"]
                                    .as_f64()
                                    .is_some_and(|cpu| (cpu - extra_cpu).abs() < 1e-9)
                        })
                    })
            },
        )
        .await;
        let pending = admin.instances(&extra, "single").await.unwrap();
        assert_eq!(pending.len(), 1);
        assert!(pending[0].machine.is_none());
        println!("RES-003 exact_{name}_fill_ready=true one_extra_pending=true revision={revision}");
        for app in [full, extra] {
            admin.delete(&format!("/v1/apps/{app}")).await.unwrap();
        }
        wait_for(
            Duration::from_secs(30),
            "capacity reservation released",
            || async {
                let host = admin
                    .get(&format!("/v1/machines/{}", target.id))
                    .await
                    .unwrap();
                host["allocated"]["cpu_milli"] == json!(0)
                    && host["allocated"]["memory_bytes"] == json!(0)
            },
        )
        .await;
    }
    cluster.shutdown_all().await;
}
