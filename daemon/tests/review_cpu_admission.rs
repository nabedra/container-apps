//! The planner may reserve conservatively while existing Raft entries retain their charge.

use nabedra_container_apps::{
    contract::wire::Scope,
    scheduler::{DigestMap, pending_for_room, schedule},
    state::{RaftApplyEntry, StateStore},
    types::*,
};
use std::collections::BTreeMap;

const AT: Millis = 1_800_000_000_000;
const DIGEST: &str = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
const MACHINE: MachineId = MachineId(1);

fn resources(cpu: f64) -> Resources {
    Resources {
        cpu: Some(cpu),
        ..Resources::default()
    }
}

fn pod(name: &str, replicas: u32, cpu: f64) -> Pod {
    Pod {
        name: name.into(),
        image: format!("fixture/web@{DIGEST}"),
        replicas,
        resources: Some(resources(cpu)),
        ..Pod::default()
    }
}

fn allocate(pod: &str, ordinal: u32) -> Command {
    Command::Allocate {
        instance: InstanceId::new(pod, "main", ordinal),
        machine: MACHINE,
        generation: 1,
        digest: DIGEST.into(),
    }
}

// Seed the scheduler's materialized inputs directly. The fractional charges are
// internal boundary cases, independent of validation of a public declaration.
fn fixture(path: &std::path::Path) -> StateStore {
    drop(StateStore::open(path).unwrap());
    let conn = rusqlite::Connection::open(path).unwrap();
    let insert = |kind: &str, parent: &str, name: &str, spec: serde_json::Value| {
        conn.execute(
            "INSERT INTO resource (kind, app, name, spec, generation, version)
             VALUES (?1, ?2, ?3, ?4, 1, 1)",
            [kind, parent, name, &spec.to_string()],
        )
        .unwrap();
    };
    for (app, replicas, cpu) in [
        ("half", 3, 0.0005),
        ("fraction", 1, 0.0011),
        ("quarter", 1, 0.25),
        ("tiny", 2, 0.0001),
    ] {
        insert(
            "app",
            "",
            app,
            serde_json::json!(App {
                name: app.into(),
                ..App::default()
            }),
        );
        insert(
            "pod",
            app,
            "main",
            serde_json::json!(pod("main", replicas, cpu)),
        );
    }
    // A manual job pins its execution spec from the declaration when the run starts.
    let declared = serde_json::json!({
        "cron_id": "batch",
        "pod_spec": {"image": format!("fixture/web@{DIGEST}"), "cpu": 0.0001, "memory": 1024},
    });
    conn.execute(
        "INSERT INTO decl (kind, id, declared, normalized_hash, revision)
         VALUES ('cron', 'batch', ?1, zeroblob(32), 1)",
        [declared.to_string()],
    )
    .unwrap();
    conn.execute("INSERT INTO job_identity VALUES ('batch', 1)", [])
        .unwrap();
    insert(
        "job",
        "_crons",
        "batch",
        serde_json::json!(Job {
            name: "batch".into(),
            image: format!("fixture/web@{DIGEST}"),
            resources: Some(Resources {
                memory: Some("1024".into()),
                ..resources(0.0001)
            }),
            ..Job::default()
        }),
    );
    drop(conn);
    StateStore::open(path).unwrap()
}

fn commands() -> Vec<Command> {
    let token = TokenId("fixture-enrollment".into());
    let capacity = Quantity {
        cpu_milli: 256,
        memory_bytes: 32 * 1024 * 1024,
        ..Quantity::default()
    };
    let settings = ClusterSettings {
        id: uuid::Uuid::from_u128(1),
        name: "fixture".into(),
        pod_cidr: "10.80.0.0/16".parse().unwrap(),
        machine_prefix: 24,
    };
    vec![
        Command::InitializeCluster { settings },
        Command::PutToken {
            id: token.clone(),
            hash: vec![1; 32],
            expires_at: Some(AT + 600_000),
            uses_left: Some(1),
            grant: TokenGrant::active(Scope::JoinAsController, Labels::new()),
        },
        Command::RegisterMachine {
            install_id: uuid::Uuid::from_u128(2),
            token,
            recipient_key: "ab".repeat(32),
            info: MachineInfo {
                hostname: "fixture".into(),
                addresses: vec![],
                advertise: "127.0.0.1:7400".parse().unwrap(),
                architecture: "amd64".into(),
                operating_system: "linux".into(),
                daemon_version: "fixture".into(),
                capacity,
                allocatable: capacity,
                facts: Default::default(),
                reserve: Default::default(),
                labels: BTreeMap::new(),
                cell: None,
                ingress: false,
            },
        },
        Command::SetMachineState {
            id: MACHINE,
            state: Some(OperationalState::Active),
            reachable: Some(true),
            joined: Some(true),
            labels: None,
        },
        allocate("half", 0),
        allocate("half", 1),
        allocate("half", 2),
        allocate("fraction", 0),
        allocate("quarter", 0),
        Command::RecordJobAttempt {
            app: "_crons".into(),
            job: "batch".into(),
            run: JobRunId("fixed-run".into()),
            attempt: 1,
            state: JobRunState::Pending,
            machine: Some(MACHINE),
            cron: None,
        },
    ]
}

