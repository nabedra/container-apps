mod support;

use nabedra_container_apps::{ErrorCode, raft::TypeConfig, types::*};
use openraft::{EntryPayload, type_config::alias::EntryOf};
use rusqlite::{Connection, params};
use std::collections::{BTreeMap, HashMap};
use support::*;

const SEEDS: u64 = 50;
const ROUNDS: usize = 1_000;
const LANES: u64 = 4;
const APP: &str = "con006";

type Outcome = Result<u64, ErrorCode>;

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

    async fn send(&self, admin: &Admin) -> Outcome {
        let response = match &self.command {
            Command::ApplyBlueprint {
                blueprint,
                expected_revision,
                prune,
            } => {
                admin
                    .apply_prune(blueprint, *expected_revision, Some(&self.key), *prune)
                    .await
            }
            Command::Rollback {
                revision,
                expected_revision,
            } => {
                let rev = expected_revision.map(|r| r.to_string());
                let mut headers = vec![("Idempotency-Key", self.key.as_str())];
                if let Some(rev) = &rev {
                    headers.push(("If-Match", rev));
                }
                admin
                    .call(
                        "POST",
                        "/v1/blueprint/rollback",
                        Some(serde_json::json!({ "revision": revision })),
                        &headers,
                    )
                    .await
                    .and_then(|v| revision_of(&v))
            }
            other => panic!("unexpected test command: {other:?}"),
        };
        response.map_err(|e| e.code)
    }
}

#[derive(Default)]
struct Oracle {
    history: Vec<Blueprint>,
    retained: HashMap<String, (IdempotencyKey, Outcome)>,
    latest_log: i64,
}

impl Oracle {
    fn revision(&self) -> u64 {
        self.history.len() as u64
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
        calls: &[(&Call, Outcome)],
        context: &str,
    ) {
        let state = node.cluster().group_state().expect("voter state");
        let applied: i64 = state
            .applied()
            .try_into()
            .expect("applied index fits SQLite");
        let from = self.latest_log;
        let old_rev = self.history.len();
        let mut pending: BTreeMap<_, _> = calls
            .iter()
            .map(|(call, out)| (&call.key, (&call.command, *out)))
            .collect();
        assert_eq!(
            pending.len(),
            calls.len(),
            "{context}: duplicate delivery expected separately"
        );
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
            let log_entry: EntryOf<TypeConfig> =
                serde_json::from_slice(&bytes).expect("decode Raft entry");
            let EntryPayload::Normal(entry) = log_entry.payload else {
                continue;
            };
            let Some(key) = &entry.idempotency else {
                continue;
            };
            if !key.key.starts_with("con006-") {
                continue;
            }
            let (sent, received) = pending.remove(&key.key).unwrap_or_else(|| {
                panic!(
                    "{context}: unaccounted blueprint delivery {} at {idx}",
                    key.key
                )
            });
            assert_eq!(
                sent, &entry.command,
                "{context}: request changed before commit at {idx}"
            );
            assert_eq!(
                received,
                self.evaluate(&entry),
                "{context}: wrong response for {} at {idx}",
                key.key
            );
        }
        assert!(
            pending.is_empty(),
            "{context}: missing committed commands: {pending:?} after {from}, applied through {applied}"
        );
        self.latest_log = applied;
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
        for i in old_rev..self.history.len() {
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

async fn ordered_pair(
    first: &Call,
    on_first: &Admin,
    second: &Call,
    on_second: &Admin,
) -> (Outcome, Outcome) {
    (first.send(on_first).await, second.send(on_second).await)
}

async fn lane(lane: u64) {
    let mut cluster = Cluster::new(31 + lane as u8).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    assert_eq!(cluster.wait_voters(3).await.len(), 3);
    let admins: Vec<_> = (0..3).map(|i| cluster.admin_of(i)).collect();
    let logs: Vec<_> = cluster
        .nodes
        .iter()
        .map(|node| db::open(&node.cfg.raft_db()).expect("open voter log"))
        .collect();
    let mut leader = cluster.leader().await;
    let mut oracle = Oracle::default();
    let start = Call::apply(
        format!("con006-lane-{lane}-start"),
        blueprint("start", false),
        None,
    );
    let result = start.send(&admins[leader]).await;
    oracle.audit(
        &cluster.nodes[leader],
        &logs[leader],
        &[(&start, result)],
        "initial revision",
    );

    for seed in (lane..SEEDS).step_by(LANES as usize) {
        let mut rng = Rng::new(seed);
        let mut counts = [0; 10];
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
                2 => ordered_pair(&first, &admins[a], &second, &admins[b]).await,
                3 => {
                    let (right, left) = ordered_pair(&second, &admins[b], &first, &admins[a]).await;
                    (left, right)
                }
                _ if rng.chance(0.5) => {
                    tokio::join!(first.send(&admins[a]), second.send(&admins[b]))
                }
                _ => {
                    let (right, left) =
                        tokio::join!(second.send(&admins[b]), first.send(&admins[a]));
                    (left, right)
                }
            };
            oracle.audit(
                &cluster.nodes[leader],
                &logs[leader],
                &[(&first, left), (&second, right)],
                &context,
            );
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

        // Deliberately discard the first response at the client boundary. The harness
        // inspects the commit, stops its leader, then retries the same key in the new term.
        let key = format!("con006-{seed}-transfer");
        let expected = oracle.revision();
        let original = Call::apply(key.clone(), blueprint(&key, false), Some(expected));
        let discarded = original.send(&admins[leader]).await;
        assert_eq!(
            discarded,
            Ok(expected + 1),
            "seed {seed}: first delivery did not commit"
        );
        oracle.audit(
            &cluster.nodes[leader],
            &logs[leader],
            &[(&original, discarded)],
            "lost response",
        );
        let old = leader;
        cluster.kill(old).await;
        leader = cluster.leader().await;
        assert_ne!(leader, old, "seed {seed}: no leader transfer");
        let retry_node = (0..3).find(|&i| i != old && i != leader).unwrap();
        let recovered = original.send(&admins[retry_node]).await;
        assert_eq!(
            recovered,
            Ok(expected + 1),
            "seed {seed}: stale compare masked retained result"
        );
        oracle.audit(
            &cluster.nodes[leader],
            &logs[leader],
            &[(&original, recovered)],
            "replay on new term",
        );
        let reused = Call::apply(
            key,
            blueprint("different-request", false),
            Some(expected + 1),
        );
        let collision = reused.send(&admins[retry_node]).await;
        assert_eq!(
            collision,
            Err(ErrorCode::Conflict),
            "seed {seed}: reused key accepted a different request"
        );
        oracle.audit(
            &cluster.nodes[leader],
            &logs[leader],
            &[(&reused, collision)],
            "mismatched request hash",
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
            "CON-006 PASS seed={seed} apply_apply=500 apply_rollback=500 term_transfer=1 replay=1 hash_conflict=1 history_end={expected}"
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
