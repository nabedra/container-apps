#![cfg(feature = "integration-faults")]

mod support;

use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::service::service_fn;
use nabedra_container_apps::{
    ErrorCode,
    auth::{Identity, PeerTls},
    raft::{LeaderInfo, RaftHandle},
    types::*,
};
use std::net::SocketAddr;
use support::{Cluster, LONG, NodeOpts, wait_for};
use tokio::io::AsyncReadExt;
use tokio::net::TcpListener;
use tokio::sync::{mpsc, watch};
use tokio::task::JoinHandle;

#[derive(Clone, Copy)]
enum Mode {
    RefuseTls,
    OneByte,
    Commit,
}

#[derive(serde::Deserialize)]
struct ForwardBody {
    command: Command,
    idempotency: Option<IdempotencyKey>,
}

struct Trap {
    addr: SocketAddr,
    accepted: mpsc::UnboundedReceiver<()>,
    request: mpsc::UnboundedReceiver<Option<IdempotencyKey>>,
    tls: watch::Sender<bool>,
    answer: watch::Sender<bool>,
    close: watch::Sender<bool>,
    task: JoinHandle<()>,
}

impl Drop for Trap {
    fn drop(&mut self) {
        self.close.send_replace(true);
        self.task.abort();
    }
}

impl Trap {
    async fn start(identity: &Identity, leader: RaftHandle, mode: Mode, hold_tls: bool) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let (accepted, accepts) = mpsc::unbounded_channel();
        let (request, requests) = mpsc::unbounded_channel();
        let (tls, tls_ready) = watch::channel(!hold_tls);
        let (answer, answer_ready) = watch::channel(false);
        let (close, closing) = watch::channel(false);
        let acceptor = tokio_rustls::TlsAcceptor::from(PeerTls::new(identity).unwrap().server);
        let task = tokio::spawn(async move {
            while let Ok((tcp, _)) = listener.accept().await {
                if accepted.send(()).is_err() {
                    break;
                }
                if matches!(mode, Mode::RefuseTls) {
                    drop(tcp);
                    continue;
                }
                let mut tls_ready = tls_ready.clone();
                let mut closing = closing.clone();
                let acceptor = acceptor.clone();
                let leader = leader.clone();
                let request = request.clone();
                let answer_ready = answer_ready.clone();
                tokio::spawn(async move {
                    let run = async {
                        if tls_ready.wait_for(|ready| *ready).await.is_err() {
                            return;
                        }
                        let Ok(mut stream) = acceptor.accept(tcp).await else {
                            return;
                        };
                        if matches!(mode, Mode::OneByte) {
                            let mut byte = [0];
                            if stream.read_exact(&mut byte).await.is_err() {
                                return;
                            }
                            let _ = request.send(None);
                            std::future::pending::<()>().await;
                            return;
                        }
                        let service =
                            service_fn(move |req: hyper::Request<hyper::body::Incoming>| {
                                let leader = leader.clone();
                                let request = request.clone();
                                let mut ready = answer_ready.clone();
                                async move {
                                    assert_eq!(req.uri().path(), "/peer/v1/propose");
                                    let body = req.into_body().collect().await.unwrap().to_bytes();
                                    let body: ForwardBody = serde_json::from_slice(&body).unwrap();
                                    let reply = leader
                                        .handle_forward(body.command, body.idempotency.clone())
                                        .await
                                        .unwrap();
                                    let _ = request.send(body.idempotency);
                                    ready
                                        .wait_for(|ready| *ready)
                                        .await
                                        .map_err(std::io::Error::other)?;
                                    Ok::<_, std::io::Error>(hyper::Response::new(Full::new(
                                        Bytes::from(serde_json::to_vec(&reply).unwrap()),
                                    )))
                                }
                            });
                        let _ = hyper::server::conn::http1::Builder::new()
                            .serve_connection(hyper_util::rt::TokioIo::new(stream), service)
                            .await;
                    };
                    tokio::select! { _ = run => {}, _ = closing.wait_for(|close| *close) => {} }
                });
            }
        });
        Self {
            addr,
            accepted: accepts,
            request: requests,
            tls,
            answer,
            close,
            task,
        }
    }

    async fn connection(&mut self) {
        tokio::time::timeout(LONG, self.accepted.recv())
            .await
            .unwrap()
            .unwrap();
    }

    async fn observed(&mut self) -> Option<IdempotencyKey> {
        tokio::time::timeout(LONG, self.request.recv())
            .await
            .unwrap()
            .unwrap()
    }
}

fn rollback() -> Command {
    Command::Rollback {
        revision: 1,
        expected_revision: None,
    }
}

fn keyed(label: &str) -> IdempotencyKey {
    IdempotencyKey {
        key: label.into(),
        token: TokenId("local".into()),
        request_hash: ring::digest::digest(
            &ring::digest::SHA256,
            &serde_json::to_vec(&rollback()).unwrap(),
        )
        .as_ref()
        .to_vec(),
    }
}

fn commit_revision(response: Response) -> u64 {
    match response.unwrap() {
        Outcome::Revision { revision, .. } => revision,
        other => panic!("expected a revision, got {other:?}"),
    }
}

