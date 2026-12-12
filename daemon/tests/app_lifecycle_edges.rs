#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::api::peer::fixture_legacy_lifecycle_peer;
use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
use nabedra_container_apps::types::*;
use std::path::Path;
use support::{Cluster, NodeOpts};

struct AppStore {
    store: StateStore,
    idx: u64,
    membership: u64,
    last: Option<RaftApplyEntry>,
}

impl AppStore {
    fn apply(&mut self, command: Command) -> Outcome {
        self.idx += 1;
        let entry = RaftApplyEntry {
            idx: self.idx,
            term: 1,
            membership_idx: Some(self.membership),
            entry: Entry {
                at: self.idx as i64,
                idempotency: None,
                command,
            },
        };
        let outcome = self
            .store
            .apply_raft_entries(std::slice::from_ref(&entry))
            .unwrap()
            .remove(0)
            .unwrap();
        self.last = Some(entry);
        outcome
    }

    fn status(&mut self, row: &AllocationRecord, allocated_at: u64, status: InstanceStatus) {
        self.apply(Command::RecordStatus {
            instance: row.instance.clone(),
            generation: row.generation,
            machine: row.machine,
            allocated_at,
            status,
        });
    }

    fn alloc(&mut self, name: &str, machine: MachineId) -> AllocationRecord {
        let instance = InstanceId::new("receipt", name, 0);
        let generation = self
            .store
            .reader()
            .resource(Kind::Pod, Some("receipt"), name)
            .unwrap()
            .unwrap()
            .generation;
        self.apply(Command::Allocate {
            instance: instance.clone(),
            machine,
            generation,
            digest: ImageDigest(format!("sha256:{:064x}", generation)),
        });
        self.store
            .reader()
            .allocations_of_machine(machine)
            .unwrap()
            .into_iter()
            .find(|row| row.instance == instance && row.generation == generation)
            .unwrap()
    }

    fn release(&mut self, row: &AllocationRecord) {
        for confirmed in [false, true] {
            self.apply(Command::Release {
                instance: row.instance.clone(),
                generation: row.generation,
                confirmed,
                allocated_at: confirmed.then_some(row.allocated_at),
            });
        }
    }

    fn blueprint(&mut self, image: &str) -> u64 {
        let blueprint = Blueprint {
            apps: vec![support::app(
                "receipt",
                &[
                    ("first", image, 1, 0.1, "1Mi"),
                    ("second", "fixture:second", 1, 0.1, "1Mi"),
                ],
            )],
            ..Default::default()
        };
        match self.apply(Command::ApplyBlueprint {
            blueprint,
            expected_revision: None,
            prune: false,
        }) {
            Outcome::Revision { revision, .. } => revision,
            other => panic!("unexpected blueprint outcome {other:?}"),
        }
    }
}

const TYPES: &[&str] = &[
    event_type::APP_READY,
    event_type::APP_DEGRADED,
    event_type::APP_STOPPED,
    event_type::BLUEPRINT_APPLIED,
    event_type::BLUEPRINT_FAILED,
    event_type::BLUEPRINT_RECONCILED,
];

fn events(store: &StateStore) -> Vec<(String, serde_json::Value)> {
    store
        .reader()
        .events(
            0,
            &TYPES
                .iter()
                .map(|name| name.to_string())
                .collect::<Vec<_>>(),
            1_000,
        )
        .unwrap()
        .into_iter()
        .map(|e| (e.event_type, e.data))
        .collect()
}

