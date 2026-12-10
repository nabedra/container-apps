//! Node shutdown and stopping (wave 9, tester q2): what happens to the connections of a node that
//! is shut down in process, and how long a stopped container is given.
//!
//! - Connections end at node shutdown (`api::spawn_server`'s hard stop = shutdown + 5 s,
//!   `until_stop`: an in-flight request is answered `503`, a streaming body is cut). An event
//!   stream, a followed log stream and a slow request are open on a node; the node is shut down
//!   (`Cluster::kill`, which awaits `Node::shutdown`) and started again. Each old connection
//!   ends within the bound and receives nothing after it; the request is answered or
//!   completes, never hangs; a new connection to the restarted node serves current state; the
//!   streams on another node are unaffected.
//! - Stop grace (decision 44, `plans/1.1.0/cluster/app/pod_spec.md` "Stopping": SIGTERM, 30 s,
//!   SIGKILL): an app pod, a cron run attempt and a handler pod are each stopped with a grace of
//!   30 s; a container that ignores SIGTERM is gone after the grace and reported stopped. The
//!   fake Docker ignores the grace argument of `stop`, so the daemon of the node under test
//!   runs on `Recording`, a runtime that wraps the fake, records every `stop` with its grace and
//!   makes the containers named by the test behave as Docker does with a process that ignores
//!   SIGTERM (the `stop` call returns after the grace, then the container is gone).
//!
//! Ids 240-247 (loopback `127.<id>.x.y`) are this file's lanes. Run:
//! `cg test --locked --features integration-faults,legacy-v1 --test v2_shutdown`.

#[path = "support/v2_machines.rs"]
mod mach;
#[path = "support/v2_membership.rs"]
mod mem;
mod support;

use async_trait::async_trait;
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper_util::rt::TokioIo;
use mach::{Fleet, Spec, svc};
use mem::{cursor, leader_idx, wait_app_ready};
use nabedra_container_apps::types::*;
use nabedra_container_apps::{ContainerRuntime, Node, NodeConfig, Result};
use serde_json::json;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::fakes::FakeRuntime;
use support::wait_until;

const FIRST_ID: u8 = 240;
const MIB: u64 = 1 << 20;

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

// ───────────────────────────── a raw connection that is watched ─────────────────────────────

/// One streaming request over its own TLS connection, read by a task that stamps each line and
/// the end of the body.
struct Tap {
    status: u16,
    lines: Arc<Mutex<Vec<(Instant, String)>>>,
    end: Arc<Mutex<Option<(Instant, String)>>>,
}

impl Tap {
    fn ended(&self) -> Option<(Instant, String)> {
        self.end.lock().unwrap().clone()
    }
    fn text(&self) -> String {
        self.lines
            .lock()
            .unwrap()
            .iter()
            .map(|(_, l)| l.clone())
            .collect::<Vec<_>>()
            .join("\n")
    }
    fn count(&self) -> usize {
        self.lines.lock().unwrap().len()
    }
    /// The lines that arrived after `t`.
    fn after(&self, t: Instant) -> Vec<String> {
        self.lines
            .lock()
            .unwrap()
            .iter()
            .filter(|(at, _)| *at > t)
            .map(|(_, l)| l.clone())
            .collect()
    }
}

