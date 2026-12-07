//! SCA-007 exercises real daemon nodes, SQLite, Raft and local HTTP over Unix sockets.
//! Workload containers and host networking use the same test doubles as canonical T5.
#![cfg(feature = "integration-faults")]

mod support;

use futures_util::future::join_all;
use http_body_util::{BodyExt, Full};
use hyper::body::Bytes;
use hyper::client::conn::http1::handshake;
use hyper_util::rt::TokioIo;
use nabedra_container_apps::api::admin::{
    fixture_delay_voter_relay, fixture_end_voter_relay_delay,
};
use nabedra_container_apps::types::*;
use nabedra_container_apps::{Node, state::StateReader};
use serde_json::{Value, json};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::time::Duration;
use support::{Cluster, NodeOpts, Rng, TestNode, app, wait_for};
use tokio::net::UnixStream;
use tokio::time::{Instant, sleep_until, timeout};

const MEMBERS: usize = 200;
const VOTERS: usize = 3;
const LANES: usize = 8;
const MUTATIONS: usize = 500;
const READY: usize = 5_000;
const SLOTS: usize = MUTATIONS / 4;
const WINDOW: Duration = Duration::from_secs(20);
const LIMIT: Duration = Duration::from_secs(1);

fn worker_app(name: &str, pods: &[(&str, &str, u32, f64, &str)]) -> App {
    let mut resource = app(name, pods);
    resource.placement = Placement {
        selector: Some(MachineSelector {
            labels: [("role".into(), "worker".into())].into(),
            architecture: None,
        }),
        strategy: Strategy::Spread,
        ..Default::default()
    };
    resource
}

fn fixture_blueprint(cpu: f64) -> Blueprint {
    let mut apps = Vec::new();
    let names = (0..SLOTS).map(|p| format!("p{p}")).collect::<Vec<_>>();
    let workload = names[..5]
        .iter()
        .map(|name| (name.as_str(), "load/work:1", 95, cpu, "4Mi"))
        .collect::<Vec<_>>();
    for a in 0..10 {
        apps.push(worker_app(&format!("a{a}"), &workload));
    }
    for (name, image) in [("delete", "load/disposable:1"), ("roll", "load/rolling:1")] {
        let pods = names
            .iter()
            .map(|pod| (pod.as_str(), image, 1, cpu, "4Mi"))
            .collect::<Vec<_>>();
        apps.push(worker_app(name, &pods));
    }
    Blueprint {
        apps,
        ..Default::default()
    }
}

fn ready_allocations(state: &StateReader) -> Option<usize> {
    let mut page_token = None;
    let mut ready = 0;
    loop {
        let page = state
            .allocations(&PageRequest {
                limit: Some(1_000),
                page_token,
            })
            .ok()?;
        ready += page
            .items
            .iter()
            .filter(|allocation| allocation.status == CommittedStatus::Ready)
            .count();
        page_token = page.next_page_token;
        if page_token.is_none() {
            return Some(ready);
        }
    }
}

struct Mutation {
    operation: &'static str,
    method: &'static str,
    path: String,
    body: Option<Value>,
}

fn mutation(id: usize, cpu: f64, rng: &mut Rng) -> Mutation {
    let n = id / 4;
    match id % 4 {
        0 => {
            let blueprint = Blueprint {
                apps: vec![worker_app(
                    &format!("apply-{n}"),
                    &[("p", "load/applied:1", 1, cpu, "4Mi")],
                )],
                ..Default::default()
            };
            Mutation {
                operation: "apply",
                method: "PUT",
                path: "/v1/blueprint".into(),
                body: Some(serde_json::to_value(blueprint).unwrap()),
            }
        }
        1 => {
            let a = n % 10;
            let p = (n / 10) % 5;
            let replicas = 96 + rng.below(7);
            Mutation {
                operation: "scale",
                method: "POST",
                path: format!("/v1/apps/a{a}/pods/p{p}:scale"),
                body: Some(json!({ "replicas": replicas })),
            }
        }
        2 => {
            let name = format!("p{n}");
            let pod = app("roll", &[(name.as_str(), "load/rolling:2", 1, cpu, "4Mi")])
                .pods
                .remove(0);
            Mutation {
                operation: "rolling_update",
                method: "PUT",
                path: format!("/v1/apps/roll/pods/{name}"),
                body: Some(serde_json::to_value(pod).unwrap()),
            }
        }
        _ => Mutation {
            operation: "delete",
            method: "DELETE",
            path: format!("/v1/apps/delete/pods/p{n}"),
            body: None,
        },
    }
}

