#![cfg(feature = "integration-faults")]

//! COR-103 complete event histories through the daemon API, probes and worker runtime.

mod support;

use nabedra_container_apps::{NodeConfig, types::*};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::Duration;
use support::{Admin, Cluster, LONG, NodeOpts, wait_until};

const APP: &str = "complete-events";
const BASE: &str = "/v1/apps/complete-events";
const PROBE: &[&str] = &["complete-events-ready"];
const PROBE_INSTANCE: &str = "complete-events/probe/0";
const MAIN_INSTANCE: &str = "complete-events/work/0";
const EXTRA_INSTANCE: &str = "complete-events/work/1";

type Inventory = BTreeMap<(String, String), u32>;

async fn observe(admin: &Admin, kind: &str, key: &str, value: &Value) -> Event {
    wait_until(LONG, &format!("{kind} naming {value}"), || async {
        admin
            .events(0, &[kind])
            .await
            .ok()?
            .into_iter()
            .find(|e| e.data.get(key) == Some(value))
    })
    .await
}

/// A `pod.*` event about `instance` (v2.md §12.2 names a pod by `pod_id`, see `pod_event_of`).
async fn observe_pod(admin: &Admin, kind: &str, instance: &str) -> Event {
    wait_until(LONG, &format!("{kind} naming {instance}"), || async {
        admin
            .events(0, &[kind])
            .await
            .ok()?
            .into_iter()
            .find(|e| support::pod_event_of(&e.data, instance))
    })
    .await
}

/// The 1.0.0 instance (`app/pod/ordinal`) a v2.md §12.2 `pod_id` of a blueprint pod names:
/// `<app>:<pod>-<ordinal>:<allocation index>`.
fn instance_of(pod_id: &str) -> String {
    let mut parts = pod_id.split(':');
    let (app, slot) = (parts.next().unwrap(), parts.next().unwrap());
    let (pod, ordinal) = slot.rsplit_once('-').unwrap();
    format!("{app}/{pod}/{ordinal}")
}

fn totals(events: Vec<Event>) -> Inventory {
    let mut observed = Inventory::new();
    for event in events {
        let subject = match event.event_type.split_once('.').map(|(scope, _)| scope) {
            Some("app") => event.data["app_id"].as_str().unwrap().to_string(),
            Some("pod") => instance_of(event.data["pod_id"].as_str().unwrap()),
            Some("blueprint") => event.data["revision"].as_u64().unwrap().to_string(),
            _ => continue,
        };
        *observed.entry((event.event_type, subject)).or_default() += 1;
    }
    observed
}

fn expected(first: u64, updated: u64, failed: u64, deleted: u64) -> Inventory {
    let mut inventory = Inventory::new();
    let mut count = |kind: &str, subject: &str, n| {
        inventory.insert((kind.into(), subject.into()), n);
    };
    for kind in [
        event_type::APP_CREATED,
        event_type::APP_UPDATED,
        event_type::APP_DEGRADED,
        event_type::APP_STOPPED,
        event_type::APP_DELETED,
    ] {
        count(kind, APP, 1);
    }
    count(event_type::APP_READY, APP, 2);
    for subject in [PROBE_INSTANCE, MAIN_INSTANCE, EXTRA_INSTANCE] {
        let further = u32::from(subject == PROBE_INSTANCE);
        count(event_type::POD_SCHEDULED, subject, 1 + further);
        count(event_type::POD_STARTED, subject, 1);
        count(event_type::POD_READY, subject, 1 + further);
        count(event_type::POD_DRAINING, subject, 1 + further);
        count(event_type::POD_STOPPED, subject, 1 + further);
    }
    count(event_type::POD_FAILED, PROBE_INSTANCE, 1);
    for revision in [first, updated, failed, deleted] {
        count(event_type::BLUEPRINT_APPLIED, &revision.to_string(), 1);
        count(
            if revision == failed {
                event_type::BLUEPRINT_FAILED
            } else {
                event_type::BLUEPRINT_RECONCILED
            },
            &revision.to_string(),
            1,
        );
    }
    inventory
}

