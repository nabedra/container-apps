//! Hosted API regressions for EDGE-008 and EDGE-025 through real three-voter nodes.

mod support;

use nabedra_container_apps::{ErrorCode, types::Blueprint};
use serde_json::json;
use support::*;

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

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge_008_rejects_nonpositive_page_limits() {
    let mut cluster = three_voters(38).await;
    let admin = cluster.admin_of(cluster.leader().await);
    for limit in ["0", "-1", "1.5", "x", ""] {
        let response = admin.get(&format!("/v1/apps?limit={limit}")).await;
        assert_eq!(
            code(&response),
            Some(ErrorCode::Invalid),
            "EDGE-008 limit={limit}: {response:?}"
        );
    }

    let blueprint = Blueprint {
        apps: (0..1002)
            .map(|index| app(&format!("page-{index:04}"), &[]))
            .collect(),
        ..Default::default()
    };
    let revision = admin.apply(&blueprint, None, None).await.unwrap();
    for index in 0..3 {
        let admin = cluster.admin_of(index);
        wait_until(LONG, "voter observes the committed app list", || async {
            (admin.revision().await.ok() == Some(revision)).then_some(())
        })
        .await;
        let page = admin.get("/v1/apps?limit=1").await.unwrap();
        let (rows, token) = items(page);
        assert_eq!(rows.len(), 1);
        assert!(token.is_some());
        let cap = admin.get("/v1/apps?limit=1000").await.unwrap();
        let (rows, token) = items(cap.clone());
        assert_eq!(rows.len(), 1000);
        assert!(token.is_some());
        for limit in ["1001", "429496729600"] {
            let clamped = admin.get(&format!("/v1/apps?limit={limit}")).await.unwrap();
            assert_eq!(clamped, cap, "EDGE-008 expected cap for limit={limit}");
        }
    }
    eprintln!("EDGE-008 numeric boundary cases passed on three voters");
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge_025_only_issues_usable_tokens() {
    let mut cluster = three_voters(39).await;
    let admin = cluster.admin_of(cluster.leader().await);
    let tokens = admin.list_all("/v1/tokens").await.unwrap();
    let events = admin.events(0, &[]).await.unwrap();

    for (field, values) in [
        ("max_uses", vec![json!(0), json!(-1), json!("x")]),
        (
            "ttl",
            ["0s", "-5m", "15", "15q", "18446744073709551615d"]
                .into_iter()
                .map(|value| json!(value))
                .collect(),
        ),
    ] {
        for value in values {
            let mut request = json!({"scope": "join"});
            request[field] = value.clone();
            let error = admin
                .post("/v1/tokens", request)
                .await
                .expect_err(&format!("EDGE-025 accepted {field}={value}"));
            assert_eq!(error.code, ErrorCode::Invalid, "{field}={value}: {error}");
            assert!(error.message.contains(field), "{field}={value}: {error}");
            assert_eq!(admin.list_all("/v1/tokens").await.unwrap(), tokens);
            assert_eq!(admin.events(0, &[]).await.unwrap(), events);
        }
    }

    let token = admin
        .post(
            "/v1/tokens",
            json!({"scope": "join", "max_uses": 1, "ttl": "1s"}),
        )
        .await
        .unwrap();
    let id = token["id"].as_str().unwrap();
    let listed = admin.get(&format!("/v1/tokens/{id}")).await.unwrap();
    assert_eq!(listed["uses_left"], 1);
    eprintln!("EDGE-025 invalid inputs leave tokens and events unchanged");
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec_032_replays_the_id_without_a_bearer() {
    let mut cluster = three_voters(40).await;
    let leader = cluster.leader().await;
    let writer = cluster.admin_of(leader);
    let follower = cluster.admin_of((leader + 1) % 3);
    for role in ["admin", "read", "join"] {
        let key = format!("replay-token-{role}");
        let headers = [("Idempotency-Key", key.as_str())];
        let payload = json!({"scope": role, "max_uses": 1, "ttl": "10m"});
        let issued = writer
            .call("POST", "/v1/tokens", Some(payload.clone()), &headers)
            .await
            .expect("create token");
        let bearer = issued["token"].as_str().expect("initial response bearer");
        let id = issued["id"].as_str().expect("initial response ID");
        let replay = follower
            .call("POST", "/v1/tokens", Some(payload), &headers)
            .await
            .expect("replay token create");
        assert!(replay["token"].is_null(), "SEC-032 replay exposed bearer");
        assert_eq!(
            replay["id"].as_str(),
            Some(id),
            "SEC-032 replay did not preserve the ID"
        );
        assert_eq!(replay["expires_at"], issued["expires_at"]);
        assert_eq!(replay["uses_left"], issued["uses_left"]);
        assert_eq!(replay["scope"], role);
        assert_eq!(replay["replayed"], true);

        let listed = follower.list_all("/v1/tokens").await.unwrap();
        let entries = listed.iter().filter(|row| row["id"] == id).count();
        assert_eq!(entries, 1, "the first token remains the only issued ID");
        assert!(
            !json!(listed).to_string().contains(bearer),
            "SEC-032 token list exposed bearer"
        );
    }
    eprintln!("SEC-032 admin, read and join replays return one ID and no bearer");
    cluster.shutdown_all().await;
}
