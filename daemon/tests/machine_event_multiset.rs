#![cfg(feature = "integration-faults")]

//! COR-105 cause inventory through five simulated daemons with real committed membership.

mod support;

use nabedra_container_apps::{Lifecycle, NodeConfig, types::*};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::Duration;
use support::{Admin, Cluster, LONG, NodeOpts, wait_until};

const CELL: &str = "complete-cell";
const POLICY: &str = "complete-idle";
const APP: &str = "drain-work";

type Inventory = BTreeMap<(String, String), u32>;

fn add(counts: &mut Inventory, kind: &str, subject: &str) {
    *counts
        .entry((kind.to_string(), subject.to_string()))
        .or_default() += 1;
}

async fn observe(admin: &Admin, kind: &str, key: &str, subject: &str) -> Event {
    wait_until(LONG, &format!("{kind} naming {subject}"), || async {
        admin
            .events(0, &[kind])
            .await
            .ok()?
            .into_iter()
            .find(|row| row.data[key] == subject)
    })
    .await
}

fn local(cluster: &Cluster, node: usize, after: u64) -> Vec<(u64, String, Value)> {
    let c = support::db::open(&cluster.nodes[node].cfg.local_db()).unwrap();
    let mut query = c
        .prepare("SELECT seq, type, data FROM local_event WHERE seq > ?1 ORDER BY seq")
        .unwrap();
    query
        .query_map([i64::try_from(after).unwrap()], |row| {
            let body: String = row.get(2)?;
            Ok((
                row.get::<_, i64>(0)? as u64,
                row.get(1)?,
                serde_json::from_str(&body).unwrap(),
            ))
        })
        .unwrap()
        .collect::<rusqlite::Result<_>>()
        .unwrap()
}

async fn local_fault(cluster: &mut Cluster, seed: u8) {
    let leader = cluster.leader().await;
    let peers: Vec<_> = (0..3).filter(|idx| *idx != leader).collect();
    let member = peers[usize::from(seed) % peers.len()];
    let anchors: Vec<_> = (0..cluster.nodes.len())
        .map(|idx| {
            let history = local(cluster, idx, 0);
            let enrolled = cluster.nodes[idx].id().to_string();
            assert!(history.windows(2).any(|events| {
                events[0].1 == event_type::DAEMON_STARTED
                    && events[1].1 == event_type::DAEMON_READY
                    && events[0].2["machine"] == enrolled
                    && events[1].2["machine"] == enrolled
            }));
            history.last().unwrap().0
        })
        .collect();
    cluster.kill(member).await;
    cluster.restart(member).await;
    let leader = cluster.leader().await;
    assert_ne!(leader, member);
    let db = rusqlite::Connection::open(cluster.nodes[member].cfg.state_db()).unwrap();
    db.busy_timeout(Duration::from_secs(5)).unwrap();
    db.execute("DROP TABLE applied", []).unwrap();
    drop(db);
    cluster.nodes[leader]
        .cluster()
        .raft
        .as_ref()
        .unwrap()
        .propose(Command::ExpireIdempotency, None)
        .await
        .unwrap()
        .unwrap();
    let node = cluster.nodes[member].node.as_mut().unwrap();
    assert_eq!(
        tokio::time::timeout(LONG, node.wait_lifecycle())
            .await
            .unwrap(),
        Lifecycle::Failed
    );
    let expected = [
        event_type::DAEMON_STOPPING,
        event_type::DAEMON_STARTED,
        event_type::DAEMON_READY,
        event_type::DAEMON_FAILED,
    ];
    for (idx, &anchor) in anchors.iter().enumerate() {
        let rows = local(cluster, idx, anchor);
        let observed: Vec<_> = rows.iter().map(|event| event.1.as_str()).collect();
        if idx == member {
            eprintln!(
                "COR-105 seed={seed} daemon={} expected={expected:?} observed={observed:?}",
                cluster.nodes[idx].id()
            );
            assert_eq!(observed, expected);
            assert!(
                rows.iter()
                    .all(|row| row.2["machine"] == cluster.nodes[idx].id().to_string())
            );
        } else {
            assert!(
                observed.is_empty(),
                "another machine persisted the daemon's lifecycle {observed:?}"
            );
        }
    }
    assert!(
        cluster
            .admin_of(leader)
            .events(0, &["daemon.*"])
            .await
            .unwrap()
            .is_empty()
    );
}

