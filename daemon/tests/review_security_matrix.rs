//! Authorization decisions on the documented admin methods of an isolated fixture.

mod support;

use http_body_util::{BodyExt, Full, Limited};
use hyper::{Request, StatusCode, body::Bytes};
use nabedra_container_apps::{api::http, cluster::JoinRequest, types::Blueprint};
use serde_json::{Value, json};
use std::{net::SocketAddr, time::Duration};
use support::*;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Grant {
    Neither,
    Both,
    Viewer,
    Deployer,
}

struct Route {
    method: &'static str,
    path: String,
    grant: Grant,
}

fn routes(machine: &str, token_id: &str) -> Vec<Route> {
    use Grant::*;
    let mut routes = Vec::new();
    let mut push = |method: &'static str, path: String, grant| {
        if method == "GET" {
            routes.push(Route {
                method: "HEAD",
                path: path.clone(),
                grant,
            });
        }
        routes.push(Route {
            method,
            path,
            grant,
        });
    };
    for path in [
        "/status",
        "/cluster/cron-replay",
        "/cluster/webhook-protocol",
        "/resources",
        "/metrics",
        "/resources?cell=office",
        "/metrics?cell=office",
        "/blueprint",
        "/blueprint/diff/1",
        "/blueprint/history",
        "/blueprint/history/1",
        "/events",
        "/events?scope=daemon",
        "/backup",
        "/local/status",
        "/autoscaling/requests",
        "/autoscaling/requests/probe",
    ] {
        push("GET", format!("/v1{path}"), Neither);
    }
    for view in ["status", "resources", "metrics", "apps", "pods"] {
        push("GET", format!("/v1/cells/office/{view}"), Neither);
    }
    for path in [
        "/cluster/cron-replay:activate",
        "/cluster/webhook-protocol:activate",
        "/blueprint/plan",
        "/blueprint/rollback",
        "/images:resolve",
        "/local/init",
        "/local/join",
        "/local/backup",
        "/autoscaling/requests/probe:acknowledge",
        "/autoscaling/requests/probe:fail",
    ] {
        push("POST", format!("/v1{path}"), Neither);
    }
    push("PUT", "/v1/blueprint".into(), Neither);
    for (collection, name, writes) in [
        ("apps", "matrix", true),
        ("cells", "office", true),
        ("registries", "probe", true),
        ("connections", "probe", true),
        ("autoscaling", "probe", true),
        ("roles", "matrix-viewer", true),
        ("machines", machine, false),
        ("secrets", "probe", true),
        ("tokens", token_id, false),
        ("webhooks", "probe", true),
        ("local/webhooks", "probe", true),
        ("networks", "probe", true),
    ] {
        let base = format!("/v1/{collection}");
        let read = if collection == "apps" { Both } else { Neither };
        push("GET", base.clone(), read);
        push("POST", base.clone(), Neither);
        push("GET", format!("{base}/{name}"), read);
        if writes {
            push("PUT", format!("{base}/{name}"), Neither);
        }
        push("DELETE", format!("{base}/{name}"), Neither);
        let actions: &[&str] = match collection {
            "apps" => &["start", "stop", "restart"],
            "machines" => &["cordon", "uncordon", "drain", "leave", "label"],
            "cells" => &["drain"],
            "registries" | "webhooks" | "local/webhooks" => &["test"],
            "autoscaling" => &["pause", "resume"],
            _ => &[],
        };
        for action in actions {
            push("POST", format!("{base}/{name}:{action}"), Neither);
        }
    }
    push("GET", "/v1/apps?cell=office".into(), Neither);
    for base in ["/v1/webhooks", "/v1/local/webhooks"] {
        push("GET", format!("{base}/probe/deliveries"), Neither);
    }
    for (collection, name) in [
        ("pods", "web"),
        ("jobs", "probe"),
        ("crons", "probe"),
        ("routes", "probe"),
        ("volumes", "probe"),
    ] {
        let base = format!("/v1/apps/matrix/{collection}");
        let view = if collection == "pods" {
            Viewer
        } else {
            Neither
        };
        let mutate = if collection == "pods" {
            Deployer
        } else {
            Neither
        };
        push("GET", base.clone(), view);
        push("POST", base.clone(), Neither);
        push("GET", format!("{base}/{name}"), view);
        push("PUT", format!("{base}/{name}"), Neither);
        push("DELETE", format!("{base}/{name}"), mutate);
        let subviews: &[&str] = match collection {
            "pods" => &["instances"],
            "jobs" => &["runs", "logs"],
            "crons" => &["history", "recovery"],
            _ => &[],
        };
        for sub in subviews {
            push("GET", format!("{base}/{name}/{sub}"), view);
        }
        let actions: &[&str] = match collection {
            "pods" => &["scale", "start", "stop", "restart", "rollback", "metrics"],
            "jobs" => &["run", "cancel"],
            "crons" => &["pause", "resume", "run", "recover"],
            "volumes" => &["resize"],
            _ => &[],
        };
        for action in actions {
            let grant = if *action == "rollback" {
                Neither
            } else {
                mutate
            };
            push("POST", format!("{base}/{name}:{action}"), grant);
        }
    }
    let pod = "/v1/apps/matrix/pods/web";
    push("POST", format!("{pod}/metrics"), Deployer);
    push("GET", format!("{pod}/instances/0/logs"), Viewer);
    for action in ["restart", "drain"] {
        push("POST", format!("{pod}/instances/0:{action}"), Deployer);
    }
    push("POST", format!("{pod}/instances/0/exec"), Deployer);
    routes
}

