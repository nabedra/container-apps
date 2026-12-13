//! Apply duplicate dispatch and parent completion against disposable voter copies.

use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
use nabedra_container_apps::types::{Command, Entry, JobRunId, JobRunState, MachineId, Outcome};
use std::path::Path;

fn apply(store: &StateStore, at: i64, term: u64, command: Command) -> Outcome {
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
    store
        .apply_raft_entries(&[entry])
        .unwrap()
        .pop()
        .unwrap()
        .unwrap()
}

fn main() {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [scenario, database, run_id, job, at, machine] = args.as_slice() else {
        panic!("usage: replay SCENARIO DB RUN_ID JOB AT_MS MACHINE");
    };
    let store = StateStore::open(Path::new(database)).unwrap();
    let at = at.parse::<i64>().unwrap();
    let run = JobRunId(run_id.to_owned());
    let machine = MachineId(machine.parse::<u64>().unwrap());
    match scenario.as_str() {
        "dispatch" => {
            let label = job.strip_suffix("-a").unwrap();
            apply(
                &store,
                at,
                999,
                Command::SetMachineState {
                    id: machine,
                    state: None,
                    reachable: None,
                    joined: None,
                    labels: Some([(label.to_owned(), "yes".to_owned())].into()),
                },
            );
            let first = Command::DispatchEventJob {
                run,
                attempt: 1,
                machine: Some(machine),
                key: None,
            };
            let once = apply(&store, at, 999, first.clone());
            let duplicate = apply(&store, at + 1, 1000, first.clone());
            let repeated = apply(&store, at + 2, 1000, first);
            assert_eq!(once, Outcome::Done);
            assert_eq!(duplicate, Outcome::Ignored);
            assert_eq!(repeated, Outcome::Ignored);
        }
        "complete" | "complete-attempt-identity" => {
            if scenario == "complete-attempt-identity" {
                let result = std::process::Command::new("python3")
                    .args([
                        "-c",
                        "import sqlite3,sys; sqlite3.connect(sys.argv[1]).execute('DROP INDEX event_job_once')",
                        database,
                    ])
                    .status()
                    .unwrap();
                assert!(result.success());
            }
            let result = apply(
                &store,
                at,
                999,
                Command::RecordJobAttempt {
                    app: "_crons".to_owned(),
                    job: job.to_owned(),
                    run,
                    attempt: 1,
                    state: JobRunState::Succeeded,
                    machine: Some(machine),
                    cron: None,
                },
            );
            assert_eq!(result, Outcome::Done);
        }
        other => panic!("unknown replay scenario {other:?}"),
    }
}
