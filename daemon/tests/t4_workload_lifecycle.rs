//! T4 `workload_lifecycle` (plan, Tests): state sequence, readiness gates DNS and routes,
//! liveness restart, `depends_on` order, hook order, rolling update with one digest per
//! generation, client disconnects mid-rollout, daemon killed between container start and
//! persist (no duplicate after restart), voters unreachable (workloads keep running from the
//! cached view), machine loss reschedules stateless and holds stateful. Folded in from the
//! independent read: a status report for a released generation changes nothing, and a
//! force-removed machine that boots removes its containers.
//! Guarantees: G01 G07 G08 G22. Spec properties: Allocation A06, A07, A08, A10, A13, A14, A16.

mod support;

use nabedra_container_apps::machine::status::ingest;
use nabedra_container_apps::net::dns::table_from_view;
use nabedra_container_apps::scaling::Metrics;
use nabedra_container_apps::types::*;
use std::time::Duration;
use support::*;

fn exec_check(cmd: &str) -> HealthCheck {
    HealthCheck {
        probe: Probe::Exec {
            command: vec![cmd.into()],
        },
        interval: "100ms".into(),
        timeout: "100ms".into(),
        retries: 2,
    }
}

fn workers() -> nabedra_container_apps::types::Placement {
    let mut labels = Labels::new();
    labels.insert("role".into(), "worker".into());
    nabedra_container_apps::types::Placement {
        selector: Some(MachineSelector {
            labels,
            architecture: None,
        }),
        strategy: Strategy::Spread,
        ..Default::default()
    }
}

fn blueprint(front_image: &str, front_replicas: u32) -> Blueprint {
    let mut web = app(
        "web",
        &[
            ("db", "web/db:1", 1, 0.01, "8Mi"),
            ("front", front_image, front_replicas, 0.01, "8Mi"),
        ],
    );
    web.placement = workers();
    web.volumes.push(Volume {
        name: "data".into(),
        kind: VolumeType::Persistent,
        scope: VolumeScope::Pod,
        ..Default::default()
    });
    let db = &mut web.pods[0];
    db.mounts.push(Mount {
        volume: "data".into(),
        path: "/data".into(),
        read_only: false,
    });
    db.readiness = Some(exec_check("db-ready"));
    let front = &mut web.pods[1];
    front.ports = vec![80];
    front.depends_on = vec!["db".into()];
    front.readiness = Some(exec_check("front-ready"));
    front.liveness = Some(exec_check("front-alive"));
    front.lifecycle = Some(Lifecycle {
        on_start: Some(vec!["hook-start".into()]),
        on_stop: Some(vec!["hook-stop".into()]),
        grace_period: "1s".into(),
        drain_timeout: "1s".into(),
        ..Default::default()
    });
    web.routes.push(Route {
        name: "www".into(),
        domain: "web.test".into(),
        target: "front:80".into(),
        https: Https::Named(HttpsNamed::Internal),
        ..Default::default()
    });
    Blueprint {
        apps: vec![web],
        ..Default::default()
    }
}

fn dns_of(c: &Cluster, idx: usize, name: &str) -> Vec<std::net::Ipv4Addr> {
    c.nodes[idx]
        .cluster()
        .view
        .current()
        .map(|v| {
            table_from_view(&v)
                .records
                .get(name)
                .cloned()
                .unwrap_or_default()
        })
        .unwrap_or_default()
}

