//! Live Raft failover and duplicate proposal tests for VRUN-002 and VRUN-003.
//! Run with the controlled clock runner in docs/testing/1.2.0/daemon/helpers/jobs/VRUN-002.

mod support;

use chrono::{TimeZone, Utc};
use nabedra_container_apps::{
    ErrorCode,
    cluster::{InitOptions, init},
    events::envelope,
    jobs::cron_pass,
    raft::{LeaderInfo, RaftHandle, TypeConfig},
    state::StateReader,
    types::{Command, Entry, Event, JobRunId, JobRunState, Millis, Outcome, now_ms},
};
use openraft::{EntryPayload, type_config::alias::EntryOf};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::time::Duration;
use support::{Cluster, LONG, NodeOpts, Op, Rng, db, wait_until};

const MINUTE: Millis = 60_000;
const CALENDAR: &str = "failover-calendar";
const INTERVAL: &str = "failover-interval";
const EVENT_JOB: &str = "failover-event";
const EVENT_IMAGE: &str = "fixture/event-failover:1";

fn origin() -> Millis {
    Utc.with_ymd_and_hms(2026, 12, 12, 10, 0, 0)
        .unwrap()
        .timestamp_millis()
}

fn trace(case: &str, data: Value) {
    println!(
        "{}",
        json!({"case": case, "clock_ms": now_ms(), "data": data})
    );
}

#[cfg(target_os = "linux")]
fn clock(at: Millis) {
    // This symbol only exists in the clock shim preloaded into the test executable.
    unsafe {
        let address = libc::dlsym(libc::RTLD_DEFAULT, c"nca_fixture_set_time_ms".as_ptr());
        assert!(!address.is_null(), "run via the controlled clock runner");
        let set: unsafe extern "C" fn(Millis) = std::mem::transmute(address);
        set(at);
    }
    assert_eq!(now_ms(), at);
}

#[cfg(not(target_os = "linux"))]
fn clock(_: Millis) {
    panic!("run the controlled clock fixture on Linux");
}

struct Fixture(Cluster);

impl Fixture {
    async fn start(id: u8) -> Self {
        let mut cluster = Cluster::new(id).await;
        // The cron task runs immediately on promotion. A long subsequent interval
        // lets the harness hold the old leader's evaluation before any proposal.
        cluster.tweak = Some(|cfg| {
            cfg.cron_interval = Duration::from_secs(3_600);
            cfg.snapshot_logs_since_last = 20_000;
            cfg.event_retention = Duration::from_secs(30 * 24 * 3_600);
        });
        for _ in 0..3 {
            cluster.add_node(NodeOpts::default()).await;
        }
        cluster.start(0).await;
        let init_opts = InitOptions {
            name: format!("run-failover-{id}"),
            advertise: cluster.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve: Default::default(),
        };
        let initialised = init(cluster.nodes[0].node.as_ref().unwrap(), init_opts)
            .await
            .unwrap();
        cluster.nodes[0].machine = Some(initialised.machine);
        cluster.admin_token = Some(initialised.api_key.clone());
        cluster.init_result = Some(initialised);
        cluster.kill(0).await;
        cluster.start(0).await;
        let mut fixture = Self(cluster);
        fixture.wait_local(0).await;
        for node in 1..3 {
            let admin = fixture.0.admin_of(0);
            let invite = admin
                .post("/v3/machines:invite", json!({"role": "controller"}))
                .await
                .unwrap();
            admin
                .post(
                    &format!("/v3/tokens/{}:confirm", invite["id"].as_str().unwrap()),
                    json!({}),
                )
                .await
                .unwrap();
            fixture
                .0
                .try_join(node, 0, invite["value"].as_str().unwrap())
                .await
                .unwrap();
            fixture.0.kill(node).await;
            fixture.0.start(node).await;
            fixture.wait_local(node).await;
        }
        fixture.quorum().await;
        fixture
    }

    fn raft(&self, node: usize) -> &RaftHandle {
        self.0.nodes[node].cluster().raft.as_ref().unwrap()
    }

    fn state(&self, node: usize) -> &StateReader {
        self.0.nodes[node].cluster().group_state().unwrap()
    }

    fn db(&self, node: usize) -> Connection {
        db::open(&self.0.nodes[node].cfg.state_db()).unwrap()
    }

    async fn wait_local(&self, node: usize) {
        wait_until(LONG, "enrolled voter discovers leader", || async {
            let status = self.0.admin_of(node).get("/v3/local/status").await.ok()?;
            (status["initialised"] == true && !status["leader"].is_null()).then_some(())
        })
        .await;
    }