/// `GET uri` on `addr` with `bearer`; returns once the headers are in.
async fn tap(addr: SocketAddr, bearer: &str, uri: &str) -> Tap {
    let tcp = tokio::net::TcpStream::connect(addr).await.expect("connect");
    let name = rustls::pki_types::ServerName::try_from("localhost".to_string()).unwrap();
    let io = tokio_rustls::TlsConnector::from(support::api::tls::client_config(None))
        .connect(name, tcp)
        .await
        .expect("TLS handshake");
    let (mut sender, conn) = hyper::client::conn::http1::handshake(TokioIo::new(io))
        .await
        .expect("HTTP/1 handshake");
    tokio::spawn(async move {
        let _ = conn.await;
    });
    let req = hyper::Request::builder()
        .method("GET")
        .uri(uri)
        .header("host", "localhost")
        .header("accept", "application/x-ndjson")
        .header("authorization", format!("Bearer {bearer}"))
        .header("x-nca-api-version", "2")
        .body(Full::new(Bytes::new()))
        .unwrap();
    let resp = sender.send_request(req).await.expect("send request");
    let status = resp.status().as_u16();
    let lines = Arc::new(Mutex::new(Vec::new()));
    let end = Arc::new(Mutex::new(None));
    let (l, e) = (lines.clone(), end.clone());
    let mut body = resp.into_body();
    tokio::spawn(async move {
        let _keep = sender;
        let mut buf: Vec<u8> = Vec::new();
        let why = loop {
            match body.frame().await {
                None => break "end of body".to_string(),
                Some(Err(err)) => break format!("body error: {err}"),
                Some(Ok(frame)) => {
                    if let Ok(data) = frame.into_data() {
                        buf.extend_from_slice(&data);
                        while let Some(p) = buf.iter().position(|b| *b == b'\n') {
                            let line: Vec<u8> = buf.drain(..=p).collect();
                            let s = String::from_utf8_lossy(&line).trim().to_string();
                            if !s.is_empty() {
                                l.lock().unwrap().push((Instant::now(), s));
                            }
                        }
                    }
                }
            }
        };
        *e.lock().unwrap() = Some((Instant::now(), why));
    });
    Tap { status, lines, end }
}

/// Three tiny controllers (voters, no room for a pod) and one roomy worker (node 3), so every
/// pod runs on the worker; `propose_timeout` 30 s so a request that cannot reach the leader is
/// still in flight when a node's hard stop comes (the harness has 3 s). The worker's daemon runs
/// on a [`Recording`] runtime whose followed logs never end (the fake Docker's log of a container
/// is a fixed list, so a followed log would end by itself).
async fn shutdown_fleet(lane_no: usize) -> (Fleet, Arc<Recording>) {
    mach::set_first_id(FIRST_ID);
    let mut f = Fleet::empty(lane_no, 4, true).await;
    for n in &mut f.c.nodes {
        n.cfg.propose_timeout = secs(30);
    }
    let reserve = || nabedra_container_apps::types::ReserveRequest::default();
    f.init0(reserve()).await;
    for i in 1..3 {
        f.join_controller(i, reserve()).await;
    }
    f.c.wait_voters(3).await;
    f.join_worker(3, reserve()).await;
    let specs = [
        Spec::exact(0.1, 64, 10),
        Spec::exact(0.1, 64, 10),
        Spec::exact(0.1, 64, 10),
        Spec::roomy(),
    ];
    f.inject_all(&specs, 0).await;
    let rec = Recording::new(&["fixture/never-ignored"], true);
    wrap(&mut f, 3, &rec).await;
    (f, rec)
}

/// Restarts node `i` with its runtime wrapped in `rec` (same fake Docker underneath).
async fn wrap(f: &mut Fleet, i: usize, rec: &Arc<Recording>) {
    f.c.kill(i).await;
    let n = &f.c.nodes[i];
    let runtime = Arc::new(Wrapped {
        inner: n.rt.clone(),
        shared: rec.clone(),
    });
    let node = Node::start(n.cfg.clone(), runtime, n.net.clone(), n.proxy.clone())
        .await
        .expect("Node::start");
    f.c.nodes[i].node = Some(node);
    f.wait_local(i).await;
}

/// The outcome of the slow request: how long it took and what it was answered, or why there was
/// no answer.
#[derive(Debug)]
struct Slow {
    took: Duration,
    answer: std::result::Result<(u16, String), String>,
}

