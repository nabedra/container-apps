//! Production Raft / SQLite / HTTPS checks for the cluster webhook protocol.
//!
//! 1.1.0 contract: a webhook URL is `https://`, and a delivery is one POST per event whose body
//! is the event object (not the 1.0.0 array of one). The receivers here are HTTPS servers with a
//! certificate from the CA of `support/v2_connections_webhooks.rs`, generated at test start and
//! trusted by the daemons through `NodeConfig::extra_webhook_roots`.

#[path = "support/v2_connections_webhooks.rs"]
mod cw;
mod support;

use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::http::{HeaderMap, StatusCode};
use hyper_util::rt::TokioIo;
use nabedra_container_apps::{ErrorCode, NodeConfig, events, raft::RaftHandle, types::*, webhooks};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicU16, Ordering},
};
use std::time::{Duration, Instant};
use support::{Cluster, LONG, NodeOpts, Rng, db, wait_for, wait_until};
use tokio::sync::watch;

const READY: &str = event_type::POD_READY;
const COMPLETED: &str = event_type::JOB_COMPLETED;
const CORDONED: &str = event_type::MACHINE_CORDONED;
const FIXTURE: &str = "webhook_protocol_test";
const ORIGINAL_SECRET: &str = "cor110-receiver-original";
const EDITED_SECRET: &str = "cor110-receiver-edited";

#[derive(Clone, Debug)]
struct Receipt {
    case: u64,
    ordinal: u64,
    seq: u64,
    status: u16,
    at: Instant,
    signed_by_original: bool,
    signed_by_edited: bool,
}

type Receipts = Arc<Mutex<Vec<Receipt>>>;

#[derive(Clone)]
struct ReceiverState {
    receipts: Receipts,
    wanted: Arc<Mutex<Option<Hold>>>,
    status: Arc<AtomicU16>,
}

struct Hold {
    case: u64,
    ordinal: u64,
    release: watch::Receiver<bool>,
}

struct Receiver {
    addr: std::net::SocketAddr,
    url: String,
    state: ReceiverState,
    server: tokio::task::JoinHandle<()>,
}

impl Drop for Receiver {
    fn drop(&mut self) {
        self.server.abort();
    }
}

impl Receiver {
    async fn start() -> Self {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let url = format!("https://{addr}/events");
        let state = ReceiverState {
            receipts: Default::default(),
            wanted: Default::default(),
            status: Arc::new(AtomicU16::new(200)),
        };
        let acceptor = cw::trusted_acceptor();
        let served = state.clone();
        let server = tokio::spawn(async move {
            loop {
                let Ok((tcp, _)) = listener.accept().await else {
                    continue;
                };
                let (acceptor, state) = (acceptor.clone(), served.clone());
                tokio::spawn(async move {
                    let Ok(tls) = acceptor.accept(tcp).await else {
                        return;
                    };
                    let service = hyper::service::service_fn(move |request| {
                        let state = state.clone();
                        async move { Ok::<_, std::convert::Infallible>(answer(state, request).await) }
                    });
                    let _ = hyper::server::conn::http1::Builder::new()
                        .serve_connection(TokioIo::new(tls), service)
                        .await;
                });
            }
        });
        Self {
            addr,
            url,
            state,
            server,
        }
    }

    fn set_status(&self, status: u16) {
        self.state.status.store(status, Ordering::Relaxed);
    }

    fn hold(&self, case: u64, ordinal: u64) -> watch::Sender<bool> {
        let (sender, release) = watch::channel(false);
        let replaced = self.state.wanted.lock().unwrap().replace(Hold {
            case,
            ordinal,
            release,
        });
        assert!(replaced.is_none());
        sender
    }

    fn accepted(&self, case: u64) -> Vec<Receipt> {
        self.state
            .receipts
            .lock()
            .unwrap()
            .iter()
            .filter(|r| r.case == case && r.status == 200)
            .cloned()
            .collect()
    }
}

/// A real TCP request waits before any of its bytes reach the old receiver.
async fn defer_request(
    receiver: &Receiver,
) -> (String, watch::Receiver<bool>, watch::Sender<bool>) {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::{TcpListener, TcpStream};
    let proxy = TcpListener::bind("127.0.0.1:0").await.unwrap();
    // The proxy copies bytes, so the TLS handshake runs end to end with the receiver and the
    // first byte held back is the start of the client's handshake.
    let url = format!("https://{}/events", proxy.local_addr().unwrap());
    let (arrived, arrival) = watch::channel(false);
    let (release, mut released) = watch::channel(false);
    let addr = receiver.addr;
    tokio::spawn(async move {
        let (mut client, _) = proxy.accept().await.unwrap();
        let mut first = [0];
        client.read_exact(&mut first).await.unwrap();
        arrived.send_replace(true);
        released.wait_for(|ready| *ready).await.unwrap();
        let mut upstream = TcpStream::connect(addr).await.unwrap();
        upstream.write_all(&first).await.unwrap();
        let _ = tokio::io::copy_bidirectional(&mut client, &mut upstream).await;
    });
    (url, arrival, release)
}