    async fn quorum(&self) -> (usize, LeaderInfo) {
        wait_until(
            LONG,
            "all three voters agree on the leader and term",
            || async {
                let leader = self.raft(0).leader()?;
                let index = self.0.idx_of(leader.id)?;
                (0..3)
                    .all(|node| {
                        self.raft(node).membership().voters.len() == 3
                            && self.raft(node).leader().is_some_and(|view| {
                                view.id == leader.id && view.term == leader.term
                            })
                    })
                    .then(|| (index, self.raft(index).leader().unwrap()))
            },
        )
        .await
    }

    async fn successor(&self, old: usize, term: u64) -> (usize, LeaderInfo) {
        wait_until(
            LONG,
            "surviving voters elect a leader in a newer term",
            || async {
                (0..3).filter(|&node| node != old).find_map(|node| {
                    let raft = self.raft(node);
                    let view = raft.leader()?;
                    (view.is_self && view.term > term && raft.membership().voters.len() == 3)
                        .then_some((node, view))
                })
            },
        )
        .await
    }

    async fn replicated(&self, last: u64) {
        wait_until(
            LONG,
            "all three voters apply the checked proposal index",
            || async {
                (0..3)
                    .all(|node| self.state(node).applied() >= last)
                    .then_some(())
            },
        )
        .await;
    }

    async fn deploy(&self, node: usize, resources: Vec<Value>) {
        self.0
            .admin_of(node)
            .post("/v3/deploy", json!({"resources": resources}))
            .await
            .unwrap();
    }

    async fn propose(&self, leader: usize, term: u64, entry: Entry, expected: Outcome) {
        let outcome = self
            .raft(leader)
            .propose_as_leader(term, entry.clone())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(outcome, expected, "term {term}, proposal {entry:?}");
    }

    fn commits(&self, node: usize, after: u64, select: impl Fn(&Command) -> bool) -> Vec<Commit> {
        let db = db::open(&self.0.nodes[node].cfg.raft_db()).unwrap();
        let mut statement = db
            .prepare("SELECT idx,term,entry FROM log WHERE idx>?1 AND idx<=?2 ORDER BY idx")
            .unwrap();
        let rows = statement
            .query_map(
                [
                    i64::try_from(after).unwrap(),
                    i64::try_from(self.state(node).applied()).unwrap(),
                ],
                |row| {
                    Ok((
                        u64::try_from(row.get::<_, i64>(0)?).unwrap(),
                        u64::try_from(row.get::<_, i64>(1)?).unwrap(),
                        row.get::<_, Vec<u8>>(2)?,
                    ))
                },
            )
            .unwrap();
        let mut commits = Vec::new();
        for row in rows {
            let (index, term, bytes) = row.unwrap();
            let logged: EntryOf<TypeConfig> = serde_json::from_slice(&bytes).unwrap();
            let EntryPayload::Normal(entry) = logged.payload else {
                continue;
            };
            let commands = match &entry.command {
                Command::Batch { commands } => commands.as_slice(),
                command => std::slice::from_ref(command),
            };
            commits.extend(
                commands
                    .iter()
                    .filter(|command| select(command))
                    .map(|command| Commit {
                        index,
                        term,
                        entry: Entry {
                            at: entry.at,
                            idempotency: entry.idempotency.clone(),
                            command: command.clone(),
                        },
                    }),
            );
        }
        commits
    }
}

#[derive(Debug, serde::Serialize)]
struct Commit {
    index: u64,
    term: u64,
    entry: Entry,
}

fn entry(command: Command) -> Entry {
    Entry {
        at: now_ms(),
        idempotency: None,
        command,
    }
}

fn schedule(job: &str, format: &str) -> Value {
    json!({"kind": "job", "spec": {
        "id": job, "image": "fixture/schedule-failover:1", "schedule": format,
        "overlap": "allow", "reserved_cpu": 0.1, "reserved_memory": 16 * 1024 * 1024,
        "requires": {"failover": "closed"},
    }})
}

fn occurrence(command: &Command, job: &str, due: Millis) -> bool {
    matches!(command, Command::RecordCronOccurrence { cron, scheduled_at, .. }
        if cron.strip_prefix("_crons/") == Some(job) && *scheduled_at == due)
}

