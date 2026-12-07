//! Additional bounded observations run against the clean daemon with the stock test support.

mod support;

use axum::{Json, Router, extract::State, http::StatusCode, routing::post};
use nabedra_container_apps::{NodeConfig, events, types::*};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::*;

async fn cluster(id: u8, workers: bool, tweak: Option<fn(&mut NodeConfig)>) -> Cluster {
    let mut group = Cluster::new(id).await;
    group.tweak = tweak;
    let count = if workers { 5 } else { 3 };
    for index in 0..count {
        group
            .add_node(NodeOpts {
                labels: Labels::from([(
                    "role".into(),
                    if index >= 3 { "worker" } else { "control" }.into(),
                )]),
                ..Default::default()
            })
            .await;
    }
    group.init(0).await;
    for index in 1..count {
        group.join(index).await;
    }
    group.wait_voters(3).await;
    group
}

fn workers() -> Placement {
    Placement {
        selector: Some(MachineSelector {
            labels: Labels::from([("role".into(), "worker".into())]),
            architecture: None,
        }),
        ..Default::default()
    }
}

fn start_backoff(cfg: &mut NodeConfig) {
    cfg.start_backoff_min = Duration::from_secs(1);
    cfg.start_backoff_max = Duration::from_secs(2);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn single_start_failure_streak_is_fenced_and_recovers() {
    let mut group = cluster(111, true, Some(start_backoff)).await;
    let admin = group.admin().await;
    let mut application = app("retry", &[("worker", "fixture/start:1", 1, 0.02, "10Mi")]);
    application.placement = workers();
    group.world.fail_starts("fixture/start", 3);
    admin
        .apply(
            &Blueprint {
                apps: vec![application],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let first = wait_until(LONG, "Failed allocation visible in API", || async {
        admin
            .instances("retry", "worker")
            .await
            .ok()?
            .into_iter()
            .find(|instance| instance.status.eq_ignore_ascii_case("failed"))
    })
    .await;
    let ready = wait_until(LONG, "same allocation reaches Ready", || async {
        admin
            .ready_instances("retry", "worker")
            .await
            .ok()?
            .into_iter()
            .next()
    })
    .await;
    let calls: Vec<_> = group
        .world
        .calls()
        .into_iter()
        .filter(|call| {
            call.alloc.as_deref() == Some("retry/worker/0")
                && matches!(call.op, Op::Start | Op::StartFailed)
        })
        .collect();
    let failed = admin.events(0, &[event_type::POD_FAILED]).await.unwrap();
    let scheduled = admin.events(0, &[event_type::POD_SCHEDULED]).await.unwrap();
    let gaps_ms: Vec<_> = calls
        .windows(2)
        .map(|pair| pair[1].at.duration_since(pair[0].at).as_millis())
        .collect();
    let placed: BTreeSet<_> = calls
        .iter()
        .map(|call| (call.machine, call.generation))
        .collect();
    println!(
        "FT010_011 starts={:?} gaps_ms={gaps_ms:?} identities={placed:?} initial={first:?} ready={ready:?} failed_events={} scheduled_events={}",
        calls.iter().map(|call| &call.op).collect::<Vec<_>>(),
        failed.len(),
        scheduled.len()
    );
    assert_eq!(
        calls
            .iter()
            .filter(|call| call.op == Op::StartFailed)
            .count(),
        3
    );
    assert_eq!(calls.last().map(|call| &call.op), Some(&Op::Start));
    assert_eq!(gaps_ms.len(), 3);
    assert!((950..1600).contains(&gaps_ms[0]));
    assert!(gaps_ms[1..].iter().all(|gap| (1950..2600).contains(gap)));
    assert_eq!(failed.len(), 1);
    assert_eq!(scheduled.len(), 1);
    assert_eq!(placed.len(), 1);
    assert_eq!(
        (first.machine, first.generation),
        (ready.machine, ready.generation)
    );
    group.shutdown_all().await;
}

fn attempt_owner(db_path: &std::path::Path, run: &str) -> Option<(MachineId, i64, String)> {
    let db = db::open(db_path).ok()?;
    let (machine, generation, state): (String, i64, String) = db.query_row(
        "SELECT machine, generation, state FROM allocation WHERE instr(instance, ?1) > 0 ORDER BY generation LIMIT 1",
        [run], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?))
    ).ok()?;
    Some((machine.parse().ok()?, generation, state))
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn job_attempt_retained_past_timeout_on_unreachable_worker() {
    let mut group = cluster(112, true, None).await;
    let admin = group.admin().await;
    let db_path = group.nodes[group.leader().await].cfg.state_db();
    let job = Job {
        name: "attempt".into(),
        image: "fixture/timeout:1".into(),
        retries: 1,
        timeout: Some("4s".into()),
        ..Default::default()
    };
    let application = App {
        name: "batch".into(),
        placement: workers(),
        jobs: vec![job.clone()],
        ..Default::default()
    };
    group
        .world
        .exit_after("fixture/timeout", 0, Duration::from_secs(6));
    admin
        .apply(
            &Blueprint {
                apps: vec![application],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let created = admin
        .post("/v1/apps/batch/jobs", serde_json::to_value(job).unwrap())
        .await
        .unwrap();
    let run = created["id"].as_str().unwrap();
    let path = format!("/v1/apps/batch/jobs/{run}");
    let original = wait_until(LONG, "attempt running on a worker", || async {
        (admin.get(&path).await.ok()?["state"] == "running")
            .then(|| attempt_owner(&db_path, run))
            .flatten()
    })
    .await;
    let index = group
        .nodes
        .iter()
        .position(|node| node.id() == original.0)
        .unwrap();
    assert!(index >= 3);
    let loss_started = Instant::now();
    group.partition(index);
    wait_for(LONG, "member marked committed unreachable", || async {
        db::open(&db_path)
            .unwrap()
            .query_row(
                "SELECT reachable FROM machine WHERE id = ?1",
                [original.0.to_string()],
                |row| row.get::<_, i64>(0),
            )
            .ok()
            == Some(0)
    })
    .await;
    let unreachable_ms = loss_started.elapsed().as_millis();
    let mut statuses = Vec::new();
    for checkpoint in [3_000, 4_500, 5_700] {
        tokio::time::sleep_until(tokio::time::Instant::from_std(
            loss_started + Duration::from_millis(checkpoint),
        ))
        .await;
        let response = admin.get(&path).await.unwrap();
        statuses.push((
            loss_started.elapsed().as_millis(),
            response["state"].as_str().unwrap().to_string(),
            response["attempt"].as_u64().unwrap(),
            attempt_owner(&db_path, run),
        ));
    }
    println!("FT029 unreachable_ms={unreachable_ms} original={original:?} outage={statuses:?}");
    group.heal(index);
    let outcome = wait_until(
        LONG,
        "known terminal outcome after original owner heals",
        || async {
            let value = admin.get(&path).await.ok()?;
            matches!(value["state"].as_str(), Some("succeeded" | "failed")).then_some(value)
        },
    )
    .await;
    println!(
        "FT029 healed_state={} healed_attempt={}",
        outcome["state"], outcome["attempt"]
    );
    assert!(
        statuses
            .iter()
            .all(|(_, state, number, owner)| state == "unknown"
                && *number == 1
                && owner.as_ref() == Some(&original))
    );
    assert_eq!(outcome["state"], "succeeded");
    assert_eq!(outcome["attempt"], 1);
    group.shutdown_all().await;
}

#[derive(Clone, Default)]
struct DeliveryState {
    attempts: Arc<Mutex<Vec<(u64, u64, Instant)>>>,
    capacity: Arc<Mutex<Vec<(String, String, String)>>>,
}

async fn delivery(State(state): State<DeliveryState>, Json(body): Json<Value>) -> StatusCode {
    let event = &body.as_array().unwrap()[0];
    if let Some(ordinal) = event["data"]["followup_ordinal"].as_u64() {
        let seq = event["id"].as_u64().unwrap();
        state
            .attempts
            .lock()
            .unwrap()
            .push((ordinal, seq, Instant::now()));
        if ordinal == 4 {
            StatusCode::SERVICE_UNAVAILABLE
        } else {
            StatusCode::OK
        }
    } else {
        let data = &event["data"];
        let request = data["request"].as_str().unwrap();
        let mut deliveries = state.capacity.lock().unwrap();
        let first = deliveries.iter().all(|(id, _, _)| id != request);
        deliveries.push((
            request.into(),
            data["instance"].as_str().unwrap().into(),
            data["join_token"].as_str().unwrap().into(),
        ));
        if first {
            StatusCode::SERVICE_UNAVAILABLE
        } else {
            StatusCode::OK
        }
    }
}

async fn receiver() -> (
    String,
    DeliveryState,
    tokio::task::JoinHandle<std::io::Result<()>>,
) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}/events", listener.local_addr().unwrap());
    let state = DeliveryState::default();
    let routes = Router::new()
        .route("/events", post(delivery))
        .with_state(state.clone());
    (
        url,
        state,
        tokio::spawn(async move { axum::serve(listener, routes).await }),
    )
}

fn short_webhook(cfg: &mut NodeConfig) {
    cfg.webhook_backoff_min = Duration::from_millis(100);
    cfg.webhook_backoff_max = Duration::from_millis(250);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn one_declined_event_dead_letters_and_later_events_arrive() {
    let mut group = cluster(113, false, Some(short_webhook)).await;
    let leader = group.leader().await;
    let admin = group.admin_of(leader);
    let (url, state, server) = receiver().await;
    admin
        .post(
            "/v1/webhooks",
            json!({
                "name":"followup", "scope":"cluster", "url":url, "events":[event_type::POD_READY]
            }),
        )
        .await
        .unwrap();
    let handle = group.nodes[leader].cluster().raft.as_ref().unwrap();
    for ordinal in 1..=12 {
        handle
            .propose(
                events::event(event_type::POD_READY, json!({"followup_ordinal":ordinal})),
                None,
            )
            .await
            .unwrap()
            .unwrap();
    }
    wait_for(
        LONG,
        "first three failed attempts before leader restart",
        || async {
            state
                .attempts
                .lock()
                .unwrap()
                .iter()
                .filter(|row| row.0 == 4)
                .count()
                >= 3
        },
    )
    .await;
    let before_election = state
        .attempts
        .lock()
        .unwrap()
        .iter()
        .filter(|row| row.0 == 4)
        .count();
    group.kill(leader).await;
    let new_leader = group.leader().await;
    assert_ne!(leader, new_leader);
    let db_path = group.nodes[new_leader].cfg.state_db();
    wait_for(
        LONG,
        "eight receiver failures in the replacement term",
        || async {
            state
                .attempts
                .lock()
                .unwrap()
                .iter()
                .filter(|row| row.0 == 4)
                .count()
                >= before_election + 8
        },
    )
    .await;
    let eight_state: (i64, i64) = db::open(&db_path).unwrap()
        .query_row("SELECT seq, (SELECT count(*) FROM webhook_dead_letter WHERE webhook = 'followup') FROM webhook_cursor WHERE webhook = 'followup'",
            [], |row| Ok((row.get(0)?, row.get(1)?))).unwrap();
    let early = state.attempts.lock().unwrap().clone();
    let poison = early.iter().find(|row| row.0 == 4).unwrap().1;
    assert!(
        eight_state.0 < i64::try_from(poison).unwrap()
            && eight_state.1 == 0
            && !early.iter().any(|row| row.0 > 4),
        "at eight failures the cursor moved early or a later event was sent"
    );
    wait_for(
        LONG,
        "event after the rejection reached receiver",
        || async { state.attempts.lock().unwrap().iter().any(|row| row.0 == 5) },
    )
    .await;
    wait_for(LONG, "tail delivered after dead letter", || async {
        state.attempts.lock().unwrap().iter().any(|row| row.0 == 12)
    })
    .await;
    let rows = state.attempts.lock().unwrap().clone();
    let rejected: Vec<_> = rows.iter().filter(|row| row.0 == 4).collect();
    let rejected_seqs: BTreeSet<_> = rejected.iter().map(|row| row.1).collect();
    let accepted_tail: Vec<_> = rows
        .iter()
        .filter(|row| row.0 >= 5)
        .map(|row| row.0)
        .collect();
    let payload: (i64, i64, i64) = db::open(&group.nodes[new_leader].cfg.state_db()).unwrap()
        .query_row("SELECT seq, attempts, (SELECT count(*) FROM webhook_dead_letter WHERE webhook = 'followup') FROM webhook_dead_letter WHERE webhook = 'followup'",
            [], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?))).unwrap();
    let after_last_ms = rows
        .iter()
        .find(|row| row.0 == 5)
        .unwrap()
        .2
        .duration_since(rejected.last().unwrap().2)
        .as_millis();
    println!(
        "FT034 leader_changed=true pre_election_rejections={before_election} total_rejections={} fixed_sequence={rejected_seqs:?} at_eight_cursor={} at_eight_dead_letters={} dead_letter={payload:?} tail={accepted_tail:?} first_later_after_last_rejection_ms={after_last_ms}",
        rejected.len(),
        eight_state.0,
        eight_state.1
    );
    assert_eq!(rejected_seqs, BTreeSet::from([payload.0 as u64]));
    assert_eq!((payload.1, payload.2), (10, 1));
    assert_eq!(rejected.len() - before_election, 10);
    assert_eq!(accepted_tail, (5..=12).collect::<Vec<_>>());
    server.abort();
    group.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn failed_provisioning_is_reissued_for_same_shortage() {
    let mut group = cluster(114, false, None).await;
    let admin = group.admin().await;
    let (url, state, server) = receiver().await;
    admin
        .apply(
            &Blueprint {
                apps: vec![app(
                    "shortage",
                    &[("worker", "fixture/scale:1", 1, 1_000.0, "16Mi")],
                )],
                autoscaling: vec![MachineAutoscaling {
                    name: "pool".into(),
                    min_machines: 0,
                    max_machines: 10,
                    on_expand: Some(Webhook {
                        name: "expand".into(),
                        url,
                        ..Default::default()
                    }),
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let (first, original_need, first_token) =
        wait_until(LONG, "first capacity webhook", || async {
            state.capacity.lock().unwrap().first().cloned()
        })
        .await;
    let initial_path = format!("/v1/autoscaling/requests/{first}");
    let initial_leader = group.leader().await;
    let other = group.admin_of((initial_leader + 1) % 3);
    admin
        .post(&format!("{initial_path}:acknowledge"), json!({}))
        .await
        .unwrap();
    let acknowledged = admin.get(&initial_path).await.unwrap();
    let repeated_ack = other
        .post(&format!("{initial_path}:acknowledge"), json!({}))
        .await;
    let same_ack = acknowledged == admin.get(&initial_path).await.unwrap();
    let clock = Instant::now();
    admin
        .post(
            &format!("{initial_path}:fail"),
            json!({"reason":"normal fixture provisioning failure"}),
        )
        .await
        .unwrap();
    let initial_failed = admin.get(&initial_path).await.unwrap();
    let terminal_fail = other
        .post(
            &format!("{initial_path}:fail"),
            json!({"reason":"ordinary second fixture report"}),
        )
        .await;
    let terminal_ack = other
        .post(&format!("{initial_path}:acknowledge"), json!({}))
        .await;
    let same_terminal = initial_failed == admin.get(&initial_path).await.unwrap();
    println!(
        "IDM013 repeated_ack_success={} identical_acknowledged_row={same_ack} late_fail_error={:?} late_ack_error={:?} original_reason_unchanged={same_terminal}",
        repeated_ack.is_ok(),
        terminal_fail.err().map(|error| error.code),
        terminal_ack.err().map(|error| error.code)
    );
    let (second, current_need, second_token) =
        wait_until(LONG, "fresh request after provisioner failure", || async {
            state
                .capacity
                .lock()
                .unwrap()
                .iter()
                .find(|row| row.0 != first)
                .cloned()
        })
        .await;
    let replacement_ms = clock.elapsed().as_millis();
    let old = admin.get(&initial_path).await.unwrap();
    let new = admin
        .get(&format!("/v1/autoscaling/requests/{second}"))
        .await
        .unwrap();
    let distinct_tokens =
        !first_token.is_empty() && !second_token.is_empty() && first_token != second_token;
    println!(
        "FT035 replacement_ms={replacement_ms} distinct_requests={} distinct_tokens={distinct_tokens} same_shortage={} first_state={} second_state={}",
        first != second,
        original_need == current_need,
        old["state"],
        new["state"]
    );
    assert_eq!(
        (old["state"].as_str(), new["state"].as_str()),
        (Some("failed"), Some("requested"))
    );
    assert_eq!(original_need, current_need);
    assert!(distinct_tokens);
    let repeats = wait_until(
        LONG,
        "receiver got same supported provisioner callback twice",
        || async {
            let deliveries = state.capacity.lock().unwrap();
            let messages: Vec<_> = deliveries
                .iter()
                .filter(|(id, _, _)| id == &second)
                .cloned()
                .collect();
            (messages.len() >= 2).then_some(messages)
        },
    )
    .await;
    let same_callback = repeats
        .iter()
        .all(|(_, need, credential)| need == &current_need && credential == &second_token);
    let counts_before = group
        .admin()
        .await
        .list_all("/v1/machines")
        .await
        .unwrap()
        .len();
    let db_path = group.nodes[initial_leader].cfg.state_db();
    let one_use: i64 = db::open(&db_path).unwrap().query_row(
        "SELECT uses_left FROM token WHERE id = (SELECT token FROM capacity_request WHERE id = ?1)",
        [&second], |row| row.get(0),
    ).unwrap();
    let index = group.nodes.len();
    group.add_node(NodeOpts::default()).await;
    let added = group
        .try_join(index, initial_leader, &second_token)
        .await
        .unwrap();
    group.restart(index).await;
    group.wait_joined(added).await;
    let fulfilled = wait_until(
        LONG,
        "once joined, the request becomes fulfilled",
        || async {
            let result = admin
                .get(&format!("/v1/autoscaling/requests/{second}"))
                .await
                .ok()?;
            (result["state"] == "fulfilled").then_some(result)
        },
    )
    .await;
    let counts_after = group
        .admin()
        .await
        .list_all("/v1/machines")
        .await
        .unwrap()
        .len();
    println!(
        "IDM014 deliveries={} identical_callback={same_callback} stored_uses_before_join={one_use} machines_before={counts_before} machines_after={counts_after} state={}",
        repeats.len(),
        fulfilled["state"]
    );
    assert_eq!(counts_after, counts_before + 1);
    assert!(same_callback);
    assert_eq!(one_use, 1);
    server.abort();
    group.shutdown_all().await;
}

#[test]
fn legacy_eight_attempt_dead_letter_replays_and_keeps_cursor() {
    use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
    let temp = tempfile::tempdir().unwrap();
    let db_path = temp.path().join("state.db");
    let store = StateStore::open(&db_path).unwrap();
    let reader = store.reader();
    let protocol = |action| Command::WebhookProtocol { action };
    let committed = |idx, command| RaftApplyEntry {
        idx,
        term: 1,
        membership_idx: Some(0),
        entry: Entry {
            at: 1000 + idx as i64,
            command,
            idempotency: None,
        },
    };
    let history = [
        committed(1, protocol(WebhookCommand::Activate { membership_idx: 0 })),
        committed(2, protocol(WebhookCommand::Fence { term: 1 })),
        committed(
            3,
            Command::ApplyBlueprint {
                blueprint: Blueprint {
                    webhooks: vec![Webhook {
                        name: "history".into(),
                        url: "http://127.0.0.1:8080/fixture".into(),
                        events: vec![event_type::POD_READY.into()],
                        ..Default::default()
                    }],
                    ..Default::default()
                },
                expected_revision: None,
                prune: false,
            },
        ),
        committed(
            4,
            events::event(event_type::POD_READY, json!({"descriptive_fixture":true})),
        ),
    ];
    let responses = store.apply_raft_entries(&history).unwrap();
    assert!(responses.iter().all(Result::is_ok));
    let seq = match responses.last().unwrap().as_ref().unwrap() {
        Outcome::Event { seq } => *seq,
        other => panic!("missing normal event {other:?}"),
    };
    let row = reader
        .resource(Kind::Webhook, None, "history")
        .unwrap()
        .unwrap();
    let position = WebhookPosition {
        webhook: "history".into(),
        revision: row.version,
        cursor: reader.webhook_cursors().unwrap()["history"],
        term: 1,
    };
    // This committed record reflects the historical dispatcher's eight-attempt output.
    let old_log = [
        committed(
            5,
            protocol(WebhookCommand::Claim {
                position: position.clone(),
                event: seq,
            }),
        ),
        committed(
            6,
            protocol(WebhookCommand::Complete {
                position,
                token: 5,
                event: seq,
                dead_letter: Some(DeadLetter {
                    seq,
                    attempts: 8,
                    error: "historical receiver failure".into(),
                }),
            }),
        ),
    ];
    let receipt = store.apply_raft_entries(&old_log).unwrap();
    assert!(receipt.iter().all(Result::is_ok), "{receipt:?}");
    assert_eq!(reader.webhook_cursors().unwrap()["history"], seq);
    drop(reader);
    drop(store);
    let reopened = StateStore::open(&db_path).unwrap();
    let persisted = db::open(&db_path)
        .unwrap()
        .query_row(
            "SELECT seq, attempts FROM webhook_dead_letter WHERE webhook = 'history'",
            [],
            |row| Ok((row.get::<_, i64>(0)?, row.get::<_, u32>(1)?)),
        )
        .unwrap();
    assert_eq!(persisted, (i64::try_from(seq).unwrap(), 8));
    assert_eq!(reopened.reader().webhook_cursors().unwrap()["history"], seq);
    println!(
        "FT034 legacy_committed_attempts={} persisted_cursor={seq} persisted_row=true",
        persisted.1
    );
}

fn quick_resync(cfg: &mut NodeConfig) {
    cfg.machine_reconcile_interval = Duration::from_millis(100);
    cfg.resync_interval = Duration::from_millis(500);
}

fn reports(command: &Command, allocation: &str) -> usize {
    match command {
        Command::RecordStatus {
            instance,
            status: InstanceStatus::Ready,
            ..
        } if instance.to_string() == allocation => 1,
        Command::Batch { commands } => commands
            .iter()
            .map(|command| reports(command, allocation))
            .sum(),
        _ => 0,
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn stable_runtime_and_regular_resync_have_no_duplicate_transitions() {
    use nabedra_container_apps::raft::TypeConfig;
    use openraft::EntryPayload;
    use openraft::type_config::alias::EntryOf;

    let mut group = cluster(115, false, Some(quick_resync)).await;
    let leader = group.leader().await;
    let admin = group.admin_of(leader);
    admin
        .apply(
            &Blueprint {
                apps: vec![app(
                    "steady",
                    &[("web", "fixture/steady:1", 1, 0.02, "10Mi")],
                )],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let ready = wait_until(LONG, "stable workload has reached Ready", || async {
        admin
            .ready_instances("steady", "web")
            .await
            .ok()?
            .into_iter()
            .next()
    })
    .await;
    let baseline_cursor = admin.events(0, &[]).await.unwrap().last().unwrap().seq;
    let call_cursor = group.world.calls().last().unwrap().seq;
    let raft_db = group.nodes[leader].cfg.raft_db();
    let log_cursor: i64 = db::open(&raft_db)
        .unwrap()
        .query_row("SELECT COALESCE(MAX(idx),0) FROM log", [], |row| row.get(0))
        .unwrap();
    let start = Instant::now();
    tokio::time::sleep(Duration::from_millis(2_500)).await;
    let changed: Vec<_> = group
        .world
        .calls()
        .into_iter()
        .filter(|call| {
            call.seq > call_cursor
                && (call.alloc.as_deref() == Some("steady/web/0")
                    || matches!(&call.op, Op::Pull(image) if image == "fixture/steady:1"))
                && matches!(
                    call.op,
                    Op::Create | Op::Start | Op::StartFailed | Op::Stop | Op::Remove | Op::Pull(_)
                )
        })
        .map(|call| call.op)
        .collect();
    let after = admin.ready_instances("steady", "web").await.unwrap();
    println!(
        "IDM009 steady_ms={} configured_reconcile_ms=100 runtime_mutations={changed:?} same_ready_instance={}",
        start.elapsed().as_millis(),
        after == [ready.clone()]
    );
    assert!(changed.is_empty());
    assert_eq!(after, [ready]);

    let raw = db::open(&raft_db).unwrap();
    let mut query = raw.prepare("SELECT entry FROM log WHERE idx > ?1").unwrap();
    let after_resync: usize = query
        .query_map([log_cursor], |row| row.get::<_, Vec<u8>>(0))
        .unwrap()
        .map(|encoded| serde_json::from_slice::<EntryOf<TypeConfig>>(&encoded.unwrap()).unwrap())
        .map(|entry| match entry.payload {
            EntryPayload::Normal(entry) => reports(&entry.command, "steady/web/0"),
            _ => 0,
        })
        .sum();
    let duplicate = admin
        .events(
            baseline_cursor,
            &[
                event_type::POD_READY,
                event_type::POD_FAILED,
                event_type::POD_STOPPED,
            ],
        )
        .await
        .unwrap()
        .len();
    println!(
        "IDM010 configured_resync_ms=500 repeated_ready_log_commands={after_resync} duplicate_transition_events={duplicate}"
    );
    assert_eq!(duplicate, 0);
    assert!(
        after_resync >= 2,
        "repeat status report precondition was not observed"
    );
    group.shutdown_all().await;
}

fn sparse_cron_tick(cfg: &mut NodeConfig) {
    cfg.cron_interval = Duration::from_secs(6);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn repeated_resume_retains_occurrence_due_between_requests() {
    let mut group = cluster(116, false, Some(sparse_cron_tick)).await;
    let leader = group.leader().await;
    let db_path = group.nodes[leader].cfg.state_db();
    let admin = group.admin_of(leader);
    let peer = group.admin_of((leader + 1) % 3);
    let path = "/v1/apps/schedule/crons/followup";
    group
        .world
        .exit_after("fixture/cron", 0, Duration::from_millis(100));
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "schedule".into(),
                    jobs: vec![Job {
                        name: "clock".into(),
                        image: "fixture/cron:1".into(),
                        ..Default::default()
                    }],
                    crons: vec![Cron {
                        name: "followup".into(),
                        job: "clock".into(),
                        schedule: "* * * * * *".into(),
                        ..Default::default()
                    }],
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    admin
        .post(&format!("{path}:pause"), json!({}))
        .await
        .unwrap();
    peer.post(&format!("{path}:pause"), json!({}))
        .await
        .unwrap();
    admin
        .post(&format!("{path}:resume"), json!({}))
        .await
        .unwrap();
    let cursor = || -> i64 {
        db::open(&db_path)
            .unwrap()
            .query_row(
                "SELECT cursor FROM cron_state WHERE cron = 'schedule/followup'",
                [],
                |row| row.get(0),
            )
            .unwrap()
    };
    let visible = |due: i64| -> Option<String> {
        db::open(&db_path).unwrap().query_row(
            "SELECT job_run FROM cron_occurrence WHERE cron = 'schedule/followup' AND scheduled_at = ?1",
            [due], |row| row.get(0),
        ).ok()
    };
    let resumed = cursor();
    let due = (resumed / 1_000 + 1) * 1_000;
    tokio::time::sleep(Duration::from_millis((due + 100 - now_ms()).max(0) as u64)).await;
    assert!(now_ms() >= due);
    assert!(
        visible(due).is_none(),
        "precondition: occurrence already recorded before duplicate resume"
    );
    let delayed_ms = now_ms() - due;
    peer.post(&format!("{path}:resume"), json!({}))
        .await
        .unwrap();
    let cursor_unchanged = cursor() == resumed;
    let job = wait_until(
        LONG,
        "the due occurrence is recorded after the second resume",
        || async { visible(due) },
    )
    .await;
    let job_api = format!("/v1/apps/schedule/jobs/{job}");
    wait_for(LONG, "the due occurrence's run succeeds", || async {
        admin
            .get(&job_api)
            .await
            .is_ok_and(|row| row["state"] == "succeeded")
    })
    .await;
    println!(
        "IDM011 delayed_ms_after_occurrence_due={delayed_ms} occurrence_missing_before_repeat=true same_resume_cursor={cursor_unchanged} exact_occurrence_completed=true"
    );
    assert!(cursor_unchanged);
    group.shutdown_all().await;
}