async fn answer(
    state: ReceiverState,
    request: hyper::Request<hyper::body::Incoming>,
) -> hyper::Response<Full<Bytes>> {
    let (parts, body) = request.into_parts();
    assert_eq!(parts.method, hyper::Method::POST);
    assert_eq!(parts.uri.path(), "/events");
    let bytes = body.collect().await.unwrap().to_bytes();
    let status = receive(state, parts.headers, bytes).await;
    hyper::Response::builder()
        .status(status)
        .body(Full::new(Bytes::new()))
        .unwrap()
}

async fn receive(state: ReceiverState, headers: HeaderMap, bytes: Bytes) -> StatusCode {
    let event: Value = serde_json::from_slice(&bytes).unwrap();
    // 1.1.0: one event object per request, not an array.
    assert!(event.is_object(), "body is not one event object: {event}");
    assert_eq!(headers["content-type"], "application/json");
    let event = &event;
    let seq = event["id"].as_u64().unwrap();
    assert_eq!(headers["x-nca-event-id"].to_str().unwrap(), seq.to_string());
    let signature = headers
        .get("x-nca-signature")
        .and_then(|value| value.to_str().ok());
    let timestamp: Option<Millis> = signature
        .and_then(|value| value.strip_prefix("t=")?.split_once(",v1="))
        .and_then(|(time, _)| time.parse().ok());
    let signed_by = |secret: &str| {
        timestamp.is_some_and(|time| {
            signature == Some(webhooks::sign(secret.as_bytes(), time, &bytes).as_str())
        })
    };
    let status = state.status.load(Ordering::Relaxed);
    if event["data"]["fixture"] == FIXTURE {
        let case = event["data"]["case"].as_u64().unwrap();
        let ordinal = event["data"]["ordinal"].as_u64().unwrap();
        let hold = {
            let mut wanted = state.wanted.lock().unwrap();
            if wanted
                .as_ref()
                .is_some_and(|h| h.case == case && h.ordinal == ordinal)
            {
                wanted.take()
            } else {
                None
            }
        };
        state.receipts.lock().unwrap().push(Receipt {
            case,
            ordinal,
            seq,
            status,
            at: Instant::now(),
            signed_by_original: signed_by(ORIGINAL_SECRET),
            signed_by_edited: signed_by(EDITED_SECRET),
        });
        if let Some(mut hold) = hold {
            let _ = hold.release.wait_for(|released| *released).await;
        }
    }
    StatusCode::from_u16(status).unwrap()
}

fn fast_webhook(cfg: &mut NodeConfig) {
    // The daemons trust the test CA that signs the receivers' certificates.
    cw::hooks(cfg);
    cfg.webhook_backoff_min = Duration::from_millis(50);
    cfg.webhook_timeout = Duration::from_secs(8);
    cfg.snapshot_logs_since_last = 5_000;
}

fn retention_config(cfg: &mut NodeConfig) {
    fast_webhook(cfg);
    cfg.event_retention = Duration::from_secs(30);
    cfg.housekeeping_interval = Duration::from_secs(1);
    cfg.webhook_backoff_min = Duration::from_secs(20);
    cfg.webhook_backoff_max = Duration::from_secs(20);
}

async fn start_cluster(test_id: u8, tweak: fn(&mut NodeConfig)) -> Cluster {
    let mut cluster = Cluster::new(test_id).await;
    cluster.tweak = Some(tweak);
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for idx in 1..3 {
        cluster.join(idx).await;
    }
    cluster.wait_voters(3).await;
    let status = cluster
        .admin()
        .await
        .get("/v1/cluster/webhook-protocol")
        .await
        .unwrap();
    assert_eq!(status["active"], true);
    cluster
}

async fn put(cluster: &Cluster, name: &str, receiver: &Receiver, filters: &[&str], create: bool) {
    put_url(cluster, name, &receiver.url, filters, create).await;
}

async fn put_url(cluster: &Cluster, name: &str, url: &str, filters: &[&str], create: bool) {
    let spec = json!({"name": name, "url": url, "events": filters, "scope":"cluster"});
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    if create {
        admin.post("/v1/webhooks", spec).await.unwrap();
    } else {
        admin
            .put(&format!("/v1/webhooks/{name}"), spec)
            .await
            .unwrap();
    }
}

fn handle(cluster: &Cluster, idx: usize) -> RaftHandle {
    cluster.nodes[idx].cluster().raft.as_ref().unwrap().clone()
}

