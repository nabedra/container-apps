#![cfg(feature = "integration-faults")]

//! Public lifecycle checks for the follow-up worker event causes.

mod support;

use nabedra_container_apps::{
    state::{RaftApplyEntry, StateStore},
    types::*,
};
use serde_json::Value;
use std::path::Path;
use std::time::Duration;
use support::{Cluster, LONG, NodeOpts, wait_until};

async fn three_voters(test_id: u8) -> Cluster {
    let mut cluster = Cluster::new(test_id).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    cluster
}

const APP: &str = "job-mount";
const JOB: &str = "work";
const JOBS: &str = "/v1/apps/job-mount/jobs";
const TEST_VOLUME: &str = "data";

fn commit(store: &StateStore, term: u64, command: Command) -> Outcome {
    let idx = store.reader().applied() + 1;
    store
        .apply_raft_entries(&[RaftApplyEntry {
            idx,
            term,
            membership_idx: None,
            entry: Entry {
                at: now_ms(),
                command,
                idempotency: None,
            },
        }])
        .unwrap()
        .remove(0)
        .unwrap()
}

fn verify_retired(path: &Path, owner: MachineId, other: MachineId) {
    let store = StateStore::open(path).unwrap();
    let version = store
        .reader()
        .resource(Kind::Volume, Some(APP), TEST_VOLUME)
        .unwrap()
        .unwrap()
        .version;
    for seed in 0..20 {
        let run = JobRunId(format!("late-mount-{seed}"));
        let attempt = |attempt, state, machine| Command::RecordJobAttempt {
            app: APP.into(),
            job: JOB.into(),
            run: run.clone(),
            attempt,
            state,
            machine,
            cron: None,
        };
        commit(&store, 1, attempt(1, JobRunState::Pending, Some(owner)));
        let instance = InstanceId::new(APP, format!("{JOB}.{run}"), 1);
        let allocation = store
            .reader()
            .allocations_of_machine(owner)
            .unwrap()
            .into_iter()
            .find(|row| row.instance == instance)
            .unwrap();
        let attach = VolumeReceipt {
            allocation: PodStartReceipt {
                instance,
                generation: allocation.generation,
                allocated_at: allocation.allocated_at,
            },
            binding: VolumeBindingReceipt {
                resource_app: APP.into(),
                volume: TEST_VOLUME.into(),
                version,
            },
            container: Some(format!("mounted-{seed}")),
            effect: VolumeEffect::Attached,
        };
        let mut detach = attach.clone();
        detach.effect = VolumeEffect::Detached;
        let submit = |machine, term, receipt| {
            commit(
                &store,
                term,
                Command::RecordVolumeReceipt { machine, receipt },
            )
        };
        commit(&store, 1, attempt(1, JobRunState::Failed, Some(owner)));
        commit(&store, 2, attempt(2, JobRunState::Pending, Some(other)));
        assert!(matches!(submit(owner, 2, detach.clone()), Outcome::Ignored));
        assert!(matches!(submit(other, 2, attach.clone()), Outcome::Ignored));
        let mut wrong = attach.clone();
        wrong.binding.version += 1;
        assert!(
            matches!(submit(owner, 2, wrong), Outcome::Ignored),
            "COR-104 receipt used the wrong volume version"
        );
        let mut wrong = attach.clone();
        wrong.allocation.allocated_at += 1;
        assert!(matches!(submit(owner, 2, wrong), Outcome::Ignored));
        assert!(
            matches!(submit(owner, 2, attach.clone()), Outcome::Done),
            "COR-104 late exact attachment lost its committed grant"
        );
        assert!(matches!(submit(owner, 2, attach.clone()), Outcome::Ignored));
        let mut wrong = detach.clone();
        wrong.container = Some("other-container".into());
        assert!(matches!(submit(owner, 2, wrong), Outcome::Ignored));
        assert!(matches!(submit(owner, 2, detach.clone()), Outcome::Done));
        commit(&store, 2, attempt(2, JobRunState::Cancelled, Some(other)));
        let kinds = [
            event_type::VOLUME_ATTACHED.to_string(),
            event_type::VOLUME_DETACHED.to_string(),
        ];
        let reader = store.reader();
        let before = reader.event_floor().unwrap().saturating_sub(1);
        let effects: Vec<_> = store
            .reader()
            .events(before, &kinds, 960)
            .unwrap()
            .into_iter()
            .filter(|event| event.data["instance"] == attach.allocation.instance.to_string())
            .collect();
        assert_eq!(effects.len(), 2);
        assert_eq!(effects[0].event_type, event_type::VOLUME_ATTACHED);
        assert_eq!(effects[1].event_type, event_type::VOLUME_DETACHED);
        let trim = if store.reader().webhook_protocol_active().unwrap() {
            Command::WebhookProtocol {
                action: WebhookCommand::Trim {
                    cutoff: effects[1].ts + 1,
                },
            }
        } else {
            Command::TrimEvents {
                before: effects[1].seq + 1,
            }
        };
        commit(&store, 3, trim);
        let floor = reader.event_floor().unwrap();
        assert!(
            floor > effects[1].seq,
            "the receipt history was not trimmed"
        );
        assert!(reader.events(floor - 1, &kinds, 960).unwrap().is_empty());
        assert!(matches!(submit(owner, 3, attach), Outcome::Ignored));
        assert!(matches!(submit(owner, 3, detach), Outcome::Ignored));
        eprintln!(
            "COR-104 seed={seed} delayed exact mount survived retirement and rejected wrong authority through retry, cancel and trim"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor104_job_mount_records_attachment_and_exact_removal() {
    let mut cluster = three_voters(81).await;
    let admin = cluster.admin().await;
    let world = cluster.world.clone();
    wait_until(
        LONG,
        "workers received job volume receipt capability",
        || async {
            cluster
                .nodes
                .iter()
                .all(|node| {
                    node.cluster().view.current().is_some_and(|view| {
                        view.extra
                            .get("job_volume_receipts_v1")
                            .and_then(Value::as_bool)
                            == Some(true)
                    })
                })
                .then_some(())
        },
    )
    .await;
    // Let this runtime fixture observe its physical bind in a regular reconciliation pass.
    // The storage cases below separately retire the attempt before sending any mount receipt.
    world.exit_after("fixtures/mounted-job", 0, Duration::from_secs(2));
    let job = Job {
        name: JOB.into(),
        image: "fixtures/mounted-job:1".into(),
        mounts: vec![Mount {
            volume: TEST_VOLUME.into(),
            path: "/observed".into(),
            read_only: false,
        }],
        retries: 1,
        ..Default::default()
    };
    let application = App {
        name: APP.into(),
        jobs: vec![job],
        volumes: vec![Volume {
            name: TEST_VOLUME.into(),
            kind: VolumeType::Ephemeral,
            ..Default::default()
        }],
        ..Default::default()
    };
    admin
        .apply(
            &Blueprint {
                apps: vec![application],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let answer = admin
        .post(&format!("{JOBS}/{JOB}:run"), Value::Null)
        .await
        .unwrap();
    let run = answer["id"].as_str().unwrap();
    let instance = format!("{APP}/work.{run}/1");
    let path = format!("{JOBS}/{run}");
    let events = wait_until(
        LONG,
        "COR-104 mounted job lacked exact attach and detach",
        || async {
            let reply: Value = admin.get(&path).await.ok()?;
            if reply["state"] != "succeeded" {
                return None;
            }
            let types = [event_type::VOLUME_ATTACHED, event_type::VOLUME_DETACHED];
            let observed: Vec<_> = admin
                .events(0, &types)
                .await
                .ok()?
                .into_iter()
                .filter(|event| {
                    event.data["instance"] == instance && event.data["volume"] == TEST_VOLUME
                })
                .collect();
            (observed.len() >= 2).then_some(observed)
        },
    )
    .await;
    assert_eq!(events.len(), 2);
    assert_eq!(events[0].event_type, event_type::VOLUME_ATTACHED);
    assert_eq!(events[1].event_type, event_type::VOLUME_DETACHED);
    assert_eq!(events[0].data["machine"], events[1].data["machine"]);
    assert_eq!(events[0].data["generation"], 1);
    let containers: Vec<_> = world
        .containers()
        .into_iter()
        .filter(|container| container.alloc().as_deref() == Some(instance.as_str()))
        .collect();
    assert_eq!(containers.len(), 1);
    let container = &containers[0];
    assert!(
        container
            .spec
            .binds
            .iter()
            .any(|bind| bind.target == "/observed")
    );
    assert!(
        container.removed,
        "detach requires observed runtime removal"
    );
    eprintln!("COR-104 each mounted job event names its exact attempt and real container outcome");
    let leader = cluster.leader().await;
    let dir = tempfile::tempdir().unwrap();
    let sample = dir.path().join("committed-job-mount.db");
    let conn = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    conn.execute("VACUUM INTO ?1", [sample.to_str().unwrap()])
        .unwrap();
    drop(conn);
    verify_retired(&sample, cluster.nodes[0].id(), cluster.nodes[1].id());
    cluster.shutdown_all().await;
}
