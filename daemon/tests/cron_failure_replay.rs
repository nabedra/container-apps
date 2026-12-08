use nabedra_container_apps::jobs::{
    CRON_OCCURRENCES_PER_PAGE_ITEM, CRON_SWEEP_PAGE_SIZE, cron_sweep,
};
use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
use nabedra_container_apps::types::*;
use std::collections::{BTreeMap, BTreeSet};

const EPOCH: Millis = 1_767_225_600_000;
const SECOND: Millis = 1_000;
const PERIOD: Millis = 10 * SECOND;
const LEADER_WAIT: Millis = 10 * SECOND;
const DEADLINE: Millis = 5 * SECOND + LEADER_WAIT + 5 * SECOND;
const CRON: &str = "batch/clock";

struct SplitMix(u64);

impl SplitMix {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e3779b97f4a7c15);
        let mut v = self.0;
        v = (v ^ (v >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        v = (v ^ (v >> 27)).wrapping_mul(0x94d049bb133111eb);
        v ^ (v >> 31)
    }
}

/// A deterministic commit dispatcher, with a persistent state machine for each voter.
/// A crashed voter reopens its own database and applies the committed suffix on restart.
struct Voters {
    dir: tempfile::TempDir,
    nodes: [Option<StateStore>; 3],
    log: Vec<RaftApplyEntry>,
    term: u64,
    offsets: [Millis; 3],
    connected: [bool; 3],
}

impl Voters {
    fn new(random: &mut SplitMix) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let nodes = std::array::from_fn(|i| {
            Some(StateStore::open(&dir.path().join(format!("{i}.db"))).unwrap())
        });
        let mut offsets = [-5 * SECOND, 0, 5 * SECOND];
        offsets.rotate_left((random.next() % 3) as usize);
        if random.next() % 2 == 0 {
            offsets.swap(1, 2);
        }
        Self {
            dir,
            nodes,
            log: Vec::new(),
            term: 1,
            offsets,
            connected: [true; 3],
        }
    }

    fn clock(&self, voter: usize, now: Millis) -> Millis {
        EPOCH + now + self.offsets[voter]
    }

    fn reader(&self, voter: usize) -> nabedra_container_apps::state::StateReader {
        self.nodes[voter].as_ref().unwrap().reader()
    }

    fn kill(&mut self, voter: usize) {
        assert!(self.nodes[voter].take().is_some());
    }

    fn restart(&mut self, voter: usize) {
        assert!(self.nodes[voter].is_none());
        let store = StateStore::open(&self.dir.path().join(format!("{voter}.db"))).unwrap();
        let applied = store.reader().applied() as usize;
        store.apply_raft_entries(&self.log[applied..]).unwrap();
        self.nodes[voter] = Some(store);
    }

    fn commit(&mut self, leader: usize, at: Millis, command: Command) -> Response {
        assert!(self.nodes[leader].is_some() && self.connected[leader]);
        assert!(
            self.nodes
                .iter()
                .zip(self.connected)
                .filter(|(node, connected)| node.is_some() && *connected)
                .count()
                >= 2
        );
        let entry = RaftApplyEntry {
            idx: self.log.len() as u64 + 1,
            term: self.term,
            membership_idx: Some(0),
            entry: Entry {
                at,
                command,
                idempotency: None,
            },
        };
        let mut leader_response = None;
        for (i, store) in self.nodes.iter().enumerate() {
            if let Some(store) = store.as_ref().filter(|_| self.connected[i]) {
                let response = store
                    .apply_raft_entries(std::slice::from_ref(&entry))
                    .unwrap()
                    .remove(0);
                if i == leader {
                    leader_response = Some(response);
                }
            }
        }
        self.log.push(entry);
        leader_response.unwrap()
    }

    fn init(&mut self, concurrency: Concurrency, names: &[String]) {
        self.commit(0, EPOCH, Command::ActivateCronReplay { membership_idx: 0 })
            .unwrap();
        let app = App {
            name: "batch".into(),
            jobs: vec![Job {
                name: "run".into(),
                image: "example/run:1".into(),
                ..Job::default()
            }],
            crons: names
                .iter()
                .map(|name| Cron {
                    name: name.clone(),
                    schedule: "0/10 * * * * *".into(),
                    job: "run".into(),
                    concurrency,
                    ..Cron::default()
                })
                .collect(),
            ..App::default()
        };
        self.commit(
            0,
            EPOCH,
            Command::PutResource {
                kind: Kind::App,
                app: None,
                name: app.name.clone(),
                spec: serde_json::to_value(app).unwrap(),
                expected_version: None,
                observed_at: None,
            },
        )
        .unwrap();
    }

    fn sweep(&self, leader: usize, now: Millis) -> Option<Command> {
        let page = self.reader(leader).cron_sweep_page().unwrap().unwrap();
        assert!(page.crons.len() <= CRON_SWEEP_PAGE_SIZE);
        cron_sweep(page, self.clock(leader, now))
    }

    fn commit_sweep(
        &mut self,
        leader: usize,
        now: Millis,
        command: Command,
    ) -> Vec<(String, Millis)> {
        let Command::Batch { commands } = &command else {
            panic!("sweep did not batch")
        };
        assert!(commands.len() <= CRON_SWEEP_PAGE_SIZE * CRON_OCCURRENCES_PER_PAGE_ITEM + 1);
        let chosen: Vec<_> = commands
            .iter()
            .map(|cmd| {
                if let Command::RecordNextCronOccurrence {
                    cron, scheduled_at, ..
                } = cmd
                {
                    Some((cron.clone(), *scheduled_at))
                } else {
                    None
                }
            })
            .collect();
        let Outcome::Batch { results } = self
            .commit(leader, self.clock(leader, now), command)
            .unwrap()
        else {
            panic!("expected batch result");
        };
        results
            .into_iter()
            .zip(chosen)
            .filter_map(|(result, chosen)| match result.unwrap() {
                Outcome::Done => chosen,
                Outcome::Ignored => None,
                other => panic!("unexpected sweep response {other:?}"),
            })
            .collect()
    }

    fn occurrences(&self, voter: usize, cron: &str) -> Vec<(Millis, Option<JobRunId>)> {
        let mut rows = self
            .reader(voter)
            .cron_occurrences(
                cron,
                &PageRequest {
                    limit: Some(100),
                    page_token: None,
                },
            )
            .unwrap()
            .items;
        rows.sort_by_key(|row| row.0);
        rows
    }

    fn assert_replicas(&self, cron: &str) -> Vec<(Millis, Option<JobRunId>)> {
        let rows = self.occurrences(0, cron);
        for i in 1..3 {
            assert_eq!(self.occurrences(i, cron), rows, "voter {i} differs");
        }
        rows
    }

    fn fence(&self, leader: usize) -> CronFence {
        let state = self
            .reader(leader)
            .cron_recovery("batch", "clock", None)
            .unwrap();
        serde_json::from_value(state["fence"].clone()).unwrap()
    }
}

