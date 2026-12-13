#![cfg(feature = "integration-faults")]

//! COR-104 volume, route and job event histories.

mod support;

use nabedra_container_apps::{NodeConfig, types::*};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::Duration;
use support::{Admin, Cluster, LONG, NodeOpts, wait_until};

const APP: &str = "resource-events";
const PATH: &str = "/v1/apps/resource-events";

type Counts = BTreeMap<(String, String), u32>;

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

async fn run_job(admin: &Admin, job: &str) -> String {
    admin
        .post(&format!("{PATH}/jobs/{job}:run"), Value::Null)
        .await
        .unwrap()["id"]
        .as_str()
        .unwrap()
        .to_string()
}

fn add(counts: &mut Counts, kind: &str, subject: &str, n: u32) {
    assert!(counts.insert((kind.into(), subject.into()), n).is_none());
}

fn inventory(rows: &[Event]) -> Counts {
    let mut observed = Counts::new();
    for row in rows {
        let subject = match row.event_type.split_once('.').map(|(scope, _)| scope) {
            Some("volume") => row.data["volume"].as_str().unwrap(),
            // v2.md §12.2: `route.ready` and `route.failed` carry `route_id`;
            // `route.created` and `route.deleted` are 1.0.0 types and keep `route`.
            Some("route")
                if row.event_type == event_type::ROUTE_READY
                    || row.event_type == event_type::ROUTE_FAILED =>
            {
                row.data["route_id"].as_str().unwrap()
            }
            Some("route") => row.data["route"].as_str().unwrap(),
            Some("job") => row.data["run"].as_str().unwrap(),
            _ => continue,
        };
        *observed
            .entry((row.event_type.clone(), subject.to_string()))
            .or_default() += 1;
    }
    observed
}