fn decision(db: &Connection, job: &str, due: Millis) -> Option<String> {
    let key = format!("_crons/{job}");
    let mut statement = db
        .prepare("SELECT job_run FROM cron_occurrence WHERE cron=?1 AND scheduled_at=?2")
        .unwrap();
    let decisions = statement
        .query_map((&key, due), |row| row.get::<_, String>(0))
        .unwrap()
        .collect::<rusqlite::Result<Vec<_>>>()
        .unwrap();
    assert!(
        decisions.len() <= 1,
        "{job} at {due} has duplicate decisions"
    );
    let mut statement = db
        .prepare("SELECT id FROM run WHERE cron=?1 AND scheduled_at=?2 ORDER BY id")
        .unwrap();
    let runs = statement
        .query_map((&key, due), |row| row.get::<_, String>(0))
        .unwrap()
        .collect::<rusqlite::Result<Vec<_>>>()
        .unwrap();
    assert_eq!(
        runs, decisions,
        "{job} at {due} must have one run per decision"
    );
    decisions.into_iter().next()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
#[ignore = "requires the Linux controlled-clock runner"]
async fn scheduled_occurrence_proposals_survive_live_failover() {
    let start = origin();
    clock(start - MINUTE / 2);
    let mut fixture = Fixture::start(231).await;
    let (leader, _) = fixture.quorum().await;
    fixture
        .deploy(
            leader,
            vec![schedule(CALENDAR, "* * * * *"), schedule(INTERVAL, "1m")],
        )
        .await;
    fixture.replicated(fixture.state(leader).applied()).await;
    trace(
        "scheduled fixture",
        json!({"voters": 3, "calendar": "* * * * *", "interval": "1m",
        "first_due": start, "overlap": "allow", "periodic_cron_pass_seconds": 3600}),
    );

    for seed in 614_801..=614_850 {
        let (old, old_view) = fixture.quorum().await;
        let mut random = Rng::new(seed);
        let due = start + i64::try_from(seed - 614_801).unwrap() * MINUTE;
        let evaluated = due + i64::try_from(random.below(150)).unwrap();
        let successor_tick = evaluated + 100 + i64::try_from(random.below(300)).unwrap();
        clock(evaluated);
        let before = fixture.state(old).applied();
        let snapshot = fixture.state(old).snapshot().unwrap();
        let mut held = cron_pass(&snapshot, now_ms())
            .into_iter()
            .map(entry)
            .collect::<Vec<_>>();
        assert_eq!(held.len(), 2, "seed {seed}: {held:?}");
        held.rotate_left(usize::try_from(random.below(2)).unwrap());
        for job in [CALENDAR, INTERVAL] {
            assert_eq!(
                held.iter()
                    .filter(|e| occurrence(&e.command, job, due))
                    .count(),
                1
            );
            assert_eq!(decision(&fixture.db(old), job, due), None);
        }

        // Hold both evaluated commands while the old leader loses quorum. The
        // successor's production CronTask writes its own decisions on promotion.
        fixture.0.partition(old);
        clock(successor_tick);
        let (new, new_view) = fixture.successor(old, old_view.term).await;
        let recorded = wait_until(LONG, "successor commits both due occurrences", || async {
            let db = fixture.db(new);
            Some([decision(&db, CALENDAR, due)?, decision(&db, INTERVAL, due)?])
        })
        .await;

        let first = fixture.commits(new, before, |cmd| {
            occurrence(cmd, CALENDAR, due) || occurrence(cmd, INTERVAL, due)
        });
        assert_eq!(first.len(), 2, "seed {seed}: {first:?}");
        assert!(
            first
                .iter()
                .all(|commit| commit.term == new_view.term && commit.entry.at == successor_tick)
        );
        for pending in &held {
            assert!(
                first
                    .iter()
                    .any(|commit| commit.entry.command == pending.command)
            );
            let fenced = fixture
                .raft(new)
                .propose_as_leader(old_view.term, pending.clone())
                .await
                .unwrap_err();
            assert_eq!(fenced.code, ErrorCode::Unavailable);
        }
        let mut replayed_at = Vec::new();
        for _ in 0..2 {
            clock(now_ms() + 1 + i64::try_from(random.below(1_000)).unwrap());
            replayed_at.push(now_ms());
            for pending in &held {
                fixture
                    .propose(new, new_view.term, pending.clone(), Outcome::Ignored)
                    .await;
            }
        }

        fixture.0.heal(old);
        let last = fixture.state(new).applied();
        fixture.replicated(last).await;
        let mut history = Vec::new();
        for (job, run) in [CALENDAR, INTERVAL].into_iter().zip(recorded) {
            let proposals = fixture.commits(new, before, |cmd| occurrence(cmd, job, due));
            assert_eq!(proposals.len(), 3, "seed {seed}: {proposals:?}");
            assert!(proposals.iter().all(|commit| commit.term == new_view.term));
            assert!(
                proposals
                    .windows(2)
                    .all(|pair| pair[0].index < pair[1].index)
            );
            assert!(
                proposals[1..]
                    .iter()
                    .all(|commit| commit.entry.at == evaluated
                        && commit.entry.command == proposals[0].entry.command)
            );
            for node in 0..3 {
                let actual = fixture.commits(node, before, |cmd| occurrence(cmd, job, due));
                assert_eq!(
                    actual.iter().map(|commit| commit.index).collect::<Vec<_>>(),
                    proposals
                        .iter()
                        .map(|commit| commit.index)
                        .collect::<Vec<_>>(),
                );
                assert_eq!(decision(&fixture.db(node), job, due).as_ref(), Some(&run));
            }
            history.push(
                json!({"job": job, "run_id": run, "proposals": proposals.iter()
                .map(|commit| json!({"index": commit.index, "at": commit.entry.at}))
                .collect::<Vec<_>>(), "outcomes": ["done", "ignored", "ignored"]}),
            );
        }
        trace(
            "live schedule failover",
            json!({
                "seed": seed, "due_ms": due, "evaluated_ms": evaluated, "successor_tick_ms": successor_tick,
                "old_voter": old, "old_term": old_view.term, "new_voter": new, "new_term": new_view.term,
                "replayed_at_ms": replayed_at, "voters_agree": 3, "decisions": history,
            }),
        );
    }
    let (leader, view) = fixture.quorum().await;
    let next = start + 50 * MINUTE;
    let before = fixture.state(leader).applied();
    clock(next + 1);
    let stale = cron_pass(&fixture.state(leader).snapshot().unwrap(), now_ms());
    assert_eq!(stale.len(), 2);
    clock(next + 31_000);
    assert!(cron_pass(&fixture.state(leader).snapshot().unwrap(), now_ms()).is_empty());
    for command in stale {
        fixture
            .propose(leader, view.term, entry(command), Outcome::Ignored)
            .await;
    }

    // Both declarations were deployed 30 seconds off the epoch grid. A
    // deploy-relative scheduler would propose at this shifted instant.
    let shifted = next + 30_000;
    clock(next + 31_001);
    fixture
        .propose(
            leader,
            view.term,
            entry(Command::RecordCronOccurrence {
                cron: format!("_crons/{INTERVAL}"),
                scheduled_at: shifted,
                skipped: false,
            }),
            Outcome::Ignored,
        )
        .await;

    clock(next + 5 * MINUTE + 30_000);
    for job in [CALENDAR, INTERVAL] {
        for missed in 0..5 {
            fixture
                .propose(
                    leader,
                    view.term,
                    entry(Command::RecordCronOccurrence {
                        cron: format!("_crons/{job}"),
                        scheduled_at: next + missed * MINUTE,
                        skipped: false,
                    }),
                    Outcome::Ignored,
                )
                .await;
        }
    }
    fixture.replicated(fixture.state(leader).applied()).await;
    for node in 0..3 {
        let db = fixture.db(node);
        assert_eq!(decision(&db, INTERVAL, shifted), None);
        for job in [CALENDAR, INTERVAL] {
            for missed in 0..5 {
                assert_eq!(decision(&db, job, next + missed * MINUTE), None);
            }
        }
    }
    let rejected = fixture.commits(leader, before, |cmd| {
        matches!(cmd, Command::RecordCronOccurrence { .. })
    });
    assert_eq!(rejected.len(), 13);
    trace(
        "live schedule negative controls",
        json!({
            "proposals": rejected, "outcome": "ignored", "voters_with_no_decisions_or_runs": 3,
        }),
    );
    fixture.0.shutdown_all().await;
}

#[derive(Clone, Debug, PartialEq)]
struct EventRun {
    seq: u64,
    id: JobRunId,
    event: Event,
    dispatched: u32,
    done: bool,
}

fn event_runs(db: &Connection) -> Vec<EventRun> {
    let mut statement = db
        .prepare(
            "SELECT t.event_seq,t.id,t.event,COALESCE(t.dispatched,0),r.done
             FROM run_trigger t JOIN run r USING(id) WHERE t.job=?1 ORDER BY t.event_seq,t.id",
        )
        .unwrap();
    statement
        .query_map([EVENT_JOB], |row| {
            let event: String = row.get(2)?;
            Ok(EventRun {
                seq: u64::try_from(row.get::<_, i64>(0)?).unwrap(),
                id: JobRunId(row.get(1)?),
                event: serde_json::from_str(&event).unwrap(),
                dispatched: row.get(3)?,
                done: row.get(4)?,
            })
        })
        .unwrap()
        .collect::<rusqlite::Result<Vec<_>>>()
        .unwrap()
}

fn event_apps(first: usize, end: usize) -> Vec<Value> {
    (first..end)
        .map(|id| {
            json!({"kind": "app", "spec": {
                "id": format!("failover-source-{id:02}"), "image": "fixture/producer:1",
                "reserved_cpu": 0.1, "reserved_memory": 16 * 1024 * 1024,
                "requires": {"failover": "unavailable"},
            }})
        })
        .collect()
}

fn dispatch(command: &Command) -> bool {
    matches!(command, Command::DispatchEventJob { .. })
}

#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
#[ignore = "requires the Linux controlled-clock runner"]
async fn ordinary_event_dispatch_replayed_across_live_failovers() {
    clock(origin());
    let mut fixture = Fixture::start(232).await;
    let (producer, producer_view) = fixture.quorum().await;
    let before = fixture.state(producer).applied();
    let cursor = fixture
        .db(producer)
        .query_row("SELECT COALESCE(MAX(seq),0) FROM event", [], |row| {
            row.get::<_, i64>(0)
        })
        .unwrap();
    let cursor = u64::try_from(cursor).unwrap();
    fixture
        .deploy(
            producer,
            vec![json!({"kind": "job", "spec": {
                "id": EVENT_JOB, "image": EVENT_IMAGE, "on": ["app.created"], "reserved_cpu": 0.1,
                "reserved_memory": 16 * 1024 * 1024, "requires": {"event-failover": "eligible"},
            }})],
        )
        .await;

    fixture.deploy(producer, event_apps(0, 10)).await;
    let original = event_runs(&fixture.db(producer));
    assert_eq!(original.len(), 10);
    assert!(original.iter().all(|run| run.dispatched == 0 && !run.done));
    fixture.0.partition(producer);
    let (consumer, consumer_view) = fixture.successor(producer, producer_view.term).await;
    fixture.deploy(consumer, event_apps(10, 20)).await;
    let admitted = event_runs(&fixture.db(consumer));
    assert_eq!(admitted.len(), 20);
    assert_eq!(admitted[..10], original);
    assert!(
        admitted
            .iter()
            .all(|run| run.dispatched == 0 && !run.done && run.seq == run.event.seq)
    );
    assert!(admitted.windows(2).all(|pair| pair[0].seq < pair[1].seq));
    let events = fixture
        .state(consumer)
        .events(cursor, &["app.created".to_owned()], 20)
        .unwrap();
    assert_eq!(
        events.iter().collect::<Vec<_>>(),
        admitted.iter().map(|run| &run.event).collect::<Vec<_>>()
    );
    fixture.0.heal(producer);
    fixture.replicated(fixture.state(consumer).applied()).await;
    for node in 0..3 {
        assert_eq!(event_runs(&fixture.db(node)), admitted);
    }
    trace(
        "live producer failover",
        json!({"old_voter": producer, "old_term": producer_view.term,
            "new_voter": consumer, "new_term": consumer_view.term, "voters_agree": 3,
            "cursor_before_registration": cursor,
            "admitted": admitted.iter().map(|run| json!({"event": run.event, "run": run.id})).collect::<Vec<_>>(),
        }),
    );

    let (consumer, consumer_view) = fixture.quorum().await;
    let target = (consumer + 1) % 3;
    let target_id = fixture.0.nodes[target].id();
    fixture
        .0
        .admin_of(consumer)
        .post(
            &format!("/v3/machines/{target_id}:label"),
            json!({"labels": {"event-failover": "eligible"}}),
        )
        .await
        .unwrap();

    let first_run = &admitted[0].id;
    let allocation = format!("_crons/{EVENT_JOB}.{}/1", first_run.0);
    wait_until(LONG, "first dispatched run starts", || async {
        (!fixture.0.world.running_of(&allocation).is_empty()).then_some(())
    })
    .await;
    let mut logs = fixture.commits(consumer, before, dispatch);
    assert_eq!(logs.len(), 1);
    let original = logs.remove(0);
    assert_eq!(original.term, consumer_view.term);
    assert_eq!(
        original.entry.command,
        Command::DispatchEventJob {
            run: first_run.clone(),
            attempt: 1,
            machine: Some(target_id),
            key: None,
        }
    );

    fixture.0.partition(consumer);
    let (successor, successor_view) = fixture.successor(consumer, consumer_view.term).await;
    for _ in 0..2 {
        fixture
            .propose(
                successor,
                successor_view.term,
                original.entry.clone(),
                Outcome::Ignored,
            )
            .await;
    }
    let logs = fixture.commits(successor, before, dispatch);
    assert_eq!(logs.len(), 3);
    assert!(logs.windows(2).all(|pair| pair[0].index < pair[1].index));
    assert_eq!(logs[0].index, original.index);
    assert!(logs[1..].iter().all(|copy| copy.term == successor_view.term
        && copy.entry.at == original.entry.at
        && copy.entry.command == original.entry.command));

    fixture.0.heal(consumer);
    fixture.replicated(logs[2].index).await;
    let mut expected = admitted.clone();
    expected[0].dispatched = 1;
    for node in 0..3 {
        assert_eq!(event_runs(&fixture.db(node)), expected);
    }
    trace(
        "live consumer failover duplicates",
        json!({
            "old_voter": consumer, "old_term": consumer_view.term, "new_voter": successor,
            "new_term": successor_view.term, "event_seq": admitted[0].seq, "voters_agree": 3,
            "outcomes": ["done", "ignored", "ignored"], "proposals": logs,
        }),
    );

    let cluster_id = fixture
        .0
        .init_result
        .as_ref()
        .unwrap()
        .cluster_id
        .to_string();
    for run in &admitted {
        let allocation = format!("_crons/{EVENT_JOB}.{}/1", run.id.0);
        let containers = wait_until(LONG, "next committed event starts", || async {
            let running = fixture.0.world.running_of(&allocation);
            (!running.is_empty()).then_some(running)
        })
        .await;
        assert_eq!(containers.len(), 1);
        let input: Value = serde_json::from_str(&containers[0].spec.env["NCA_EVENT"]).unwrap();
        assert_eq!(
            input,
            serde_json::to_value(envelope(&cluster_id, &run.event)).unwrap()
        );
        assert_eq!(fixture.0.world.exit_with(&allocation, 0), 1);
    }
    wait_until(LONG, "all queued events finish in order", || async {
        let rows = event_runs(&fixture.db(successor));
        (rows.len() == 20 && rows.iter().all(|run| run.done)).then_some(())
    })
    .await;

    let (leader, _) = fixture.quorum().await;
    fixture.replicated(fixture.state(leader).applied()).await;
    for run in &mut expected {
        run.dispatched = 1;
        run.done = true;
    }
    for node in 0..3 {
        assert_eq!(event_runs(&fixture.db(node)), expected);
        for run in &admitted {
            let (job, attempt) = fixture
                .state(node)
                .job_run("_crons", &run.id.0)
                .unwrap()
                .unwrap();
            assert_eq!(job, EVENT_JOB);
            assert_eq!(attempt.attempt, 1);
            assert_eq!(attempt.state, JobRunState::Succeeded);
        }
    }
    let commits = fixture.commits(leader, before, dispatch);
    assert_eq!(commits.len(), admitted.len() + 2);
    let accepted = std::iter::once(&commits[0]).chain(commits[3..].iter());
    for (commit, run) in accepted.zip(&admitted) {
        assert_eq!(
            commit.entry.command,
            Command::DispatchEventJob {
                run: run.id.clone(),
                attempt: 1,
                machine: Some(target_id),
                key: None,
            }
        );
        let prefix = format!("_crons/{EVENT_JOB}.{}/", run.id.0);
        assert_eq!(
            fixture
                .0
                .world
                .calls()
                .iter()
                .filter(|call| call.op == Op::Start
                    && call
                        .alloc
                        .as_deref()
                        .is_some_and(|alloc| alloc.starts_with(&prefix)))
                .count(),
            1
        );
        trace(
            "ordinary event dispatched",
            json!({
                "event_seq": run.seq, "run_id": run.id, "dispatch_index": commit.index,
                "dispatch_term": commit.term, "attempts": 1, "voters_agree": 3, "event_input_equal": true,
            }),
        );
    }
    fixture.0.shutdown_all().await;
}
