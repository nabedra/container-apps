//! Custom-role permission and freshness assertions through actual admin handlers.

mod support;

use nabedra_container_apps::{ErrorCode, types::Blueprint};
use serde_json::json;
use support::*;

async fn issue(admin: &Admin, name: &str, permissions: &[&str]) -> String {
    admin
        .post("/v1/roles", json!({"name": name, "permissions": permissions}))
        .await
        .unwrap();
    let token = admin
        .post("/v1/tokens", json!({"role": name}))
        .await
        .unwrap();
    token["token"].as_str().unwrap().to_string()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn custom_roles_enforce_collection_actions_and_current_grants() {
    let pod = "/v1/apps/example/pods/web";
    let scale = format!("{pod}:scale");
    let exec = format!("{pod}/instances/0/exec");
    for seed in 0..20 {
        let mut cluster = Cluster::new(200 + seed).await;
        for _ in 0..3 {
            cluster.add_node(NodeOpts::default()).await;
        }
        cluster.init(0).await;
        cluster.join(1).await;
        cluster.join(2).await;
        cluster.wait_voters(3).await;
        let leader = cluster.leader().await;
        let admin = cluster.admin_of(leader);
        admin
            .apply(
                &Blueprint {
                    apps: vec![app("example", &[("web", "fake/web:1", 1, 0.1, "32Mi")])],
                    ..Default::default()
                },
                None,
                None,
            )
            .await
            .unwrap();

        let viewer = issue(&admin, "viewer", &["apps.read", "pods.read"]).await;
        let deployer = issue(&admin, "deployer", &["apps.read", "pods.write"]).await;
        let empty = issue(&admin, "empty", &[]).await;
        let metadata = issue(&admin, "app-writer", &["apps.write"]).await;
        let root_endpoint = cluster.nodes[leader].listen();
        let app_writer = Admin::tls(root_endpoint, Some(&metadata));
        app_writer
            .post("/v1/apps", json!({"name": "empty-app"}))
            .await
            .unwrap();
        let (left, right) = tokio::join!(
            app_writer.post("/v1/apps", json!({"name": "one-winner"})),
            app_writer.post("/v1/apps", json!({"name": "one-winner"})),
        );
        assert_ne!(left.is_ok(), right.is_ok(), "concurrent creates must have one winner");
        assert_eq!(code(&left).or_else(|| code(&right)), Some(ErrorCode::Conflict));
        app_writer
            .put("/v1/apps/example", json!({"name": "example"}))
            .await
            .unwrap();
        assert!(admin.get(pod).await.is_ok(), "metadata update pruned existing pod");
        for body in [
            json!({"env": {"FLAG": "scope-check"}}),
            json!({"pods": [{"name": "unexpected", "image": "fake/web:1", "replicas": 0}]}),
        ] {
            assert_eq!(
                code(&app_writer.put("/v1/apps/example", body).await),
                Some(ErrorCode::Forbidden),
                "aggregate app writes must acquire affected child grants"
            );
        }
        assert_eq!(
            code(&app_writer.delete("/v1/apps/example").await),
            Some(ErrorCode::Forbidden)
        );
        let (child_created, inheritance_denied) = tokio::join!(
            admin.post("/v1/apps/example/pods", json!({"name": "sibling", "image": "fake/web:1", "replicas": 0})),
            app_writer.put("/v1/apps/example", json!({"env": {"FLAG": "scope-check"}})),
        );
        assert!(child_created.is_ok());
        assert_eq!(code(&inheritance_denied), Some(ErrorCode::Forbidden));
        for permissions in [vec!["bogus.read"], vec!["pods.admin"], vec!["roles.write"]] {
            assert_eq!(
                code(&admin
                    .post("/v1/roles", json!({"name": "invalid", "permissions": permissions}))
                    .await),
                Some(ErrorCode::Invalid)
            );
        }
        assert_eq!(
            code(&admin.put("/v1/roles/admin", json!({"permissions": []})).await),
            Some(ErrorCode::Invalid)
        );
        assert!(admin.delete("/v1/roles/read").await.is_err());

        for (index, node) in cluster.nodes.iter().enumerate() {
            let viewer = Admin::tls(node.listen(), Some(&viewer));
            let deployer = Admin::tls(node.listen(), Some(&deployer));
            let empty = Admin::tls(node.listen(), Some(&empty));
            assert!(viewer.get("/v1/apps").await.is_ok());
            assert!(viewer.get(pod).await.is_ok());
            assert!(viewer.get(&format!("{pod}/instances")).await.is_ok());
            for path in [
                "/v1/secrets",
                "/v1/roles",
                "/v1/tokens",
                "/v1/backup",
                "/v1/blueprint",
                "/v1/apps/example/pods/web/unrecognized",
                "/v1/apps/example/%70ods/web",
            ] {
                assert_eq!(
                    code(&viewer.get(path).await),
                    Some(ErrorCode::Forbidden),
                    "seed {seed}, voter {index}, GET {path}"
                );
            }
            assert_eq!(
                code(&viewer.post(&exec, json!({"command": ["true"]})).await),
                Some(ErrorCode::Forbidden),
                "pods.read authorizes inspection only"
            );
            assert!(deployer.post(&scale, json!({"replicas": 1})).await.is_ok());
            assert_eq!(code(&deployer.get(pod).await), Some(ErrorCode::Forbidden));
            assert_eq!(
                code(&deployer.post(&format!("{pod}:unrecognized"), json!({})).await),
                Some(ErrorCode::Forbidden)
            );
            assert_eq!(code(&empty.get("/v1/apps").await), Some(ErrorCode::Forbidden));
        }

        admin
            .put("/v1/roles/deployer", json!({"permissions": ["apps.read"]}))
            .await
            .unwrap();
        let original = Admin::tls(root_endpoint, Some(&deployer));
        assert_eq!(
            code(&original.post(&scale, json!({"replicas": 1})).await),
            Some(ErrorCode::Forbidden)
        );
        cluster.kill(leader).await;
        let successor = cluster.leader().await;
        assert_ne!(successor, leader);
        let current = cluster.admin_of(successor);
        let scoped = Admin::tls(cluster.nodes[successor].listen(), Some(&deployer));
        assert_eq!(
            code(&scoped.post(&scale, json!({"replicas": 1})).await),
            Some(ErrorCode::Forbidden)
        );
        current
            .put("/v1/roles/deployer", json!({"permissions": ["apps.read", "pods.write"]}))
            .await
            .unwrap();
        assert!(scoped.post(&scale, json!({"replicas": 1})).await.is_ok());
        current.delete("/v1/roles/deployer").await.unwrap();
        assert_eq!(code(&scoped.get("/v1/apps").await), Some(ErrorCode::Forbidden));
        println!("SEC-034 seed={seed} custom_roles_checked=true role_update_survives_election=true");
        cluster.shutdown_all().await;
    }
}