/// EDGE-007-style shutdown behaviour of the API server (`api::spawn_server`): the connections of
/// a node that is shut down in process end within the shutdown bound (the node's `shutdown`
/// signal, then the server's hard stop 5 s later), and a node that starts again serves.
///
/// Three controllers and a worker; `lg` runs one pod, on the worker. On node `n` (a controller
/// that is not the leader; the streams of node `m` do not depend on it): an event stream, a
/// followed log stream of `lg`, and a slow request (a secret write sent to `n` while `n` is cut
/// off from the others, so it waits for the leader; `propose_timeout` is 30 s). The same two
/// streams are open on node `m`. `n` is shut down and started again.
///
/// Asserted: every connection of `n` has ended within 6 s of the shutdown call (hard stop + 1 s);
/// none received a line after the shutdown call returned, none carries an event committed
/// after it; the slow request got an answer (`200`, `503` or `504`) and not a cut connection or a
/// hang; the streams of `m` are open and carry an event committed after `n` went down; after the
/// restart a new event stream and a read on `n` serve current state (the app and the secret
/// written while it was down), and a new event reaches the new stream. Control: `m`'s streams
/// and the new stream of `n` receive what the old streams of `n` do not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connections_end_at_node_shutdown_and_a_restarted_node_serves() {
    let (mut f, _rec) = shutdown_fleet(0).await;
    let l = leader_idx(&f, 0).await;
    let api = f.v2(l);
    let admin = f.admin.clone();
    api.deploy(svc("lg", 0.2, 128)).await.ok();
    wait_app_ready(&api, "lg", 1).await;
    let host = 3;
    let n = (0..3)
        .find(|i| *i != l)
        .expect("a controller that does not lead");
    let m = (0..3).find(|i| *i != n).unwrap();
    let (an, am) = (f.c.nodes[n].listen(), f.c.nodes[m].listen());
    eprintln!("SHUTDOWN: leader {l}, pod on {host}, node under test {n}, other node {m}");

    let ev_n = tap(an, &admin, "/v2/events?follow=true").await;
    let lg_n = tap(an, &admin, "/v2/apps/lg/logs?follow=true").await;
    let ev_m = tap(am, &admin, "/v2/events?follow=true").await;
    let lg_m = tap(am, &admin, "/v2/apps/lg/logs?follow=true").await;
    for (what, t) in [
        ("events on n", &ev_n),
        ("logs on n", &lg_n),
        ("events on m", &ev_m),
        ("logs on m", &lg_m),
    ] {
        assert_eq!(t.status, 200, "{what}");
    }
    // The streams work: the logs carry the pod's lines; an event committed now reaches both
    // event streams (control).
    api.deploy(svc("zz-before", 0.2, 128).scale(0)).await.ok();
    wait_until(secs(20), "the streams carry what they should", || async {
        (lg_n.count() > 0
            && lg_m.count() > 0
            && ev_n.text().contains("zz-before")
            && ev_m.text().contains("zz-before"))
        .then_some(())
    })
    .await;
    assert!(
        ev_n.ended().is_none() && lg_n.ended().is_none(),
        "a stream ended before the shutdown"
    );

    // A request that waits: n is cut off from the others, and a write sent to it has to reach
    // the leader.
    f.c.partition(n);
    let slow_api = f.v2(n);
    let slow = tokio::spawn(async move {
        let t = Instant::now();
        let call = tokio::spawn(async move {
            slow_api
                .put("/v2/secrets/slow-one", json!({"value": "x"}))
                .await
        });
        let answer = match call.await {
            Ok(r) => Ok((r.status, r.text().chars().take(200).collect::<String>())),
            Err(e) => Err(match e.try_into_panic() {
                Ok(p) => p
                    .downcast_ref::<String>()
                    .cloned()
                    .or_else(|| p.downcast_ref::<&str>().map(|s| s.to_string()))
                    .unwrap_or_else(|| "a panic".to_string()),
                Err(e) => e.to_string(),
            }),
        };
        Slow {
            took: t.elapsed(),
            answer,
        }
    });
    tokio::time::sleep(Duration::from_millis(300)).await;

    let t0 = Instant::now();
    f.c.kill(n).await;
    let killed = t0.elapsed();
    let returned = Instant::now();
    eprintln!("SHUTDOWN: Node::shutdown of node {n} returned after {killed:?}");

    // Something happens in the cluster after the node is down.
    f.c.heal(n);
    let wr = f
        .v2(m)
        .put("/v2/secrets/while-down", json!({"value": "x"}))
        .await;
    assert_eq!(wr.status, 200, "{}", wr.summary());
    f.v2(m)
        .deploy(svc("zz-after", 0.2, 128).scale(0))
        .await
        .ok();

    // Every connection of n ends within the bound.
    let bound = secs(6);
    let mut report = Vec::new();
    for (what, t) in [("events", &ev_n), ("logs", &lg_n)] {
        let end = wait_until(
            secs(30),
            &format!("the {what} stream of node {n} ends"),
            || async { t.ended() },
        )
        .await;
        let after = end.0.saturating_duration_since(t0);
        report.push(format!(
            "{what} stream ended {after:?} after the shutdown call ({})",
            end.1
        ));
        assert!(
            after <= bound,
            "the {what} stream of node {n} ended {after:?} after the shutdown call; the bound is {bound:?}"
        );
    }
    let slow = tokio::time::timeout(secs(40), slow)
        .await
        .expect("the slow request never ended")
        .expect("slow task");
    report.push(format!("slow request: {slow:?}"));
    for line in &report {
        eprintln!("SHUTDOWN: {line}");
    }
    assert!(
        slow.took <= bound + Duration::from_millis(300),
        "the request took {:?} (bound {bound:?}): {slow:?}",
        slow.took
    );
    match &slow.answer {
        Ok((200 | 503 | 504, _)) => {}
        other => panic!(
            "the request in flight at the shutdown was neither answered nor completed: {other:?}"
        ),
    }
    // Nothing arrives on the old connections after the node is down, and no event committed
    // after it ever does.
    tokio::time::sleep(Duration::from_millis(500)).await;
    for (what, t) in [("events", &ev_n), ("logs", &lg_n)] {
        let late = t.after(returned);
        assert!(
            late.is_empty(),
            "the {what} stream of node {n} got {late:?} after the shutdown returned"
        );
    }
    assert!(
        !ev_n.text().contains("zz-after"),
        "the old event stream of node {n} carries an event committed after it was shut down"
    );

    // Control: the streams of the other node go on and carry the new event.
    wait_until(
        secs(20),
        "the event stream of the other node carries the event",
        || async { ev_m.text().contains("zz-after").then_some(()) },
    )
    .await;
    assert!(
        ev_m.ended().is_none(),
        "the event stream of node {m} ended: {:?}",
        ev_m.ended()
    );
    assert!(
        lg_m.ended().is_none(),
        "the log stream of node {m} ended: {:?}",
        lg_m.ended()
    );

    // The node starts again and serves the current state.
    f.c.start(n).await;
    f.wait_local(n).await;
    let reborn = f.v2(n);
    let state = wait_until(
        secs(60),
        "the restarted node serves the current state",
        || {
            let reborn = reborn.clone();
            async move {
                let a = reborn.get("/v2/apps/zz-after").await;
                let s = reborn.get("/v2/secrets/while-down").await;
                (a.status == 200 && s.status == 200).then_some((a.json, s.json))
            }
        },
    )
    .await;
    assert_eq!(state.0["id"], json!("zz-after"));
    assert_eq!(state.1["version"], json!(1));
    let ev_new = tap(f.c.nodes[n].listen(), &admin, "/v2/events?follow=true").await;
    assert_eq!(ev_new.status, 200);
    let c0 = cursor(&f.v2(m)).await;
    f.v2(m)
        .deploy(svc("zz-final", 0.2, 128).scale(0))
        .await
        .ok();
    wait_until(
        secs(30),
        "the new stream of the restarted node carries a new event",
        || async { ev_new.text().contains("zz-final").then_some(()) },
    )
    .await;
    assert!(
        !ev_n.text().contains("zz-final") && ev_n.ended().is_some(),
        "the old stream is dead for good (events after cursor {c0})"
    );
    f.shutdown().await;
}

