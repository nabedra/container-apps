//! Hosted write replay contracts through separate TLS ingress points.

mod support;

use axum::http::{Request, header};
use bytes::Bytes;
use http_body_util::Full;
use nabedra_container_apps::{
    ErrorCode,
    api::http::{ClientTls, collect, send},
    types::{App, Blueprint, Cron, Job},
};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::Duration;
use support::*;

async fn cluster(test_id: u8) -> Cluster {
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

async fn synchronize_fixture(cluster: &Cluster) {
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

async fn keyed(
    admin: &Admin,
    method: &str,
    path: &str,
    body: Option<Value>,
    key: &str,
) -> nabedra_container_apps::Result<Value> {
    admin
        .call(method, path, body, &[("Idempotency-Key", key)])
        .await
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm004_job_and_manual_cron_replay_return_the_committed_run() {
    const JOBS: &str = "/v1/apps/job-replay/jobs";
    const CRON: &str = "/v1/apps/job-replay/crons/manual";
    const RUN_CRON: &str = "/v1/apps/job-replay/crons/manual:run";
    let mut cluster = cluster(53).await;
    let world = cluster.world.clone();
    world.exit_after("fixtures/job-replay", 0, Duration::from_millis(100));
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let follower = cluster.admin_of((leader + 1) % 3);
    let job = Job {
        name: "work".into(),
        image: "fixtures/job-replay:1".into(),
        ..Default::default()
    };
    let spare = Job {
        name: "spare".into(),
        ..job.clone()
    };
    let mut cron = Cron {
        name: "manual".into(),
        schedule: "0 0 0 1 1 * 2099".into(),
        job: job.name.clone(),
        ..Default::default()
    };
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "job-replay".into(),
                    jobs: vec![job.clone(), spare.clone()],
                    crons: vec![cron.clone()],
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    synchronize_fixture(&cluster).await;
    let job_body = serde_json::to_value(&job).unwrap();
    let (a, b) = tokio::join!(
        keyed(&admin, "POST", JOBS, Some(job_body.clone()), "review-job"),
        keyed(
            &follower,
            "POST",
            JOBS,
            Some(job_body.clone()),
            "review-job"
        ),
    );
    let original = a.expect("IDM-004 duplicate job did not replay its result");
    let duplicate = b.expect("IDM-004 duplicate job did not replay its result");
    assert_eq!(
        original, duplicate,
        "IDM-004 duplicate returned a different run"
    );
    let job_run = original["id"].as_str().unwrap();

    let error = keyed(
        &follower,
        "POST",
        JOBS,
        Some(serde_json::to_value(spare).unwrap()),
        "review-job",
    )
    .await
    .unwrap_err();
    assert_eq!(error.code, ErrorCode::Conflict);
    let error = keyed(&admin, "POST", RUN_CRON, None, "review-job")
        .await
        .unwrap_err();
    assert_eq!(error.code, ErrorCode::Conflict);
    let manual = keyed(&admin, "POST", RUN_CRON, None, "review-cron")
        .await
        .unwrap();
    let cron_run = manual["id"].as_str().unwrap();
    assert_ne!(job_run, cron_run);

    let state = cluster.nodes[leader].cfg.state_db();
    wait_until(LONG, "both original runs succeed", || async {
        let rows = db::rows(&state, "SELECT id, state FROM job_run ORDER BY id").unwrap();
        (rows.len() == 2 && rows.iter().all(|row| row[1] == "'succeeded'")).then_some(())
    })
    .await;
    let starts = || {
        world
            .calls()
            .iter()
            .filter(|call| call.op == Op::Start)
            .count()
    };
    assert_eq!(starts(), 2);

    // The stored cron response also keeps the original job name after edits.
    cron.job = "spare".into();
    admin
        .put(CRON, serde_json::to_value(cron).unwrap())
        .await
        .unwrap();
    cluster.kill(leader).await;
    let new_leader = cluster.leader().await;
    assert_ne!(leader, new_leader);
    cluster.restart(leader).await;
    synchronize_fixture(&cluster).await;

    for ingress in [new_leader, leader, (new_leader + 1) % 3] {
        let endpoint = cluster.admin_of(ingress);
        assert_eq!(
            original,
            keyed(
                &endpoint,
                "POST",
                JOBS,
                Some(job_body.clone()),
                "review-job"
            )
            .await
            .expect("IDM-004 duplicate job did not replay its result")
        );
        assert_eq!(
            manual,
            keyed(&endpoint, "POST", RUN_CRON, None, "review-cron")
                .await
                .expect("IDM-004 duplicate cron did not replay its result")
        );
        for id in [job_run, cron_run] {
            let run = endpoint.get(&format!("{JOBS}/{id}")).await.unwrap();
            assert_eq!(run["id"], id);
            assert_eq!(run["state"], "succeeded");
        }
    }
    assert_eq!(starts(), 2);
    let db = cluster.nodes[new_leader].cfg.state_db();
    assert_eq!(db::rows(&db, "SELECT id FROM job_run").unwrap().len(), 2);
    eprintln!("IDM-004 two retained IDs, two terminal runs and two starts through failover");
    cluster.shutdown_all().await;
}

fn write_state(cluster: &Cluster, leader: usize) -> [Vec<Vec<String>>; 4] {
    let state = cluster.nodes[leader].cfg.state_db();
    [
        db::rows(&state, "SELECT * FROM revision ORDER BY rowid").unwrap(),
        db::rows(&state, "SELECT * FROM resource ORDER BY kind, app, name").unwrap(),
        db::rows(&state, "SELECT * FROM allocation ORDER BY rowid").unwrap(),
        db::rows(&state, "SELECT COUNT(*) FROM event").unwrap(),
    ]
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm005_key_reuse_conflicts_and_first_response_survives() {
    const APPLY: &str = "/v1/blueprint";
    let mut cluster = cluster(54).await;
    let leader = cluster.leader().await;
    for seed in 0..30 {
        let mut rng = Rng::new(seed);
        let ingress = (leader + 1 + rng.below(2) as usize) % 3;
        let first = cluster.admin_of(leader);
        let other = cluster.admin_of(ingress);
        let mut bp = Blueprint {
            apps: vec![app(
                "key-review",
                &[("web", "fixtures/key:1", 0, 0.1, "16Mi")],
            )],
            ..Default::default()
        };
        bp.apps[0].pods[0].image = format!("fixtures/key:{}", seed * 4 + 1);
        let a = serde_json::to_value(&bp).unwrap();
        bp.apps[0].pods[0].image = format!("fixtures/key:{}", seed * 4 + 2);
        let b = serde_json::to_value(&bp).unwrap();
        let key = format!("review-key-{seed}");
        let initial = keyed(&first, "PUT", APPLY, Some(a.clone()), &key)
            .await
            .unwrap();
        let committed = write_state(&cluster, leader);
        for (verb, path, body) in [
            ("PUT", APPLY, Some(b.clone())),
            (
                "POST",
                "/v1/apps/key-review/pods/web:scale",
                Some(json!({"replicas": 1})),
            ),
            ("DELETE", "/v1/apps/key-review/pods/web", None),
        ] {
            let error = keyed(&other, verb, path, body, &key)
                .await
                .expect_err("IDM-005 reused key accepted a different request");
            assert_eq!(error.code, ErrorCode::Conflict);
            assert!(error.message.contains("different request"), "{error}");
            assert_eq!(write_state(&cluster, leader), committed);
        }
        let replay = keyed(&other, "PUT", APPLY, Some(a.clone()), &key)
            .await
            .unwrap();
        assert_eq!(replay, initial);

        bp.apps[0].pods[0].image = format!("fixtures/key:{}", seed * 4 + 3);
        let c = serde_json::to_value(&bp).unwrap();
        let race = format!("review-race-{seed}");
        let (left, right) = tokio::join!(
            keyed(&first, "PUT", APPLY, Some(b.clone()), &race),
            keyed(&other, "PUT", APPLY, Some(c.clone()), &race),
        );
        let (winner, original) = match (left, right) {
            (Ok(response), Err(error)) => (b, (response, error)),
            (Err(error), Ok(response)) => (c, (response, error)),
            other => panic!("IDM-005 expected one winner and one conflict: {other:?}"),
        };
        assert_eq!(original.1.code, ErrorCode::Conflict);
        assert!(original.1.message.contains("different request"));
        assert_eq!(
            keyed(&other, "PUT", APPLY, Some(winner), &race)
                .await
                .unwrap(),
            original.0
        );
        eprintln!("IDM-005 seed={seed} leader={leader} other={ingress} conflicts=4");
    }
    cluster.shutdown_all().await;
}

struct Write {
    name: &'static str,
    method: &'static str,
    path: String,
    body: Option<Value>,
}

impl Write {
    fn new(
        name: &'static str,
        method: &'static str,
        path: impl Into<String>,
        body: Option<Value>,
    ) -> Self {
        Self {
            name,
            method,
            path: path.into(),
            body,
        }
    }

    fn request(&self, bearer: &str, key: &str) -> Request<Full<Bytes>> {
        let body = self.body.as_ref().map(Value::to_string).unwrap_or_default();
        Request::builder()
            .method(self.method)
            .uri(self.path.as_str())
            .header(header::HOST, "localhost")
            .header(header::AUTHORIZATION, format!("Bearer {bearer}"))
            .header(header::CONTENT_TYPE, "application/json")
            .header("Idempotency-Key", key)
            .body(Full::new(Bytes::from(body)))
            .unwrap()
    }
}

async fn wire_write(
    cluster: &Cluster,
    target: usize,
    tls: &ClientTls,
    write: &Write,
    key: &str,
) -> (u16, Option<String>, Value) {
    wire_condition(cluster, target, tls, write, key, None).await
}

async fn wire_condition(
    cluster: &Cluster,
    target: usize,
    tls: &ClientTls,
    write: &Write,
    key: &str,
    condition: Option<&str>,
) -> (u16, Option<String>, Value) {
    let bearer = cluster.admin_token.as_ref().unwrap();
    let mut request = write.request(bearer, key);
    if let Some(condition) = condition {
        request
            .headers_mut()
            .insert(header::IF_MATCH, condition.parse().unwrap());
    }
    let response = send(
        cluster.nodes[target].listen(),
        Some(tls.clone()),
        request,
        LONG,
    )
    .await
    .unwrap();
    let etag = response
        .headers()
        .get(header::ETAG)
        .map(|value| value.to_str().unwrap().to_string());
    let (status, body) = collect(response, LONG).await.unwrap();
    let mut json: Value = serde_json::from_slice(&body).unwrap();
    if let Some(error) = json.get_mut("error").and_then(Value::as_object_mut) {
        error.remove("request_id");
    }
    (status.as_u16(), etag, json)
}

type ReplayState = BTreeMap<&'static str, Vec<Vec<String>>>;

async fn replay_state(cluster: &Cluster, leader: usize) -> ReplayState {
    assert_eq!(
        cluster.leader().await,
        leader,
        "replay fixture leader changed"
    );
    let node = cluster.nodes[leader].cluster();
    node.raft.as_ref().unwrap().read_barrier().await.unwrap();
    let state = cluster.nodes[leader].cfg.state_db();
    let mut connection = db::open(&state).unwrap();
    let transaction = connection.transaction().unwrap();
    [
        ("revision", "SELECT * FROM revision ORDER BY id"),
        (
            "resource",
            "SELECT * FROM resource ORDER BY kind, app, name",
        ),
        (
            "allocation",
            "SELECT * FROM allocation ORDER BY instance, generation",
        ),
        ("job_run", "SELECT * FROM job_run ORDER BY id, attempt"),
        (
            "machine",
            "SELECT id, state, joined, block FROM machine ORDER BY id",
        ),
        (
            "token",
            "SELECT id, role, expires_at, uses_left FROM token ORDER BY id",
        ),
        ("secret", "SELECT name, version FROM secret ORDER BY name"),
        (
            "event",
            "SELECT seq, type, ts, data FROM event ORDER BY seq",
        ),
        (
            "retained",
            "SELECT key, response FROM idempotency ORDER BY key",
        ),
    ]
    .into_iter()
    .map(|(table, sql)| (table, db::rows_on(&transaction, sql).unwrap()))
    .collect()
}

fn state_difference(before: &ReplayState, after: &ReplayState) -> Vec<String> {
    before
        .iter()
        .filter_map(|(table, old)| {
            let new = &after[table];
            if old == new {
                return None;
            }
            let first = old
                .iter()
                .zip(new)
                .position(|(a, b)| a != b)
                .unwrap_or(old.len().min(new.len()));
            // The fixture uses synthetic specs and values. Token hashes and ciphertext
            // are excluded from the SQL projections used in diagnostic output.
            Some(format!(
                "{table}: {} -> {} rows; first difference {first}: {:?} -> {:?}",
                old.len(),
                new.len(),
                old.get(first),
                new.get(first)
            ))
        })
        .collect()
}

fn retained_response(state: &ReplayState, key: &str) -> Value {
    let row = state["retained"]
        .iter()
        .find(|row| row[0] == format!("'{key}'"))
        .unwrap_or_else(|| panic!("IDM-004 missing retained result for {key}"));
    let result: Value = serde_json::from_str(row[1].trim_matches('\'')).unwrap();
    let outcome = &result["Ok"];
    assert!(
        outcome.is_object(),
        "IDM-004 stored result for {key} was {result}"
    );
    outcome.get("response").unwrap_or(outcome).clone()
}

fn assert_retained_answer(
    state: &ReplayState,
    key: &str,
    write: &Write,
    reply: &(u16, Option<String>, Value),
) {
    let mut expected = retained_response(state, key);
    if let Some(fields) = expected.as_object_mut() {
        let version = fields.remove("resource_version").and_then(|v| v.as_u64());
        assert_eq!(
            reply.1,
            version.map(|v| format!("\"{v}\"")),
            "{} retained ETag",
            write.name
        );
    }
    match write.name {
        "job-create" => {
            assert_eq!(reply.2["result"], expected);
            let run = retained_response(state, &format!("{key}#run"));
            assert_eq!(reply.2["id"], run["run_id"]);
            assert_eq!(reply.2["job"], run["job"]);
            assert_eq!(reply.2["state"], "pending");
        }
        "cron-run" => {
            assert_eq!(reply.2["id"], expected["run_id"]);
            assert_eq!(reply.2["job"], expected["job"]);
            assert_eq!(reply.2["state"], "pending");
        }
        "secret-set" => {
            assert_eq!(reply.2["result"], expected);
            let secret = format!("'{}'", reply.2["name"].as_str().unwrap());
            let version = reply.2["version"].as_u64().unwrap().to_string();
            assert!(
                state["secret"]
                    .iter()
                    .any(|row| row[0] == secret && row[1] == version)
            );
        }
        _ => assert_eq!(reply.2, expected, "{} retained body", write.name),
    }
}

fn assert_first_effect(
    before: &ReplayState,
    after: &ReplayState,
    write: &Write,
    app: &str,
    reply: &Value,
) {
    let revision_added = matches!(
        write.name,
        // The job definition write also snapshots the preceding imperative scale.
        "apply"
            | "rollback"
            | "resource-create"
            | "resource-update"
            | "resource-delete"
            | "job-create"
    );
    assert_eq!(
        after["revision"].len(),
        before["revision"].len() + usize::from(revision_added),
        "{} added an unexpected number of revisions",
        write.name
    );
    let scoped_app = format!("'{app}'");
    let pod = |pod: &str| {
        let name = format!("'{pod}'");
        after["resource"]
            .iter()
            .find(|row| row[0] == "'pod'" && row[1] == scoped_app && row[2] == name)
    };
    match write.name {
        "resource-create" | "resource-update" => {
            let row = pod("spare").unwrap();
            let spec: Value = serde_json::from_str(row[3].trim_matches('\'')).unwrap();
            assert_eq!(spec["image"], write.body.as_ref().unwrap()["image"]);
        }
        "resource-delete" => assert!(pod("spare").is_none()),
        "pod-scale" => {
            let row = pod("web").unwrap();
            let spec: Value = serde_json::from_str(row[3].trim_matches('\'')).unwrap();
            assert_eq!(spec["replicas"], 1);
        }
        "machine-cordon" => {
            let target = write
                .path
                .rsplit('/')
                .next()
                .unwrap()
                .trim_end_matches(":cordon");
            let target = format!("'{target}'");
            assert!(
                after["machine"]
                    .iter()
                    .any(|row| row[0] == target && row[1] == "'cordoned'")
            );
        }
        "token-revoke" => {
            let token = format!("'{}'", write.path.rsplit('/').next().unwrap());
            assert!(before["token"].iter().any(|row| row[0] == token));
            assert!(after["token"].iter().all(|row| row[0] != token));
        }
        "job-create" | "cron-run" => {
            let run = format!("'{}'", reply["id"].as_str().unwrap());
            let attempts: Vec<_> = after["job_run"]
                .iter()
                .filter(|row| row[0] == run)
                .collect();
            assert_eq!(attempts.len(), 1);
            assert_eq!(attempts[0][1], "1");
            assert_eq!(attempts[0][2], "'succeeded'");
            assert_eq!(after["job_run"].len(), before["job_run"].len() + 1);
        }
        "app-restart" => {
            let current = pod("web").unwrap();
            let previous = before["resource"]
                .iter()
                .find(|row| row[..3] == current[..3])
                .unwrap();
            assert!(current[4].parse::<u64>().unwrap() > previous[4].parse::<u64>().unwrap());
        }
        _ => {}
    }
}

async fn replay_lists(admin: &Admin, app: &str) -> Vec<Vec<Value>> {
    let mut lists = Vec::new();
    for path in [
        "/v1/apps".to_string(),
        format!("/v1/apps/{app}/pods"),
        format!("/v1/apps/{app}/jobs"),
        format!("/v1/apps/{app}/crons"),
        "/v1/secrets".to_string(),
        "/v1/tokens".to_string(),
    ] {
        lists.push(admin.list_all(&path).await.unwrap());
    }
    lists
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm004_twelve_write_routes_replay_the_same_wire_response() {
    const BLUEPRINT: &str = "/v1/blueprint";
    let tls = (tls::client_config(None), "localhost".try_into().unwrap());
    let mut checked = 0;
    for seed in 0..30 {
        // Isolate each seed from unfinished allocation and container retirement in
        // earlier fixtures while keeping normal workers active for the write under test.
        let mut cluster = cluster(55).await;
        cluster
            .world
            .exit_after("fixtures/matrix-job", 0, Duration::from_millis(100));
        let leader = cluster.leader().await;
        let leader_admin = cluster.admin_of(leader);
        let cordon_id = cluster.nodes[(leader + 1) % 3].id();
        let cordon = format!("/v1/machines/{cordon_id}:cordon");
        let uncordon = format!("/v1/machines/{cordon_id}:uncordon");
        let mut rng = Rng::new(seed);
        let app_name = format!("replay-{seed}");
        let app_path = format!("/v1/apps/{app_name}");
        let pods = format!("{app_path}/pods");
        let spare = format!("{pods}/spare");
        let jobs = format!("{app_path}/jobs");
        let mut workload = app(
            &app_name,
            &[("web", "fixtures/matrix-web:1", 0, 0.1, "16Mi")],
        );
        let job = Job {
            name: "work".into(),
            image: "fixtures/matrix-job:1".into(),
            ..Default::default()
        };
        workload.jobs.push(job.clone());
        workload.crons.push(Cron {
            name: "manual".into(),
            schedule: "0 0 0 1 1 * 2099".into(),
            job: job.name.clone(),
            ..Default::default()
        });
        let mut blueprint = Blueprint {
            apps: vec![workload],
            ..Default::default()
        };
        let original_revision = leader_admin.apply(&blueprint, None, None).await.unwrap();
        blueprint.apps[0].pods[0].image = "fixtures/matrix-web:2".to_string();
        let (token, _) = leader_admin
            .create_token("read", Some("10m"), None)
            .await
            .unwrap();
        let writes = [
            Write::new(
                "apply",
                "PUT",
                BLUEPRINT,
                Some(serde_json::to_value(blueprint).unwrap()),
            ),
            Write::new(
                "rollback",
                "POST",
                "/v1/blueprint/rollback",
                Some(json!({"revision": original_revision})),
            ),
            Write::new(
                "resource-create",
                "POST",
                &pods,
                Some(json!({"name":"spare","image":"fixtures/spare:1","replicas":0})),
            ),
            Write::new(
                "resource-update",
                "PUT",
                &spare,
                Some(json!({"name":"spare","image":"fixtures/spare:2","replicas":0})),
            ),
            Write::new("resource-delete", "DELETE", &spare, None),
            Write::new(
                "pod-scale",
                "POST",
                format!("{pods}/web:scale"),
                Some(json!({"replicas":1})),
            ),
            Write::new("machine-cordon", "POST", &cordon, Some(json!({}))),
            Write::new(
                "secret-set",
                "PUT",
                format!("/v1/secrets/matrix-{seed}"),
                Some(json!({"value":"fixture-value"})),
            ),
            Write::new(
                "token-revoke",
                "DELETE",
                format!("/v1/tokens/{token}"),
                None,
            ),
            Write::new(
                "job-create",
                "POST",
                &jobs,
                Some(serde_json::to_value(job).unwrap()),
            ),
            Write::new(
                "cron-run",
                "POST",
                format!("{app_path}/crons/manual:run"),
                None,
            ),
            Write::new("app-restart", "POST", format!("{app_path}:restart"), None),
        ];
        let mut blocked = Vec::new();
        for write in writes {
            synchronize_fixture(&cluster).await;
            let key = format!("replay-{seed}-{}", write.name);
            let initial = rng.below(3) as usize;
            let retry = (initial + 1) % 3;
            let before = replay_state(&cluster, leader).await;
            let pod_generation = if write.name == "app-restart" {
                leader_admin
                    .ready_instances(&app_name, "web")
                    .await
                    .unwrap()[0]
                    .generation
            } else {
                0
            };
            let answer = if write.name == "apply" {
                // Observe the commit via the leader after the client's response body is lost.
                // The first complete reply the client sees is from another TLS ingress.
                let bearer = cluster.admin_token.as_ref().unwrap();
                let incomplete = send(
                    cluster.nodes[initial].listen(),
                    Some(tls.clone()),
                    write.request(bearer, &key),
                    LONG,
                )
                .await
                .unwrap();
                assert!(incomplete.status().is_success());
                drop(incomplete);
                let after = replay_state(&cluster, leader).await;
                let revision = retained_response(&after, &key);
                assert_eq!(revision["revision"], original_revision + 1);
                assert_eq!(after["revision"].len(), before["revision"].len() + 1);
                assert_eq!(after["allocation"], before["allocation"]);
                let first_retry = wire_write(&cluster, retry, &tls, &write, &key).await;
                let after_retry = replay_state(&cluster, leader).await;
                let changes = state_difference(&after, &after_retry);
                assert!(
                    changes.is_empty(),
                    "IDM-004 lost-reply apply seed {seed}: {changes:?}"
                );
                first_retry
            } else {
                wire_write(&cluster, initial, &tls, &write, &key).await
            };
            if answer.0 != 200 {
                blocked.push(format!("{} HTTP {}", write.name, answer.0));
                continue;
            }
            let run = answer.2["id"]
                .as_str()
                .filter(|_| matches!(write.name, "job-create" | "cron-run"));
            if let Some(run) = run {
                let run_path = format!("{jobs}/{run}");
                wait_for(SHORT, "run reached succeeded before replay", || async {
                    leader_admin
                        .get(&run_path)
                        .await
                        .is_ok_and(|value| value["state"] == "succeeded")
                })
                .await;
            }
            if matches!(write.name, "pod-scale" | "app-restart") {
                wait_for(SHORT, "web settled at the committed generation", || async {
                    leader_admin
                        .instances(&app_name, "web")
                        .await
                        .is_ok_and(|rows| {
                            rows.len() == 1
                                && rows[0].is_ready()
                                && rows[0].generation > pod_generation
                        })
                })
                .await;
            }
            synchronize_fixture(&cluster).await;
            let committed = replay_state(&cluster, leader).await;
            assert_retained_answer(&committed, &key, &write, &answer);
            assert_first_effect(&before, &committed, &write, &app_name, &answer.2);
            let lists = replay_lists(&leader_admin, &app_name).await;
            for offset in 1..=3 {
                let ingress = (initial + offset) % 3;
                let replay = wire_write(&cluster, ingress, &tls, &write, &key).await;
                if replay != answer {
                    blocked.push(format!(
                        "{} ingress={ingress} wire replay differed",
                        write.name
                    ));
                }
                let state = replay_state(&cluster, leader).await;
                let changes = state_difference(&committed, &state);
                if !changes.is_empty() {
                    blocked.push(format!(
                        "{} ingress={ingress} durable state changed: {changes:?}",
                        write.name
                    ));
                }
            }
            if replay_lists(&leader_admin, &app_name).await != lists {
                blocked.push(format!("{} API lists changed", write.name));
            }
            if let Some(run) = run {
                let starts = cluster
                    .world
                    .calls()
                    .iter()
                    .filter(|call| {
                        call.op == Op::Start
                            && call.alloc.as_ref().is_some_and(|alloc| alloc.contains(run))
                    })
                    .count();
                if starts != 1 {
                    blocked.push(format!("{} started {starts} times", write.name));
                }
            }
            if write.name == "machine-cordon" {
                leader_admin.post(&uncordon, json!({})).await.unwrap();
            }
            checked += 1;
        }
        eprintln!("IDM-004 seed={seed} routes=12 discrepancies={blocked:?}");
        assert!(
            blocked.is_empty(),
            "IDM-004 twelve-route replay did not hold at seed {seed}: {blocked:?}"
        );
        cluster.shutdown_all().await;
    }
    assert_eq!(checked, 360);
}

#[cfg(feature = "integration-faults")]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor022_if_match_delete_guards_the_committed_resource() {
    use nabedra_container_apps::api::peer::fixture_legacy_conditional_delete_peer;

    let mut cluster = cluster(56).await;
    let leader = cluster.leader().await;
    let follower = (leader + 1) % 3;
    let tls = (tls::client_config(None), "localhost".try_into().unwrap());
    let admin = cluster.admin_of(leader);
    admin
        .post("/v1/apps", json!({"name": "mixed-delete"}))
        .await
        .unwrap();
    let read = Write::new("get", "GET", "/v1/apps/mixed-delete", None);
    let delete = Write::new("delete", "DELETE", "/v1/apps/mixed-delete", None);
    let version = wire_write(&cluster, leader, &tls, &read, "mixed-read")
        .await
        .1
        .unwrap();
    let committed = replay_state(&cluster, leader).await;
    fixture_legacy_conditional_delete_peer(Some(cluster.nodes[follower].advertise()));
    let refused = wire_condition(
        &cluster,
        leader,
        &tls,
        &delete,
        "mixed-guard",
        Some(&version),
    )
    .await;
    fixture_legacy_conditional_delete_peer(None);
    assert_eq!(
        refused.0, 503,
        "COR-022 conditional delete did not fail closed"
    );
    assert_eq!(replay_state(&cluster, leader).await, committed);
    let unconditional = wire_write(&cluster, leader, &tls, &delete, "mixed-unconditional").await;
    assert_eq!(unconditional.0, 200);
    eprintln!("COR-022 mixed-peer guard failed closed and unconditional delete remained available");

    for seed in 0..20 {
        let name = format!("conditional-{seed}");
        let app_path = format!("/v1/apps/{name}");
        admin.post("/v1/apps", json!({"name": name})).await.unwrap();
        let initial_image = "fixtures/cas:1";
        for (resource, initial, changed) in [
            (
                "pods/pod",
                json!({"image": initial_image, "replicas": 0, "ports": [80]}),
                json!({"image": "fixtures/cas:2", "replicas": 0, "ports": [80]}),
            ),
            (
                "volumes/vol",
                json!({"type": "persistent", "scope": "app", "size": "16Mi"}),
                json!({"type": "persistent", "scope": "app", "size": "32Mi"}),
            ),
            (
                "routes/web",
                json!({"domain": "cas.example", "target": "pod:80", "https": false}),
                json!({"domain": "new-cas.example", "target": "pod:80", "https": false}),
            ),
            (
                "",
                json!({"env":{"FLAG":"before"}}),
                json!({"env":{"FLAG":"after"}}),
            ),
        ] {
            let path = if resource.is_empty() {
                app_path.clone()
            } else {
                format!("{app_path}/{resource}")
            };
            let read = Write::new("get", "GET", &path, None);
            let delete = Write::new("delete", "DELETE", &path, None);
            let create = Write::new("put", "PUT", &path, Some(initial));
            let update = Write::new("put", "PUT", &path, Some(changed));
            let key = format!("cas-{seed}-{resource}");
            let created =
                wire_write(&cluster, leader, &tls, &create, &format!("{key}-create")).await;
            assert_eq!(created.0, 200, "{resource} setup failed: {:?}", created.2);
            let before = wire_write(&cluster, leader, &tls, &read, &key).await;
            let old = before.1.unwrap();
            let update_guard = if resource == "pods/pod" {
                admin.scale(&name, "pod", 1).await.unwrap();
                let scaled = wire_write(&cluster, leader, &tls, &read, &key).await;
                let scaled_version = scaled.1.unwrap();
                assert_ne!(scaled_version, old);
                assert_eq!(scaled.2["generation"], before.2["generation"]);
                let stale_put = wire_condition(
                    &cluster,
                    leader,
                    &tls,
                    &update,
                    &format!("{key}-stale-put"),
                    Some(&old),
                )
                .await;
                assert_eq!(stale_put.0, 409);
                assert_eq!(
                    wire_write(&cluster, leader, &tls, &read, &key).await.2,
                    scaled.2
                );
                scaled_version
            } else {
                old.clone()
            };
            let updated = wire_condition(
                &cluster,
                leader,
                &tls,
                &update,
                &format!("{key}-update"),
                Some(&update_guard),
            )
            .await;
            assert_eq!(updated.0, 200);
            let current = wire_write(&cluster, leader, &tls, &read, &key)
                .await
                .1
                .unwrap();
            assert_ne!(old, current);
            assert_eq!(updated.1.as_deref(), Some(current.as_str()));
            synchronize_fixture(&cluster).await;
            let stale = wire_condition(
                &cluster,
                follower,
                &tls,
                &delete,
                &format!("{key}-stale"),
                Some(&old),
            )
            .await;
            assert_eq!(stale.0, 409, "COR-022 stale If-Match deleted {resource}");
            let deletion_key = format!("{key}-delete");
            let deleted = wire_condition(
                &cluster,
                follower,
                &tls,
                &delete,
                &deletion_key,
                Some(&current),
            )
            .await;
            assert_eq!(deleted.0, 200);
            assert!(deleted.1.is_some());
            assert_ne!(deleted.1.as_deref(), Some(current.as_str()));
            assert_eq!(wire_write(&cluster, leader, &tls, &read, &key).await.0, 404);
            let recreated =
                wire_write(&cluster, leader, &tls, &create, &format!("{key}-recreate")).await;
            assert_eq!(recreated.0, 200);
            synchronize_fixture(&cluster).await;
            let replay = wire_condition(
                &cluster,
                follower,
                &tls,
                &delete,
                &deletion_key,
                Some(&current),
            )
            .await;
            assert_eq!(
                replay, deleted,
                "COR-022 changed an earlier delete response"
            );
            assert_eq!(wire_write(&cluster, leader, &tls, &read, &key).await.0, 200);
            let recreated_version = recreated.1.as_deref().unwrap();
            assert_ne!(current, recreated_version);
            let changed_condition = wire_condition(
                &cluster,
                follower,
                &tls,
                &delete,
                &deletion_key,
                Some(recreated_version),
            )
            .await;
            assert_eq!(
                changed_condition.0, 409,
                "COR-022 key accepted a changed condition"
            );
            let obsolete = wire_condition(
                &cluster,
                follower,
                &tls,
                &delete,
                &format!("{key}-obsolete"),
                Some(&current),
            )
            .await;
            assert_eq!(
                obsolete.0, 409,
                "COR-022 older ETag deleted a newly created row"
            );
            assert_eq!(wire_write(&cluster, leader, &tls, &read, &key).await.0, 200);
        }
        eprintln!("COR-022 seed={seed} pod/volume/route/app guarded delete and replay");
        admin.delete(&app_path).await.unwrap();
    }
    cluster.shutdown_all().await;
}