async fn request(
    addr: SocketAddr,
    bearer: &str,
    method: &str,
    path: &str,
    body: Option<&Value>,
) -> (StatusCode, Bytes) {
    let name = rustls::pki_types::ServerName::try_from("localhost").unwrap();
    let config = tls::client_config(None);
    let mut req = Request::builder()
        .method(method)
        .uri(path)
        .header("Host", "localhost")
        .header("Authorization", format!("Bearer {bearer}"));
    if body.is_some() {
        req = req.header("Content-Type", "application/json");
    }
    let req = req
        .body(Full::new(
            body.map(|value| Bytes::from(value.to_string()))
                .unwrap_or_default(),
        ))
        .unwrap();
    let timeout = Duration::from_secs(8);
    let response = http::send(addr, Some((config, name)), req, timeout)
        .await
        .unwrap();
    let status = response.status();
    // Error envelopes are kept in-memory for the no-resource-data oracle.
    if status != StatusCode::FORBIDDEN && status != StatusCode::UNAUTHORIZED {
        return (status, Bytes::new());
    }
    let body = tokio::time::timeout(timeout, Limited::new(response.into_body(), 4096).collect())
        .await
        .unwrap()
        .unwrap()
        .to_bytes();
    (status, body)
}

fn deny(answer: (StatusCode, Bytes), expected: StatusCode, method: &str, path: &str) {
    let (status, bytes) = answer;
    assert_eq!(status, expected, "{method} {path}");
    if method == "HEAD" {
        assert!(bytes.is_empty(), "HEAD {path} returned data");
        return;
    }
    let envelope: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(
        envelope.as_object().unwrap().len(),
        1,
        "{method} {path} returned resource data"
    );
    let code = if expected == StatusCode::FORBIDDEN {
        "forbidden"
    } else {
        "unauthenticated"
    };
    assert_eq!(envelope["error"]["code"], code, "{method} {path}");
}

async fn scoped_role(admin: &Admin, name: &str, permissions: &[&str]) -> String {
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
        .to_string()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "hosted authorization route matrix"]
