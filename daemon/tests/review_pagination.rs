//! Public continuation provenance, stable keysets, and restore fencing.

mod support;

use nabedra_container_apps::{
    ErrorCode,
    cluster::{InitOptions, backup},
    types::{Blueprint, Command, Labels, MAX_BATCH, Outcome},
};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use support::*;

fn token(page: &Value) -> &str {
    let token = page["next_page_token"].as_str().expect("next page token");
    assert!(token.starts_with("pc1."));
    token
}

fn rows(page: &Value) -> &[Value] {
    page["items"].as_array().unwrap()
}

async fn invalid(admin: &Admin, path: &str) {
    let reply = admin.get(path).await;
    assert_eq!(
        code(&reply),
        Some(ErrorCode::Invalid),
        "EDGE-008 accepted a foreign or malformed cursor"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cluster_tokens_verify_across_ingress_and_reject_wrong_scope() {
    let mut cluster = Cluster::new(46).await;
    for _ in 0..6 {
        cluster
            .add_node(NodeOpts {
                labels: Labels::from([
                    ("zone".into(), "west".into()),
                    ("tier".into(), "web".into()),
                ]),
                ..Default::default()
            })
            .await;
    }
    let initialized = cluster.init(0).await;
    for index in 1..6 {
        // 1.1.0: node 5 must be a controller outside the Raft group (a relaying member); an
        // ordinary `join(5)` now enrols a worker, which serves no admin API.
        cluster.join_as(index, "join-control-plane").await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let app_list: Vec<_> = (0..150)
        .map(|n| app(&format!("page-{n:03}"), &[]))
        .collect();
    let revision = admin
        .apply(
            &Blueprint {
                apps: app_list,
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let first = admin.get("/v1/apps?limit=10").await.unwrap();
    let next = token(&first).to_string();
    let continuation = format!("/v1/apps?limit=10&page_token={next}");
    let expected = admin.get(&continuation).await.unwrap();
    let mut relayers = 0;
    let mut learners = 0;
    // Still needed in 1.1.0: this test uses the legacy `/v1` admin API, which `api/admin.rs`
    // still gates on a bearer for a controller outside the Raft group (the keyless relay
    // exists for `/v2` only; see v2_local_socket.rs). Same check as review_member_relays.
    let (_, bearer) = admin.create_token("admin", None, None).await.unwrap();
    for i in 0..6 {
        let endpoint = if cluster.nodes[i].cluster().group_state().is_none() {
            Admin::tls(cluster.nodes[i].listen(), Some(&bearer))
        } else {
            cluster.admin_of(i)
        };
        wait_until(LONG, "endpoint reads the applied apps", || async {
            (endpoint.revision().await.ok() == Some(revision)).then_some(())
        })
        .await;
        let group = cluster.nodes[i].cluster().group_state();
        if group.is_none() {
            relayers += 1;
        } else if cluster.nodes[i]
            .cluster()
            .raft
            .as_ref()
            .unwrap()
            .membership()
            .learners
            .contains(&cluster.nodes[i].id())
        {
            learners += 1;
        }
        assert_eq!(endpoint.get(&continuation).await.unwrap(), expected);
    }
    assert!(
        relayers > 0 && learners > 0,
        "exercise both learner and member"
    );

    let raw = hex::encode("page-009");
    for path in [
        format!("/v1/apps?page_token={raw}"),
        format!("/v1/tokens?page_token={next}"),
        format!("/v1/blueprint/history?page_token={next}"),
        format!("/v1/events?page_token={next}"),
        format!("/v1/apps?page_token={}", &next[..next.len() - 3]),
        "/v1/apps?page_token=".into(),
        format!("/v1/apps?page_token={}", "x".repeat(1025)),
    ] {
        invalid(&admin, &path).await;
    }
    let forged = format!(
        "pc1.{}{}",
        if next.as_bytes()[4] == b'A' { 'B' } else { 'A' },
        &next[5..]
    );
    invalid(&admin, &format!("/v1/apps?page_token={forged}")).await;

    let machine_first = admin
        .get("/v1/machines?labels=zone=west,tier=web&limit=1")
        .await
        .unwrap();
    let machines = token(&machine_first);
    let search = format!("/v1/machines?limit=1&labels=tier=web,zone=west&page_token={machines}");
    assert_eq!(rows(&admin.get(&search).await.unwrap()).len(), 1);
    invalid(
        &admin,
        &format!("/v1/machines?limit=1&page_token={machines}"),
    )
    .await;

    // Deleting an earlier key must not move the continuation past an untouched key.
    admin.delete("/v1/apps/page-002").await.unwrap();
    admin
        .put("/v1/apps/page-009a", json!({"name": "page-009a"}))
        .await
        .unwrap();
    let mut seen: BTreeSet<String> = rows(&first)
        .iter()
        .map(|row| row["name"].as_str().unwrap().to_string())
        .collect();
    let mut page_path = format!("/v1/apps?limit=7&page_token={next}");
    loop {
        let page = admin.get(&page_path).await.unwrap();
        assert!(rows(&page).len() <= 7);
        for item in rows(&page) {
            assert!(
                seen.insert(item["name"].as_str().unwrap().into()),
                "duplicate list key"
            );
        }
        let Some(next) = page["next_page_token"].as_str() else {
            break;
        };
        page_path = format!("/v1/apps?limit=7&page_token={next}");
    }
    assert_eq!(seen.len(), 151);
    assert!((0..150).all(|n| seen.contains(&format!("page-{n:03}"))));

    let path = "/v1/apps/ordinal-review/pods/web/instances";
    admin
        .put(
            "/v1/apps/ordinal-review",
            json!({"name": "ordinal-review", "pods": [{
                "name":"web", "image":"test/web:1", "replicas":37,
                "resources":{"cpu":100000.0}
            }]}),
        )
        .await
        .unwrap();
    let instance_first = admin.get(&format!("{path}?limit=10")).await.unwrap();
    assert_eq!(rows(&instance_first).len(), 10);
    let instance_next = token(&instance_first);
    let rest = admin
        .get(&format!("{path}?limit=1001&page_token={instance_next}"))
        .await
        .unwrap();
    assert_eq!(rows(&rest).len(), 27);
    assert_eq!(rows(&rest)[0]["name"], "web-10");
    assert_eq!(rows(&rest)[26]["name"], "web-36");
    assert!(rest["next_page_token"].is_null());

    let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
    let events = vec![
        Command::AppendEvent {
            event_type: "review.dense".into(),
            data: Value::Null,
        };
        2100
    ];
    for chunk in events.chunks(MAX_BATCH) {
        let result = raft
            .propose(
                Command::Batch {
                    commands: chunk.to_vec(),
                },
                None,
            )
            .await
            .unwrap()
            .unwrap();
        assert!(matches!(result, Outcome::Batch { .. }));
    }
    let event_page = admin
        .get("/v1/events?types=review.dense&limit=1001")
        .await
        .unwrap();
    assert_eq!(rows(&event_page).len(), 1000);
    let event_next = token(&event_page);
    invalid(
        &admin,
        &format!("/v1/events?types=review.other&page_token={event_next}"),
    )
    .await;
    let same = admin
        .get(&format!(
            "/v1/events?types=review.dense&page_token={event_next}&limit=1"
        ))
        .await
        .unwrap();
    assert_eq!(rows(&same).len(), 1);

    let local_page = admin.get("/v1/events?scope=daemon&limit=1").await.unwrap();
    let local = token(&local_page);
    invalid(
        &cluster.admin_of((leader + 1) % 6),
        &format!("/v1/events?scope=daemon&page_token={local}"),
    )
    .await;
    invalid(&admin, &format!("/v1/events?page_token={local}")).await;

    let file = tempfile::tempdir().unwrap();
    let snapshot = file.path().join("pagination.sqlite");
    backup(cluster.nodes[leader].cluster(), &snapshot)
        .await
        .unwrap();
    let restore_authority = support::cluster::restore_authority(
        cluster.nodes[leader].cluster(),
        cluster.tmp.path().join("current-authority.json"),
    )
    .await;
    cluster.shutdown_all().await;

    let mut other = Cluster::new(47).await;
    other.add_node(NodeOpts::default()).await;
    other.init(0).await;
    invalid(&other.admin_of(0), &format!("/v1/apps?page_token={next}")).await;
    other.shutdown_all().await;

    let mut restored = Cluster::new(48).await;
    restored.add_node(NodeOpts::default()).await;
    let restored_result = restored
        .init_with(
            0,
            InitOptions {
                name: "pagination-recovered".into(),
                advertise: restored.nodes[0].advertise(),
                pod_cidr: "100.64.0.0/10".parse().unwrap(),
                machine_prefix: 24,
                restore: Some(snapshot),
                restore_authority: Some(restore_authority),
                admin_sans: Vec::new(),
                reserve: Default::default(),
            },
        )
        .await;
    assert_eq!(
        restored_result.cluster_id, initialized.cluster_id,
        "same restored identity"
    );
    let restored_admin = restored.admin().await;
    invalid(&restored_admin, &format!("/v1/apps?page_token={next}")).await;
    let restarted = restored_admin.get("/v1/apps?limit=1").await.unwrap();
    assert_ne!(token(&restarted), next);
    assert_eq!(rows(&restarted).len(), 1);
    eprintln!(
        "EDGE-008 same-group voter/learner/member tokens passed; wrong route/filter/cluster/restore/local scope and tampering refused"
    );
    restored.shutdown_all().await;
}
