mod support;

use nabedra_container_apps::{
    Error, ErrorCode, api::http::idempotency_key, raft::TypeConfig, types::*,
};
use openraft::{EntryPayload, type_config::alias::EntryOf};
use rusqlite::{Connection, params};
use std::collections::HashMap;
use support::*;
use tokio::time::Instant;

const SEEDS: u64 = 50;
const ROUNDS: usize = 1_000;
const LANES: u64 = 4;
const APP: &str = "con006";

type Outcome = Result<u64, ErrorCode>;
type Reply = Result<u64, Error>;

fn blueprint(marker: &str, reverse: bool) -> Blueprint {
    let mut primary = app(APP, &[]);
    primary.env.insert("CON006".into(), marker.into());
    let mut apps = vec![primary, app("canonical-order", &[])];
    if reverse {
        apps.reverse();
    }
    Blueprint {
        apps,
        ..Default::default()
    }
}

fn canonical(bp: &Blueprint) -> Blueprint {
    let mut sorted = bp.clone();
    sorted.apps.sort_by(|a, b| a.name.cmp(&b.name));
    sorted
}

#[derive(Clone, Debug)]
struct Call {
    key: String,
    command: Command,
}

impl Call {
    fn apply(key: String, bp: Blueprint, expected_revision: Option<u64>) -> Self {
        Self {
            key,
            command: Command::ApplyBlueprint {
                blueprint: bp,
                expected_revision,
                prune: false,
            },
        }
    }

    fn request(&self) -> (&str, &str, serde_json::Value, Option<u64>) {
        match &self.command {
            Command::ApplyBlueprint {
                blueprint,
                expected_revision,
                prune,
            } => {
                let path = if *prune {
                    "/v1/blueprint?prune=true"
                } else {
                    "/v1/blueprint"
                };
                (
                    "PUT",
                    path,
                    serde_json::to_value(blueprint).unwrap(),
                    *expected_revision,
                )
            }
            Command::Rollback {
                revision,
                expected_revision,
            } => (
                "POST",
                "/v1/blueprint/rollback",
                serde_json::json!({ "revision": revision }),
                *expected_revision,
            ),
            other => panic!("unexpected test command: {other:?}"),
        }
    }

    fn identity(&self) -> IdempotencyKey {
        use axum::http::{HeaderMap, Method};
        let (method, path, body, _) = self.request();
        let mut headers = HeaderMap::new();
        headers.insert("Idempotency-Key", self.key.parse().unwrap());
        idempotency_key(
            &headers,
            &TokenId("local".into()),
            &Method::from_bytes(method.as_bytes()).unwrap(),
            path.split('?').next().unwrap(),
            &serde_json::to_vec(&body).unwrap(),
        )
        .unwrap()
        .unwrap()
    }

    async fn send(&self, admin: &Admin) -> Reply {
        let (method, path, body, expected) = self.request();
        let rev = expected.map(|r| r.to_string());
        let mut headers = vec![("Idempotency-Key", self.key.as_str())];
        if let Some(rev) = &rev {
            headers.push(("If-Match", rev));
        }
        let response = admin.call(method, path, Some(body), &headers).await?;
        revision_of(&response)
    }
}

fn ambiguous(err: &Error) -> bool {
    matches!(err.code, ErrorCode::Unavailable | ErrorCode::UnknownOutcome)
}

#[derive(Debug)]
struct Attempt {
    ingress: usize,
    reply: Reply,
}

#[derive(Debug)]
struct RequestLedger {
    command: Command,
    identity: IdempotencyKey,
    attempts: Vec<Attempt>,
    committed: Vec<(i64, Outcome)>,
}

#[derive(Default)]
struct Oracle {
    history: Vec<Blueprint>,
    retained: HashMap<String, (IdempotencyKey, Outcome)>,
    requests: HashMap<String, Vec<RequestLedger>>,
    latest_log: i64,
    anchor: Vec<u8>,
    confirmed_term: Option<u64>,
    ambiguous_attempts: usize,
    audited_deliveries: usize,
}