async fn role_and_join_route_matrix() {
    for seed in 0..20 {
        let mut cluster = Cluster::new(230 + seed).await;
        for _ in 0..4 {
            cluster.add_node(NodeOpts::default()).await;
        }
        cluster.init(0).await;
        cluster.join(1).await;
        cluster.join(2).await;
        cluster.wait_voters(3).await;
        let leader = cluster.leader().await;
        let admin = cluster.admin_of(leader);
        let endpoint = cluster.nodes[leader].listen();
        admin
            .apply(
                &Blueprint {
                    apps: vec![app("matrix", &[("web", "fake/matrix:1", 1, 0.1, "32Mi")])],
                    ..Default::default()
                },
                None,
                None,
            )
            .await
            .unwrap();
        wait_for(
            LONG,
            "one Ready fixture pod for the exec control",
            || async {
                admin
                    .ready_instances("matrix", "web")
                    .await
                    .is_ok_and(|ready| ready.len() == 1)
            },
        )
        .await;
        let (_, read) = admin.create_token("read", None, None).await.unwrap();
        let (_, ordinary_admin) = admin.create_token("admin", None, None).await.unwrap();
        let (join_id, join) = admin
            .create_token("join", Some("10m"), Some(1))
            .await
            .unwrap();
        let cases = routes(&cluster.nodes[leader].id().to_string(), &join_id);
        let before = admin.revision().await.unwrap();
        let valid_join = serde_json::to_value(JoinRequest {
            install_id: uuid::Uuid::new_v4(),
            info: nabedra_container_apps::cluster::machine_info(
                &cluster.nodes[3].cfg,
                cluster.nodes[3].advertise(),
            ),
            csr_pem: support::cluster::join_csr(),
        })
        .unwrap();
        let empty_body = json!({});
        let scale = json!({"replicas": 1});
        let safe_exec = json!({"command": ["true"]});
        for case in &cases {
            let body = (case.method == "POST" || case.method == "PUT").then_some(&empty_body);
            deny(
                request(endpoint, &join, case.method, &case.path, body).await,
                StatusCode::FORBIDDEN,
                case.method,
                &case.path,
            );
        }
        for token in [&read, &ordinary_admin] {
            deny(
                request(endpoint, token, "POST", "/v1/join", Some(&valid_join)).await,
                StatusCode::FORBIDDEN,
                "POST",
                "/v1/join",
            );
        }
        assert_eq!(
            request(endpoint, &read, "GET", "/v1/apps", None).await.0,
            StatusCode::OK
        );
        assert_eq!(admin.revision().await.unwrap(), before);
        assert_eq!(admin.machines().await.unwrap().len(), 3);
        assert_eq!(
            admin.get(&format!("/v1/tokens/{join_id}")).await.unwrap()["uses_left"],
            1
        );

        let viewer = scoped_role(&admin, "matrix-viewer", &["apps.read", "pods.read"]).await;
        let deployer = scoped_role(&admin, "matrix-deployer", &["apps.read", "pods.write"]).await;
        let empty = scoped_role(&admin, "matrix-empty", &[]).await;
        let exec_path = "/v1/apps/matrix/pods/web/instances/0/exec";
        deny(
            request(endpoint, &viewer, "POST", exec_path, Some(&safe_exec)).await,
            StatusCode::FORBIDDEN,
            "POST",
            exec_path,
        );
        let exec_status = request(endpoint, &deployer, "POST", exec_path, Some(&safe_exec))
            .await
            .0;
        assert_eq!(
            exec_status,
            StatusCode::OK,
            "authorized fixture exec control"
        );
        let invalid = admin
            .post(
                "/v1/roles",
                json!({"name": "matrix-invalid", "permissions": ["bogus.read"]}),
            )
            .await;
        assert_eq!(
            code(&invalid),
            Some(nabedra_container_apps::ErrorCode::Invalid)
        );
        for builtin in ["admin", "read"] {
            let path = format!("/v1/roles/{builtin}");
            assert!(admin.put(&path, json!({"permissions": []})).await.is_err());
            assert!(admin.delete(&path).await.is_err());
        }
        for (role, permits) in [
            (viewer, Some(Grant::Viewer)),
            (deployer, Some(Grant::Deployer)),
            (empty, None),
        ] {
            // Read/deny the preserved fixture before any authorized pod lifecycle mutation.
            for case in cases
                .iter()
                .filter(|case| case.method != "DELETE")
                .chain(cases.iter().filter(|case| case.method == "DELETE"))
            {
                let body = match case.method {
                    "POST" | "PUT" if case.path.ends_with(":scale") => Some(&scale),
                    "POST" | "PUT" if case.path.ends_with("/exec") => Some(&safe_exec),
                    "POST" | "PUT" => Some(&empty_body),
                    _ => None,
                };
                let answer = request(endpoint, &role, case.method, &case.path, body).await;
                if permits.is_some_and(|grant| case.grant == grant || case.grant == Grant::Both) {
                    assert!(
                        !matches!(answer.0, StatusCode::FORBIDDEN | StatusCode::UNAUTHORIZED),
                        "scoped {0} {1}: {2}",
                        case.method,
                        case.path,
                        answer.0
                    );
                } else {
                    deny(answer, StatusCode::FORBIDDEN, case.method, &case.path);
                }
            }
        }
        let joined = cluster.try_join(3, leader, &join).await.unwrap();
        cluster.restart(3).await;
        cluster.wait_joined(joined).await;
        println!(
            "SEC-031/034 seed={seed} matrix_request_methods={} exec_authority_control=true join_use_preserved=true",
            cases.len()
        );
        cluster.shutdown_all().await;
    }
}