#[test]
fn ft031_fifty_seed_short_elections_with_clock_drift() {
    let mut worst = 0;
    let mut crossed_while_unrecorded = 0;
    for policy in [
        Concurrency::Allow,
        Concurrency::Forbid,
        Concurrency::Replace,
    ] {
        for seed in 0..50 {
            let mut random = SplitMix(seed);
            let mut voters = Voters::new(&mut random);
            voters.init(policy, &["clock".into()]);
            let mut leader = (random.next() % 3) as usize;
            let mut next_pass = 0;
            let mut election = None;
            let mut proposal = None;
            let mut selected = BTreeMap::new();
            let mut offsets_seen = BTreeSet::new();
            let mut faults = 0;
            let mut missed = 0;
            for now in (0..=600 * SECOND + DEADLINE).step_by(250) {
                if now > 0 && now <= 600 * SECOND && now % (25 * SECOND) == 0 {
                    assert!(election.is_none());
                    voters.kill(leader);
                    let successor = (leader + 1 + (random.next() % 2) as usize) % 3;
                    let gap = 250 * (1 + (random.next() % 32) as i64);
                    assert!(gap < PERIOD);
                    election = Some((now + gap, leader, successor));
                    proposal = None;
                    faults += 1;
                }
                if let Some((at, down, successor)) = election {
                    if now < at {
                        if now <= 600 * SECOND
                            && now % PERIOD == 0
                            && !selected.contains_key(&(EPOCH + now))
                        {
                            missed += 1;
                        }
                        continue;
                    }
                    voters.term += 1;
                    voters.restart(down);
                    leader = successor;
                    election = None;
                    next_pass = now;
                }
                if let Some((due, _)) = &proposal {
                    if *due <= now {
                        let (_, cmd) = proposal.take().unwrap();
                        for (_, tick) in voters.commit_sweep(leader, now, cmd) {
                            assert!(selected.insert(tick, now).is_none());
                        }
                    }
                }
                if now == next_pass {
                    next_pass += SECOND;
                    offsets_seen.insert(voters.offsets[leader]);
                    if let Some(cmd) = voters.sweep(leader, now) {
                        let latency = 250 * (1 + (random.next() % 3) as i64);
                        assert!(proposal.replace((now + latency, cmd)).is_none());
                    }
                }
            }
            assert_eq!(faults, 24);
            assert_eq!(offsets_seen.len(), 3);
            assert!(
                missed > 0,
                "seed {seed}, {policy:?} never crossed an unrecorded tick without a leader"
            );
            crossed_while_unrecorded += missed;
            let rows = voters.assert_replicas(CRON);
            let covered: Vec<_> = rows
                .into_iter()
                .filter(|(tick, _)| *tick <= EPOCH + 600 * SECOND)
                .collect();
            assert_eq!(covered.len(), 60, "seed {seed}, {policy:?}");
            for (i, (tick, run)) in covered.into_iter().enumerate() {
                let due = (i as i64 + 1) * PERIOD;
                assert_eq!(tick, EPOCH + due);
                let lag = selected[&tick] - due;
                assert!(
                    lag <= DEADLINE,
                    "seed {seed}, {policy:?}, due {due}, lag {lag}"
                );
                assert!(
                    lag >= -5 * SECOND,
                    "recorded before the allowed clock error"
                );
                assert_eq!(run.is_some(), policy != Concurrency::Forbid || i == 0);
                worst = worst.max(lag);
            }
        }
    }
    eprintln!(
        "50 seeds x 3 policies x 60 occurrences; {crossed_while_unrecorded} unrecorded ticks crossed during gaps; worst observed lag {worst} ms (limit {DEADLINE} ms)"
    );
}