// Keep a real HTTP status separate from any client-side disconnect or timeout.
#[derive(Default)]
struct TransportTiming {
    connected_us: Option<u128>,
    handshake_us: Option<u128>,
    response_head_us: Option<u128>,
}

async fn send(
    endpoint: &Path,
    mutation: &Mutation,
    timing: &mut TransportTiming,
    start: Instant,
) -> Result<(u16, String, &'static str), Box<dyn std::error::Error + Send + Sync>> {
    let stream = UnixStream::connect(endpoint).await?;
    timing.connected_us = Some(start.elapsed().as_micros());
    let (mut client, connection) = handshake(TokioIo::new(stream)).await?;
    timing.handshake_us = Some(start.elapsed().as_micros());
    tokio::spawn(connection);
    let request = hyper::Request::builder()
        .method(mutation.method)
        .uri(mutation.path.as_str())
        .header(hyper::header::HOST, "localhost")
        .header(hyper::header::CONTENT_TYPE, "application/json")
        .body(Full::new(Bytes::from(
            mutation
                .body
                .as_ref()
                .map(Value::to_string)
                .unwrap_or_default(),
        )))?;
    let response = client.send_request(request).await?;
    timing.response_head_us = Some(start.elapsed().as_micros());
    let status = response.status();
    let body = response.into_body().collect().await?.to_bytes();
    let (code, reason) = if status.is_success() {
        ("ok".to_string(), "acknowledged")
    } else {
        let payload: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
        let error = &payload["error"];
        let code = error["code"].as_str().unwrap_or("malformed_error");
        let reason = error["message"].as_str().unwrap_or_default();
        let category = match reason {
            "no leader" => "no_leader",
            "proposal timed out" => "proposal_timeout",
            "forwarded proposal timed out" => "forward_timeout",
            "entry discarded on a leader change" => "discarded_on_term_change",
            _ if reason.starts_with("not the leader") => "not_leader",
            _ if reason.starts_with("forwarding failed:") => "forward_lost",
            _ if reason.contains("relayed to") => "relay_lost",
            _ if reason.contains("connecting to") => "unable_to_connect",
            _ if reason.contains("raft stopped") => "raft_stopped",
            _ if reason.contains("timed out") => "other_timeout",
            _ => "other_error",
        };
        (code.to_string(), category)
    };
    Ok((status.as_u16(), code, reason))
}

struct Sample {
    lane: usize,
    node: usize,
    endpoint: PathBuf,
    scheduled: Instant,
    start: Instant,
    end: Instant,
    mutation: Mutation,
    status: Option<u16>,
    code: String,
    reason: &'static str,
    transport: TransportTiming,
}

async fn sample(
    lane: usize,
    node: usize,
    endpoint: PathBuf,
    mutation: Mutation,
    scheduled: Instant,
) -> Sample {
    sleep_until(scheduled).await;
    let start = Instant::now();
    let mut transport = TransportTiming::default();
    let wire = timeout(
        Duration::from_secs(12),
        send(&endpoint, &mutation, &mut transport, start),
    )
    .await;
    let (status, code, reason) = match wire {
        Ok(Ok((status, code, reason))) => (Some(status), code, reason),
        Ok(Err(_)) => (None, "transport_error".to_string(), "transport_error"),
        Err(_) => (None, "transport_timeout".to_string(), "transport_timeout"),
    };
    Sample {
        lane,
        node,
        endpoint,
        scheduled,
        start,
        end: Instant::now(),
        mutation,
        status,
        code,
        reason,
        transport,
    }
}

async fn recycle(node: &mut TestNode, restart_at: Instant) -> (usize, Instant, Instant) {
    let stopped = Instant::now();
    timeout(
        Duration::from_secs(15),
        node.node.take().expect("running member").shutdown(),
    )
    .await
    .expect("member shutdown within 15 seconds");
    sleep_until(restart_at).await;
    let service = Node::start(
        node.cfg.clone(),
        node.rt.clone(),
        node.net.clone(),
        node.proxy.clone(),
    )
    .await
    .expect("start stopped member");
    node.node = Some(service);
    (node.idx, stopped, Instant::now())
}

