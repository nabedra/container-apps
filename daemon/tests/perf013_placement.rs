//! PERF-013 nca placement across 100 workers with capacity and isolation checks.

mod support;

use nabedra_container_apps::types::*;
use std::path::Path;
use std::time::{Duration, Instant};
use support::*;
use tokio::sync::oneshot;

const WORKERS: usize = 100;
const INSTANCES: i64 = 2_500;
const SEEDS: [u64; 6] = [240130, 240131, 240132, 240133, 240134, 240135];

fn workload(seed: u64, slot_cpu: f64) -> Blueprint {
    let mut random = Rng::new(seed);
    let mut apps = Vec::new();
    for application in 0..10 {
        let pods: Vec<_> = (0..5)
            .map(|pod| {
                let name = format!("p{pod}");
                let cpu = slot_cpu * (0.75 + 0.05 * random.below(6) as f64);
                (name, "fixture/small:1", 50, cpu, "4Mi")
            })
            .collect();
        let specs: Vec<_> = pods
            .iter()
            .map(|(name, image, replicas, cpu, memory)| {
                (name.as_str(), *image, *replicas, *cpu, *memory)
            })
            .collect();
        let mut app = app(&format!("perf-{seed}-a{application}"), &specs);
        app.placement = Placement {
            selector: Some(MachineSelector {
                labels: [("role".into(), "worker".into())].into_iter().collect(),
                architecture: None,
            }),
            isolation: match application {
                0 => Isolation::App,
                1 => Isolation::Pod,
                _ => Isolation::Shared,
            },
            ..Default::default()
        };
        apps.push(app);
    }
    Blueprint {
        apps,
        ..Default::default()
    }
}

fn measure(path: &Path, first_app: &str, loaded: oneshot::Sender<()>) -> (Duration, Duration) {
    let conn = db::open(path).expect("open observer's read-only SQLite connection");
    let has_apply = || {
        conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM resource WHERE kind='app' AND name=?1)",
            [first_app],
            |row| row.get::<_, bool>(0),
        )
        .expect("sample blueprint commit")
    };
    assert!(
        !has_apply(),
        "the fixture applies after the observer starts"
    );
    let started = Instant::now();
    let mut missing = started;
    loaded.send(()).expect("client awaits observer");
    let first_observed = loop {
        let checked = Instant::now();
        if has_apply() {
            break Instant::now();
        }
        missing = checked;
        assert!(started.elapsed().as_secs() < 90, "blueprint commit missing");
        std::thread::sleep(Duration::from_millis(5));
    };
    let mut last_pending = first_observed;
    loop {
        let checked = Instant::now();
        let count = conn
            .query_row("SELECT count(*) FROM allocation", [], |row| {
                row.get::<_, i64>(0)
            })
            .expect("sample committed allocations");
        assert!(count <= INSTANCES, "unexpected placement count {count}");
        if count == INSTANCES {
            return (
                last_pending.saturating_duration_since(first_observed),
                Instant::now().duration_since(missing),
            );
        }
        last_pending = checked;
        assert!(
            started.elapsed().as_secs() < 100,
            "only {count} committed allocations"
        );
        std::thread::sleep(Duration::from_millis(5));
    }
}