async fn scenario(seed: u8) {
    let mut cluster = Cluster::new(120 + seed).await;
    cluster.tweak = Some(|cfg: &mut NodeConfig| {
        cfg.reschedule_delay = Duration::from_secs(2);
    });
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    for idx in 3..5 {
        cluster
            .add_node(NodeOpts {
                cell: Some(CELL.into()),
                labels: [("member-index".into(), idx.to_string())].into(),
                ..Default::default()
            })
            .await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    let voters = cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    admin.post("/v1/cells", json!({"name":CELL})).await.unwrap();
    let index = 3 + usize::from(seed % 2);
    // 1.1.0: only workers idle (a controller never does); `join` would enrol both as
    // controllers.
    cluster.join_as(index, "join").await;
    cluster.join_as(7 - index, "join").await;
    let subject = cluster.nodes[index].id();
    let companion = cluster.nodes[7 - index].id();
    assert!(!voters.contains(&subject) && !voters.contains(&companion));
    let ids: Vec<_> = cluster.nodes.iter().map(|node| node.id()).collect();
    let path = cluster.nodes[leader].cfg.state_db();
    wait_until(LONG, "cell, idle and SWIM authority activated", || async {
        support::db::rows(&path,
            "SELECT COUNT(*) FROM state_meta WHERE value=1 AND key IN ('machine_idle_episodes','machine_suspicion','cell_transition_activation')")
            .is_ok_and(|rows| rows == [vec!["3".to_string()]]).then_some(())
    }).await;
    let enrolled = admin
        .events(0, &["machine.*", "cell.*"])
        .await
        .unwrap()
        .last()
        .map_or(0, |event| event.seq);

    admin
        .apply(
            &Blueprint {
                autoscaling: vec![MachineAutoscaling {
                    name: POLICY.into(),
                    cell: Some(CELL.into()),
                    idle_timeout: "2s".into(),
                    min_machines: 2,
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    for machine in [subject, companion] {
        observe(
            &admin,
            event_type::MACHINE_IDLE,
            "machine_id",
            &machine.to_string(),
        )
        .await;
    }
    admin
        .post(&format!("/v1/autoscaling/{POLICY}:pause"), Value::Null)
        .await
        .unwrap();

    let mut app = support::app(APP, &[("web", "fixture/machine-drain:1", 1, 0.1, "16Mi")]);
    app.placement.selector = Some(MachineSelector {
        labels: [("member-index".into(), index.to_string())].into(),
        ..Default::default()
    });
    admin
        .apply(
            &Blueprint {
                apps: vec![app],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    wait_until(LONG, "pod.ready naming drain-work/web/0", || async {
        admin
            .events(0, &[event_type::POD_READY])
            .await
            .ok()?
            .into_iter()
            .find(|row| support::pod_event_of(&row.data, "drain-work/web/0"))
    })
    .await;

    // Enrolling a worker restarts its daemon, so it is `lost` once at enrolment, with no
    // suspicion before it. The pair under test is the one the partition causes.
    let before_partition = admin
        .events(0, &["machine.*"])
        .await
        .unwrap()
        .last()
        .map_or(0, |event| event.seq);
    cluster.partition(index);
    let after_partition = |kind: &'static str| {
        let admin = admin.clone();
        let subject = subject.to_string();
        async move {
            wait_until(
                LONG,
                &format!("{kind} naming {subject} after the partition"),
                || async {
                    admin
                        .events(before_partition, &[kind])
                        .await
                        .ok()?
                        .into_iter()
                        .find(|row| row.data["machine_id"] == subject)
                },
            )
            .await
        }
    };
    let suspected = after_partition(event_type::MACHINE_SUSPECTED).await;
    let lost = after_partition(event_type::MACHINE_LOST).await;
    assert!(
        suspected.seq < lost.seq,
        "machine.suspected (seq {}) must precede machine.lost (seq {}); machine events: {:?}",
        suspected.seq,
        lost.seq,
        admin
            .events(0, &["machine.*"])
            .await
            .unwrap_or_default()
            .into_iter()
            .map(|e| (e.seq, e.event_type, e.data))
            .collect::<Vec<_>>()
    );
    observe(&admin, event_type::CELL_DEGRADED, "cell", CELL).await;
    cluster.heal(index);
    observe(&admin, event_type::CELL_RECOVERED, "cell", CELL).await;
    wait_until(
        LONG,
        "recovered member serves the drain workload",
        || async {
            let rows = admin.ready_instances(APP, "web").await.ok()?;
            (rows.len() == 1).then_some(())
        },
    )
    .await;

    // 1.1.0 (decision 24): a drain moves a pod by placing a copy on another machine first and
    // retiring the draining copy once the copy is ready. A pod pinned to the drained machine
    // by a selector has nowhere to go, so the machine would never be empty and `machine.drained`
    // would never come. The pin was there for the partition above (the recovered member serves
    // the workload); lift it before the drains so the pod can move.
    admin
        .apply(
            &Blueprint {
                apps: vec![support::app(
                    APP,
                    &[("web", "fixture/machine-drain:1", 1, 0.1, "16Mi")],
                )],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    for action in ["cordon", "drain"] {
        admin
            .post(&format!("/v1/machines/{subject}:{action}"), Value::Null)
            .await
            .unwrap();
    }
    observe(
        &admin,
        event_type::MACHINE_DRAINED,
        "machine_id",
        &subject.to_string(),
    )
    .await;
    admin
        .post(&format!("/v1/cells/{CELL}:drain"), Value::Null)
        .await
        .unwrap();
    observe(&admin, event_type::CELL_DRAINED, "cell", CELL).await;
    for machine in [subject, companion] {
        admin
            .post(&format!("/v1/machines/{machine}:leave"), Value::Null)
            .await
            .unwrap();
        observe(
            &admin,
            event_type::MACHINE_LEFT,
            "machine_id",
            &machine.to_string(),
        )
        .await;
    }
    // A cell still named by an autoscaling policy cannot be deleted (409): drop the policy.
    admin
        .delete(&format!("/v1/autoscaling/{POLICY}"))
        .await
        .unwrap();
    admin.delete(&format!("/v1/cells/{CELL}")).await.unwrap();
    observe(&admin, event_type::CELL_DELETED, "cell", CELL).await;

    let mut expected = Inventory::new();
    for machine in ids {
        add(
            &mut expected,
            event_type::MACHINE_JOINED,
            &machine.to_string(),
        );
        add(
            &mut expected,
            event_type::MACHINE_READY,
            &machine.to_string(),
        );
    }
    for kind in [
        event_type::MACHINE_IDLE,
        event_type::MACHINE_DRAINED,
        event_type::MACHINE_LEFT,
    ] {
        for machine in [subject, companion] {
            add(&mut expected, kind, &machine.to_string());
        }
    }
    for kind in [
        event_type::MACHINE_SUSPECTED,
        event_type::MACHINE_LOST,
        // The partitioned machine returns: `machine.ready` again (v2.md §12.2).
        event_type::MACHINE_READY,
        event_type::MACHINE_CORDONED,
    ] {
        add(&mut expected, kind, &subject.to_string());
    }
    for kind in [
        event_type::CELL_CREATED,
        event_type::CELL_DEGRADED,
        event_type::CELL_RECOVERED,
        event_type::CELL_DRAINED,
        event_type::CELL_DELETED,
    ] {
        add(&mut expected, kind, CELL);
    }
    let mut observed = Inventory::new();
    let events = admin.events(0, &["machine.*", "cell.*"]).await.unwrap();
    for event in &events {
        // Enrolling a worker restarts its daemon, so the machine is `lost` for a moment (and
        // the cell degraded, then recovered), a number of times that depends on timing. These
        // belong to the enrolment, not to the causes this inventory covers: count from the
        // events that exist once both workers are enrolled (`enrolled`), keeping the enrolment
        // events themselves.
        if event.seq <= enrolled
            && !matches!(
                event.event_type.as_str(),
                event_type::MACHINE_JOINED | event_type::MACHINE_READY | event_type::CELL_CREATED
            )
        {
            continue;
        }
        // v2.md §12.2: every machine event (`machine.cordoned` too) carries `machine_id`.
        let field = if event.event_type.starts_with("machine.") {
            "machine_id"
        } else {
            "cell"
        };
        add(
            &mut observed,
            &event.event_type,
            event.data[field].as_str().unwrap(),
        );
    }
    for machine in cluster.nodes.iter().map(|node| node.id().to_string()) {
        let pair: Vec<_> = events
            .iter()
            .filter(|event| {
                event.data["machine_id"] == machine
                    && matches!(
                        event.event_type.as_str(),
                        event_type::MACHINE_JOINED | event_type::MACHINE_READY
                    )
            })
            .map(|event| (event.seq, event.event_type.as_str()))
            .collect();
        let kinds: Vec<_> = pair.iter().map(|(_, kind)| *kind).collect();
        if machine == subject.to_string() {
            // v2.md §12.2: a machine that was committed unreachable and returns is `active`
            // again, and that emits `machine.ready` again, after its `machine.lost`.
            assert_eq!(
                kinds,
                [
                    event_type::MACHINE_JOINED,
                    event_type::MACHINE_READY,
                    event_type::MACHINE_READY
                ]
            );
            assert!(
                pair[2].0 > lost.seq,
                "the second machine.ready (seq {}) must follow machine.lost (seq {})",
                pair[2].0,
                lost.seq
            );
        } else {
            assert_eq!(
                kinds,
                [event_type::MACHINE_JOINED, event_type::MACHINE_READY]
            );
        }
    }
    eprintln!("COR-105 seed={seed} expected={expected:?}");
    eprintln!("COR-105 seed={seed} observed={observed:?}");
    assert_eq!(
        observed, expected,
        "COR-105 machine and cell event multiset differs"
    );
    // Keep the machine/cell comparison at the end of its actions. The final fault may
    // subsequently provoke membership observations for its voter, independent of local events.
    local_fault(&mut cluster, seed).await;
    println!("COR-105 seed={seed} complete machine, cell and local daemon inventories matched");
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor105_first_enrollment_has_ready_event_before_any_cell_drain() {
    let mut cluster = Cluster::new(141).await;
    cluster.add_node(NodeOpts::default()).await;
    cluster.init(0).await;
    let expected = [event_type::MACHINE_JOINED, event_type::MACHINE_READY];
    let rows = cluster.admin_of(0).events(0, &expected).await.unwrap();
    let machine = cluster.nodes[0].id().to_string();
    assert_eq!(
        rows.iter()
            .filter(|e| e.data["machine_id"] == machine)
            .map(|e| e.event_type.as_str())
            .collect::<Vec<_>>(),
        expected,
        "COR-105 bootstrap enrollment omitted the ordered machine.ready event"
    );
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "hosted five-daemon seed groups"]
async fn cor105_matches_machine_cell_and_local_daemon_events() {
    let start: u8 = std::env::var("REVIEW_FIRST_SEED")
        .unwrap_or_else(|_| "0".into())
        .parse()
        .unwrap();
    let count: u8 = std::env::var("REVIEW_SEED_COUNT")
        .unwrap_or_else(|_| "1".into())
        .parse()
        .unwrap();
    assert!(start < 20 && count > 0 && start + count <= 20);
    for seed in start..start + count {
        scenario(seed).await;
    }
}