fn starts_of(world: &FakeWorld, alloc: &str) -> usize {
    world
        .calls()
        .iter()
        .filter(|c| c.op == Op::Start && c.alloc.as_deref() == Some(alloc))
        .count()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pod_recreated_and_placed_in_one_entry_gets_its_own_view() {
    let mut cluster = Cluster::new(76).await;
    cluster.add_node(NodeOpts::default()).await;
    cluster.init(0).await;
    let mut spec = app("replace", &[("web", "batch-view/old:1", 0, 0.01, "8Mi")]);
    cluster
        .admin()
        .await
        .apply(
            &Blueprint {
                apps: vec![spec.clone()],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let machine = cluster.nodes[0].id();
    let node = cluster.nodes[0].cluster();
    let raft = node.raft.as_ref().unwrap();
    let state = node.group_state().unwrap();
    let old = state
        .resource(Kind::Pod, Some("replace"), "web")
        .unwrap()
        .unwrap();
    let pod = &mut spec.pods[0];
    pod.image = "batch-view/new:1".into();
    pod.replicas = 1;
    let image = pod.image.clone();
    let result = raft
        .propose(
            Command::Batch {
                commands: vec![
                    Command::DeleteResource {
                        kind: Kind::Pod,
                        app: Some("replace".into()),
                        name: "web".into(),
                    },
                    Command::PutResource {
                        kind: Kind::Pod,
                        app: Some("replace".into()),
                        name: "web".into(),
                        spec: serde_json::to_value(pod).unwrap(),
                        expected_version: Some(0),
                        observed_at: None,
                    },
                    Command::Allocate {
                        instance: InstanceId::new("replace", "web", 0),
                        machine,
                        generation: old.generation + 1,
                        digest: ImageDigest(cluster.world.resolve(&image)),
                    },
                ],
            },
            None,
        )
        .await
        .unwrap()
        .unwrap();
    let Outcome::Batch { results } = result else {
        panic!("expected batch response, got {result:?}");
    };
    assert!(results.iter().all(Result::is_ok), "{results:?}");
    let view = nabedra_container_apps::machine::view::build_view(&state, machine).unwrap();
    assert_eq!(view.allocations.len(), 1);
    let replacement = &view.allocations[0];
    assert_eq!(replacement.record.state, AllocationState::Active);
    assert_eq!(replacement.record.generation, old.generation + 1);
    assert_eq!(replacement.pod.image, image);
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cached_starts_are_bounded_and_fenced() {
    let mut cluster = Cluster::new(74).await;
    for index in 0..4 {
        cluster
            .add_node(NodeOpts {
                labels: Labels::from([(
                    "role".into(),
                    if index == 3 { "worker" } else { "control" }.into(),
                )]),
                ..Default::default()
            })
            .await;
    }
    cluster.init(0).await;
    for index in 1..4 {
        cluster.join(index).await;
    }
    cluster.wait_voters(3).await;
    let admin = cluster.admin().await;
    let world = cluster.world.clone();
    let image = format!("speed/cache@{}", digest_of("cached starts"));
    let mut workload = app("speed", &[("cache", image.as_str(), 1, 0.01, "8Mi")]);
    workload.placement = workers();
    admin
        .apply(
            &Blueprint {
                apps: vec![workload],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    wait_for(LONG, "one cached replica Ready", || async {
        admin
            .ready_instances("speed", "cache")
            .await
            .is_ok_and(|ready| ready.len() == 1)
    })
    .await;

    // Keep the worker's daemon and peer connections up while all five placements arrive
    // in its view. None can start until its runtime returns.
    world.set_down(3, true);
    admin.scale("speed", "cache", 6).await.unwrap();
    wait_for(LONG, "six committed allocations on the worker", || async {
        cluster.nodes[3]
            .cluster()
            .view
            .current()
            .is_some_and(|view| {
                view.allocations
                    .iter()
                    .filter(|a| a.record.instance.app == "speed")
                    .count()
                    == 6
            })
    })
    .await;
    let first = world.hold_start("nca-speed-cache-1-");
    let fourth = world.hold_create("nca-speed-cache-4-");
    world.set_down(3, false);
    tokio::time::timeout(SHORT, first.reached.notified())
        .await
        .expect("first cached start reached");
    wait_for(
        Duration::from_secs(5),
        "cached sibling starts while the first start is held",
        || async {
            starts_of(&world, "speed/cache/2") == 1 && starts_of(&world, "speed/cache/3") == 1
        },
    )
    .await;
    tokio::time::timeout(SHORT, fourth.reached.notified())
        .await
        .expect("fourth cached create reached before any response from the first");
    assert!(
        world
            .containers()
            .iter()
            .all(|c| c.alloc().as_deref() != Some("speed/cache/5")),
        "the fifth create must wait for the four-operation wave"
    );
    let started: std::collections::BTreeSet<_> = world
        .running_of("speed/cache/")
        .into_iter()
        .map(|c| c.id)
        .collect();
    assert_eq!(started.len(), 4);

    admin.scale("speed", "cache", 4).await.unwrap();
    wait_for(
        LONG,
        "the fourth create's stop intent reaches the worker",
        || async {
            cluster.nodes[3]
                .cluster()
                .view
                .current()
                .is_some_and(|view| {
                    view.allocations.iter().any(|a| {
                        a.record.instance == InstanceId::new("speed", "cache", 4)
                            && a.record.state == AllocationState::Stopping
                    })
                })
        },
    )
    .await;
    fourth.release.notify_one();
    let release = first.release.clone();
    tokio::join!(cluster.kill(3), async move {
        tokio::time::sleep(Duration::from_millis(300)).await;
        release.notify_one();
    });
    cluster.restart(3).await;
    wait_for(
        LONG,
        "current replicas adopted and stale creates cleaned up",
        || async {
            admin
                .ready_instances("speed", "cache")
                .await
                .is_ok_and(|ready| ready.len() == 4)
                && world.live_containers().iter().all(|c| {
                    !matches!(
                        c.alloc().as_deref(),
                        Some("speed/cache/4" | "speed/cache/5")
                    )
                })
        },
    )
    .await;
    let adopted: std::collections::BTreeSet<_> = world
        .running_of("speed/cache/")
        .into_iter()
        .map(|c| c.id)
        .collect();
    assert_eq!(
        started, adopted,
        "the restart must adopt all four containers"
    );
    for ordinal in 0..4 {
        let allocation = format!("speed/cache/{ordinal}");
        assert_eq!(starts_of(&world, &allocation), 1, "{allocation}");
        assert_eq!(world.max_running(&allocation), 1, "{allocation}");
    }
    assert_eq!(starts_of(&world, "speed/cache/4"), 0);
    assert_eq!(starts_of(&world, "speed/cache/5"), 0);
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn workload_lifecycle() {
    let mut c = Cluster::new(4).await;
    for i in 0..5 {
        let mut labels = Labels::new();
        labels.insert(
            "role".into(),
            if i < 3 { "control" } else { "worker" }.into(),
        );
        c.add_node(NodeOpts {
            labels,
            ingress: i >= 3,
            ..Default::default()
        })
        .await;
    }
    c.init(0).await;
    for i in 1..5 {
        c.join(i).await;
    }
    c.wait_voters(3).await;
    let world = c.world.clone();
    let admin = c.admin().await;

    // ── readiness gates DNS and routes; depends_on; state sequence ──
    world.set_cmd_exit(&["front-ready"], 1);
    let cursor0 = admin
        .events(0, &[])
        .await
        .unwrap()
        .last()
        .map(|e| e.seq)
        .unwrap_or(0);
    admin
        .apply(&blueprint("web/front:1", 2), None, None)
        .await
        .expect("apply web");
    wait_for(LONG, "two front containers running", || {
        let w = world.clone();
        async move { w.running_of("web/front/").len() == 2 }
    })
    .await;
    hold(
        "DependsOnOrder",
        DependsOnOrder(&world, "web/db/", "web/front/"),
    );
    tokio::time::sleep(Duration::from_millis(800)).await; // several readiness periods, still failing
    let front = admin.instances("web", "front").await.unwrap();
    assert!(
        front.iter().all(|i| !i.is_ready()),
        "front ready before its check passed: {front:?}"
    );
    for m in [3, 4] {
        assert!(
            // 1.1.0 (DECISIONS 13): one name per app; only the ready db pod is listed.
            dns_of(&c, m, "web.internal").len() == 1,
            "DNS lists unready instances"
        );
    }
    assert!(
        c.nodes[3]
            .proxy
            .route("www")
            .map_or(true, |r| r.upstreams.is_empty()),
        "the route sends traffic to unready instances"
    );
    world.set_cmd_exit(&["front-ready"], 0);
    wait_for(LONG, "front ready, in DNS and behind the route", || {
        let a = admin.clone();
        let c = &c;
        async move {
            let ready = a
                .ready_instances("web", "front")
                .await
                .map(|l| l.len())
                .unwrap_or(0);
            ready == 2
                && dns_of(c, 3, "web.internal").len() == 3
                && c.nodes[3]
                    .proxy
                    .route("www")
                    .is_some_and(|r| r.upstreams.len() == 2)
        }
    })
    .await;
    // State sequence: scheduled, then ready, for the same pod.
    let ev = admin.events(cursor0, &[]).await.unwrap();
    let first = |t: &str| {
        ev.iter()
            .find(|e| e.event_type == t && e.data.to_string().contains("front"))
            .map(|e| e.seq)
    };
    let (sched, ready) = (
        first(event_type::POD_SCHEDULED),
        first(event_type::POD_READY),
    );
    assert!(
        sched.is_some() && ready.is_some() && sched < ready,
        "state sequence: pod.scheduled {sched:?} then pod.ready {ready:?}"
    );

    // ── hook order: on_start after the container starts ──
    let calls = world.calls();
    for alloc in ["web/front/0", "web/front/1"] {
        let start = calls
            .iter()
            .find(|c| c.op == Op::Start && c.alloc.as_deref() == Some(alloc))
            .map(|c| c.seq);
        let hook = calls
            .iter()
            .find(|c| {
                c.op == Op::Exec(vec!["hook-start".into()]) && c.alloc.as_deref() == Some(alloc)
            })
            .map(|c| c.seq);
        assert!(
            start.is_some() && hook > start,
            "{alloc}: on_start {hook:?} before start {start:?}"
        );
    }

    // ── liveness restart ──
    let before = starts_of(&world, "web/front/0");
    world.set_exec_exit("web/front/0", 1);
    wait_for(LONG, "liveness restarts web/front/0", || {
        let w = world.clone();
        async move { starts_of(&w, "web/front/0") > before }
    })
    .await;
    world.set_exec_exit("web/front/0", 0);

    // ── rolling update, digest fixed per generation, client gone mid-rollout ──
    let old_gen = admin.instances("web", "front").await.unwrap()[0].generation;
    let d1 = digest_of("front v2 first push");
    world.set_tag("web/front:2", &d1);
    {
        // The client applies and goes away; the cluster finishes the rollout alone (G01).
        let gone = c.nodes[1].admin();
        gone.apply(&blueprint("web/front:2", 2), None, None)
            .await
            .expect("apply v2");
    }
    let new_gen = wait_until(LONG, "rollout to the new generation", || {
        let a = admin.clone();
        async move {
            let cm = read_committed(&a).await.ok()?;
            // Sampled at every poll of the rollout.
            hold("AtMostOneSurge", AtMostOneSurge(&cm, "web", "front"));
            let l = cm.instances.get(&("web".into(), "front".into()))?;
            let g = l.iter().map(|i| i.generation).max()?;
            (g > old_gen && l.len() == 2 && l.iter().all(|i| i.generation == g && i.is_ready()))
                .then_some(g)
        }
    })
    .await;
    // The tag moves after the generation was fixed; a new instance of it keeps the digest.
    world.set_tag("web/front:2", &digest_of("front v2 second push"));
    admin.scale("web", "front", 3).await.expect("scale to 3");
    wait_for(LONG, "three ready front instances", || {
        let a = admin.clone();
        async move {
            a.ready_instances("web", "front")
                .await
                .map(|l| l.len() == 3)
                .unwrap_or(false)
        }
    })
    .await;
    let cm = read_committed(&admin).await.unwrap();
    hold(
        "G22_OneDigestPerGeneration",
        G22_OneDigestPerGeneration(&cm, &world),
    );
    let digests: Vec<_> = cm.instances[&("web".to_string(), "front".to_string())]
        .iter()
        .filter(|i| i.generation == new_gen)
        .filter_map(|i| i.digest.clone())
        .collect();
    assert!(
        digests.iter().all(|d| *d == d1),
        "G22: generation {new_gen} digests {digests:?}"
    );
    // on_stop ran before the old generation's containers stopped.
    let calls = world.calls();
    for stop in calls
        .iter()
        .filter(|c| c.op == Op::Stop && c.generation == Some(old_gen))
    {
        let hook = calls
            .iter()
            .find(|h| h.op == Op::Exec(vec!["hook-stop".into()]) && h.container == stop.container);
        assert!(
            hook.is_some_and(|h| h.seq < stop.seq),
            "on_stop did not run before stopping {:?}",
            stop.container
        );
    }

    // ── daemon killed between container start and persist: no duplicate (A06, G08) ──
    let held = world.hold_start("nca-web-front-3-");
    admin.scale("web", "front", 4).await.expect("scale to 4");
    tokio::time::timeout(LONG, held.reached.notified())
        .await
        .expect("the start of web/front/3 was reached");
    let host = world
        .containers()
        .into_iter()
        .find(|k| k.spec.name.contains("nca-web-front-3-"))
        .expect("container of web/front/3")
        .machine;
    let release = held.release.clone();
    tokio::join!(c.kill(host), async move {
        tokio::time::sleep(Duration::from_millis(300)).await;
        release.notify_one();
    });
    c.restart(host).await;
    wait_for(LONG, "web/front/3 ready after the restart", || {
        let a = admin.clone();
        async move {
            a.ready_instances("web", "front")
                .await
                .map(|l| l.iter().any(|i| i.name == "front-3"))
                .unwrap_or(false)
        }
    })
    .await;
    hold("G08_NoDuplicateContainer", G08_NoDuplicateContainer(&world));
    assert_eq!(
        world.max_running("web/front/3"),
        1,
        "G08: two copies of web/front/3 ran"
    );

    // ── voters unreachable: members keep running from the cached view (A10) ──
    let running_before: Vec<String> = world
        .running()
        .into_iter()
        .filter(|k| k.machine >= 3)
        .map(|k| k.id)
        .collect();
    let seq0 = world.last_seq();
    for v in 0..3 {
        c.kill(v).await;
    }
    tokio::time::sleep(Duration::from_secs(4)).await; // twice the reschedule delay, no quorum
    let running_during: Vec<String> = world
        .running()
        .into_iter()
        .filter(|k| k.machine >= 3)
        .map(|k| k.id)
        .collect();
    assert_eq!(
        running_before, running_during,
        "workloads changed while voters were unreachable"
    );
    hold(
        "NoStopWithoutCommit",
        NoStopWithoutCommit(&world.calls_since(seq0)),
    );
    for v in 0..3 {
        c.start(v).await;
    }
    for v in 0..3 {
        c.wait_serving(v).await;
    }
    let admin = c.admin().await;
    c.leader().await;

    // ── a status report for a released generation changes nothing (A16) ──
    let front0 = admin
        .instances("web", "front")
        .await
        .unwrap()
        .into_iter()
        .find(|i| i.name == "front-0")
        .expect("front-0");
    let leader = c.leader().await;
    let raft = c.nodes[leader]
        .cluster()
        .raft
        .clone()
        .expect("leader holds raft");
    let metrics = std::sync::Mutex::new(Metrics::default());
    let front0_id = InstanceId::new("web", "front", 0);
    // (a) A released generation; (b) the current generation and machine, but an earlier
    // allocation (`allocated_at` 0 is never the index of an `Allocate` entry).
    let stale = status_report(
        front0.machine.expect("front-0 placed"),
        vec![
            instance_report(&front0_id, old_gen, 0, InstanceStatus::Failed, true),
            instance_report(
                &front0_id,
                front0.generation,
                0,
                InstanceStatus::Failed,
                true,
            ),
        ],
    );
    let ev_before = admin
        .events(0, &[event_type::POD_FAILED])
        .await
        .unwrap()
        .len();
    ingest(&raft, &metrics, stale)
        .await
        .expect("ingest stale report");
    let after = admin
        .instances("web", "front")
        .await
        .unwrap()
        .into_iter()
        .find(|i| i.name == "front-0");
    assert_eq!(
        after.as_ref(),
        Some(&front0),
        "StatusOnlyForCurrentAllocation: {after:?}"
    );
    assert_eq!(
        admin
            .events(0, &[event_type::POD_FAILED])
            .await
            .unwrap()
            .len(),
        ev_before,
        "a stale report committed pod.failed"
    );

    // ── machine loss: stateless rescheduled, stateful held (A07, A08) ──
    let db = admin.instances("web", "db").await.unwrap();
    let db_machine = db[0].machine.expect("db placed");
    let lost = c.idx_of(db_machine).expect("db host is a test node");
    let other = if lost == 3 { 4 } else { 3 };
    c.kill(lost).await;
    wait_for(LONG, "the lost machine is committed unreachable", || {
        let a = admin.clone();
        async move {
            a.machine(db_machine)
                .await
                .map(|m| !m.reachable)
                .unwrap_or(false)
        }
    })
    .await;
    // The stateless fronts of the lost machine are released and placed again on the machine that
    // is left (after the committed `reschedule_delay`, 2 s here). They are placed, but not ready:
    // `front` has `depends_on: ["db"]` (the machine reconciler starts a pod only when its
    // dependencies are ready in the view: `machine/reconciler.rs`, `deps_ready`), and the only
    // `db` pod is on the unreachable machine, where it reads `unknown`, not ready (decision 43;
    // before it, its stale `Ready` status satisfied the dependency, which is why this wait used to
    // ask for four READY fronts). A replacement front that cannot start before its database is
    // back is the dependency rule, not a pod that does not move: a run measured the two
    // replacements `Scheduled` on the remaining worker and the two untouched ones `Ready` there.
    // So this wait is for the placement; readiness of all four is waited for below, once `db` is
    // back.
    wait_for(
        LONG,
        "stateless front instances moved off the lost machine",
        || {
            let a = admin.clone();
            async move {
                a.instances("web", "front")
                    .await
                    .map(|l| {
                        l.len() == 4
                            && l.iter()
                                .all(|i| i.machine.is_some() && i.machine != Some(db_machine))
                    })
                    .unwrap_or(false)
            }
        },
    )
    .await;
    let db_now = admin.instances("web", "db").await.unwrap();
    assert_eq!(db_now.len(), 1);
    assert_eq!(
        db_now[0].machine,
        Some(db_machine),
        "a stateful instance was reallocated automatically"
    );
    assert_eq!(
        db_now[0].status, "Unknown",
        "the list keeps an unreachable stateful allocation without exposing a stale Ready status"
    );
    hold(
        "G07_NoConcurrentStatefulWriter",
        G07_NoConcurrentStatefulWriter(&world, &["web/db/0".into()]),
    );

    // ── leave --force, then the removed machine boots: it removes its containers ──
    world.power_off(lost); // ForceOnlyWhenStopped: the operator powered it off
    admin
        .machine_action(db_machine, "leave", serde_json::json!({ "force": true }))
        .await
        .expect("leave --force");
    wait_for(LONG, "db replaced on the remaining worker", || {
        let a = admin.clone();
        let target = c.nodes[other].id();
        async move {
            a.ready_instances("web", "db")
                .await
                .map(|l| l.len() == 1 && l[0].machine == Some(target))
                .unwrap_or(false)
        }
    })
    .await;
    // `db` is ready again: the fronts that waited for it start, so all four are ready.
    wait_for(LONG, "four ready fronts once db is back", || {
        let a = admin.clone();
        async move {
            a.ready_instances("web", "front")
                .await
                .map(|l| l.len() == 4 && l.iter().all(|i| i.machine != Some(db_machine)))
                .unwrap_or(false)
        }
    })
    .await;
    c.start(lost).await; // boots with its old identity; every peer call answers `gone`
    wait_for(
        LONG,
        "the removed machine removed its nca containers",
        || {
            let w = world.clone();
            async move { w.live_containers().iter().all(|k| k.machine != lost) }
        },
    )
    .await;
    hold(
        "G07_NoConcurrentStatefulWriter",
        G07_NoConcurrentStatefulWriter(&world, &["web/db/0".into()]),
    );
    hold("G08_NoDuplicateContainer", G08_NoDuplicateContainer(&world));

    c.shutdown_all().await;
}