async fn scenario(seed: u8, omit_degraded: bool) {
    let mut cluster = Cluster::new(100 + seed).await;
    cluster.tweak = Some(|cfg: &mut NodeConfig| {
        // The script exercises one failed pull before deletion, rather than a retry race.
        cfg.start_backoff_min = Duration::from_secs(10);
        cfg.start_backoff_max = Duration::from_secs(10);
    });
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    let order = if seed.is_multiple_of(2) {
        [1, 2]
    } else {
        [2, 1]
    };
    for member in order {
        cluster.join(member).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let state = cluster.nodes[leader].cfg.state_db();
    wait_until(LONG, "lifecycle event protocols activated", || async {
        support::db::rows(&state,
            "SELECT COUNT(*) FROM state_meta WHERE value=1 AND key IN ('lifecycle_events','worker_receipts')")
            .is_ok_and(|rows| rows == [vec!["2".to_string()]]).then_some(())
    }).await;
    let admin = cluster.admin_of(leader);
    let world = cluster.world.clone();
    let mut application = support::app(
        APP,
        &[
            ("probe", "fixture/app-events-probe:1", 1, 0.1, "16Mi"),
            ("work", "fixture/app-events-work:1", 2, 0.1, "16Mi"),
        ],
    );
    application.pods[0].readiness = Some(HealthCheck {
        probe: Probe::Exec {
            command: PROBE.iter().map(|command| (*command).into()).collect(),
        },
        interval: "1s".into(),
        timeout: "1s".into(),
        retries: 1,
    });
    let mut blueprint = Blueprint {
        apps: vec![application],
        ..Default::default()
    };
    let first = admin.apply(&blueprint, None, None).await.unwrap();
    observe(
        &admin,
        event_type::BLUEPRINT_RECONCILED,
        "revision",
        &json!(first),
    )
    .await;

    blueprint.apps[0].resources = Some(Capacity {
        cpu: Some(2.0 + f64::from(seed) / 100.0),
        ..Default::default()
    });
    let updated = admin.apply(&blueprint, None, None).await.unwrap();
    observe(
        &admin,
        event_type::BLUEPRINT_RECONCILED,
        "revision",
        &json!(updated),
    )
    .await;

    world.set_cmd_exit(PROBE, 1);
    if omit_degraded {
        // The control still runs the complete scenario. Readiness observation, independent
        // from the mutated event producer, establishes that the real failure reached Raft.
        wait_until(LONG, "the worker's probe removed readiness", || async {
            admin
                .ready_instances(APP, "probe")
                .await
                .is_ok_and(|list| list.is_empty())
                .then_some(())
        })
        .await;
    } else {
        observe(&admin, event_type::APP_DEGRADED, "app_id", &json!(APP)).await;
    }
    tokio::time::sleep(Duration::from_secs(20)).await;
    world.set_cmd_exit(PROBE, 0);
    wait_until(
        LONG,
        "probe serves again after the full failure interval",
        || async {
            admin
                .ready_instances(APP, "probe")
                .await
                .is_ok_and(|list| list.len() == 1)
                .then_some(())
        },
    )
    .await;

    admin
        .post(&format!("{BASE}/pods/work:scale"), json!({"replicas":1}))
        .await
        .unwrap();
    observe_pod(&admin, event_type::POD_STOPPED, EXTRA_INSTANCE).await;
    admin
        .post(&format!("{BASE}:stop"), Value::Null)
        .await
        .unwrap();
    observe(&admin, event_type::APP_STOPPED, "app_id", &json!(APP)).await;
    for pod in ["probe", "work"] {
        admin
            .post(&format!("{BASE}/pods/{pod}:scale"), json!({"replicas":0}))
            .await
            .unwrap();
    }
    admin
        .post(&format!("{BASE}:start"), Value::Null)
        .await
        .unwrap();

    // Pin the digest so assignment takes place, then fail the actual worker pull.
    world.fail_pulls("fixture/app-events-unpullable", u32::MAX);
    blueprint.apps[0].pods[0].image = format!(
        "fixture/app-events-unpullable@sha256:{:064x}",
        u64::from(seed) + 1
    );
    blueprint.apps[0].pods[1].replicas = 0;
    let failed = admin.apply(&blueprint, None, None).await.unwrap();
    observe(
        &admin,
        event_type::BLUEPRINT_FAILED,
        "revision",
        &json!(failed),
    )
    .await;
    let deleted = admin
        .apply_prune(&Blueprint::default(), None, None, true)
        .await
        .unwrap();
    observe(
        &admin,
        event_type::BLUEPRINT_RECONCILED,
        "revision",
        &json!(deleted),
    )
    .await;
    wait_until(
        LONG,
        "failed allocation drained and released after app removal",
        || async {
            let events = admin.events(0, &[event_type::POD_STOPPED]).await.ok()?;
            (events
                .iter()
                .filter(|e| support::pod_event_of(&e.data, PROBE_INSTANCE))
                .count()
                >= 2)
                .then_some(())
        },
    )
    .await;

    let expected = expected(first, updated, failed, deleted);
    let observed = totals(admin.events(0, &[]).await.unwrap());
    eprintln!("COR-103 seed={seed} expected={expected:?}");
    eprintln!("COR-103 seed={seed} observed={observed:?}");
    if omit_degraded {
        let mut mutated_expected = expected.clone();
        mutated_expected.remove(&(event_type::APP_DEGRADED.into(), APP.into()));
        assert_eq!(
            observed, mutated_expected,
            "COR-103 omitted-degrade control diverged elsewhere"
        );
        assert_ne!(
            observed, expected,
            "COR-103 omitted-degrade control passed the original criterion"
        );
        println!("COR-103 seed={seed} omitted-degrade control detected the sole missing event");
    } else {
        assert_eq!(
            observed, expected,
            "COR-103 full expected event multiset differs"
        );
        println!("COR-103 seed={seed} full expected event multiset matched");
    }
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "hosted 20-second readiness interval and dedicated seed groups"]
async fn cor103_matches_all_app_pod_blueprint_events() {
    let start: u8 = std::env::var("REVIEW_FIRST_SEED")
        .unwrap_or_else(|_| "0".into())
        .parse()
        .unwrap();
    let count: u8 = std::env::var("REVIEW_SEED_COUNT")
        .unwrap_or_else(|_| "1".into())
        .parse()
        .unwrap();
    assert!(start < 20 && count > 0 && start + count <= 20);
    let mutant = std::env::var("REVIEW_OMIT_DEGRADED").as_deref() == Ok("1");
    for seed in start..start + count {
        scenario(seed, mutant).await;
    }
}