// ───────────────────────────── stop grace ─────────────────────────────

/// A runtime that wraps the fake Docker of one node: records every `stop` with its grace, and for
/// the containers whose image contains one of `ignore` makes `stop` behave as Docker does with a
/// process that ignores SIGTERM: the call returns after the grace, with the container gone.
struct Recording {
    stops: Mutex<Vec<(String, Duration, Instant)>>,
    ignore: Mutex<Vec<String>>,
    /// Whether a followed log never ends.
    hold_logs: bool,
}

/// One node's runtime: the fake Docker of that node under the state shared by all [`Recording`]
/// runtimes of a test.
struct Wrapped {
    inner: Arc<FakeRuntime>,
    shared: Arc<Recording>,
}

impl Recording {
    fn new(ignore: &[&str], hold_logs: bool) -> Arc<Recording> {
        Arc::new(Recording {
            stops: Mutex::new(Vec::new()),
            ignore: Mutex::new(ignore.iter().map(|s| s.to_string()).collect()),
            hold_logs,
        })
    }

    fn grace_of(&self, container: &str) -> Option<Duration> {
        self.stops
            .lock()
            .unwrap()
            .iter()
            .find(|(id, _, _)| id == container)
            .map(|(_, g, _)| *g)
    }
}

#[async_trait]
impl ContainerRuntime for Wrapped {
    async fn image_present(&self, image: &ImageRef) -> Result<bool> {
        self.inner.image_present(image).await
    }
    async fn resolve_image(
        &self,
        image: &ImageRef,
        auth: Option<&RegistryAuth>,
    ) -> Result<ImageDigest> {
        self.inner.resolve_image(image, auth).await
    }
    async fn inspect_image(
        &self,
        image: &ImageRef,
        auth: Option<&RegistryAuth>,
    ) -> Result<ResolvedImage> {
        self.inner.inspect_image(image, auth).await
    }
    async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
        self.inner.pull(image, auth).await
    }
    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId> {
        self.inner.create(spec).await
    }
    async fn start(&self, id: &ContainerId) -> Result<()> {
        self.inner.start(id).await
    }
    async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()> {
        self.shared
            .stops
            .lock()
            .unwrap()
            .push((id.0.clone(), grace, Instant::now()));
        let ignores = {
            let ignore = self.shared.ignore.lock().unwrap().clone();
            self.inner
                .world
                .containers()
                .into_iter()
                .find(|c| c.id == id.0)
                .is_some_and(|c| ignore.iter().any(|p| c.spec.image.0.contains(p.as_str())))
        };
        if ignores {
            tokio::time::sleep(grace).await;
        }
        self.inner.stop(id, grace).await
    }
    async fn remove(&self, id: &ContainerId) -> Result<()> {
        self.inner.remove(id).await
    }
    async fn list(&self) -> Result<Vec<ContainerStatus>> {
        self.inner.list().await
    }
    async fn container_started(&self, container: &ContainerStatus) -> Result<bool> {
        self.inner.container_started(container).await
    }
    async fn last_start_identity(&self, container: &ContainerId) -> Result<Option<i64>> {
        self.inner.last_start_identity(container).await
    }
    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput> {
        self.inner.exec(id, cmd).await
    }
    async fn logs(&self, id: &ContainerId, query: &LogQuery) -> Result<LogLines> {
        let lines = self.inner.logs(id, query).await?;
        if self.shared.hold_logs && query.follow {
            // As `docker logs --follow` of a process that keeps running: the stream stays open.
            return Ok(Box::pin(futures_util::StreamExt::chain(
                lines,
                futures_util::stream::pending(),
            )));
        }
        Ok(lines)
    }
    async fn stats(&self, id: &ContainerId) -> Result<Usage> {
        self.inner.stats(id).await
    }
    async fn usage_counters(&self, id: &ContainerId) -> Result<Option<(u64, u64)>> {
        self.inner.usage_counters(id).await
    }
    async fn probe(&self, id: &ContainerId, ip: std::net::Ipv4Addr, check: &HealthCheck) -> bool {
        self.inner.probe(id, ip, check).await
    }
    async fn scrape_metrics(
        &self,
        id: &ContainerId,
        ip: std::net::Ipv4Addr,
        port: u16,
    ) -> Option<String> {
        self.inner.scrape_metrics(id, ip, port).await
    }
}