#[ignore = "hosted 103-node PERF-013 placement measurement"]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn perf013_committed_placement() {
    let mut cluster = Cluster::new(5).await;
    for index in 0..3 + WORKERS {
        let role = if index < 3 { "control" } else { "worker" };
        cluster
            .add_node(NodeOpts {
                labels: [("role".into(), role.into())].into_iter().collect(),
                ..Default::default()
            })
            .await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let token = cluster.join_token(Some("1h"), Some(WORKERS as u32)).await;
    for index in 3..3 + WORKERS {
        cluster
            .try_join(index, index % 3, &token)
            .await
            .expect("join placement worker");
        cluster.restart(index).await;
    }
    let admin = cluster.admin_of(0);
    wait_for(
        Duration::from_secs(120),
        "all placement workers ready",
        || {
            let admin = admin.clone();
            async move {
                admin
                    .machines()
                    .await
                    .map(|rows| {
                        rows.iter()
                            .filter(|machine| machine.joined && machine.reachable)
                            .count()
                            == 3 + WORKERS
                    })
                    .unwrap_or(false)
            }
        },
    )
    .await;
    let workers: Vec<_> = admin
        .machines()
        .await
        .unwrap()
        .into_iter()
        .filter(|m| {
            m.info
                .labels
                .get("role")
                .is_some_and(|role| role == "worker")
        })
        .map(|m| m.info.allocatable)
        .collect();
    let min_cpu = workers
        .iter()
        .map(|capacity| capacity.cpu_milli)
        .min()
        .unwrap();
    let min_memory = workers
        .iter()
        .map(|capacity| capacity.memory_bytes)
        .min()
        .unwrap();
    assert_eq!(workers.len(), WORKERS);
    assert!(
        workers
            .iter()
            .all(|capacity| capacity.cpu_milli == min_cpu && capacity.memory_bytes == min_memory)
    );
    println!("PERF-013 worker_cpu_milli={min_cpu} worker_memory_bytes={min_memory}");
    let cpu = min_cpu as f64 / 40_000.0;
    let mut rate_floors = Vec::new();
    for (run, seed) in SEEDS.into_iter().enumerate() {
        let leader = cluster.leader().await;
        let state = cluster.nodes[leader].cfg.state_db();
        let blueprint = workload(seed, cpu);
        let first = blueprint.apps[0].name.clone();
        let (loaded, ready_to_apply) = oneshot::channel();
        let observer = tokio::task::spawn_blocking(move || measure(&state, &first, loaded));
        ready_to_apply.await.unwrap();
        admin.apply(&blueprint, None, None).await.unwrap();
        let (lower_duration, upper_duration) = observer.await.unwrap();
        assert_eq!(cluster.leader().await, leader);
        let checked = read_committed(&admin).await.unwrap();
        hold("G04 no duplicate owner", G04_SingleOwner(&checked));
        hold("G05 capacity", G05_NoOverCapacity(&checked));
        hold("G06 isolation", G06_IsolationHeld(&checked));
        assert_eq!(
            checked.instances.values().flatten().count(),
            INSTANCES as usize
        );
        assert!(
            checked
                .instances
                .values()
                .flatten()
                .all(|i| i.machine.is_some())
        );
        let floor = INSTANCES as f64 / upper_duration.as_secs_f64();
        println!(
            "PERF-013 run={run} seed={seed} placed={INSTANCES} commit_elapsed_min_s={:.6} commit_elapsed_max_s={:.6} placements_s_floor={floor:.4}",
            lower_duration.as_secs_f64(),
            upper_duration.as_secs_f64(),
        );
        if run != 0 {
            rate_floors.push(floor);
        }
        for app in blueprint.apps {
            admin
                .delete(&format!("/v1/apps/{}", app.name))
                .await
                .unwrap();
        }
        wait_for(
            Duration::from_secs(150),
            "previous placement workload removed",
            || {
                let admin = admin.clone();
                async move { admin.blueprint().await.is_ok_and(|bp| bp.apps.is_empty()) }
            },
        )
        .await;
        let state = cluster.nodes[cluster.leader().await].cfg.state_db();
        wait_for(Duration::from_secs(150), "no stale allocations", || {
            let state = state.clone();
            async move {
                db::open(&state).is_ok_and(|conn| {
                    conn.query_row("SELECT count(*) FROM allocation", [], |row| {
                        row.get::<_, i64>(0)
                    })
                    .is_ok_and(|count| count == 0)
                })
            }
        })
        .await;
    }
    rate_floors.sort_by(f64::total_cmp);
    println!(
        "PERF-013 n=5 min_floor={:.4} median_floor={:.4} max_floor={:.4}",
        rate_floors[0], rate_floors[2], rate_floors[4]
    );
    assert!(rate_floors[2] >= 300.0);
    cluster.shutdown_all().await;
}
