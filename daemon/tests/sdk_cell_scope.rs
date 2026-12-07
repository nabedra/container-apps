#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::ErrorCode;
use serde_json::json;
use support::{Admin, Cluster, LONG, NodeOpts, wait_until};

async fn issue(admin: &Admin, name: &str, permissions: &[&str]) -> String {
    admin
        .post(
            "/v1/roles",
            json!({"name": name, "permissions": permissions}),
        )
        .await
        .unwrap();
    admin
        .post("/v1/tokens", json!({"role": name}))
        .await
        .unwrap()["token"]
        .as_str()
        .unwrap()
        .to_owned()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cell_scope_checks_each_permission_through_a_plain_member() {
    let mut cluster = Cluster::new(68).await;
    for _ in 0..6 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for index in 1..6 {
        cluster.join(index).await;
    }
    cluster.wait_voters(3).await;
    let plain = wait_until(LONG, "one plain member for cell reads", || async {
        cluster
            .nodes
            .iter()
            .find(|node| node.cluster().group_state().is_none())
            .map(|node| node.listen())
    })
    .await;
    let leader = cluster.leader().await;
    let admin = cluster.nodes[leader].admin();
    admin
        .post("/v1/cells", json!({"name": "empty"}))
        .await
        .unwrap();

    let cell_only = issue(&admin, "cell-only", &["cells.read"]).await;
    let all = issue(
        &admin,
        "cell-reader",
        &[
            "cells.read",
            "machines.read",
            "apps.read",
            "pods.read",
            "cluster.read",
        ],
    )
    .await;
    let legacy = issue(&admin, "legacy-reader", &["apps.read", "cluster.read"]).await;
    let apps = issue(&admin, "cell-app-reader", &["cells.read", "apps.read"]).await;
    let cell_only = Admin::tls(plain, Some(&cell_only));
    let allowed = Admin::tls(plain, Some(&all));
    let legacy = Admin::tls(plain, Some(&legacy));
    let app_reader = Admin::tls(plain, Some(&apps));
    assert!(cell_only.get("/v1/cells/empty").await.is_ok());
    for view in ["status", "resources", "metrics", "apps", "pods"] {
        let path = format!("/v1/cells/empty/{view}");
        assert_eq!(
            cell_only.get(&path).await.unwrap_err().code,
            ErrorCode::Forbidden
        );
        let answer = allowed.get(&path).await.unwrap();
        match view {
            "apps" | "pods" => assert_eq!(answer["items"], json!([])),
            "metrics" => assert_eq!(answer["instances"], json!([])),
            "resources" => assert_eq!(answer["capacity"]["cpu_milli"], 0),
            "status" => assert_eq!(answer["machines"], json!([])),
            _ => unreachable!(),
        }
    }
    assert!(app_reader.get("/v1/cells/empty/apps").await.is_ok());
    assert_eq!(
        app_reader
            .get("/v1/cells/empty/pods")
            .await
            .unwrap_err()
            .code,
        ErrorCode::Forbidden
    );
    for path in [
        "/v1/apps?cell=empty",
        "/v1/resources?cell=empty",
        "/v1/metrics?cell=empty",
    ] {
        assert_eq!(
            legacy.get(path).await.unwrap_err().code,
            ErrorCode::Forbidden
        );
        assert!(allowed.get(path).await.is_ok());
    }
    admin.delete("/v1/cells/empty").await.unwrap();
    assert_eq!(
        allowed
            .get("/v1/cells/empty/status")
            .await
            .unwrap_err()
            .code,
        ErrorCode::NotFound
    );
    println!(
        "PYCOR-012/COR-122 authenticated member accepted scoped cell views and rejected missing permissions"
    );
    cluster.shutdown_all().await;
}