impl Oracle {
    fn revision(&self) -> u64 {
        self.history.len() as u64
    }

    fn record_attempt(&mut self, call: &Call, ingress: usize, reply: Reply, context: &str) {
        if let Err(err) = &reply {
            if ambiguous(err) {
                self.ambiguous_attempts += 1;
                eprintln!(
                    "{context}: key={} ingress={ingress} ambiguous={err}",
                    call.key
                );
            }
        }
        let requests = self.requests.entry(call.key.clone()).or_default();
        let slot = requests
            .iter()
            .position(|request| request.command == call.command);
        match slot {
            Some(i) => requests[i].attempts.push(Attempt { ingress, reply }),
            None => requests.push(RequestLedger {
                command: call.command.clone(),
                identity: call.identity(),
                attempts: vec![Attempt { ingress, reply }],
                committed: Vec::new(),
            }),
        }
    }

    fn tracked(&self, call: &Call) -> &RequestLedger {
        self.requests[&call.key]
            .iter()
            .find(|r| r.command == call.command)
            .unwrap()
    }

    fn evaluate(&mut self, entry: &Entry) -> Outcome {
        let key = entry.idempotency.as_ref().unwrap();
        if let Some((original, outcome)) = self.retained.get(&key.key) {
            return if original == key {
                *outcome
            } else {
                Err(ErrorCode::Conflict)
            };
        }
        let current = self.revision();
        let outcome = match &entry.command {
            Command::ApplyBlueprint {
                blueprint,
                expected_revision,
                ..
            } => {
                if expected_revision.is_some_and(|expected| expected != current) {
                    Err(ErrorCode::Conflict)
                } else {
                    if self
                        .history
                        .last()
                        .is_none_or(|latest| canonical(latest) != canonical(blueprint))
                    {
                        self.history.push(blueprint.clone());
                    }
                    Ok(self.revision())
                }
            }
            Command::Rollback {
                revision,
                expected_revision,
            } => {
                if expected_revision.is_some_and(|expected| expected != current) {
                    Err(ErrorCode::Conflict)
                } else {
                    let original = self.history[(*revision - 1) as usize].clone();
                    self.history.push(original);
                    Ok(self.revision())
                }
            }
            other => panic!("unexpected command in test log: {other:?}"),
        };
        self.retained
            .insert(key.key.clone(), (key.clone(), outcome));
        outcome
    }

