#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
use nabedra_container_apps::types::*;
use std::path::Path;
use std::time::Duration;
use support::{Cluster, NodeOpts, wait_until};

const TYPES: &[&str] = &[
    event_type::VOLUME_CREATED,
    event_type::VOLUME_ATTACHED,
    event_type::VOLUME_FAILED,
    event_type::VOLUME_DETACHED,
    event_type::VOLUME_DELETED,
];

fn apply(store: &StateStore, term: u64, command: Command) -> Outcome {
    let idx = store.reader().applied() + 1;
    store
        .apply_raft_entries(&[RaftApplyEntry {
            idx,
            term,
            membership_idx: None,
            entry: Entry {
                at: now_ms(),
                idempotency: None,
                command,
            },
        }])
        .unwrap()
        .remove(0)
        .unwrap()
}

fn detached(store: &StateStore) -> usize {
    store
        .reader()
        .events(0, &[event_type::VOLUME_DETACHED.into()], 100)
        .unwrap()
        .into_iter()
        .filter(|event| event.data["app"] == "volume-receipt" && event.data["volume"] == "good")
        .count()
}

fn check_late_detach(snapshot: &Path) {
    let conn = rusqlite::Connection::open(snapshot).unwrap();
    let (machine, instance, generation, allocated_at, resource_app, volume, version, container) =
        conn.query_row(
            "SELECT machine, instance, generation, allocated_at, resource_app, volume, version, container
             FROM observed_volume WHERE volume = 'good' AND effect = 'attached'",
            [],
            |r| Ok((
                r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)?,
                r.get::<_, i64>(3)?, r.get(4)?, r.get(5)?, r.get::<_, i64>(6)?, r.get(7)?,
            )),
        ).unwrap();
    drop(conn);
    let machine = machine.parse().unwrap();
    let instance: InstanceId = instance.parse().unwrap();
    let (generation, allocated_at, version) =
        (generation as u64, allocated_at as u64, version as u64);
    let store = StateStore::open(snapshot).unwrap();
    apply(
        &store,
        10,
        Command::SetMachineState {
            id: machine,
            state: None,
            reachable: Some(false),
            joined: None,
            labels: None,
        },
    );
    apply(
        &store,
        10,
        Command::Release {
            instance: instance.clone(),
            generation,
            confirmed: false,
            allocated_at: None,
        },
    );
    assert!(
        store
            .reader()
            .allocations_of_machine(machine)
            .unwrap()
            .iter()
            .all(|row| row.instance != instance)
    );
    assert_eq!(
        detached(&store),
        0,
        "worker loss incorrectly invented a detach"
    );
    drop(store);

    let store = StateStore::open(snapshot).unwrap();
    let old = VolumeReceipt {
        allocation: PodStartReceipt {
            instance,
            generation,
            allocated_at,
        },
        binding: VolumeBindingReceipt {
            resource_app,
            volume,
            version,
        },
        container: Some(container),
        effect: VolumeEffect::Detached,
    };
    let mut stale = old.clone();
    stale.binding.version += 1;
    assert!(matches!(
        apply(
            &store,
            11,
            Command::RecordVolumeReceipt {
                machine,
                receipt: stale
            }
        ),
        Outcome::Ignored
    ));
    let detached_old = Command::RecordVolumeReceipt {
        machine,
        receipt: old,
    };
    assert!(
        matches!(apply(&store, 11, detached_old.clone()), Outcome::Done),
        "exact retired volume receipt was not accepted after the allocation left"
    );
    assert!(matches!(apply(&store, 12, detached_old), Outcome::Ignored));
    assert_eq!(detached(&store), 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn volume_events_require_installed_mount_and_confirmed_removal() {
    let mut cluster = Cluster::new(73).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    wait_until(
        Duration::from_secs(20),
        "workers received volume receipt capability",
        || async {
            cluster
                .nodes
                .iter()
                .all(|node| {
                    node.cluster()
                        .view
                        .current()
                        .is_some_and(|view| view.extra["volume_receipts_v1"] == true)
                })
                .then_some(())
        },
    )
    .await;
    let evidence = tempfile::tempdir().unwrap();
    let missing = evidence.path().join("missing-operator-base");
    let mut app = support::app(
        "volume-receipt",
        &[
            ("good", "fixture:good", 1, 0.1, "1Mi"),
            ("bad", "fixture:bad", 1, 0.1, "1Mi"),
        ],
    );
    app.volumes = vec![
        Volume {
            name: "good".into(),
            kind: VolumeType::Ephemeral,
            ..Default::default()
        },
        Volume {
            name: "bad".into(),
            kind: VolumeType::Persistent,
            driver: StorageDriver {
                name: "hostpath".into(),
                config: [("path".into(), missing.to_str().unwrap().into())].into(),
            },
            ..Default::default()
        },
    ];
    for pod in &mut app.pods {
        pod.mounts.push(Mount {
            volume: pod.name.clone(),
            path: "/observed".into(),
            read_only: false,
        });
    }
    let admin = cluster.admin().await;
    let blueprint = Blueprint {
        apps: vec![app],
        ..Default::default()
    };
    admin.apply(&blueprint, None, None).await.unwrap();
    let read = |volume: &'static str| {
        let admin = &admin;
        async move {
            admin.events(0, TYPES).await.ok().map(|events| {
                events
                    .into_iter()
                    .filter(|event| {
                        event.data["app"] == "volume-receipt" && event.data["volume"] == volume
                    })
                    .map(|event| event.event_type)
                    .collect::<Vec<_>>()
            })
        }
    };
    wait_until(
        Duration::from_secs(10),
        "missing committed volume.created before runtime observation",
        || async {
            let good = read("good").await?;
            let bad = read("bad").await?;
            (good
                .first()
                .is_some_and(|kind| kind == event_type::VOLUME_CREATED)
                && bad
                    .first()
                    .is_some_and(|kind| kind == event_type::VOLUME_CREATED))
            .then_some(())
        },
    )
    .await;
    wait_until(
        Duration::from_secs(20),
        "positive control did not start a container with the requested bind and mount identity",
        || async {
            cluster
                .world
                .running_of("volume-receipt/good/0")
                .iter()
                .any(|container| {
                    container.spec.labels.contains_key("nca.volume_refs")
                        && container
                            .spec
                            .binds
                            .iter()
                            .any(|bind| bind.target == "/observed")
                })
                .then_some(())
        },
    )
    .await;
    wait_until(
        Duration::from_secs(20),
        "missing volume.attached after successful mounted start",
        || async {
            (read("good").await? == [event_type::VOLUME_CREATED, event_type::VOLUME_ATTACHED])
                .then_some(())
        },
    )
    .await;
    wait_until(
        Duration::from_secs(20),
        "missing volume.failed after missing operator base",
        || async {
            (read("bad").await? == [event_type::VOLUME_CREATED, event_type::VOLUME_FAILED])
                .then_some(())
        },
    )
    .await;
    assert!(!missing.exists());
    admin.apply(&blueprint, None, None).await.unwrap();
    assert_eq!(
        read("good").await.unwrap(),
        [event_type::VOLUME_CREATED, event_type::VOLUME_ATTACHED]
    );
    assert_eq!(
        read("bad").await.unwrap(),
        [event_type::VOLUME_CREATED, event_type::VOLUME_FAILED]
    );
    let snapshot = evidence.path().join("attached.db");
    let leader = cluster.leader().await;
    let conn = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    conn.busy_timeout(Duration::from_secs(5)).unwrap();
    conn.execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
        .unwrap();
    drop(conn);
    admin.scale("volume-receipt", "good", 0).await.unwrap();
    wait_until(
        Duration::from_secs(20),
        "missing volume.detached after exact container removal",
        || async {
            (read("good").await?
                == [
                    event_type::VOLUME_CREATED,
                    event_type::VOLUME_ATTACHED,
                    event_type::VOLUME_DETACHED,
                ])
            .then_some(())
        },
    )
    .await;
    cluster.shutdown_all().await;
    check_late_detach(&snapshot);
}