fn serialized(commands: impl IntoIterator<Item = Command>) -> Vec<Vec<u8>> {
    commands
        .into_iter()
        .map(|command| {
            serde_json::to_vec(&Entry {
                at: AT,
                idempotency: None,
                command,
            })
            .unwrap()
        })
        .collect()
}

fn apply(store: &StateStore, entries: &[Vec<u8>]) {
    let initial = store.reader().applied();
    let entries: Vec<_> = entries
        .iter()
        .enumerate()
        .map(|(i, data)| RaftApplyEntry {
            idx: initial + i as u64 + 1,
            term: 1,
            membership_idx: None,
            entry: serde_json::from_slice(data).unwrap(),
        })
        .collect();
    let results = store.apply_raft_entries(&entries).unwrap();
    assert_eq!(results.len(), entries.len());
    for (entry, reply) in entries.iter().zip(results) {
        assert!(reply.is_ok(), "{:?}: {reply:?}", entry.entry.command);
    }
}

#[test]
fn serialized_allocations_and_jobs_replay_with_original_charges() {
    let dir = tempfile::tempdir().unwrap();
    let mut commands = commands();
    commands.extend([allocate("tiny", 0), allocate("tiny", 1)]);
    let entries = serialized(commands);
    let log_digest = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, &entries.concat());
    let mut previous = None;
    for name in ["first.db", "replay.db"] {
        let store = fixture(&dir.path().join(name));
        apply(&store, &entries);
        assert_eq!(store.reader().applied(), entries.len() as u64);
        let rows = store.reader().snapshot().unwrap().allocations;
        let snapshot: Vec<_> = rows
            .iter()
            .map(|row| (&row.instance, row.machine, row.cpu_milli, row.ip))
            .collect();
        let snapshot = serde_json::to_vec(&snapshot).unwrap();
        if let Some(previous) = &previous {
            assert_eq!(&snapshot, previous);
        } else {
            previous = Some(snapshot);
        }
        let charges: BTreeMap<_, _> = rows
            .iter()
            .map(|row| (row.instance.to_string(), row.cpu_milli))
            .collect();
        assert_eq!(charges["fraction/main/0"], 1);
        assert_eq!(charges["tiny/main/0"], 0);
        assert_eq!(charges["tiny/main/1"], 0);
        assert_eq!(charges["_crons/batch.fixed-run/1"], 0);
        assert_eq!(charges.values().sum::<u64>(), 254);
    }
    let applied_digest = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, &previous.unwrap());
    eprintln!(
        "entries={} log_sha256={} outcome_sha256={} cpu_charged=254",
        entries.len(),
        hex::encode(log_digest),
        hex::encode(applied_digest),
    );
}

#[test]
fn planner_admits_the_last_millicore_once_across_successive_passes() {
    let dir = tempfile::tempdir().unwrap();
    let store = fixture(&dir.path().join("planner.db"));
    apply(&store, &serialized(commands()));
    let snapshot = store.reader().snapshot().unwrap();
    let digests: DigestMap = snapshot
        .pods
        .iter()
        .map(|(app, pod, generation)| ((app.clone(), pod.name.clone(), *generation), DIGEST.into()))
        .collect();
    let first = schedule(&snapshot, &digests, AT);
    let placements: Vec<_> = first
        .iter()
        .filter(|command| matches!(command, Command::Allocate { .. }))
        .collect();
    assert_eq!(placements, vec![&allocate("tiny", 0)]);
    // 1.1.0: the scheduler emits no event itself (`capacity.required` is gone; the shortage
    // task turns the pods pending for room into `capacity.needed`). The pod that did not fit
    // is reported by `pending_for_room` with the one millicore it asked for.
    let unplaced = pending_for_room(&snapshot);
    assert_eq!(
        unplaced
            .iter()
            .map(|p| (p.instance.to_string(), p.request.cpu_milli))
            .collect::<Vec<_>>(),
        vec![("tiny/main/1".to_string(), 1)],
    );
    apply(&store, &serialized(first));
    let snapshot = store.reader().snapshot().unwrap();
    assert_eq!(
        snapshot
            .allocations
            .iter()
            .find(|row| row.instance == InstanceId::new("tiny", "main", 0))
            .unwrap()
            .cpu_milli,
        0,
    );
    let next = schedule(&snapshot, &digests, AT);
    assert!(
        !next
            .iter()
            .any(|command| matches!(command, Command::Allocate { .. }))
    );
}
