//! Custom-role permission and freshness assertions through actual admin handlers.

mod support;

use nabedra_container_apps::{
    ErrorCode, auth,
    types::{Blueprint, Command, Kind, ScopedRoleBinding},
};
use serde_json::json;
use support::*;

async fn issue(admin: &Admin, name: &str, permissions: &[&str]) -> String {
    admin
        .post(
            "/v1/roles",
            json!({"name": name, "permissions": permissions}),
        )
        .await
        .unwrap();
    let token = admin
        .post("/v1/tokens", json!({"role": name}))
        .await
        .unwrap();
    token["token"].as_str().unwrap().to_string()
}

#[cfg(feature = "integration-faults")]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scoped_role_activation_requires_the_authenticated_cohort() {
    use nabedra_container_apps::api::peer::fixture_legacy_scoped_role_peer;
    struct ResetCapability;
    impl Drop for ResetCapability {
        fn drop(&mut self) {
            fixture_legacy_scoped_role_peer(None);
        }
    }

    let mut cluster = Cluster::new(222).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let before = admin.list_all("/v1/tokens").await.unwrap().len();
    admin
        .post(
            "/v1/roles",
            json!({"name": "reviewer", "permissions": ["apps.read"]}),
        )
        .await
        .unwrap();
    let _reset = ResetCapability;
    fixture_legacy_scoped_role_peer(Some(cluster.nodes[(leader + 1) % 3].advertise()));
    let refused = admin.post("/v1/tokens", json!({"role": "reviewer"})).await;
    assert_eq!(code(&refused), Some(ErrorCode::Unavailable));
    assert_eq!(admin.list_all("/v1/tokens").await.unwrap().len(), before);
    fixture_legacy_scoped_role_peer(None);
    let issued = admin
        .post("/v1/tokens", json!({"role": "reviewer"}))
        .await
        .unwrap();
    let viewer = Admin::tls(cluster.nodes[leader].listen(), issued["token"].as_str());
    assert!(viewer.get("/v1/apps").await.is_ok());
    println!("SEC-034 authenticated_capability_gate=true");
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scoped_spec_reads_and_writes_through_a_plain_member() {
    const SECRET: &str = "fixture-value-should-not-be-in-spec-59408";
    let mut cluster = Cluster::new(223).await;
    for _ in 0..6 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for node in 1..6 {
        cluster.join(node).await;
    }
    cluster.wait_voters(3).await;
    let plain = wait_until(
        LONG,
        "one plain member and five Raft participants",
        || async {
            let members: Vec<_> = cluster
                .nodes
                .iter()
                .filter(|n| n.cluster().group_state().is_none())
                .collect();
            (members.len() == 1).then(|| members[0].listen())
        },
    )
    .await;
    let leader = cluster.leader().await;
    let direct = cluster.nodes[leader].listen();
    let admin = cluster.admin_of(leader);
    admin
        .post(
            "/v1/secrets",
            json!({"name": "fixture-secret", "value": SECRET}),
        )
        .await
        .unwrap();
    admin
        .put(
            "/v1/blueprint",
            json!({"apps": [{
                "name": "example",
                "env": {"FIXTURE_APP_LITERAL": "sample-app"},
                "secrets": {"FIXTURE_PRIVATE": "fixture-secret"},
                "pods": [{"name": "web", "image": "fake/web:1", "replicas": 0,
                          "env": {"FIXTURE_POD_LITERAL": "sample-pod"}}],
                "jobs": [{"name": "approved", "image": "fake/job:1", "command": ["true"],
                          "env": {"FIXTURE_JOB_LITERAL": "sample-job"}}]
            }]}),
        )
        .await
        .unwrap();
    let spec_reader = issue(
        &admin,
        "spec-reader",
        &["apps.read", "pods.read", "jobs.read"],
    )
    .await;
    let job_runner = issue(&admin, "job-runner", &["jobs.write"]).await;
    let pod_runner = issue(&admin, "pod-runner", &["pods.write"]).await;
    let cron_writer = issue(&admin, "cron-writer", &["crons.write"]).await;
    let job_author = issue(&admin, "job-author", &["apps.write", "jobs.write"]).await;
    for (index, endpoint) in [direct, plain].into_iter().enumerate() {
        let reader = Admin::tls(endpoint, Some(&spec_reader));
        for (path, key, expected) in [
            ("/v1/apps/example", "FIXTURE_APP_LITERAL", "sample-app"),
            (
                "/v1/apps/example/pods/web",
                "FIXTURE_POD_LITERAL",
                "sample-pod",
            ),
            (
                "/v1/apps/example/jobs/approved",
                "FIXTURE_JOB_LITERAL",
                "sample-job",
            ),
        ] {
            let result = reader.get(path).await.unwrap();
            assert_eq!(result["spec"]["env"][key], expected);
            assert!(
                !result.to_string().contains(SECRET),
                "stored spec returned a secret value"
            );
        }
        let app = reader.get("/v1/apps/example").await.unwrap();
        assert_eq!(app["spec"]["secrets"]["FIXTURE_PRIVATE"], "fixture-secret");
        assert_eq!(
            code(&reader.get("/v1/secrets/fixture-secret").await),
            Some(ErrorCode::Forbidden)
        );

        let job_runner = Admin::tls(endpoint, Some(&job_runner));
        let pod_runner = Admin::tls(endpoint, Some(&pod_runner));
        let cron_writer = Admin::tls(endpoint, Some(&cron_writer));
        let job_author = Admin::tls(endpoint, Some(&job_author));
        let name = format!("fixture-job-{index}");
        let job = json!({"name": name, "image": "fake/job:1", "command": ["true"]});
        let before = admin.revision().await.unwrap();
        assert_eq!(
            code(&job_runner.post("/v1/apps/example/jobs", job.clone()).await),
            Some(ErrorCode::Forbidden)
        );
        assert_eq!(
            code(
                &job_runner
                    .put(
                        "/v1/apps/example/jobs/approved",
                        json!({
                            "image": "fake/job:2", "command": ["true"]
                        })
                    )
                    .await
            ),
            Some(ErrorCode::Forbidden)
        );
        assert_eq!(
            code(
                &pod_runner
                    .put(
                        "/v1/apps/example/pods/web",
                        json!({
                            "image": "fake/web:2", "replicas": 0
                        })
                    )
                    .await
            ),
            Some(ErrorCode::Forbidden)
        );
        assert_eq!(
            code(
                &cron_writer
                    .post(
                        "/v1/apps/example/crons",
                        json!({
                            "name": "nightly", "schedule": "0 1 * * *", "job": "approved"
                        })
                    )
                    .await
            ),
            Some(ErrorCode::Forbidden)
        );
        assert_eq!(admin.revision().await.unwrap(), before);
        assert!(
            job_runner
                .post("/v1/apps/example/jobs/approved:run", json!({}))
                .await
                .unwrap()["id"]
                .is_string()
        );
        assert!(job_author.post("/v1/apps/example/jobs", job).await.unwrap()["id"].is_string());
    }
    let node = cluster.nodes[leader].cluster();
    let raft = node.raft.as_ref().unwrap();
    let old_version = node
        .group_state()
        .unwrap()
        .resource(Kind::Role, None, "spec-reader")
        .unwrap()
        .unwrap()
        .version;
    let legacy = auth::generate_token();
    raft.propose(
        Command::PutToken {
            id: legacy.id,
            hash: legacy.hash,
            role: "spec-reader".into(),
            expires_at: None,
            uses_left: None,
            scoped_role: None,
        },
        None,
    )
    .await
    .unwrap()
    .unwrap();
    let req = Admin::tls(direct, Some(&legacy.bearer));
    assert_eq!(
        code(&req.get("/v1/apps/example").await),
        Some(ErrorCode::Forbidden)
    );
    admin
        .put(
            "/v1/roles/spec-reader",
            json!({"permissions": ["apps.read"]}),
        )
        .await
        .unwrap();
    let stale = auth::generate_token();
    let staged = raft
        .propose(
            Command::PutToken {
                id: stale.id,
                hash: stale.hash,
                role: "spec-reader".into(),
                expires_at: None,
                uses_left: None,
                scoped_role: Some(ScopedRoleBinding {
                    role_version: old_version,
                    membership_idx: raft.membership_index().unwrap(),
                }),
            },
            None,
        )
        .await
        .unwrap();
    assert_eq!(code(&staged), Some(ErrorCode::Conflict));
    let current = Admin::tls(plain, Some(&spec_reader));
    assert!(current.get("/v1/apps/example").await.is_ok());
    assert_eq!(
        code(&current.get("/v1/apps/example/pods/web").await),
        Some(ErrorCode::Forbidden)
    );
    admin.delete("/v1/roles/spec-reader").await.unwrap();
    let fresh = issue(&admin, "spec-reader", &["apps.read"]).await;
    for endpoint in [direct, plain] {
        assert_eq!(
            code(
                &Admin::tls(endpoint, Some(&spec_reader))
                    .get("/v1/apps/example")
                    .await
            ),
            Some(ErrorCode::Forbidden)
        );
        assert_eq!(
            code(
                &Admin::tls(endpoint, Some(&legacy.bearer))
                    .get("/v1/apps/example")
                    .await
            ),
            Some(ErrorCode::Forbidden)
        );
        assert!(
            Admin::tls(endpoint, Some(&fresh))
                .get("/v1/apps/example")
                .await
                .is_ok()
        );
    }
    assert!(
        cluster
            .nodes
            .iter()
            .any(|node| node.listen() == plain && node.cluster().group_state().is_none())
    );
    println!("SEC-034 forwarded_and_direct_views=true inherited_execution_authority=true");
    println!(
        "SEC-030 role_edit_preserves_binding=true stale_issuance_denied=true role_recreation_cannot_resurrect_tokens=true"
    );
    cluster.shutdown_all().await;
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
        assert_ne!(
            left.is_ok(),
            right.is_ok(),
            "concurrent creates must have one winner"
        );
        assert_eq!(
            code(&left).or_else(|| code(&right)),
            Some(ErrorCode::Conflict)
        );
        app_writer
            .put("/v1/apps/example", json!({"name": "example"}))
            .await
            .unwrap();
        assert!(
            admin.get(pod).await.is_ok(),
            "metadata update pruned existing pod"
        );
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
            admin.post(
                "/v1/apps/example/pods",
                json!({"name": "sibling", "image": "fake/web:1", "replicas": 0})
            ),
            app_writer.put("/v1/apps/example", json!({"env": {"FLAG": "scope-check"}})),
        );
        assert!(child_created.is_ok());
        assert_eq!(code(&inheritance_denied), Some(ErrorCode::Forbidden));
        for permissions in [vec!["bogus.read"], vec!["pods.admin"], vec!["roles.write"]] {
            assert_eq!(
                code(
                    &admin
                        .post(
                            "/v1/roles",
                            json!({"name": "invalid", "permissions": permissions})
                        )
                        .await
                ),
                Some(ErrorCode::Invalid)
            );
        }
        assert_eq!(
            code(
                &admin
                    .put("/v1/roles/admin", json!({"permissions": []}))
                    .await
            ),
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
                code(
                    &deployer
                        .post(&format!("{pod}:unrecognized"), json!({}))
                        .await
                ),
                Some(ErrorCode::Forbidden)
            );
            assert_eq!(
                code(&empty.get("/v1/apps").await),
                Some(ErrorCode::Forbidden)
            );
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
            .put(
                "/v1/roles/deployer",
                json!({"permissions": ["apps.read", "pods.write"]}),
            )
            .await
            .unwrap();
        assert!(scoped.post(&scale, json!({"replicas": 1})).await.is_ok());
        current.delete("/v1/roles/deployer").await.unwrap();
        assert_eq!(
            code(&scoped.get("/v1/apps").await),
            Some(ErrorCode::Forbidden)
        );
        println!(
            "SEC-034 seed={seed} custom_roles_checked=true role_update_survives_election=true"
        );
        cluster.shutdown_all().await;
    }
}