#[test]
fn rec022_fifty_seed_explicit_cutoffs_and_unannounced_outages() {
    for seed in 0..50 {
        let periods = 1 + seed as i64 % 20;
        for explicit in [false, true] {
            for partition in [false, true] {
                let mut random = SplitMix(seed);
                let mut voters = Voters::new(&mut random);
                voters.init(Concurrency::Allow, &["clock".into()]);
                let fence = voters.fence(0);
                if partition {
                    voters.connected = [false; 3];
                } else {
                    for i in 0..3 {
                        voters.kill(i);
                    }
                }
                let restored_at = (periods + 1) * PERIOD + (random.next() % 4_000) as i64;
                for i in 0..3 {
                    if voters.nodes[i].is_none() {
                        voters.restart(i);
                    }
                }
                voters.connected = [true; 3];
                voters.term += 1;
                let leader = (random.next() % 3) as usize;
                if explicit {
                    let cutoff = EPOCH + periods * PERIOD;
                    let cmd = Command::RecoverCron {
                        cron: CRON.into(),
                        cutoff,
                        fence,
                    };
                    let at = voters.clock(leader, restored_at);
                    let first = voters.commit(leader, at, cmd.clone()).unwrap();
                    let Outcome::CronRecovered { receipt } = &first else {
                        panic!("missing recovery receipt, seed {seed}: {first:?}");
                    };
                    assert_eq!(receipt.scheduled_at, cutoff);
                    assert_eq!(receipt.cutoff, cutoff);
                    assert_eq!(receipt.fence, fence);
                    voters.term += 1;
                    let successor = (leader + 1) % 3;
                    assert_eq!(voters.commit(successor, at, cmd).unwrap(), first);
                    assert_eq!(
                        voters.assert_replicas(CRON),
                        vec![(cutoff, receipt.run.clone())]
                    );
                } else {
                    assert!(voters.assert_replicas(CRON).is_empty());
                }
                voters.term += 1;
                let successor = (leader + 2) % 3;
                for now in (restored_at..=restored_at + 20 * SECOND).step_by(SECOND as usize) {
                    if let Some(cmd) = voters.sweep(successor, now) {
                        voters.commit_sweep(successor, now, cmd);
                    }
                }
                let rows = voters.assert_replicas(CRON);
                let first = if explicit { periods } else { 1 };
                assert_eq!(
                    rows.iter()
                        .filter(|(at, _)| *at <= EPOCH + (periods + 1) * PERIOD)
                        .map(|(at, _)| *at)
                        .collect::<Vec<_>>(),
                    (first..=periods + 1)
                        .map(|p| EPOCH + p * PERIOD)
                        .collect::<Vec<_>>(),
                    "seed {seed}, cutoff {explicit}, partition {partition}",
                );
            }
        }
    }
}

