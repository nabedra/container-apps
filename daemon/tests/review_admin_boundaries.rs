//! Hosted API regressions for EDGE-008 and EDGE-025 through real three-voter nodes.

mod support;

use nabedra_container_apps::{
    ErrorCode,
    types::{Blueprint, Command, Kind},
};
use serde_json::json;
use std::path::Path;
use support::*;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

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
            let result = admin.post("/v1/tokens", request).await;
            assert!(
                admin.list_all("/v1/tokens").await.unwrap() == tokens,
                "EDGE-025 accepted {field}={value}: token list changed"
            );
            assert!(result.is_err(), "EDGE-025 accepted {field}={value}");
            let error = result.err().unwrap();
            assert_eq!(error.code, ErrorCode::Invalid, "{field}={value}: {error}");
            assert!(error.message.contains(field), "{field}={value}: {error}");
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

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge_011_resource_names_and_ordinal_limits() {
    let mut cluster = three_voters(41).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    admin
        .put(
            "/v1/blueprint",
            json!({"apps": [{"name": "names", "pods": [
                {"name": "web", "image": "test/web:1", "replicas": 0, "ports": [80]}
            ], "jobs": [{"name": "sample", "image": "test/job:1"}]}]}),
        )
        .await
        .unwrap();
    let registry = json!({"url": "https://registry.test"});
    let routes = [
        ("/v1/apps", json!({})),
        ("/v1/apps/names/pods", json!({"image": "test/web:1"})),
        ("/v1/apps/names/jobs", json!({"image": "test/job:1"})),
        (
            "/v1/apps/names/crons",
            json!({"schedule": "0 0 1 1 *", "job": "sample"}),
        ),
        (
            "/v1/apps/names/routes",
            json!({"domain": "review.test", "target": "web:80"}),
        ),
        ("/v1/apps/names/volumes", json!({})),
        ("/v1/registries", registry),
        ("/v1/cells", json!({})),
        ("/v1/secrets", json!({"value": "review-fixture-value"})),
        (
            "/v1/webhooks",
            json!({"url": "http://127.0.0.1:9", "events": ["review.never"]}),
        ),
        ("/v1/roles", json!({"permissions": ["apps.read"]})),
    ];
    let revision = admin.revision().await.unwrap();
    let long = "x".repeat(64);
    for (path, template) in &routes {
        let before = admin.list_all(path).await.unwrap();
        for invalid in [
            long.as_str(),
            "",
            "Web",
            "a_b",
            "a.b",
            "a b",
            "-a",
            "a-",
            "é",
            "1start",
        ] {
            let mut input = template.clone();
            input["name"] = json!(invalid);
            let result = admin.post(path, input).await;
            assert_eq!(
                code(&result),
                Some(ErrorCode::Invalid),
                "EDGE-011 invalid name accepted for {path}: {invalid:?}"
            );
        }
        assert_eq!(admin.list_all(path).await.unwrap(), before);
    }
    assert_eq!(admin.revision().await.unwrap(), revision);

    let bound = "x".repeat(63);
    for (path, mut template) in routes {
        if path.ends_with("/pods") {
            continue;
        }
        template["name"] = json!(bound);
        admin.post(path, template).await.unwrap_or_else(|error| {
            panic!("EDGE-011 legal 63-character {path} resource failed: {error}")
        });
        assert!(
            admin.get(&format!("{path}/{bound}")).await.is_ok(),
            "EDGE-011 legal 63-character {path} resource unavailable"
        );
    }
    let name = "p".repeat(61);
    let valid_pod = json!({"name": name, "image": "test/web:1", "replicas": 10});
    let invalid_pod = json!({"name": name, "image": "test/web:1", "replicas": 11});
    let before = admin.revision().await.unwrap();
    for (method, path) in [("PUT", "/v1/blueprint"), ("POST", "/v1/blueprint/plan")] {
        let input = json!({"apps": [{"name": bound, "pods": [invalid_pod.clone()]}]});
        let result = admin.call(method, path, Some(input), &[]).await;
        assert_eq!(
            code(&result),
            Some(ErrorCode::Invalid),
            "{method} admitted an oversized ordinal label"
        );
    }
    assert_eq!(admin.revision().await.unwrap(), before);
    admin
        .put(
            "/v1/blueprint",
            json!({"apps": [{"name": bound, "pods": [valid_pod]}]}),
        )
        .await
        .unwrap();
    let pod = format!("/v1/apps/{bound}/pods/{name}");
    let before = admin.get(&pod).await.unwrap();
    let result = admin
        .post(&format!("{pod}:scale"), json!({"replicas": 11}))
        .await;
    assert_eq!(code(&result), Some(ErrorCode::Invalid));
    assert_eq!(admin.get(&pod).await.unwrap(), before);

    let before = admin.revision().await.unwrap();
    for (kind, item) in [
        ("apps", json!({"name": "twice"})),
        ("cells", json!({"name": "twice"})),
        (
            "registries",
            json!({"name": "twice", "url": "https://registry.test"}),
        ),
        (
            "webhooks",
            json!({"name": "twice", "url": "http://localhost:9000"}),
        ),
        ("volumes", json!({"name": "twice", "app": "names"})),
    ] {
        let mut duplicate = json!({});
        duplicate[kind] = json!([item.clone(), item]);
        for (method, path) in [("PUT", "/v1/blueprint"), ("POST", "/v1/blueprint/plan")] {
            let result = admin.call(method, path, Some(duplicate.clone()), &[]).await;
            assert_eq!(
                code(&result),
                Some(ErrorCode::Invalid),
                "{method} admitted duplicate {kind}"
            );
        }
    }
    assert_eq!(admin.revision().await.unwrap(), before);

    // Apply the original wire command to simulate an older admission endpoint.
    let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
    raft.propose(
        Command::PutResource {
            kind: Kind::Registry,
            app: None,
            name: "Old_Registry".into(),
            spec: json!({"name": "Old_Registry", "url": "https://registry.test"}),
            expected_version: None,
            observed_at: None,
        },
        None,
    )
    .await
    .unwrap()
    .unwrap();
    assert!(admin.get("/v1/registries/Old_Registry").await.is_ok());
    admin.delete("/v1/registries/Old_Registry").await.unwrap();
    eprintln!("EDGE-011 resource, blueprint, scale, duplicate and legacy-name cases passed");
    cluster.shutdown_all().await;
}