async fn publish(
    raft: &RaftHandle,
    case: u64,
    events: impl IntoIterator<Item = (u64, &'static str)>,
) -> Vec<u64> {
    let commands: Vec<_> = events
        .into_iter()
        .map(|(ordinal, kind)| {
            events::event(
                kind,
                json!({"fixture":FIXTURE,"case":case,"ordinal":ordinal}),
            )
        })
        .collect();
    let mut seqs = Vec::with_capacity(commands.len());
    for chunk in commands.chunks(MAX_BATCH) {
        let result = raft
            .propose(
                Command::Batch {
                    commands: chunk.to_vec(),
                },
                None,
            )
            .await
            .unwrap()
            .unwrap();
        let Outcome::Batch { results } = result else {
            panic!("unexpected batch outcome: {result:?}")
        };
        for result in results {
            match result.unwrap() {
                Outcome::Event { seq } => seqs.push(seq),
                other => panic!("unexpected event outcome {other:?}"),
            }
        }
    }
    seqs
}

fn read_cursor(cluster: &Cluster, node: usize, name: &str) -> Option<u64> {
    db::open(&cluster.nodes[node].cfg.state_db())
        .ok()?
        .query_row(
            "SELECT seq FROM webhook_cursor WHERE webhook = ?1",
            [name],
            |r| r.get::<_, i64>(0),
        )
        .ok()
        .and_then(|seq| u64::try_from(seq).ok())
}

#[cfg(feature = "integration-faults")]
fn has_proposed_completion(cluster: &Cluster, node: usize, term: u64, seq: u64) -> bool {
    use nabedra_container_apps::raft::TypeConfig;
    use openraft::EntryPayload;
    use openraft::type_config::alias::EntryOf;
    let Ok(db) = db::open(&cluster.nodes[node].cfg.raft_db()) else {
        return false;
    };
    let Ok(mut stmt) =
        db.prepare("SELECT entry FROM log WHERE term = ?1 ORDER BY idx DESC LIMIT 300")
    else {
        return false;
    };
    let Ok(entries) = stmt.query_map([term as i64], |r| r.get::<_, Vec<u8>>(0)) else {
        return false;
    };
    entries
        .filter_map(Result::ok)
        .filter_map(|bytes| serde_json::from_slice::<EntryOf<TypeConfig>>(&bytes).ok())
        .any(|entry| {
            matches!(entry.payload, EntryPayload::Normal(Entry {
            command: Command::WebhookProtocol { action: WebhookCommand::Complete { event, .. } }, ..
        }) if event == seq)
        })
}

#[cfg(feature = "integration-faults")]
async fn new_leader(cluster: &Cluster, former: usize) -> (usize, Instant) {
    wait_until(LONG, "surviving voters elect a replacement", || async {
        for node in cluster.nodes.iter().filter(|n| n.idx != former && n.up()) {
            if handle(cluster, node.idx)
                .leader()
                .is_some_and(|leader| leader.is_self && leader.id == node.id())
            {
                return Some((node.idx, Instant::now()));
            }
        }
        None
    })
    .await
}

async fn wait_cursor(cluster: &Cluster, leader: usize, name: &str, expected: u64) {
    wait_for(
        Duration::from_secs(90),
        &format!("{name} resolves through {expected}"),
        || async { read_cursor(cluster, leader, name).is_some_and(|cursor| cursor >= expected) },
    )
    .await
}

#[cfg(feature = "integration-faults")]
fn claim_term(cluster: &Cluster, node: usize, event: u64) -> Option<u64> {
    db::open(&cluster.nodes[node].cfg.state_db())
        .ok()?
        .query_row(
            "SELECT term FROM webhook_claim WHERE webhook = 'recovery' AND event = ?1",
            [event as i64],
            |row| row.get::<_, i64>(0),
        )
        .ok()
        .and_then(|term| u64::try_from(term).ok())
}

#[cfg(feature = "integration-faults")]
fn recovery_config(cfg: &mut NodeConfig) {
    fast_webhook(cfg);
    // The test intentionally pauses a receiver's response until the fault is armed.
    cfg.webhook_timeout = Duration::from_secs(30);
}

#[cfg(feature = "integration-faults")]
async fn run_recovery_cases(seeds: u64) {
    let mut cluster = start_cluster(81, recovery_config).await;
    let receiver = Receiver::start().await;
    put(&cluster, "recovery", &receiver, &[READY], true).await;
    for seed in 0..seeds {
        let ingress = cluster.leader().await;
        let mut rng = Rng::new(seed);
        let held = 50 + rng.below(400);
        let retained = seed % 2 != 0;
        let release = receiver.hold(seed, held);
        let seqs = publish(
            &handle(&cluster, ingress),
            seed,
            (0..500).map(|i| (i, READY)),
        )
        .await;
        let expected = seqs[held as usize];
        let receipt = wait_until(
            LONG,
            "old receiver accepted event before cursor commit",
            || async {
                receiver
                    .accepted(seed)
                    .into_iter()
                    .find(|receipt| receipt.seq == expected)
            },
        )
        .await;
        let (former, term) = wait_until(
            Duration::from_secs(2),
            &format!("seed {seed} still has a leader holding the exact claim for event {expected}"),
            || async {
                cluster.nodes.iter().filter(|n| n.up()).find_map(|node| {
                    let info = handle(&cluster, node.idx).leader()?;
                    (info.is_self && claim_term(&cluster, node.idx, expected) == Some(info.term))
                        .then_some((node.idx, info.term))
                })
            },
        )
        .await;
        assert!(
            receipt.at.elapsed() < cluster.nodes[former].cfg.webhook_timeout,
            "seed {seed} receiver hold expired before the fault was armed"
        );
        assert_eq!(
            receiver
                .accepted(seed)
                .iter()
                .filter(|receipt| receipt.seq == expected)
                .count(),
            1,
            "seed {seed} target was retried before the controlled failure"
        );
        assert!(read_cursor(&cluster, former, "recovery").unwrap() < expected);
        if retained {
            use openraft::EntryPayload;
            use std::sync::atomic::AtomicU64;
            // Do not let a later empty append prove a matching prefix that
            // already includes the held completion. Earlier heartbeats pass.
            let completion_index = AtomicU64::new(u64::MAX);
            handle(&cluster, former).inject_append_reply_loss(move |request| {
                if let Some(entry) = request.entries.iter().find(|entry| {
                    entry.log_id.committed_leader_id().term == term
                        && matches!(&entry.payload,
                            EntryPayload::Normal(Entry {
                                command: Command::WebhookProtocol {
                                    action: WebhookCommand::Complete { position, event, .. },
                                },
                                ..
                            }) if *event == expected && position.term == term && position.webhook == "recovery"
                        )
                }) {
                    completion_index.fetch_min(entry.log_id.index, Ordering::Relaxed);
                    return true;
                }
                let index = completion_index.load(Ordering::Relaxed);
                request.prev_log_id.as_ref().is_some_and(|id| id.index >= index)
                    || request.entries.last().is_some_and(|entry| entry.log_id.index >= index)
            });
            release.send_replace(true);
            wait_for(
                Duration::from_secs(5),
                &format!("seed {seed} term {term} completion for event {expected} becomes durable on a survivor"),
                || async {
                    has_proposed_completion(&cluster, former, term, expected)
                        && (0..3).filter(|idx| *idx != former).any(|idx| {
                            has_proposed_completion(&cluster, idx, term, expected)
                        })
                },
            )
            .await;
            assert!(read_cursor(&cluster, former, "recovery").unwrap() < expected);
        } else {
            assert!(!has_proposed_completion(&cluster, former, term, expected));
        }
        cluster.kill(former).await;
        let (elected, election_seen) = new_leader(&cluster, former).await;
        drop(release);

        let cfg = &cluster.nodes[elected].cfg;
        let replay_bound =
            cfg.propose_timeout.max(cfg.election_timeout_max * 2) + Duration::from_secs(5);
        if !retained {
            wait_for(
                replay_bound,
                "new leader retries unread accepted event",
                || async {
                    receiver
                        .accepted(seed)
                        .iter()
                        .filter(|receipt| receipt.seq == expected)
                        .count()
                        >= 2
                },
            )
            .await;
            let replay = receiver
                .accepted(seed)
                .into_iter()
                .filter(|receipt| receipt.seq == expected)
                .nth(1)
                .unwrap();
            assert!(replay.at.saturating_duration_since(election_seen) <= replay_bound);
        }

        wait_cursor(&cluster, elected, "recovery", seqs[499]).await;
        let mut counts = BTreeMap::<u64, usize>::new();
        for receipt in receiver.accepted(seed) {
            assert_eq!(
                seqs[receipt.ordinal as usize], receipt.seq,
                "seed {seed} changed event ID"
            );
            *counts.entry(receipt.seq).or_default() += 1;
        }
        assert_eq!(
            counts.keys().copied().collect::<Vec<_>>(),
            seqs,
            "seed {seed} lost an event"
        );
        assert_eq!(
            counts[&expected],
            if retained { 1 } else { 2 },
            "seed {seed} unexpected replay"
        );
        // Do not start the next seed until the old voter has caught up.
        cluster.restart(former).await;
        wait_cursor(&cluster, former, "recovery", seqs[499]).await;
        println!(
            "REC-024 seed={seed} leader={former}->{elected} retained={retained} seq={expected} delivered={}",
            counts.len()
        );
    }
    cluster.shutdown_all().await;
}

#[cfg(feature = "integration-faults")]
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn webhook_recovery_real_raft_smoke() {
    run_recovery_cases(2).await;
}

#[cfg(feature = "integration-faults")]
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
#[ignore = "100-seed cluster acceptance run"]
async fn rec024_acceptance_100_seeds() {
    run_recovery_cases(100).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cor110_active_route_filter_and_stale_ack() {
    let mut cluster = start_cluster(82, fast_webhook).await;
    let a = Receiver::start().await;
    let b = Receiver::start().await;
    let leader = cluster.leader().await;
    let raft = handle(&cluster, leader);
    let active = cluster.admin_of(leader);
    let invalid = active
        .post(
            "/v1/webhooks",
            json!({
                "name":"legacy-wildcard","events":["pod.*"],"url":a.url,"scope":"cluster"
            }),
        )
        .await;
    assert!(invalid.is_err(), "active mode accepted a legacy wildcard");

    for seed in 0..20 {
        let name = format!("edit{seed}");
        let mut rng = Rng::new(seed);
        let types = [
            READY,
            COMPLETED,
            CORDONED,
            event_type::MACHINE_JOINED,
            event_type::POD_STARTED,
            event_type::JOB_STARTED,
            event_type::JOB_FAILED,
            event_type::BLUEPRINT_APPLIED,
            event_type::ROUTE_CREATED,
            event_type::MACHINE_READY,
        ];
        put(&cluster, &name, &a, &[READY, COMPLETED], true).await;
        let mut expected = BTreeSet::new();
        let first = (0..200)
            .map(|i| {
                let kind = types[rng.below(types.len() as u64) as usize];
                if [READY, COMPLETED].contains(&kind) {
                    expected.insert(i);
                }
                (i, kind)
            })
            .collect::<Vec<_>>();
        let first = publish(&raft, seed, first).await;
        wait_cursor(&cluster, leader, &name, *first.last().unwrap()).await;
        assert_eq!(
            a.accepted(seed)
                .into_iter()
                .map(|r| r.ordinal)
                .collect::<BTreeSet<_>>(),
            expected
        );

        put(&cluster, &name, &b, &[CORDONED], false).await;
        let second = publish(
            &raft,
            seed,
            (200..300).map(|i| (i, if i % 2 == 0 { CORDONED } else { READY })),
        )
        .await;
        wait_cursor(&cluster, leader, &name, *second.last().unwrap()).await;
        assert_eq!(
            b.accepted(seed)
                .into_iter()
                .map(|r| r.ordinal)
                .collect::<Vec<_>>(),
            (200..300).filter(|i| i % 2 == 0).collect::<Vec<_>>()
        );

        // R2 returns errors for the start of the unread backlog.
        b.set_status(500);
        let backlog = publish(&raft, seed, (300..319).map(|i| (i, CORDONED))).await;
        wait_for(LONG, "R2 attempted backlog before edit", || async {
            b.state
                .receipts
                .lock()
                .unwrap()
                .iter()
                .any(|r| r.case == seed && r.ordinal == 300 && r.status == 500)
        })
        .await;
        put(&cluster, &name, &a, &[CORDONED], false).await;
        b.set_status(200);
        wait_cursor(&cluster, leader, &name, *backlog.last().unwrap()).await;
        assert_eq!(
            a.accepted(seed)
                .into_iter()
                .filter(|r| r.ordinal >= 300)
                .count(),
            19
        );

        // The authorized request has left the worker but has not reached R1.
        // After the edit R1 can still receive it, and R2 must process the same ID.
        let (old_url, mut sent, release_old) = defer_request(&a).await;
        put_url(&cluster, &name, &old_url, &[CORDONED], false).await;
        let last = publish(&raft, seed, [(319, CORDONED)]).await[0];
        tokio::time::timeout(LONG, sent.wait_for(|sent| *sent))
            .await
            .unwrap()
            .unwrap();
        assert!(a.accepted(seed).iter().all(|r| r.seq != last));
        put(&cluster, &name, &b, &[CORDONED], false).await;
        release_old.send_replace(true);
        wait_cursor(&cluster, leader, &name, last).await;
        assert_eq!(a.accepted(seed).iter().filter(|r| r.seq == last).count(), 1);
        assert_eq!(b.accepted(seed).iter().filter(|r| r.seq == last).count(), 1);

        // Keep a request open while deleting and recreating the same name.
        let hold_deleted = b.hold(seed, 320);
        let old = publish(&raft, seed, [(320, CORDONED)]).await[0];
        wait_for(LONG, "old HTTP request was already authorized", || async {
            b.accepted(seed).iter().any(|r| r.seq == old)
        })
        .await;
        cluster
            .admin_of(leader)
            .delete(&format!("/v1/webhooks/{name}"))
            .await
            .unwrap();
        for idx in 0..3 {
            let listed = cluster
                .admin_of(idx)
                .list_all("/v1/webhooks")
                .await
                .unwrap();
            assert!(!listed.iter().any(|r| r["name"] == name));
        }
        // Deleted work still exists in the receiver; the replacement starts
        // at creation high-water, and an empty filter accepts any event type.
        put(&cluster, &name, &a, &[], true).await;
        let new_events = publish(
            &raft,
            seed,
            (321..421).map(|i| (i, if i % 2 == 0 { READY } else { CORDONED })),
        )
        .await;
        hold_deleted.send_replace(true);
        wait_cursor(&cluster, leader, &name, *new_events.last().unwrap()).await;
        assert_eq!(
            a.accepted(seed).iter().filter(|r| r.ordinal > 320).count(),
            100
        );
        assert!(a.accepted(seed).iter().all(|r| r.seq != old));
        assert!(b.accepted(seed).iter().all(|r| r.ordinal <= 320));
        cluster
            .admin_of(leader)
            .delete(&format!("/v1/webhooks/{name}"))
            .await
            .unwrap();
    }
    cluster.shutdown_all().await;
}

fn read_claim(cluster: &Cluster, leader: usize, name: &str) -> (WebhookPosition, u64, u64) {
    db::open(&cluster.nodes[leader].cfg.state_db())
        .unwrap()
        .query_row(
            "SELECT term, revision, cursor, event, token FROM webhook_claim WHERE webhook = ?1",
            [name],
            |row| {
                let unsigned = |idx| {
                    row.get::<_, i64>(idx)
                        .map(|value| u64::try_from(value).unwrap())
                };
                Ok((
                    WebhookPosition {
                        webhook: name.into(),
                        term: unsigned(0)?,
                        revision: unsigned(1)?,
                        cursor: unsigned(2)?,
                    },
                    unsigned(3)?,
                    unsigned(4)?,
                ))
            },
        )
        .expect("committed authorization for the held request")
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cor110_signed_edit_grants() {
    let mut cluster = start_cluster(84, fast_webhook).await;
    let a = Receiver::start().await;
    let b = Receiver::start().await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let raft = handle(&cluster, leader);
    let name = "signed-edit";
    let seed = 0;
    admin
        .set_secret("cor110-original", ORIGINAL_SECRET)
        .await
        .unwrap();
    admin
        .set_secret("cor110-edited", EDITED_SECRET)
        .await
        .unwrap();

    let (old_url, mut authorized, release_wire) = defer_request(&a).await;
    let release_old = a.hold(seed, 0);
    let release_new = b.hold(seed, 0);
    admin
        .post(
            "/v1/webhooks",
            json!({
                "name": name, "url": old_url, "events": [CORDONED], "scope": "cluster",
                "secret": {"secret": "cor110-original"}
            }),
        )
        .await
        .unwrap();
    let seq = publish(&raft, seed, [(0, CORDONED)]).await[0];
    tokio::time::timeout(LONG, authorized.wait_for(|ready| *ready))
        .await
        .unwrap()
        .unwrap();
    let (old, event, old_token) = read_claim(&cluster, leader, name);
    assert_eq!(event, seq);
    assert!(old.cursor < seq && a.accepted(seed).is_empty());

    admin
        .put(
            &format!("/v1/webhooks/{name}"),
            json!({
                "name": name, "url": b.url, "events": [CORDONED], "scope": "cluster",
                "secret": {"secret": "cor110-edited"}
            }),
        )
        .await
        .unwrap();
    assert_eq!(read_cursor(&cluster, leader, name), Some(old.cursor));

    for action in [
        WebhookCommand::Claim {
            position: old.clone(),
            event,
        },
        WebhookCommand::Complete {
            position: old.clone(),
            token: old_token,
            event,
            dead_letter: None,
        },
    ] {
        let error = raft
            .propose(Command::WebhookProtocol { action }, None)
            .await
            .unwrap()
            .unwrap_err();
        assert_eq!(error.code, ErrorCode::Conflict);
        assert_eq!(read_cursor(&cluster, leader, name), Some(old.cursor));
    }

    release_wire.send_replace(true);
    let old_receipt = wait_until(LONG, "old receiver gets the authorized request", || async {
        a.accepted(seed).into_iter().next()
    })
    .await;
    assert_eq!(old_receipt.seq, seq);
    assert!(old_receipt.signed_by_original && !old_receipt.signed_by_edited);
    release_old.send_replace(true);

    let new_receipt = wait_until(LONG, "new receiver gets the replay", || async {
        b.accepted(seed).into_iter().next()
    })
    .await;
    assert_eq!(new_receipt.seq, seq);
    assert!(new_receipt.signed_by_edited && !new_receipt.signed_by_original);
    let (current, replay, current_token) = read_claim(&cluster, leader, name);
    assert_eq!(replay, seq);
    assert_eq!(current.cursor, old.cursor);
    assert!(current.revision > old.revision && current_token > old_token);
    assert_eq!(read_cursor(&cluster, leader, name), Some(old.cursor));

    release_new.send_replace(true);
    wait_cursor(&cluster, leader, name, seq).await;
    println!(
        "COR-110 signed edit: original and edited signatures checked against both keys; old claim and completion rejected; event ID {seq} replayed under the new revision"
    );
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
#[ignore = "90-second retention outage acceptance run"]
async fn res020_acceptance_3_voters_10000_events() {
    let mut cluster = start_cluster(83, retention_config).await;
    let healthy = Receiver::start().await;
    let down = Receiver::start().await;
    down.set_status(503);
    put(&cluster, "healthy", &healthy, &[READY], true).await;
    put(&cluster, "down", &down, &[READY], true).await;
    let leader = cluster.leader().await;
    let base = read_cursor(&cluster, leader, "down").unwrap();
    let raft = handle(&cluster, leader);
    let start = tokio::time::Instant::now();
    let mut seqs = Vec::with_capacity(10_000);
    let mut pace = tokio::time::interval_at(start, Duration::from_millis(60));
    for batch in 0..1000 {
        pace.tick().await;
        seqs.extend(publish(&raft, 0, (batch * 10..(batch + 1) * 10).map(|i| (i, READY))).await);
    }
    assert!(
        start.elapsed() <= Duration::from_secs(60),
        "publication missed 10,000 events in 60 seconds"
    );
    println!("RES-020 published 10000 events in {:?}", start.elapsed());
    tokio::time::sleep_until(start + Duration::from_secs(90)).await;

    for idx in 0..3 {
        let conn = db::open(&cluster.nodes[idx].cfg.state_db()).unwrap();
        let count = conn
            .query_row(
                "SELECT COUNT(*) FROM event WHERE seq BETWEEN ?1 AND ?2 AND type = ?3",
                rusqlite::params![seqs[0] as i64, seqs[9999] as i64, READY],
                |r| r.get::<_, i64>(0),
            )
            .unwrap();
        assert_eq!(count, 10_000, "voter {idx} lost protected events");
        assert_eq!(
            read_cursor(&cluster, idx, "down"),
            Some(base),
            "outage resolved the cursor"
        );
    }
    down.set_status(200);
    let last = seqs[9999];
    let restored = Instant::now();
    let mut last_progress = (base, restored);
    let mut last_report = restored;
    let expected_at = Duration::from_secs(240);
    loop {
        let current = read_cursor(&cluster, leader, "down").unwrap();
        if current >= last {
            break;
        }
        if current > last_progress.0 {
            last_progress = (current, Instant::now());
        }
        if last_report.elapsed() >= Duration::from_secs(15) {
            println!(
                "RES-020 catch-up received={} cursor={current}/{last} elapsed={:?}",
                down.accepted(0).len(),
                restored.elapsed()
            );
            last_report = Instant::now();
        }
        assert!(
            last_progress.1.elapsed() < Duration::from_secs(35),
            "receiver stopped catching up at {current}/{last}"
        );
        assert!(
            restored.elapsed() < expected_at,
            "receiver still catching up at {current}/{last} after {expected_at:?}"
        );
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let catchup = restored.elapsed();
    println!(
        "RES-020 caught up in {catchup:?} after outage {:?}, rate={:.1} events/s",
        restored.duration_since(start.into_std()),
        10_000.0 / catchup.as_secs_f64()
    );
    wait_cursor(&cluster, leader, "healthy", last).await;
    let trimming = Instant::now();
    assert_eq!(
        down.accepted(0)
            .into_iter()
            .map(|r| r.seq)
            .collect::<BTreeSet<_>>(),
        seqs.into_iter().collect()
    );
    let expected_floor = last as i64 + 1;
    wait_for(
        Duration::from_secs(10).saturating_sub(trimming.elapsed()),
        "all voters trim expired quiet tail",
        || async {
            let snapshots = cluster
                .nodes
                .iter()
                .map(|node| {
                    let conn = db::open(&node.cfg.state_db()).ok()?;
                    let snapshot = conn.unchecked_transaction().ok()?;
                    let applied = snapshot
                        .query_row("SELECT log_idx FROM applied", [], |r| r.get::<_, i64>(0))
                        .ok()?;
                    let floor = snapshot
                        .query_row(
                            "SELECT value FROM state_meta WHERE key = 'event_floor'",
                            [],
                            |r| r.get::<_, i64>(0),
                        )
                        .ok()?;
                    let mut events = snapshot
                        .prepare("SELECT seq, type, ts, data FROM event ORDER BY seq")
                        .ok()?;
                    let rows = events
                        .query_map([], |r| {
                            Ok((
                                r.get::<_, i64>(0)?,
                                r.get::<_, String>(1)?,
                                r.get::<_, i64>(2)?,
                                r.get::<_, String>(3)?,
                            ))
                        })
                        .ok()?
                        .collect::<rusqlite::Result<Vec<_>>>()
                        .ok()?;
                    Some((applied, floor, rows))
                })
                .collect::<Option<Vec<_>>>();
            snapshots.is_some_and(|snapshots| {
                snapshots[0].1 >= expected_floor
                    && snapshots[0].2.iter().all(|row| row.2 >= now_ms() - 32_000)
                    && snapshots.iter().all(|snapshot| snapshot == &snapshots[0])
            })
        },
    )
    .await;
    assert!(trimming.elapsed() <= Duration::from_secs(10));
    println!(
        "RES-020 three voter logs match with floor >= {expected_floor} after {:?}",
        trimming.elapsed()
    );
    let stale = cluster
        .admin_of(leader)
        .get(&format!("/v1/events?cursor={}", last - 1))
        .await;
    assert!(stale.is_err(), "trimmed watch cursor returned a silent gap");
    let new = publish(&raft, 1, [(0, READY)]).await[0];
    assert!(new > last, "empty retained log reused an event ID");
    wait_cursor(&cluster, leader, "down", new).await;
    cluster.shutdown_all().await;
}

#[test]
fn legacy_webhook_state_activates_from_a_persisted_cursor() {
    use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("state.db");
    {
        let conn = rusqlite::Connection::open(&path).unwrap();
        conn.execute_batch(include_str!("fixtures/webhook_legacy.sql"))
            .unwrap();
    }
    let store = StateStore::open(&path).unwrap();
    let reader = store.reader();
    assert!(!reader.webhook_protocol_active().unwrap());
    let apply = |idx, term, at, command| {
        let mut outcomes = store
            .apply_raft_entries(&[RaftApplyEntry {
                idx,
                term,
                membership_idx: Some(11),
                entry: Entry {
                    at,
                    command,
                    idempotency: None,
                },
            }])
            .unwrap();
        outcomes.pop().unwrap()
    };
    let protocol = |action| Command::WebhookProtocol { action };
    // A legacy acknowledgement inherited by activation still applies.
    assert_eq!(
        apply(
            42,
            4,
            310,
            Command::AckWebhook {
                webhook: "legacy".into(),
                cursor: 3,
                dead_letter: None,
            }
        ),
        Ok(Outcome::Done)
    );
    assert!(
        apply(
            43,
            5,
            320,
            protocol(WebhookCommand::Activate { membership_idx: 10 })
        )
        .is_err()
    );
    assert!(!reader.webhook_protocol_active().unwrap());
    assert_eq!(
        apply(
            44,
            5,
            330,
            protocol(WebhookCommand::Activate { membership_idx: 11 })
        ),
        Ok(Outcome::Done)
    );
    assert!(reader.webhook_protocol_active().unwrap());
    let cursors = reader.webhook_cursors().unwrap();
    assert_eq!(cursors["legacy"], 3);
    assert_eq!(cursors["missing"], 1);
    let (_, blueprint) = reader.blueprint().unwrap();
    let legacy = blueprint
        .webhooks
        .iter()
        .find(|hook| hook.name == "legacy")
        .unwrap();
    assert!(legacy.events.iter().any(|name| name == "pod.custom"));
    assert!(legacy.events.iter().all(|name| !name.contains('*')));
    assert!(
        blueprint
            .webhooks
            .iter()
            .find(|hook| hook.name == "missing")
            .unwrap()
            .events
            .is_empty()
    );
    assert!(
        apply(
            45,
            5,
            340,
            Command::AckWebhook {
                webhook: "missing".into(),
                cursor: 3,
                dead_letter: None,
            }
        )
        .is_err()
    );
    assert!(apply(46, 5, 350, Command::TrimEvents { before: 4 }).is_err());

    let gone = Command::DeleteResource {
        kind: Kind::Webhook,
        app: None,
        name: "missing".into(),
    };
    apply(47, 5, 360, gone).unwrap();
    // Fresh event 4 precedes older-stamped event 5. A stamped trim cannot
    // remove 5 through the fresh prefix or under an unread cursor.
    apply(48, 5, 600, events::event(READY, json!({}))).unwrap();
    apply(49, 5, 400, events::event(READY, json!({}))).unwrap();
    apply(50, 5, 700, protocol(WebhookCommand::Trim { cutoff: 500 })).unwrap();
    let rows = db::rows(&path, "SELECT seq FROM event ORDER BY seq").unwrap();
    assert_eq!(rows, vec![vec!["4".to_owned()], vec!["5".to_owned()]]);
    apply(
        51,
        5,
        701,
        Command::DeleteResource {
            kind: Kind::Webhook,
            app: None,
            name: "legacy".into(),
        },
    )
    .unwrap();
    apply(52, 5, 702, protocol(WebhookCommand::Trim { cutoff: 500 })).unwrap();
    let rows = db::rows(&path, "SELECT seq FROM event ORDER BY seq").unwrap();
    assert_eq!(rows, vec![vec!["4".to_owned()], vec!["5".to_owned()]]);
    apply(53, 5, 703, protocol(WebhookCommand::Trim { cutoff: 601 })).unwrap();
    assert!(db::rows(&path, "SELECT seq FROM event").unwrap().is_empty());
    assert_eq!(
        apply(54, 5, 704, events::event(COMPLETED, json!({}))),
        Ok(Outcome::Event { seq: 6 })
    );
}