#[test]
fn ordered_sweeps_fence_old_work_and_advance_to_later_pages() {
    let names = (0..31).map(|i| format!("p{i:02}")).collect::<Vec<_>>();
    let mut voters = Voters::new(&mut SplitMix(1));
    voters.init(Concurrency::Allow, &names);
    for leader in 0..3 {
        voters.term += 1;
        let cmd = voters.sweep(leader, 60 * SECOND).unwrap();
        let old_page = cmd.clone();
        let accepted = voters.commit_sweep(leader, 60 * SECOND, cmd);
        let size = if leader < 2 { 15 } else { 1 };
        assert_eq!(accepted.len(), size * CRON_OCCURRENCES_PER_PAGE_ITEM);
        assert!(
            voters
                .commit_sweep(leader, 60 * SECOND, old_page)
                .is_empty()
        );
    }
    for name in names {
        let rows = voters.assert_replicas(&format!("batch/{name}"));
        assert_eq!(rows.len(), 4);
        assert_eq!(rows.last().unwrap().0, EPOCH + 4 * PERIOD);
    }
}

#[test]
fn rejects_future_cutoffs_and_fences_old_incarnations_without_losing_receipts() {
    let mut voters = Voters::new(&mut SplitMix(1));
    voters.init(Concurrency::Allow, &["clock".into()]);
    let fence = voters.fence(0);
    let cutoff = EPOCH + 20 * SECOND;
    let request = Command::RecoverCron {
        cron: CRON.into(),
        cutoff,
        fence,
    };
    let err = voters
        .commit(0, cutoff + 4_999, request.clone())
        .unwrap_err();
    assert_eq!(err.code, nabedra_container_apps::ErrorCode::Invalid);
    assert!(voters.assert_replicas(CRON).is_empty());

    let receipt = voters.commit(0, cutoff + 5_000, request.clone()).unwrap();
    let Outcome::CronRecovered { receipt: saved } = &receipt else {
        panic!("missing recovery receipt");
    };
    assert_eq!(saved.scheduled_at, cutoff);

    let fence_after = voters.fence(0);
    let stale = Command::RecoverCron {
        cron: CRON.into(),
        cutoff: EPOCH + 40 * SECOND,
        fence: fence_after,
    };
    for paused in [true, false] {
        voters
            .commit(
                0,
                EPOCH - SECOND,
                Command::SetCronPaused {
                    cron: CRON.into(),
                    paused,
                },
            )
            .unwrap();
    }
    let resumed = voters.fence(0);
    assert_eq!(resumed.floor, fence_after.floor);
    assert_eq!(resumed.resume_cursor, fence_after.resume_cursor);
    assert_ne!(resumed.version, fence_after.version);
    assert_eq!(
        voters
            .commit(0, EPOCH + 50 * SECOND, stale)
            .unwrap_err()
            .code,
        nabedra_container_apps::ErrorCode::Conflict,
    );

    voters
        .commit(
            0,
            EPOCH + 51 * SECOND,
            Command::DeleteResource {
                kind: Kind::Cron,
                app: Some("batch".into()),
                name: "clock".into(),
            },
        )
        .unwrap();
    let spec = Cron {
        name: "clock".into(),
        job: "run".into(),
        schedule: "0/10 * * * * *".into(),
        ..Cron::default()
    };
    voters
        .commit(
            0,
            EPOCH + 51 * SECOND,
            Command::PutResource {
                kind: Kind::Cron,
                app: Some("batch".into()),
                name: spec.name.clone(),
                spec: serde_json::to_value(spec).unwrap(),
                expected_version: None,
                observed_at: None,
            },
        )
        .unwrap();
    assert_ne!(voters.fence(0).version, resumed.version);
    voters.term += 1;
    assert_eq!(
        voters.commit(1, EPOCH + 65 * SECOND, request).unwrap(),
        receipt
    );
    assert_eq!(
        voters.assert_replicas(CRON),
        vec![(cutoff, saved.run.clone())]
    );
    let response = voters
        .reader(2)
        .cron_recovery("batch", "clock", Some((fence.version, cutoff)))
        .unwrap();
    assert_eq!(
        serde_json::from_value::<CronRecoveryReceipt>(response["receipt"].clone()).unwrap(),
        *saved
    );
}

