//! Replay the real cron pass and apply path against snapshots of three voters.

use nabedra_container_apps::jobs::cron_pass;
use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
use nabedra_container_apps::types::{Command, Entry, Outcome, PageRequest};
use std::path::Path;

fn proposal(store: &StateStore, at: i64, key: &str) -> Command {
    let snapshot = store.reader().snapshot().unwrap();
    cron_pass(&snapshot, at)
        .into_iter()
        .find(|cmd| matches!(cmd, Command::RecordCronOccurrence { cron, .. } if cron == key))
        .expect("one due occurrence")
}

fn apply(store: &StateStore, term: u64, at: i64, command: Command) -> Outcome {
    let entry = RaftApplyEntry {
        idx: store.reader().applied() + 1,
        term,
        membership_idx: None,
        entry: Entry {
            at,
            idempotency: None,
            command,
        },
    };
    let [result] = store
        .apply_raft_entries(&[entry])
        .unwrap()
        .try_into()
        .unwrap();
    result.unwrap()
}

fn random(seed: u64) -> u64 {
    let mut state = seed.wrapping_mul(0x9E3779B97F4A7C15);
    state ^= state << 13;
    state ^= state >> 7;
    state ^ (state << 17)
}

fn main() {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [first, second, third, cron_name, interval_name, minute] = args.as_slice() else {
        panic!(
            "usage: replay FIRST_DB SECOND_DB THIRD_DB CRON_NAME INTERVAL_NAME FIRST_INSTANT_MS"
        );
    };
    let stores = [first, second, third].map(|path| StateStore::open(Path::new(path)).unwrap());
    let voters = ["m1", "m2", "m4"];
    let start = minute.parse::<i64>().unwrap();
    assert_eq!(start % 60_000, 0);
    let page = PageRequest::default();
    for (form_index, (form, job)) in [("cron", cron_name), ("interval", interval_name)]
        .into_iter()
        .enumerate()
    {
        let key = format!("_crons/{job}");
        let start = start + form_index as i64 * 57 * 60_000;
        for sample in 0..50_u64 {
            let seed = 614_801 + sample;
            let jitter = random(seed);
            let old = (jitter % 3) as usize;
            let new = (old + 1 + (jitter % 2) as usize) % 3;
            let due = start + (sample as i64) * 60_000;
            let old_at = due + (jitter % 150) as i64;
            let new_at = old_at + 100 + (jitter % 300) as i64;
            let old_proposal = proposal(&stores[old], old_at, &key);
            let new_proposal = proposal(&stores[new], new_at, &key);
            assert_eq!(old_proposal, new_proposal);
            let Command::RecordCronOccurrence { scheduled_at, .. } = new_proposal else {
                unreachable!()
            };
            assert_eq!(scheduled_at, due);
            let mut observed = None;
            for store in &stores {
                let term = 100 + form_index as u64 * 51 + sample;
                let before = store
                    .reader()
                    .cron_occurrences(&key, &page)
                    .unwrap()
                    .items
                    .len();
                assert_eq!(
                    apply(store, term, new_at, new_proposal.clone()),
                    Outcome::Done
                );
                for delay in [1, 200 + (jitter % 1000) as i64] {
                    assert_eq!(
                        apply(store, term, new_at + delay, old_proposal.clone()),
                        Outcome::Ignored
                    );
                }
                let after = store.reader().cron_occurrences(&key, &page).unwrap().items;
                assert_eq!(after.len(), before + 1);
                let (instant, id) = after.last().unwrap();
                assert_eq!(*instant, due);
                let run_id = id.as_ref().unwrap();
                if let Some(expected) = &observed {
                    assert_eq!(expected, run_id);
                } else {
                    observed = Some(run_id.clone());
                }
            }
            println!(
                "{{\"form\":\"{form}\",\"seed\":{seed},\"old_voter\":\"{}\",\"new_voter\":\"{}\",\"scheduled_at\":{due},\"old_evaluated_at\":{old_at},\"new_committed_at\":{new_at},\"duplicates\":2,\"voters_agree\":3,\"run_id\":\"{}\"}}",
                voters[old],
                voters[new],
                observed.unwrap().0
            );
        }
        let stale_due = start + 50 * 60_000;
        let stale = proposal(&stores[0], stale_due + 1, &key);
        for store in &stores {
            let before = store.reader().cron_occurrences(&key, &page).unwrap().items;
            assert_eq!(
                apply(
                    store,
                    150 + form_index as u64 * 51,
                    stale_due + 31_000,
                    stale.clone()
                ),
                Outcome::Ignored
            );
            let term = 150 + form_index as u64 * 51;
            let off_grid = Command::RecordCronOccurrence {
                cron: key.clone(),
                scheduled_at: stale_due + 35_000,
                skipped: false,
            };
            assert_eq!(
                apply(store, term, stale_due + 36_000, off_grid),
                Outcome::Ignored
            );
            let resume_at = stale_due + 5 * 60_000 + 30_000;
            for missed in 0..5 {
                let backlog = Command::RecordCronOccurrence {
                    cron: key.clone(),
                    scheduled_at: stale_due + missed * 60_000,
                    skipped: false,
                };
                assert_eq!(apply(store, term, resume_at, backlog), Outcome::Ignored);
            }
            assert_eq!(
                store.reader().cron_occurrences(&key, &page).unwrap().items,
                before
            );
        }
        println!(
            "{{\"form\":\"{form}\",\"check\":\"stale, off-grid and backlog proposals rejected\",\"stale_elapsed_ms\":31000,\"backlog_proposals\":5,\"voters_agree\":3}}"
        );
    }
}