async fn scenario(seed: u8, omit_retry_start: bool) {
    let mut cluster = Cluster::new(145 + seed).await;
    cluster.tweak = Some(|cfg: &mut NodeConfig| {
        cfg.start_backoff_min = Duration::from_secs(5);
        cfg.start_backoff_max = Duration::from_secs(5);
    });
    cluster
        .add_node(NodeOpts {
            ingress: true,
            ..Default::default()
        })
        .await;
    cluster.add_node(NodeOpts::default()).await;
    cluster.init(0).await;
    cluster.join(1).await;
    let admin = cluster.admin_of(0);
    let mut blueprint = Blueprint::default();

    let leader = cluster.leader().await;
    let state_path = cluster.nodes[leader].cfg.state_db();
    wait_until(LONG, "volume, job mount and route receipt gates active", || async {
        support::db::rows(&state_path,
            "SELECT COUNT(*) FROM state_meta WHERE value=1 AND key IN ('volume_receipts','job_volume_receipts','route_receipts','worker_receipts')")
            .is_ok_and(|rows| rows == [vec!["4".to_string()]]).then_some(())
    }).await;
    let directory = tempfile::tempdir().unwrap();
    let absent = directory.path().join("operator-missing-base");
    let mut app = support::app(
        APP,
        &[
            ("server", "fixture/server:1", 1, 0.1, "16Mi"),
            ("bad", "fixture/bad-volume:1", 1, 0.1, "16Mi"),
        ],
    );
    app.pods[0].ports = vec![80];
    for (pod, name) in app.pods.iter_mut().zip(["good", "bad"]) {
        pod.mounts = vec![Mount {
            volume: name.into(),
            path: "/observed".into(),
            read_only: false,
        }];
    }
    app.volumes = vec![
        Volume {
            name: "good".into(),
            retain: false,
            ..Default::default()
        },
        Volume {
            name: "bad".into(),
            kind: VolumeType::Persistent,
            retain: false,
            driver: StorageDriver {
                name: "hostpath".into(),
                config: [("path".into(), absent.to_string_lossy().into_owned())].into(),
            },
            ..Default::default()
        },
    ];
    app.routes = vec![Route {
        name: "edge".into(),
        domain: "event-complete.test".into(),
        target: "server:80".into(),
        https: Https::Bool(false),
        ..Default::default()
    }];
    app.jobs = [("success", 0), ("retry", 1), ("cancel", 0)]
        .into_iter()
        .map(|(name, retries)| Job {
            name: name.into(),
            image: format!("fixture/event-job-{name}:1"),
            retries,
            ..Default::default()
        })
        .collect();
    let world = cluster.world.clone();
    let runtime_delay = Duration::from_millis(750 + 13 * u64::from(seed));
    world.exit_after("fixture/event-job-success", 0, runtime_delay);
    world.exit_after("fixture/event-job-retry", 1, runtime_delay);
    blueprint.apps.push(app);
    admin.apply(&blueprint, None, None).await.unwrap();
    observe(&admin, event_type::VOLUME_ATTACHED, "volume", "good").await;
    observe(&admin, event_type::VOLUME_FAILED, "volume", "bad").await;
    assert!(!absent.exists());
    observe(&admin, event_type::ROUTE_READY, "route_id", "edge").await;
    admin
        .post(&format!("{PATH}/pods/bad:scale"), json!({"replicas":0}))
        .await
        .unwrap();
    admin
        .post(&format!("{PATH}/pods/server:scale"), json!({"replicas":0}))
        .await
        .unwrap();
    observe(&admin, event_type::VOLUME_DETACHED, "volume", "good").await;
    observe(&admin, event_type::ROUTE_FAILED, "route_id", "edge").await;
    admin.delete(&format!("{PATH}/routes/edge")).await.unwrap();
    // A volume still named by a pod's mounts cannot be deleted (409, EDGE-010), also with the
    // pod scaled to zero: remove the pods first.
    for pod in ["server", "bad"] {
        admin.delete(&format!("{PATH}/pods/{pod}")).await.unwrap();
    }
    for volume in ["good", "bad"] {
        admin
            .delete(&format!("{PATH}/volumes/{volume}"))
            .await
            .unwrap();
    }

    let success = run_job(&admin, "success").await;
    observe(&admin, event_type::JOB_COMPLETED, "run", &success).await;
    let retry = run_job(&admin, "retry").await;
    observe(&admin, event_type::JOB_FAILED, "run", &retry).await;
    let cancel = run_job(&admin, "cancel").await;
    observe(&admin, event_type::JOB_STARTED, "run", &cancel).await;
    admin
        .post(&format!("{PATH}/jobs/{cancel}:cancel"), Value::Null)
        .await
        .unwrap();
    observe(&admin, event_type::JOB_CANCELLED, "run", &cancel).await;

    let rows = admin
        .events(0, &["volume.*", "route.*", "job.*"])
        .await
        .unwrap();
    let starts: Vec<_> = rows
        .iter()
        .filter(|row| row.event_type == event_type::JOB_STARTED && row.data["run"] == retry)
        .map(|row| row.data["attempt"].as_u64().unwrap())
        .collect();
    assert_eq!(
        starts,
        if omit_retry_start {
            vec![1]
        } else {
            vec![1, 2]
        }
    );
    let mut expected = Counts::new();
    for kind in [
        event_type::VOLUME_CREATED,
        event_type::VOLUME_ATTACHED,
        event_type::VOLUME_DETACHED,
        event_type::VOLUME_DELETED,
    ] {
        add(&mut expected, kind, "good", 1);
    }
    for kind in [
        event_type::VOLUME_CREATED,
        event_type::VOLUME_FAILED,
        event_type::VOLUME_DELETED,
    ] {
        add(&mut expected, kind, "bad", 1);
    }
    for kind in [
        event_type::ROUTE_CREATED,
        event_type::ROUTE_READY,
        event_type::ROUTE_FAILED,
        event_type::ROUTE_DELETED,
    ] {
        add(&mut expected, kind, "edge", 1);
    }
    for (run, terminal, times) in [
        (&success, event_type::JOB_COMPLETED, 1),
        (&retry, event_type::JOB_FAILED, 2),
        (&cancel, event_type::JOB_CANCELLED, 1),
    ] {
        add(&mut expected, event_type::JOB_STARTED, run, times);
        add(&mut expected, terminal, run, 1);
    }
    let observed = inventory(&rows);
    eprintln!("COR-104 seed={seed} expected={expected:?}");
    eprintln!("COR-104 seed={seed} observed={observed:?}");
    if omit_retry_start {
        let mut mutant_expected = expected.clone();
        *mutant_expected
            .get_mut(&(event_type::JOB_STARTED.into(), retry))
            .unwrap() -= 1;
        assert_eq!(
            observed, mutant_expected,
            "COR-104 control diverged elsewhere"
        );
        assert_ne!(observed, expected);
        println!(
            "COR-104 seed={seed} once-per-run control detected the sole missing attempt start"
        );
    } else {
        assert_eq!(
            observed, expected,
            "COR-104 full expected event multiset differs"
        );
        println!("COR-104 seed={seed} full expected event multiset matched");
    }
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "hosted three-daemon verification groups"]
async fn cor104_matches_volume_route_job_and_capacity_events() {
    let start: u8 = std::env::var("REVIEW_FIRST_SEED")
        .unwrap_or_else(|_| "0".into())
        .parse()
        .unwrap();
    let count: u8 = std::env::var("REVIEW_SEED_COUNT")
        .unwrap_or_else(|_| "1".into())
        .parse()
        .unwrap();
    assert!(start < 20 && count > 0 && start + count <= 20);
    let mutant = std::env::var("REVIEW_OMIT_RETRY_START").as_deref() == Ok("1");
    for seed in start..start + count {
        scenario(seed, mutant).await;
    }
}