    fn audit(
        &mut self,
        node: &TestNode,
        log: &Connection,
        state_db: &Connection,
        term: u64,
        calls: &[&Call],
        context: &str,
    ) {
        let state = node
            .cluster()
            .group_state()
            .expect("confirmed leader state");
        let applied: i64 = state
            .applied()
            .try_into()
            .expect("applied index fits SQLite");
        let from = self.latest_log;
        assert!(
            applied >= from,
            "{context}: term {term} regressed applied index {from} -> {applied}"
        );
        let verify_prefix = self.confirmed_term != Some(term);
        if verify_prefix && from > 0 {
            let committed: Vec<u8> = log
                .query_row("SELECT entry FROM log WHERE idx = ?1", [from], |row| {
                    row.get(0)
                })
                .expect("new leader retained the previous committed log boundary");
            assert_eq!(
                committed, self.anchor,
                "{context}: prior committed log anchor changed"
            );
        }
        let old_rev = self.history.len();
        let mut cursor = from;
        let mut command_rows = log
            .prepare_cached("SELECT idx, entry FROM log WHERE idx > ?1 AND idx <= ?2 ORDER BY idx")
            .expect("read Raft log");
        let rows = command_rows
            .query_map(params![from, applied], |row| {
                Ok((row.get::<_, i64>(0)?, row.get::<_, Vec<u8>>(1)?))
            })
            .expect("read committed Raft entries");
        for row in rows {
            let (idx, bytes) = row.expect("decode log row");
            assert_eq!(idx, cursor + 1, "{context}: committed log gap");
            cursor = idx;
            if idx == applied {
                self.anchor.clone_from(&bytes);
            }
            let log_entry: EntryOf<TypeConfig> =
                serde_json::from_slice(&bytes).expect("decode Raft entry");
            let EntryPayload::Normal(entry) = log_entry.payload else {
                continue;
            };
            if !matches!(
                entry.command,
                Command::ApplyBlueprint { .. } | Command::Rollback { .. }
            ) {
                continue;
            }
            let key = entry
                .idempotency
                .as_ref()
                .expect("every fixture write has a key");
            let outcome = self.evaluate(&entry);
            let request = self
                .requests
                .get_mut(&key.key)
                .and_then(|r| r.iter_mut().find(|r| r.command == entry.command))
                .unwrap_or_else(|| {
                    panic!("{context}: unsubmitted blueprint delivery at {idx}: {entry:?}")
                });
            assert_eq!(
                key, &request.identity,
                "{context}: changed request identity at {idx}"
            );
            request.committed.push((idx, outcome));
            self.audited_deliveries += 1;
            assert!(
                request.committed.len() <= request.attempts.len(),
                "{context}: more commits than physical client attempts: {request:?}"
            );
        }
        assert_eq!(cursor, applied, "{context}: missing tail of committed log");
        self.latest_log = applied;
        self.confirmed_term = Some(term);

        let mut stored = state_db
            .prepare_cached("SELECT token, request_hash, response FROM idempotency WHERE key = ?1")
            .expect("read persisted replies");
        for call in calls {
            let tracked = self.tracked(call);
            let definitive: Vec<_> = tracked
                .attempts
                .iter()
                .filter(|attempt| !matches!(&attempt.reply, Err(err) if ambiguous(err)))
                .collect();
            assert!(
                tracked.committed.len() >= definitive.len(),
                "{context}: definitive reply without committed delivery: {tracked:?}"
            );
            for attempt in definitive {
                let actual = attempt.reply.as_ref().copied().map_err(|err| err.code);
                assert!(
                    tracked
                        .committed
                        .iter()
                        .all(|(_, outcome)| outcome == &actual),
                    "{context}: outcome at ingress {} disagrees with committed log: {tracked:?}",
                    attempt.ingress
                );
            }
        }
        let verify_cached = |stored: &mut rusqlite::Statement<'_>,
                             key: &str,
                             identity: &IdempotencyKey,
                             expected: Outcome| {
            let (token, hash, response): (String, Vec<u8>, String) = stored
                .query_row([key], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
                .unwrap_or_else(|err| panic!("{context}: retained key {key} missing: {err}"));
            assert_eq!(token, identity.token.0, "{context}: cached token for {key}");
            assert_eq!(
                hash, identity.request_hash,
                "{context}: cached hash for {key}"
            );
            let response: Response =
                serde_json::from_str(&response).expect("decode persisted outcome");
            let actual = response
                .map(|outcome| match outcome {
                    nabedra_container_apps::types::Outcome::Revision { revision, .. } => revision,
                    other => panic!("{context}: unexpected persisted result {other:?}"),
                })
                .map_err(|err| err.code);
            assert_eq!(
                actual, expected,
                "{context}: cached logical outcome for {key}"
            );
        };
        if verify_prefix {
            for (key, (identity, expected)) in &self.retained {
                verify_cached(&mut stored, key, identity, *expected);
            }
        } else {
            for call in calls {
                if let Some((identity, expected)) = self.retained.get(&call.key) {
                    verify_cached(&mut stored, &call.key, identity, *expected);
                }
            }
        }

        let (revision, live) = state.blueprint().expect("read applied blueprint");
        assert_eq!(
            revision,
            self.revision(),
            "{context}: revision after replaying log"
        );
        assert_eq!(
            canonical(&live),
            canonical(self.history.last().unwrap()),
            "{context}: live resources"
        );
        for i in (if verify_prefix { 0 } else { old_rev })..self.history.len() {
            let committed = state
                .revision(i as u64 + 1)
                .expect("read history")
                .expect("history entry");
            assert_eq!(
                committed.blueprint,
                self.history[i],
                "{context}: exact payload at revision {}",
                i + 1
            );
        }
    }
}

async fn confirmed_leader(cluster: &Cluster) -> (usize, u64) {
    wait_until(
        LONG,
        "current leader confirmed by a quorum read",
        || async {
            for node in cluster.nodes.iter().filter(|node| node.up()) {
                let Some(raft) = node.cluster().raft.as_ref() else {
                    continue;
                };
                let Some(leader) = raft.leader().filter(|leader| leader.is_self) else {
                    continue;
                };
                if raft.read_barrier().await.is_ok() && raft.leader().as_ref() == Some(&leader) {
                    return Some((node.idx, leader.term));
                }
            }
            None
        },
    )
    .await
}

async fn settle(
    cluster: &Cluster,
    admins: &[Admin],
    oracle: &mut Oracle,
    call: &Call,
    mut ingress: usize,
    mut reply: Reply,
    context: &str,
) -> Outcome {
    let deadline = Instant::now() + LONG;
    loop {
        let retry = matches!(&reply, Err(err) if ambiguous(err));
        let outcome = reply.as_ref().copied().map_err(|err| err.code);
        oracle.record_attempt(call, ingress, reply, context);
        if !retry {
            return outcome;
        }
        assert!(
            Instant::now() < deadline,
            "{context}: could not settle {}",
            call.key
        );
        (ingress, _) = confirmed_leader(cluster).await;
        reply = call.send(&admins[ingress]).await;
    }
}

async fn audit_current(
    cluster: &Cluster,
    logs: &mut [Connection],
    states: &mut [Connection],
    oracle: &mut Oracle,
    calls: &[&Call],
    context: &str,
) -> usize {
    let (leader, term) = confirmed_leader(cluster).await;
    oracle.audit(
        &cluster.nodes[leader],
        &logs[leader],
        &states[leader],
        term,
        calls,
        context,
    );
    leader
}

async fn lane(lane: u64) {
    let mut cluster = Cluster::new(31 + lane as u8).await;
    // Audit every physical entry even when a new leader takes over. Keep the
    // raw log available throughout this test; snapshots are covered separately.
    cluster.tweak = Some(|config| config.snapshot_logs_since_last = 1_000_000);
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    assert_eq!(cluster.wait_voters(3).await.len(), 3);
    let admins: Vec<_> = (0..3).map(|i| cluster.admin_of(i)).collect();
    let mut logs: Vec<_> = cluster
        .nodes
        .iter()
        .map(|node| db::open(&node.cfg.raft_db()).expect("open voter log"))
        .collect();
    let mut states: Vec<_> = cluster
        .nodes
        .iter()
        .map(|node| db::open(&node.cfg.state_db()).expect("open voter state"))
        .collect();
    let (initial, _) = confirmed_leader(&cluster).await;
    let mut oracle = Oracle::default();
    let start = Call::apply(
        format!("con006-lane-{lane}-start"),
        blueprint("start", false),
        None,
    );
    let initial_reply = start.send(&admins[initial]).await;
    let revision = settle(
        &cluster,
        &admins,
        &mut oracle,
        &start,
        initial,
        initial_reply,
        "initial revision",
    )
    .await;
    assert_eq!(revision, Ok(1));
    audit_current(
        &cluster,
        &mut logs,
        &mut states,
        &mut oracle,
        &[&start],
        "initial revision",
    )
    .await;

    for seed in (lane..SEEDS).step_by(LANES as usize) {
        let mut rng = Rng::new(seed);
        let mut counts = [0; 10];
        let start_ambiguous = oracle.ambiguous_attempts;
        let start_deliveries = oracle.audited_deliveries;
        for round in 0..ROUNDS {
            let variant = round % 5;
            let rollback = round >= ROUNDS / 2;
            let context =
                format!("CON-006 seed={seed} round={round} variant={variant} rollback={rollback}");
            let key = format!("con006-{seed}-{round}");
            let current = oracle.revision();
            let guard = (variant != 4).then_some(current);
            let same = || {
                let mut bp = oracle.history.last().unwrap().clone();
                bp.apps.reverse();
                bp
            };
            let first_bp = if matches!(variant, 1..=3) {
                same()
            } else {
                blueprint(&key, rng.next_u64() & 1 == 0)
            };
            let first = Call::apply(format!("{key}-a"), first_bp, guard);
            let second_key = format!("{key}-b");
            let second = if rollback {
                let target = if matches!(variant, 1..=3) { current } else { 1 };
                Call {
                    key: second_key,
                    command: Command::Rollback {
                        revision: target,
                        expected_revision: guard,
                    },
                }
            } else {
                let bp = if variant == 1 {
                    same()
                } else {
                    blueprint(&second_key, rng.next_u64() & 1 == 0)
                };
                Call::apply(second_key, bp, guard)
            };
            let a = rng.below(3) as usize;
            let b = (a + 1 + rng.below(2) as usize) % 3;
            let (left, right) = match variant {
                2 | 3 => {
                    let ((before, ingress), (after, other)) = if variant == 2 {
                        ((&first, a), (&second, b))
                    } else {
                        ((&second, b), (&first, a))
                    };
                    let result = before.send(&admins[ingress]).await;
                    let early = settle(
                        &cluster,
                        &admins,
                        &mut oracle,
                        before,
                        ingress,
                        result,
                        &context,
                    )
                    .await;
                    let result = after.send(&admins[other]).await;
                    let late = settle(
                        &cluster,
                        &admins,
                        &mut oracle,
                        after,
                        other,
                        result,
                        &context,
                    )
                    .await;
                    if variant == 2 {
                        (early, late)
                    } else {
                        (late, early)
                    }
                }
                _ => {
                    let (left, right) = if rng.chance(0.5) {
                        tokio::join!(first.send(&admins[a]), second.send(&admins[b]))
                    } else {
                        let (right, left) =
                            tokio::join!(second.send(&admins[b]), first.send(&admins[a]));
                        (left, right)
                    };
                    let left =
                        settle(&cluster, &admins, &mut oracle, &first, a, left, &context).await;
                    let right =
                        settle(&cluster, &admins, &mut oracle, &second, b, right, &context).await;
                    (left, right)
                }
            };
            audit_current(
                &cluster,
                &mut logs,
                &mut states,
                &mut oracle,
                &[&first, &second],
                &context,
            )
            .await;
            let delta = oracle.revision() - current;
            match variant {
                0 => {
                    assert_eq!(delta, 1, "{context}: both competitors changed content");
                    assert_ne!(
                        left.is_ok(),
                        right.is_ok(),
                        "{context}: changing race needs one winner"
                    );
                }
                1 if !rollback => assert_eq!(
                    (left, right, delta),
                    (Ok(current), Ok(current), 0),
                    "{context}"
                ),
                1 if left.is_ok() => assert_eq!(
                    (left, right, delta),
                    (Ok(current), Ok(current + 1), 1),
                    "{context}"
                ),
                1 => assert_eq!(
                    (left, right, delta),
                    (Err(ErrorCode::Conflict), Ok(current + 1), 1),
                    "{context}"
                ),
                2 => assert_eq!(
                    (left, right, delta),
                    (Ok(current), Ok(current + 1), 1),
                    "{context}"
                ),
                3 => assert_eq!(
                    (left, right, delta),
                    (Err(ErrorCode::Conflict), Ok(current + 1), 1),
                    "{context}"
                ),
                4 => {
                    assert!(
                        left.is_ok() && right.is_ok(),
                        "{context}: unconditional requests"
                    );
                    assert_eq!(
                        delta, 2,
                        "{context}: both unconditional requests must append"
                    );
                }
                _ => unreachable!(),
            }
            counts[variant + usize::from(rollback) * 5] += 1;
        }
        assert_eq!(counts, [100; 10], "seed {seed}: incomplete schedule");

        // Commit a changing request, then lose its successful reply at the
        // client boundary. Its identical retry must survive a real transfer.
        let key = format!("con006-{seed}-transfer");
        let expected = oracle.revision();
        let original = Call::apply(key.clone(), blueprint(&key, false), Some(expected));
        let (old, _) = confirmed_leader(&cluster).await;
        let reply = original.send(&admins[old]).await;
        assert_eq!(
            reply,
            Ok(expected + 1),
            "seed {seed}: first delivery did not commit"
        );
        oracle.record_attempt(
            &original,
            old,
            Err(Error::unknown_outcome(format!("fixture dropped {reply:?}"))),
            "lost response",
        );
        let old = audit_current(
            &cluster,
            &mut logs,
            &mut states,
            &mut oracle,
            &[&original],
            "lost response",
        )
        .await;
        assert_eq!(oracle.tracked(&original).committed.len(), 1);
        cluster.kill(old).await;

        // A fresh stale request first reaches the stopped node. Keep that
        // attempt, prove it is absent from the committed log, and retry it
        // through a current voter. This is the hosted failure's other case.
        let stale = Call::apply(
            format!("con006-{seed}-stale-at-election"),
            blueprint("stale-at-election", false),
            Some(expected),
        );
        let unavailable = stale.send(&admins[old]).await;
        assert_eq!(
            unavailable.as_ref().err().map(|err| err.code),
            Some(ErrorCode::Unavailable)
        );
        oracle.record_attempt(&stale, old, unavailable, "unavailable before proposal");
        let leader = audit_current(
            &cluster,
            &mut logs,
            &mut states,
            &mut oracle,
            &[&original, &stale],
            "confirmed new leader",
        )
        .await;
        assert_ne!(leader, old, "seed {seed}: no leader transfer");
        assert!(
            oracle.tracked(&stale).committed.is_empty(),
            "unavailable attempt was not absent"
        );

        let retry_node = (0..3).find(|&i| i != old && i != leader).unwrap();
        let result = original.send(&admins[retry_node]).await;
        let recovered = settle(
            &cluster,
            &admins,
            &mut oracle,
            &original,
            retry_node,
            result,
            "replay on new term",
        )
        .await;
        assert_eq!(
            recovered,
            Ok(expected + 1),
            "seed {seed}: stale compare masked retained result"
        );
        let result = stale.send(&admins[retry_node]).await;
        let rejected = settle(
            &cluster,
            &admins,
            &mut oracle,
            &stale,
            retry_node,
            result,
            "retry stale request",
        )
        .await;
        assert_eq!(
            rejected,
            Err(ErrorCode::Conflict),
            "seed {seed}: stale request did not conflict after transfer"
        );

        let reused = Call::apply(
            key,
            blueprint("different-request", false),
            Some(expected + 1),
        );
        let result = reused.send(&admins[retry_node]).await;
        let collision = settle(
            &cluster,
            &admins,
            &mut oracle,
            &reused,
            retry_node,
            result,
            "mismatched request hash",
        )
        .await;
        assert_eq!(
            collision,
            Err(ErrorCode::Conflict),
            "seed {seed}: reused key accepted a different request"
        );
        audit_current(
            &cluster,
            &mut logs,
            &mut states,
            &mut oracle,
            &[&original, &stale, &reused],
            "settled after transfer",
        )
        .await;
        assert_eq!(
            oracle.revision(),
            expected + 1,
            "seed {seed}: replay or stale request grew history"
        );
        cluster.start(old).await;
        let expected = oracle.revision();
        for admin in &admins {
            wait_for(LONG, "voter caught up after leader transfer", || async {
                admin.revision().await.ok() == Some(expected)
            })
            .await;
        }
        assert_eq!(cluster.voters().await.len(), 3);
        eprintln!(
            "CON-006 PASS seed={seed} apply_apply=500 apply_rollback=500 term_transfer=1 replay=1 hash_conflict=1 absent_attempt=1 stale_after_transfer=1 ambiguous={} deliveries={} history_end={expected}",
            oracle.ambiguous_attempts - start_ambiguous,
            oracle.audited_deliveries - start_deliveries,
        );
    }
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn con006_seeded_compare_and_set() {
    let mut lanes = tokio::task::JoinSet::new();
    for index in 0..LANES {
        lanes.spawn(lane(index));
    }
    while let Some(result) = lanes.join_next().await {
        result.expect("a CON-006 seed lane failed");
    }
}

fn reconciliation_state(bp: &Blueprint) -> (u32, Vec<&str>) {
    let app = bp.apps.iter().find(|app| app.name == APP).unwrap();
    let mut volumes: Vec<_> = app
        .volumes
        .iter()
        .map(|volume| volume.name.as_str())
        .collect();
    volumes.sort_unstable();
    (app.pods[0].replicas, volumes)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn con006_retention_and_same_revision_reconciliation() {
    let mut cluster = Cluster::new(35).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let other = cluster.admin_of((leader + 1) % 3);

    let desired = Blueprint {
        apps: vec![
            app(APP, &[("worker", "busybox:stable", 0, 0.1, "16Mi")]),
            app("canonical-order", &[]),
        ],
        ..Default::default()
    };
    let mut bootstrap = desired.clone();
    bootstrap.apps[0].volumes = vec![
        Volume {
            name: "retained".into(),
            retain: true,
            ..Default::default()
        },
        Volume {
            name: "discard".into(),
            retain: false,
            ..Default::default()
        },
    ];
    let rev1 = admin
        .apply(&bootstrap, Some(0), Some("con006-fixture-seed"))
        .await
        .unwrap();
    let rev2 = other.apply(&desired, Some(rev1), None).await.unwrap();
    assert_eq!((rev1, rev2), (1, 2));
    assert_eq!(
        reconciliation_state(&admin.blueprint().await.unwrap()),
        (0, vec!["discard", "retained"])
    );

    let mut equal = desired.clone();
    equal.apps.reverse();
    let key = "con006-fixture-reconcile";
    admin.scale(APP, "worker", 2).await.unwrap();
    assert_eq!(
        reconciliation_state(&admin.blueprint().await.unwrap()),
        (2, vec!["discard", "retained"])
    );
    assert_eq!(
        other
            .apply_prune(&equal, Some(rev2), Some(key), true)
            .await
            .unwrap(),
        rev2
    );
    assert_eq!(
        reconciliation_state(&admin.blueprint().await.unwrap()),
        (0, vec!["retained"])
    );

    admin.scale(APP, "worker", 2).await.unwrap();
    assert_eq!(
        other
            .apply_prune(&equal, Some(rev2), Some(key), true)
            .await
            .unwrap(),
        rev2
    );
    assert_eq!(
        reconciliation_state(&admin.blueprint().await.unwrap()),
        (2, vec!["retained"])
    );

    // The test drives the normal replicated housekeeping command with an explicit logical
    // timestamp more than 24h ahead. There is no database edit or wall-clock change.
    let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
    let term = raft.leader().unwrap().term;
    assert!(matches!(
        raft.propose_as_leader(
            term,
            Entry {
                at: now_ms() + 86_400_001,
                idempotency: None,
                command: Command::ExpireIdempotency,
            }
        )
        .await
        .unwrap()
        .unwrap(),
        nabedra_container_apps::types::Outcome::Done
    ));

    let expired_stale = other
        .apply(&bootstrap, Some(0), Some("con006-fixture-seed"))
        .await;
    assert_eq!(code(&expired_stale), Some(ErrorCode::Conflict));
    assert_eq!(
        other
            .apply_prune(&equal, Some(rev2), Some(key), true)
            .await
            .unwrap(),
        rev2
    );
    assert_eq!(
        reconciliation_state(&admin.blueprint().await.unwrap()),
        (0, vec!["retained"])
    );
    let history = admin.history().await.unwrap();
    assert_eq!(history.len(), 2);
    assert_eq!(
        serde_json::from_value::<Blueprint>(history[0]["blueprint"].clone()).unwrap(),
        bootstrap
    );
    assert_eq!(
        serde_json::from_value::<Blueprint>(history[1]["blueprint"].clone()).unwrap(),
        desired
    );
    eprintln!(
        "CON-006 PASS canonical-order=1 prune=1 retained-volume=1 reset-scale=1 retained-replay=1 expire=1 stale-after-expiry=1"
    );
    cluster.shutdown_all().await;
}