async fn put_blueprint_bytes(socket: &Path, app: &str, body_bytes: usize) -> String {
    let mut body = json!({"apps": [{"name": app}]}).to_string().into_bytes();
    body.resize(body_bytes, b' ');
    let mut stream = tokio::net::UnixStream::connect(socket).await.unwrap();
    let headers = format!(
        "PUT /v1/blueprint HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: {body_bytes}\r\nConnection: close\r\n\r\n"
    );
    tokio::time::timeout(LONG, async {
        stream.write_all(headers.as_bytes()).await.unwrap();
        stream.write_all(&body).await.unwrap();
        let mut reply = String::new();
        stream.read_to_string(&mut reply).await.unwrap();
        reply
    })
    .await
    .expect("exact-byte request finished")
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge_014_request_and_environment_byte_boundaries() {
    let mut cluster = three_voters(42).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let socket = &cluster.nodes[leader].cfg.socket_path;
    let initial = admin.revision().await.unwrap();

    let below = put_blueprint_bytes(socket, "exact-size", 4_194_304).await;
    assert!(below.starts_with("HTTP/1.1 200"), "exact 4 MiB: {below}");
    let revision = admin.revision().await.unwrap();
    assert_eq!(revision, initial + 1);
    let original = admin.get("/v1/blueprint").await.unwrap();
    let events = admin.events(0, &[]).await.unwrap();
    let above = put_blueprint_bytes(socket, "over-size", 4_194_305).await;
    assert!(
        above.starts_with("HTTP/1.1 400") && above.contains("\"invalid\""),
        "EDGE-014 accepted oversized blueprint body: {above}"
    );
    assert_eq!(admin.revision().await.unwrap(), revision);
    assert_eq!(admin.get("/v1/blueprint").await.unwrap(), original);
    assert_eq!(admin.events(0, &[]).await.unwrap(), events);

    let exact = "a".repeat(131_072 - "VALUE".len() - 2);
    let too_large = format!("{exact}a");
    let pod = |value: &str| json!({"name": "entry", "image": "test/web:1", "replicas": 0, "env": {"VALUE": value}});
    let application = |value: &str| json!({"apps": [{"name": "env-size", "pods": [pod(value)]}]});
    admin
        .put("/v1/blueprint", application(&exact))
        .await
        .unwrap();
    let before = admin.get("/v1/blueprint").await.unwrap();
    let events = admin.events(0, &[]).await.unwrap();
    let result = admin.put("/v1/blueprint", application(&too_large)).await;
    assert_eq!(code(&result), Some(ErrorCode::Invalid));
    for (path, mut base) in [
        ("/v1/apps/env-size", json!({"name": "env-size"})),
        ("/v1/apps/env-size/pods/entry", pod(&exact)),
        (
            "/v1/apps/env-size/jobs/env-job",
            json!({"name": "env-job", "image": "test/job:1"}),
        ),
    ] {
        base["env"] = json!({"VALUE": too_large});
        let result = admin.put(path, base).await;
        assert_eq!(code(&result), Some(ErrorCode::Invalid), "{path}");
    }
    assert_eq!(admin.get("/v1/blueprint").await.unwrap(), before);
    assert_eq!(admin.events(0, &[]).await.unwrap(), events);
    eprintln!("EDGE-014 4194304/4194305 body and 131072/131073 env boundaries passed");
    cluster.shutdown_all().await;
}