fn describe_sample(
    seed: u64,
    mode: &str,
    begin: Instant,
    sample: &Sample,
    excluded: bool,
) -> Value {
    json!({
        "seed": seed,
        "mode": mode,
        "client": sample.lane,
        "node": sample.node,
        "endpoint": sample.endpoint,
        "request_start_us": (sample.start - begin).as_micros(),
        "admission_delay_us": (sample.start - sample.scheduled).as_micros(),
        "socket_connected_us": sample.transport.connected_us,
        "http_handshake_us": sample.transport.handshake_us,
        "response_head_us": sample.transport.response_head_us,
        "response_end_us": (sample.end - begin).as_micros(),
        "operation": sample.mutation.operation,
        "method": sample.mutation.method,
        "route": sample.mutation.path,
        "status": sample.status,
        "answer": sample.code,
        "reason": sample.reason,
        "latency_us": (sample.end - sample.start).as_micros(),
        "election_excluded": excluded,
    })
}

fn observed_effect(current: &Blueprint, mutation: &Mutation) -> Option<bool> {
    let pod = mutation.path.rsplit('/').next().unwrap();
    match mutation.operation {
        "apply" => {
            let name = mutation.body.as_ref()?["apps"][0]["name"].as_str()?;
            Some(current.apps.iter().any(|app| app.name == name))
        }
        "rolling_update" => current
            .apps
            .iter()
            .find(|app| app.name == "roll")
            .map(|app| {
                app.pods
                    .iter()
                    .any(|candidate| candidate.name == pod && candidate.image == "load/rolling:2")
            }),
        "delete" => current
            .apps
            .iter()
            .find(|app| app.name == "delete")
            .map(|app| app.pods.iter().all(|candidate| candidate.name != pod)),
        // Different calls can scale the same pod. A final replica count cannot attribute
        // an ambiguous write to one particular request.
        _ => None,
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "manual four-CPU SCA-007 acceptance"]
async fn sca007() {
    let seed: u64 = std::env::var("NCA_SCA007_SEED").unwrap().parse().unwrap();
    let mode = std::env::var("NCA_SCA007_MODE").unwrap_or_else(|_| "candidate".into());
    assert!(matches!(mode.as_str(), "candidate" | "delay"));
    let profile = std::env::var_os("NCA_PROBE").is_some();
    let fixture_start = Instant::now();
    println!("SCA-007 start seed={seed} mode={mode}");
    let mut rng = Rng::new(seed);
    let mut cluster = Cluster::new(73).await;
    cluster.tweak = Some(|cfg| {
        cfg.machine_reconcile_interval = Duration::from_millis(1_000);
        cfg.swim_period = Duration::from_millis(500);
        cfg.swim_probe_timeout = Duration::from_millis(200);
        cfg.view_poll_timeout = Duration::from_millis(2_000);
        cfg.status_retry = Duration::from_millis(500);
        cfg.resync_interval = Duration::from_secs(15);
        cfg.reschedule_delay = Duration::from_secs(10);
    });
    for i in 0..VOTERS + MEMBERS {
        let role = if i < VOTERS { "control" } else { "worker" };
        cluster
            .add_node(NodeOpts {
                labels: [("role".into(), role.into())].into(),
                ..Default::default()
            })
            .await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    let voters = cluster.wait_voters(VOTERS).await;
    let token = cluster.join_token(Some("1h"), Some(MEMBERS as u32)).await;
    for i in VOTERS..VOTERS + MEMBERS {
        cluster.try_join(i, i % VOTERS, &token).await.unwrap();
        cluster.restart(i).await;
    }
    let admin = cluster.admin_of(0);
    wait_for(
        Duration::from_secs(120),
        "203 connected machines",
        || async {
            admin.machines().await.is_ok_and(|machines| {
                machines.iter().filter(|m| m.joined && m.reachable).count() == VOTERS + MEMBERS
            })
        },
    )
    .await;
    let min_cpu = admin
        .machines()
        .await
        .unwrap()
        .iter()
        .map(|machine| machine.info.allocatable.cpu_milli)
        .min()
        .unwrap();
    let cpu = (min_cpu / 40) as f64 / 1_000.0;
    admin
        .apply(&fixture_blueprint(cpu), None, None)
        .await
        .unwrap();
    let state = cluster.nodes[0].cluster().group_state().unwrap();
    wait_for(
        Duration::from_secs(120),
        "5,000 ready allocations",
        || async { ready_allocations(state) == Some(READY) },
    )
    .await;
    println!(
        "SCA-007 populated machines={} ready={READY}",
        VOTERS + MEMBERS
    );

    let leader = cluster.leader().await;
    let leader_id = cluster.nodes[leader].id();
    assert!(voters.contains(&leader_id));
    let prior = cluster.nodes[leader]
        .cluster()
        .raft
        .as_ref()
        .unwrap()
        .leader()
        .unwrap();
    let observer = cluster
        .idx_of(*voters.iter().find(|id| **id != leader_id).unwrap())
        .unwrap();
    let mut observed = cluster.nodes[observer]
        .cluster()
        .raft
        .as_ref()
        .unwrap()
        .leader_watch();
    let endpoints = (0..LANES)
        .map(|lane| {
            let node = if lane == LANES - 1 {
                observer
            } else {
                12 + lane
            };
            if lane != LANES - 1 {
                assert!(cluster.nodes[node].cluster().group_state().is_none());
            }
            (node, cluster.nodes[node].cfg.socket_path.clone())
        })
        .collect::<Vec<_>>();

    if mode == "delay" {
        let member = cluster.nodes[endpoints[0].0].node.as_ref().unwrap();
        let known: Vec<SocketAddr> =
            serde_json::from_slice(&member.local.get("voters").unwrap().expect("known voters"))
                .unwrap();
        let raft = member.cluster.as_ref().unwrap().raft.as_ref().unwrap();
        let target = fixture_delay_voter_relay(raft, &known);
        let target_node = cluster
            .nodes
            .iter()
            .find(|node| node.advertise() == target)
            .unwrap();
        assert!(
            voters.contains(&target_node.id()),
            "delay must affect one actual voter"
        );
        println!("SCA-007 negative_delay_ms=2000 destination={target}");
    }

    let mut order = (0..MUTATIONS).collect::<Vec<_>>();
    for i in (1..MUTATIONS).rev() {
        let j = rng.below((i + 1) as u64) as usize;
        order.swap(i, j);
    }
    let first_restart = 110 + rng.below(70) as usize;
    let mut tasks = Vec::with_capacity(MUTATIONS);
    let begin = Instant::now() + Duration::from_millis(300);
    println!(
        "SCA-007 phase_begin_fixture_us={}",
        (begin - fixture_start).as_micros()
    );
    if profile {
        let mut transitions = observed.clone();
        tokio::spawn(async move {
            let until = begin + Duration::from_secs(30);
            while matches!(
                tokio::time::timeout_at(until, transitions.changed()).await,
                Ok(Ok(()))
            ) {
                let leader = transitions.borrow_and_update().clone();
                println!(
                    "SCA-007 watch_update_fixture_us={} leader={leader:?}",
                    fixture_start.elapsed().as_micros()
                );
            }
        });
    }
    for (index, id) in order.into_iter().enumerate() {
        let lane = index % LANES;
        let (node, endpoint) = endpoints[lane].clone();
        let scheduled = begin + Duration::from_millis(320 * (index / LANES) as u64);
        let request = mutation(id, cpu, &mut rng);
        tasks.push(tokio::spawn(sample(
            lane, node, endpoint, request, scheduled,
        )));
    }
    sleep_until(begin + Duration::from_secs(5)).await;
    let election_start = Instant::now();
    let old_leader = cluster.nodes[leader].node.take().unwrap();
    let leader_shutdown = tokio::spawn(old_leader.shutdown());
    let election = tokio::spawn(async move {
        let new_leader = observed
            .wait_for(|leader| {
                leader
                    .as_ref()
                    .is_some_and(|leader| leader.id != leader_id && leader.term > prior.term)
            })
            .await
            .unwrap()
            .clone()
            .unwrap();
        (Instant::now(), new_leader)
    });
    let restarts = join_all(
        cluster.nodes[first_restart..first_restart + 20]
            .iter_mut()
            .map(|node| recycle(node, begin + Duration::from_secs(10))),
    );
    let (restarted, samples, elected) = tokio::join!(
        restarts,
        join_all(tasks),
        timeout(Duration::from_secs(22), election),
    );
    let election = elected.ok().map(|task| task.expect("election observer"));
    leader_shutdown.await.expect("leader shutdown");
    println!(
        "SCA-007 leader_kill node={leader} id={leader_id} time_us={}",
        (election_start - begin).as_micros()
    );
    if let Some((at, new)) = &election {
        println!(
            "SCA-007 leader_elected id={} term={} time_us={}",
            new.id,
            new.term,
            (*at - begin).as_micros()
        );
    }
    for (node, stop, start) in &restarted {
        println!(
            "SCA-007 member_restart node={node} stop_us={} start_us={}",
            (*stop - begin).as_micros(),
            (*start - begin).as_micros()
        );
    }

    let delayed = fixture_end_voter_relay_delay();
    let mut samples = samples.into_iter().map(Result::unwrap).collect::<Vec<_>>();
    samples.sort_by_key(|sample| sample.start);
    let mut counted = Vec::new();
    let mut answered = 0;
    let mut successful = std::collections::BTreeMap::new();
    for sample in &samples {
        let excluded = sample.status == Some(503)
            && sample.code == "unavailable"
            && election
                .as_ref()
                .is_some_and(|(at, _)| election_start <= sample.end && sample.end <= *at);
        println!(
            "SCA-007 request {}",
            describe_sample(seed, &mode, begin, sample, excluded)
        );
        if sample.status.is_some() {
            answered += 1;
            if !excluded {
                counted.push(sample);
            }
        }
        if sample.code == "ok" {
            *successful.entry(sample.mutation.operation).or_insert(0) += 1;
        }
    }
    counted.sort_by_key(|sample| sample.end - sample.start);
    let p99 = counted
        .get((99 * counted.len()).div_ceil(100).saturating_sub(1))
        .map(|sample| sample.end - sample.start)
        .unwrap_or_default();
    let boundaries_ms = [10, 25, 50, 100, 250, 500, 1_000, 2_000, 5_000];
    let mut histogram = vec![0; boundaries_ms.len() + 1];
    for sample in &counted {
        let latency = sample.end - sample.start;
        let bin = boundaries_ms.partition_point(|bound| Duration::from_millis(*bound) <= latency);
        histogram[bin] += 1;
    }
    println!(
        "SCA-007 histogram exclusive_upper_ms={boundaries_ms:?} counts_with_overflow={histogram:?}"
    );
    for sample in counted.iter().rev().take(5) {
        println!(
            "SCA-007 slowest {}",
            describe_sample(seed, &mode, begin, sample, false)
        );
    }
    let last_send = samples.last().unwrap().start - begin;
    println!(
        "SCA-007 seed={seed} mode={mode} answered={answered} issued={} last_send_us={} counted={} p99_us={} delayed_relays={delayed} successes={successful:?}",
        samples.len(),
        last_send.as_micros(),
        counted.len(),
        p99.as_micros()
    );

    assert_eq!(samples.len(), MUTATIONS);
    assert!(
        last_send <= WINDOW,
        "requests exceeded the send window: {last_send:?}"
    );
    assert!(answered >= 450, "only {answered} requests answered");
    assert!(
        election.is_some(),
        "no different leader observed in a higher term"
    );
    let within_window = restarted
        .iter()
        .filter(|(_, _, start)| *start <= begin + WINDOW)
        .count();
    assert_eq!(
        within_window, 20,
        "member restarts exceeded the 20 s window"
    );
    assert_eq!(
        successful.len(),
        4,
        "each mutation kind must succeed: {successful:?}"
    );

    let serving = cluster.admin_of(observer);
    let after = serving
        .blueprint()
        .await
        .expect("read after acknowledged mutations");
    assert!(after.apps.iter().any(|app| app.name.starts_with("apply-")));
    assert!(
        after
            .apps
            .iter()
            .any(|app| app.name.starts_with('a') && app.pods.iter().any(|pod| pod.replicas > 95))
    );
    let deleted = after.apps.iter().find(|app| app.name == "delete").unwrap();
    let rolled = after.apps.iter().find(|app| app.name == "roll").unwrap();
    assert!(
        deleted.pods.len() < SLOTS,
        "a deletion must change the committed blueprint"
    );
    assert!(
        rolled.pods.iter().any(|pod| pod.image == "load/rolling:2"),
        "an image update must change the committed blueprint"
    );
    println!("SCA-007 successful operation effects confirmed in committed blueprint");
    if profile {
        for sample in samples
            .iter()
            .filter(|sample| matches!(sample.code.as_str(), "unavailable" | "unknown_outcome"))
        {
            println!(
                "SCA-007 ambiguous_effect route={} start_us={} outcome={} reason={} unique_effect_seen={:?}",
                sample.mutation.path,
                (sample.start - begin).as_micros(),
                sample.code,
                sample.reason,
                observed_effect(&after, &sample.mutation)
            );
        }
    }

    cluster.shutdown_all().await;
    if mode == "delay" {
        assert!(
            delayed >= 6,
            "negative control reached fewer than six relays"
        );
        assert!(
            p99 >= LIMIT,
            "2 s relay delay did not trigger the p99 threshold: {p99:?}"
        );
    } else {
        assert_eq!(delayed, 0);
        assert!(p99 < LIMIT, "SCA-007 admin p99 {p99:?}");
    }
}