fn selected(actual: &LeaderInfo, addr: SocketAddr) -> LeaderInfo {
    LeaderInfo {
        addr,
        term: actual.term.saturating_sub(1),
        ..actual.clone()
    }
}

fn start_forward(
    follower: &RaftHandle,
    stale: LeaderInfo,
    key: Option<IdempotencyKey>,
) -> (
    watch::Sender<Option<LeaderInfo>>,
    JoinHandle<Result<Response, nabedra_container_apps::Error>>,
) {
    let (observed, leaders) = watch::channel(Some(stale));
    let follower = follower.clone();
    let write = tokio::spawn(async move {
        follower
            .fixture_forward_watch(leaders, rollback(), key)
            .await
    });
    (observed, write)
}

#[tokio::test(flavor = "current_thread")]
async fn forward_watch_preserves_delivery_boundaries() {
    let mut cluster = Cluster::new(86).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let lead_idx = cluster.leader().await;
    let other = (lead_idx + 1) % 3;
    let voter = cluster.nodes[lead_idx].cluster();
    let follower = cluster.nodes[other]
        .cluster()
        .raft
        .as_ref()
        .unwrap()
        .clone();
    let leader = voter.raft.as_ref().unwrap().clone();
    let identity = voter.identity.clone();
    let actual = follower.wait_leader(LONG).await.unwrap();
    assert!(!actual.is_self);
    let admin = cluster.admin_of(lead_idx);
    let blueprint = Blueprint {
        apps: vec![support::app("fixture", &[])],
        ..Default::default()
    };
    assert_eq!(admin.apply(&blueprint, None, None).await.unwrap(), 1);

    // The term changes after choosing a route but before acquiring its connection.
    let mut gated = Trap::start(&identity, leader.clone(), Mode::Commit, true).await;
    let stale = selected(&actual, gated.addr);
    let (watched, mut rx) = watch::channel(Some(stale.clone()));
    watched.send_replace(Some(actual.clone()));
    assert!(
        follower
            .fixture_forward_preselected(&stale, &mut rx, rollback())
            .await
            .unwrap()
            .is_none()
    );
    assert!(gated.accepted.try_recv().is_err());

    // A disconnected stale leader is definitively unsent. Wake the retry on new term.
    let refused = Trap::start(&identity, leader.clone(), Mode::RefuseTls, false).await;
    let mut attempts = follower.fixture_forward_not_sent_events();
    let (watch, write) = start_forward(&follower, selected(&actual, refused.addr), None);
    tokio::time::timeout(LONG, attempts.changed())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(*attempts.borrow(), 1);
    watch.send_replace(Some(actual.clone()));
    assert_eq!(commit_revision(write.await.unwrap().unwrap()), 2);

    // Ten concurrent calls queue behind exactly two dials. No old socket ever carries a
    // proposal, and the abandoned handshakes return exactly two idle loans after completion.
    let (watch, rx) = watch::channel(Some(stale.clone()));
    let mut batch = tokio::task::JoinSet::new();
    for _ in 0..10 {
        let rx = rx.clone();
        let follower = follower.clone();
        batch.spawn(async move {
            commit_revision(
                follower
                    .fixture_forward_watch(rx, rollback(), None)
                    .await
                    .unwrap(),
            )
        });
    }
    gated.connection().await;
    gated.connection().await;
    assert_eq!(follower.fixture_forward_pool_counts(gated.addr), (0, 2));
    assert!(gated.accepted.try_recv().is_err());
    watch.send_replace(Some(actual.clone()));
    let mut revision = Vec::new();
    while let Some(result) = batch.join_next().await {
        revision.push(result.unwrap());
    }
    revision.sort_unstable();
    assert_eq!(revision, (3..=12).collect::<Vec<_>>());
    gated.tls.send_replace(true);
    wait_for(LONG, "abandoned dials are returned idle", || async {
        follower.fixture_forward_pool_counts(gated.addr) == (2, 0)
    })
    .await;
    assert!(gated.request.try_recv().is_err());
    assert!(gated.accepted.try_recv().is_err());
    assert_eq!(admin.revision().await.unwrap(), 12);

    // This hook publishes the term inside the dial task after it placed an unused loan in
    // the oneshot. On this current-thread test the checkout has not polled the ready result.
    let race = Trap::start(&identity, leader.clone(), Mode::Commit, false).await;
    let (watch, rx) = watch::channel(Some(selected(&actual, race.addr)));
    let update = watch.clone();
    let replacement = actual.clone();
    follower.fixture_on_dial_handoff(race.addr, move || {
        update.send_replace(Some(replacement));
    });
    assert_eq!(
        commit_revision(
            follower
                .fixture_forward_watch(rx, rollback(), None)
                .await
                .unwrap()
        ),
        13
    );
    assert_eq!(follower.fixture_forward_pool_counts(race.addr), (1, 0));
    assert!(race.request.is_empty());

    // Once even one plaintext byte arrived, the watch must not redirect an unkeyed write.
    let mut partial = Trap::start(&identity, leader.clone(), Mode::OneByte, false).await;
    let (watch, write) = start_forward(&follower, selected(&actual, partial.addr), None);
    assert_eq!(partial.observed().await, None);
    watch.send_replace(Some(actual.clone()));
    partial.close.send_replace(true);
    assert_eq!(
        write.await.unwrap().unwrap_err().code,
        ErrorCode::UnknownOutcome
    );
    assert_eq!(follower.fixture_forward_pool_counts(partial.addr), (0, 0));
    assert_eq!(admin.revision().await.unwrap(), 13);

    // Give the original in-flight response a chance to succeed even after leader changes.
    let mut slow = Trap::start(&identity, leader.clone(), Mode::Commit, false).await;
    let (watch, write) = start_forward(&follower, selected(&actual, slow.addr), None);
    assert_eq!(slow.observed().await, None);
    watch.send_replace(Some(actual.clone()));
    slow.answer.send_replace(true);
    assert_eq!(commit_revision(write.await.unwrap().unwrap()), 14);
    assert_eq!(admin.revision().await.unwrap(), 14);

    // Lose a committed response, then explicitly retry with the same key. The server sees
    // the original key/body and the retained successful answer without another revision.
    let mut lost = Trap::start(&identity, leader.clone(), Mode::Commit, false).await;
    let key = keyed("forward-watch-lost");
    let (watch, first) = start_forward(&follower, selected(&actual, lost.addr), Some(key.clone()));
    assert_eq!(lost.observed().await, Some(key.clone()));
    watch.send_replace(Some(actual.clone()));
    lost.close.send_replace(true);
    assert_eq!(
        first.await.unwrap().unwrap_err().code,
        ErrorCode::UnknownOutcome
    );
    assert_eq!(admin.revision().await.unwrap(), 15);
    assert!(
        matches!(follower.propose(rollback(), Some(key)).await.unwrap().unwrap(), Outcome::Replayed { response } if response["revision"] == 15)
    );
    assert_eq!(admin.revision().await.unwrap(), 15);

    // Keep the watch unchanged and hold TLS throughout the original forwarding budget.
    // The transport remains pending past the shorter leader-selection deadline and then
    // conservatively answers UnknownOutcome, even though no HTTP proposal was delivered.
    let mut held = Trap::start(&identity, leader.clone(), Mode::Commit, true).await;
    let cfg = &cluster.nodes[other].cfg;
    let leader_wait = cfg.propose_timeout.max(cfg.election_timeout_max * 2);
    let transport_wait = cfg.propose_timeout + cfg.election_timeout_max;
    assert!(transport_wait > leader_wait);
    let started = tokio::time::Instant::now();
    let (_watch, write) = start_forward(&follower, selected(&actual, held.addr), None);
    held.connection().await;
    tokio::time::sleep_until(started + leader_wait).await;
    assert!(
        !write.is_finished(),
        "the shorter leader budget cut off checkout"
    );
    let timeout = write.await.unwrap().unwrap_err();
    assert_eq!(timeout.code, ErrorCode::UnknownOutcome);
    assert_eq!(timeout.message, "forwarded proposal timed out");
    assert!(started.elapsed() >= transport_wait);
    assert!(held.request.try_recv().is_err());
    assert_eq!(admin.revision().await.unwrap(), 15);

    // A changed watch after the leader wait expires cancels an unsent checkout, but
    // cannot start a second transport. Neither endpoint may see the unkeyed mutation.
    let mut late = Trap::start(&identity, leader.clone(), Mode::Commit, true).await;
    let mut replacement = Trap::start(&identity, leader.clone(), Mode::Commit, false).await;
    replacement.answer.send_replace(true);
    let started = tokio::time::Instant::now();
    let (observed, write) = start_forward(&follower, selected(&actual, late.addr), None);
    late.connection().await;
    tokio::time::sleep_until(started + leader_wait + (transport_wait - leader_wait) / 2).await;
    assert!(!write.is_finished(), "the transport budget already expired");
    observed.send_replace(Some(LeaderInfo {
        addr: replacement.addr,
        ..actual.clone()
    }));
    let error = write.await.unwrap().unwrap_err();
    assert_eq!(error.code, ErrorCode::Unavailable);
    assert_eq!(error.message, "no leader");
    assert!(late.request.try_recv().is_err());
    assert!(replacement.accepted.try_recv().is_err());
    assert_eq!(admin.revision().await.unwrap(), 15);
    drop((late, replacement));

    // No initial leader means the separate leader-selection budget applies as before.
    let (_watch, leaders) = watch::channel(None);
    assert_eq!(
        follower
            .fixture_forward_watch(leaders, rollback(), None)
            .await
            .unwrap_err()
            .code,
        ErrorCode::Unavailable
    );
    assert_eq!(admin.revision().await.unwrap(), 15);

    println!(
        "forward-watch stale_term=pass not_sent_retry=pass unkeyed_exactly_once=10 returned_unsent_loans=3 stale_bytes=0 partial_send=unknown lost_reply=unknown retained_retry=15 unchanged_checkout_timeout=unknown expired_reselect=unavailable success=14 unknown=3 unavailable=2"
    );
    drop((gated, refused, race, partial, slow, lost, held));
    cluster.shutdown_all().await;
}