/// The id of the container running `image`, once there is one.
async fn running_container(f: &Fleet, image: &str) -> String {
    wait_until(
        secs(60),
        &format!("a container of {image} runs"),
        || async {
            f.c.world
                .running()
                .into_iter()
                .find(|c| c.spec.image.0.contains(image))
                .map(|c| c.id)
        },
    )
    .await
}

fn gone(f: &Fleet, id: &str) -> bool {
    f.c.world
        .containers()
        .into_iter()
        .find(|c| c.id == id)
        .is_none_or(|c| !c.running())
}

/// Decision 44, pod_spec.md "Stopping" (SIGTERM, 30 s, SIGKILL): an app pod (`apps.stop`), a cron
/// run's attempt (`runs.cancel`) and a handler pod (`apps.stop` of its app) are each stopped
/// with a grace of 30 s: the `stop` the daemon asks of the runtime carries 30 s for each of them.
/// Then an app pod that ignores SIGTERM (the wrapper runtime holds `stop` for the grace, as Docker
/// does) is stopped: it is still running 20 s after the request, gone 29 to 36 s after it, listed
/// `stopped` until then, its `pod.stopped` is committed only after the container is gone (28 s
/// or more after the request), the app then reads `stopped` and the cancelled cron run is
/// terminal. Control: the pods that do not ignore SIGTERM are gone within 3 s.
///
/// The harness runs the daemon with `stop_grace` 200 ms (a test setting); the nodes are
/// restarted with the product default, which job and handler containers get as their
/// `nca.lifecycle` label (`default_lifecycle(cfg.stop_grace)`), and app pods get `30s` from the
/// deploy (`state/deploy.rs`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec44_the_stop_grace_is_30_s_for_an_app_pod_a_cron_attempt_and_a_handler_pod() {
    mach::set_first_id(FIRST_ID);
    let mut f = Fleet::exact(1, vec![Spec::roomy(), Spec::roomy()], 1).await;
    let default_grace = NodeConfig::default().stop_grace;
    assert_eq!(default_grace, secs(30), "the product's default stop grace");
    let rec = Recording::new(&["fixture/gt"], false);
    for i in 0..2 {
        f.c.nodes[i].cfg.stop_grace = default_grace;
        wrap(&mut f, i, &rec).await;
    }
    let api = f.v2(0);

    // The workloads.
    api.deploy(svc("gt", 0.1, 64).image("fixture/gt:1"))
        .await
        .ok();
    api.deploy(svc("gq", 0.1, 64).image("fixture/gq:1"))
        .await
        .ok();
    api.deploy(json!({"id": "gh", "handlers": [{"event": "app.updated",
        "pod_spec": {"image": "fixture/gh:1", "cpu": 0.05, "memory": 16 * MIB}}]}))
        .await
        .ok();
    api.put(
        "/v2/crons/gc",
        json!({"cron_id": "gc", "schedule": null, "retries": 0,
               "pod_spec": {"image": "fixture/gc:1", "cpu": 0.05, "memory": 16 * MIB}}),
    )
    .await
    .ok();
    wait_app_ready(&api, "gt", 1).await;
    wait_app_ready(&api, "gq", 1).await;
    // A handler run, from an event committed after the handler was deployed.
    api.deploy(svc("zz-trigger", 0.1, 64).scale(0)).await.ok();
    api.deploy(svc("zz-trigger", 0.1, 64).scale(0).label("n", "1"))
        .await
        .ok();
    let run = api.post("/v2/crons/gc/runs", json!({})).await;
    assert_eq!(run.status, 201, "{}", run.summary());
    let run_id = run.json["id"].as_str().expect("run id").to_string();
    let c_pod = running_container(&f, "fixture/gt").await;
    let c_ctl = running_container(&f, "fixture/gq").await;
    let c_cron = running_container(&f, "fixture/gc").await;
    let c_hdl = running_container(&f, "fixture/gh").await;
    let c0 = cursor(&api).await;

    // Phase 1: the cron attempt, the handler pod and a plain app pod, which stop on SIGTERM.
    let called = Instant::now();
    let r = api.app_action("gq", "stop").await;
    assert!(r.status < 300, "{}", r.summary());
    let r = api.app_action("gh", "stop").await;
    assert!(r.status < 300, "{}", r.summary());
    let r = api
        .post(&format!("/v2/runs/{run_id}:cancel"), json!({}))
        .await;
    assert!(r.status < 300, "{}", r.summary());
    let quick = [
        ("the plain app pod", &c_ctl),
        ("the handler pod", &c_hdl),
        ("the cron attempt", &c_cron),
    ];
    for (what, id) in &quick {
        wait_until(secs(10), &format!("{what} is gone"), || async {
            gone(&f, id).then_some(())
        })
        .await;
    }
    let quick_took = called.elapsed();
    eprintln!("STOP GRACE: the three that stop on SIGTERM are gone after {quick_took:?}");
    assert!(quick_took < secs(3), "they took {quick_took:?}");
    for (what, id) in &quick {
        assert_eq!(
            rec.grace_of(id),
            Some(secs(30)),
            "{what} ({id}) was stopped with this grace"
        );
    }

    // Phase 2: an app pod that ignores SIGTERM.
    let called = Instant::now();
    let called_ms = now_ms();
    let r = api.app_action("gt", "stop").await;
    assert!(r.status < 300, "{}", r.summary());
    wait_until(
        secs(10),
        "the daemon asks the runtime to stop the pod",
        || async { rec.grace_of(&c_pod).map(|_| ()) },
    )
    .await;
    assert_eq!(
        rec.grace_of(&c_pod),
        Some(secs(30)),
        "the app pod's stop grace"
    );
    tokio::time::sleep(secs(20).saturating_sub(called.elapsed())).await;
    assert!(
        !gone(&f, &c_pod),
        "the pod is gone {:?} after the request though it ignores SIGTERM and has 30 s",
        called.elapsed()
    );
    let pods = api.pods("gt").await;
    eprintln!("STOP GRACE: pods of gt 20 s in: {pods:?}");
    assert!(
        pods.iter().all(|p| p["status"] != json!("ready")),
        "the pod of a stopped app is still ready: {pods:?}"
    );
    wait_until(secs(30), "the pod is gone", || async {
        gone(&f, &c_pod).then_some(())
    })
    .await;
    let exit = called.elapsed();
    eprintln!(
        "STOP GRACE: the pod that ignores SIGTERM was gone {exit:?} after the request (grace 30 s)"
    );
    assert!(
        exit >= secs(29) && exit <= secs(36),
        "the pod was gone {exit:?} after the request, the grace is 30 s"
    );
    // Reported stopped: the pod leaves the listing, `pod.stopped` is committed after the
    // container is gone, the app reads stopped and the cancelled run is terminal.
    wait_until(secs(30), "the stopped app lists no pod", || async {
        api.pods("gt").await.is_empty().then_some(())
    })
    .await;
    let stopped = wait_until(secs(30), "pod.stopped of gt", || async {
        mem::events(&api, c0, &["pod.stopped"])
            .await
            .into_iter()
            .find(|e| mem::app_of(e) == Some("gt"))
    })
    .await;
    let at = stopped["timestamp"].as_i64().unwrap_or(0);
    eprintln!(
        "STOP GRACE: pod.stopped of gt committed {} ms after the request",
        at - called_ms
    );
    assert!(
        at - called_ms >= 28_000,
        "pod.stopped of gt was committed {} ms after the request, before the container could be gone",
        at - called_ms
    );
    let r = wait_until(secs(30), "the cancelled run is terminal", || async {
        let j = api.get(&format!("/v2/runs/{run_id}")).await.ok();
        matches!(
            j["state"].as_str(),
            Some("cancelled" | "failed" | "succeeded")
        )
        .then_some(j)
    })
    .await;
    assert_eq!(r["state"], json!("cancelled"), "{r}");
    wait_until(secs(30), "the app gt reads stopped", || async {
        let a = api.app_status("gt").await.ok();
        (a["stopped"] == json!(true) && a["state"] == json!("stopped")).then_some(())
    })
    .await;
    f.shutdown().await;
}