#[test]
fn legacy_cron_floor_survives_activation_and_old_proposals_are_rejected() {
    let mut voters = Voters::new(&mut SplitMix(1));
    let app = App {
        name: "batch".into(),
        jobs: vec![Job {
            name: "run".into(),
            image: "example/run:1".into(),
            ..Job::default()
        }],
        crons: vec![Cron {
            name: "clock".into(),
            schedule: "0/10 * * * * *".into(),
            job: "run".into(),
            ..Cron::default()
        }],
        ..App::default()
    };
    voters
        .commit(
            0,
            EPOCH,
            Command::PutResource {
                kind: Kind::App,
                app: None,
                name: app.name.clone(),
                spec: serde_json::to_value(app).unwrap(),
                expected_version: None,
                observed_at: None,
            },
        )
        .unwrap();
    assert!(voters.reader(0).cron_sweep_page().unwrap().is_none());
    let legacy = |period| Command::RecordCronOccurrence {
        cron: CRON.into(),
        scheduled_at: EPOCH + period * PERIOD,
        skipped: false,
    };
    voters.commit(0, EPOCH + 2 * PERIOD, legacy(2)).unwrap();
    let old_snapshot = voters.dir.path().join("old-snapshot.db");
    voters.nodes[0]
        .as_ref()
        .unwrap()
        .vacuum_into(&old_snapshot)
        .unwrap();
    // Model the prior on-disk schema by removing only the newly added tables.
    rusqlite::Connection::open(&old_snapshot)
        .unwrap()
        .execute_batch(
            "DROP TABLE cron_protocol; DROP TABLE cron_cutoff; DROP TABLE cron_recovery;",
        )
        .unwrap();
    for replica in &voters.nodes[1..] {
        let replica = replica.as_ref().unwrap();
        replica.install(&old_snapshot).unwrap();
        assert!(replica.reader().cron_sweep_page().unwrap().is_none());
    }

    let stale_barrier = voters.commit(
        0,
        EPOCH + 25 * SECOND,
        Command::ActivateCronReplay { membership_idx: 1 },
    );
    assert_eq!(
        stale_barrier.unwrap_err().code,
        nabedra_container_apps::ErrorCode::Conflict
    );
    voters
        .commit(
            0,
            EPOCH + 25 * SECOND,
            Command::ActivateCronReplay { membership_idx: 0 },
        )
        .unwrap();
    let replica = voters.nodes[1].as_ref().unwrap();
    assert!(replica.install(&old_snapshot).is_err());
    assert!(replica.reader().cron_sweep_page().unwrap().is_some());

    assert_eq!(
        voters
            .commit(0, EPOCH + 4 * PERIOD, legacy(4))
            .unwrap_err()
            .code,
        nabedra_container_apps::ErrorCode::Conflict,
    );
    let page = voters.reader(0).cron_sweep_page().unwrap().unwrap();
    let now = EPOCH + 4 * PERIOD;
    voters.commit_sweep(0, 4 * PERIOD + 5 * SECOND, cron_sweep(page, now).unwrap());
    assert_eq!(
        voters
            .assert_replicas(CRON)
            .into_iter()
            .map(|(tick, _)| tick)
            .collect::<Vec<_>>(),
        [2, 3, 4].map(|p| EPOCH + p * PERIOD),
    );
}

#[test]
fn five_field_non_utc_schedule_uses_local_time_and_preserves_a_non_tick_cutoff() {
    let mut voters = Voters::new(&mut SplitMix(1));
    voters.init(Concurrency::Allow, &["clock".into()]);
    let cron = Cron {
        name: "clock".into(),
        schedule: "1 1 * * *".into(),
        timezone: "Europe/Madrid".into(),
        job: "run".into(),
        ..Cron::default()
    };
    voters
        .commit(
            0,
            EPOCH,
            Command::PutResource {
                kind: Kind::Cron,
                app: Some("batch".into()),
                name: cron.name.clone(),
                spec: serde_json::to_value(cron).unwrap(),
                expected_version: None,
                observed_at: None,
            },
        )
        .unwrap();
    // Madrid is one hour ahead of UTC on these January days.
    let first = EPOCH + 60 * SECOND;
    let page = voters.reader(0).cron_sweep_page().unwrap().unwrap();
    assert!(cron_sweep(page.clone(), first - 1).is_none());
    let command = cron_sweep(page, first).unwrap();
    voters.commit_sweep(0, 65 * SECOND, command);
    let next = first + 86_400 * SECOND;
    let cutoff = next + 7 * SECOND;
    let fence = voters.fence(0);
    let result = voters
        .commit(
            0,
            cutoff + 5 * SECOND,
            Command::RecoverCron {
                cron: CRON.into(),
                cutoff,
                fence,
            },
        )
        .unwrap();
    let Outcome::CronRecovered { receipt } = result else {
        panic!("missing recovery receipt")
    };
    assert_eq!(receipt.scheduled_at, next);
    assert_eq!(voters.fence(0).floor, cutoff);
    assert_eq!(
        voters
            .assert_replicas(CRON)
            .into_iter()
            .map(|(tick, _)| tick)
            .collect::<Vec<_>>(),
        [first, next],
    );
}