fn immutable_revisions(snapshot: &Path, path: &Path, members: &[MachineId], seed: usize) {
    std::fs::copy(snapshot, path).unwrap();
    let store = StateStore::open(path).unwrap();
    let idx = store.reader().applied();
    let mut fixture = AppStore {
        store,
        idx,
        membership: 42,
        last: None,
    };
    let m1 = members[seed % members.len()];
    let m2 = members[(seed + 1) % members.len()];
    let original = fixture.blueprint("fixture:first");
    let first = fixture.alloc("first", m1);
    let second = fixture.alloc("second", m1);
    fixture.status(&first, first.allocated_at, InstanceStatus::Failed);
    fixture.status(&first, first.allocated_at, InstanceStatus::Failed);
    fixture.status(&second, second.allocated_at, InstanceStatus::Ready);
    fixture.status(&first, first.allocated_at, InstanceStatus::Ready);
    fixture.status(&first, first.allocated_at - 1, InstanceStatus::Failed);
    fixture.status(&first, first.allocated_at, InstanceStatus::Failed);
    fixture.status(&first, first.allocated_at, InstanceStatus::Failed);
    fixture.status(&first, first.allocated_at, InstanceStatus::Ready);
    assert_eq!(fixture.blueprint("fixture:first"), original);
    let updated = fixture.blueprint("fixture:new");
    assert_eq!(updated, original + 1);
    let new = fixture.alloc("first", m2);
    fixture.status(&new, new.allocated_at, InstanceStatus::Ready);
    assert_eq!(
        events(&fixture.store)
            .iter()
            .filter(|(kind, _)| kind == event_type::BLUEPRINT_RECONCILED)
            .count(),
        1,
        "revision reconciled while an old allocation still held",
    );
    fixture.release(&first);
    fixture.apply(Command::SetStopped {
        app: "receipt".into(),
        pod: None,
        stopped: true,
        observed_at: None,
    });
    assert!(
        !events(&fixture.store)
            .iter()
            .any(|(kind, _)| kind == event_type::APP_STOPPED)
    );
    fixture.release(&new);
    fixture.release(&second);
    fixture.apply(Command::PutResource {
        kind: Kind::App,
        app: None,
        name: "empty".into(),
        spec: serde_json::to_value(support::app(
            "empty",
            &[("idle", "fixture:idle", 0, 0.1, "1Mi")],
        ))
        .unwrap(),
        expected_version: None,
        observed_at: None,
    });
    let replay = fixture.last.take().unwrap();
    let repeated = fixture.store.apply_raft_entries(&[replay]).unwrap();
    assert!(matches!(repeated.as_slice(), [Ok(Outcome::Ignored)]));
    drop(fixture.store);
    let store = StateStore::open(path).unwrap();
    let rev = |kind: &str, revision| (kind.to_owned(), serde_json::json!({"revision": revision}));
    // 1.1.0 (docs/api/v2.md §12.2): app events carry `app_id`, not `app`; `app.ready` and
    // `app.degraded` also carry the generation and the pod counts. The degraded `message` is
    // free text: it must be there, and is compared apart from the rest.
    let app = |kind: &str, extra: serde_json::Value| {
        let mut data = serde_json::json!({"app_id": "receipt"});
        if let Some(extra) = extra.as_object() {
            data.as_object_mut().unwrap().extend(extra.clone());
        }
        (kind.to_owned(), data)
    };
    let ready = || {
        app(
            event_type::APP_READY,
            serde_json::json!({"generation": 1, "ready_pods": 2}),
        )
    };
    let mut committed = events(&store);
    for (kind, data) in &mut committed {
        if kind == event_type::APP_DEGRADED {
            let message = data.as_object_mut().unwrap().remove("message");
            assert!(
                message.is_some_and(|m| m.as_str().is_some_and(|m| !m.is_empty())),
                "app.degraded carries a message"
            );
        }
    }
    assert_eq!(
        committed,
        [
            rev(event_type::BLUEPRINT_APPLIED, original),
            rev(event_type::BLUEPRINT_FAILED, original),
            ready(),
            rev(event_type::BLUEPRINT_RECONCILED, original),
            app(
                event_type::APP_DEGRADED,
                serde_json::json!({"generation": 1, "ready_pods": 1, "desired_pods": 2}),
            ),
            ready(),
            rev(event_type::BLUEPRINT_APPLIED, updated),
            rev(event_type::BLUEPRINT_RECONCILED, updated),
            app(event_type::APP_STOPPED, serde_json::json!({})),
        ],
        "committed app and blueprint edges differ",
    );
    println!("COR-103 seed={seed} committed app/blueprint edges matched");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn app_edges_are_fenced_and_replay_safe() {
    let mut cluster = Cluster::new(64).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    fixture_legacy_lifecycle_peer(Some(cluster.nodes[1].advertise()));
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let legacy = (0..3).find(|node| *node != leader).unwrap();
    fixture_legacy_lifecycle_peer(Some(cluster.nodes[legacy].advertise()));
    let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
    let membership_idx = raft.membership_index().unwrap();
    let command = Command::ActivateLifecycleEvents { membership_idx };
    let rejected = raft.propose(command.clone(), None).await.unwrap_err();
    assert_eq!(rejected.code, ErrorCode::Unavailable);
    assert!(rejected.message.contains("x-nca-lifecycle-events"));
    let directory = tempfile::tempdir().unwrap();
    let before_activation = directory.path().join("before-activation.db");
    let snapshot = directory.path().join("pre-workload.db");
    let state = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    state
        .busy_timeout(std::time::Duration::from_secs(5))
        .unwrap();
    state
        .execute("VACUUM INTO ?1", [before_activation.to_str().unwrap()])
        .unwrap();
    fixture_legacy_lifecycle_peer(None);
    let result = raft.propose(command, None).await.unwrap().unwrap();
    assert!(matches!(result, Outcome::Done | Outcome::Ignored));
    state
        .execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
        .unwrap();
    drop(state);
    let installed = directory.path().join("install-check.db");
    std::fs::copy(&snapshot, &installed).unwrap();
    let installed = StateStore::open(&installed).unwrap();
    assert!(
        installed
            .install(&before_activation)
            .unwrap_err()
            .message
            .contains("lifecycle event protocol")
    );
    drop(installed);
    let members: Vec<_> = cluster.nodes.iter().map(|node| node.id()).collect();
    cluster.shutdown_all().await;
    let failed = (0..20)
        .filter(|seed| {
            std::panic::catch_unwind(|| {
                immutable_revisions(
                    &snapshot,
                    &directory.path().join(format!("case-{seed}.db")),
                    &members,
                    *seed,
                );
            })
            .is_err()
        })
        .count();
    assert_eq!(failed, 0, "{failed} seeded app lifecycle scenarios failed");
}