/// Decision 44 and COR-016/COR-019 (a drain stops pods): one pod that ignores SIGTERM does not
/// hold up the stop of another pod on its machine. Two pods on one machine; the one that ignores
/// SIGTERM is stopped, and a second later the other (which stops on SIGTERM) is: its container is
/// gone within 3 s, not when the first one's 30 s grace is over. (The machine's reconciler stops
/// the containers of one pass together and waits for all of them before it takes the next pass.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: a stop requested while another pod's stop waits out its 30 s grace waits for it too (29 s measured): the machine's reconciler pass awaits every stop before the next pass"]
async fn dec44_a_pod_that_ignores_sigterm_does_not_hold_up_another_stop_on_its_machine() {
    mach::set_first_id(FIRST_ID);
    let mut f = Fleet::exact(2, vec![Spec::roomy()], 1).await;
    let rec = Recording::new(&["fixture/gt"], false);
    f.c.nodes[0].cfg.stop_grace = NodeConfig::default().stop_grace;
    wrap(&mut f, 0, &rec).await;
    let api = f.v2(0);
    api.deploy(svc("gt", 0.1, 64).image("fixture/gt:1"))
        .await
        .ok();
    api.deploy(svc("gq", 0.1, 64).image("fixture/gq:1"))
        .await
        .ok();
    wait_app_ready(&api, "gt", 1).await;
    wait_app_ready(&api, "gq", 1).await;
    let c_slow = running_container(&f, "fixture/gt").await;
    let c_plain = running_container(&f, "fixture/gq").await;

    let called = Instant::now();
    let r = api.app_action("gt", "stop").await;
    assert!(r.status < 300, "{}", r.summary());
    wait_until(
        secs(10),
        "the daemon asks the runtime to stop the first pod",
        || async { rec.grace_of(&c_slow).map(|_| ()) },
    )
    .await;
    tokio::time::sleep(secs(1)).await;
    let second = Instant::now();
    let r = api.app_action("gq", "stop").await;
    assert!(r.status < 300, "{}", r.summary());
    let plain = wait_until(secs(40), "the plain pod is gone", || async {
        gone(&f, &c_plain).then_some(second.elapsed())
    })
    .await;
    eprintln!(
        "STOP GRACE: the plain pod was gone {plain:?} after its stop request, {:?} after the request for the pod that ignores SIGTERM (still running: {})",
        called.elapsed(),
        !gone(&f, &c_slow)
    );
    assert!(
        plain < secs(3),
        "the plain pod's stop waited {plain:?}, behind the pod that ignores SIGTERM"
    );
    f.shutdown().await;
}
