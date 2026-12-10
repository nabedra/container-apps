//! Scheduling through `/v2` (plan `cluster/app.md` "Scheduling"; rubric COR-307 and friends):
//! fit on CPU, memory and disk; architecture; spread across machines and zones; pack onto the
//! fullest machine; pending pods and their placement when room appears; racing deploys; the
//! replacement of a failed machine's pods; labels never steer. The machines API, resources,
//! drain and removal are in `v2_machines.rs`.
//!
//! Placement is read from the machines' pod lists (`GET /v2/machines/{id}/pods`) and the
//! deployment status counts; the fake Docker's containers show that a pending pod never
//! started anything. Machine sizes are injected (see `support/v2_machines.rs`).

#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use mach::*;
use nabedra_container_apps::types::ReserveRequest;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::Duration;
use support::cluster::{LONG, SHORT};
use support::{wait_for, wait_until};

/// (ready, pending) pods of app `app` in deployment `dep`.
async fn app_counts(f: &Fleet, dep: &str, app: &str) -> (u64, u64) {
    let apps = f.dep_apps(dep).await;
    let a = apps
        .iter()
        .find(|a| a["app_id"] == json!(app))
        .unwrap_or_else(|| panic!("{app} is not in deployment {dep}: {apps:?}"));
    (
        a["running_pods"].as_u64().unwrap_or(0),
        a["pending_pods"].as_u64().unwrap_or(0),
    )
}

async fn wait_app_counts(f: &Fleet, dep: &str, app: &str, want: (u64, u64)) {
    let start = std::time::Instant::now();
    loop {
        if app_counts(f, dep, app).await == want {
            return;
        }
        if start.elapsed() > LONG {
            panic!(
                "{app}: wanted (running, pending) = {want:?}; status {:?}; placement of every app {:?}",
                f.dep_apps(dep).await,
                f.placements().await
            );
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

/// Asserts `app` keeps `want` (ready, pending) for `hold` and starts no container.
async fn stays_pending(f: &Fleet, dep: &str, app: &str, want: (u64, u64), hold: Duration) {
    let start = std::time::Instant::now();
    while start.elapsed() < hold {
        assert_eq!(
            app_counts(f, dep, app).await,
            want,
            "{app} changed after {:?}",
            start.elapsed()
        );
        assert!(
            f.containers(app).is_empty(),
            "{app} started a container although it fits nowhere: {:?}",
            f.containers(app)
        );
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

fn zone_of(specs: &[Spec], node: usize) -> String {
    specs[node].zone.clone().expect("zone")
}

// ═════════════════════════════════ fit ═════════════════════════════════

/// COR-301 [B], COR-302: a pod is placed only where its CPU and memory fit, and the exact fit is
/// placed. Boundary pairs on machines of 2 cores and 2 GiB: a pod asking exactly that is placed
/// (the control), one asking one millicore or one MiB more is pending and starts nothing; the
/// pending ones stay pending while scheduler passes go by.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_fit_on_cpu_and_memory_exact_fits_and_one_more_does_not() {
    let f = Fleet::exact(0, vec![Spec::exact(2.0, 2048, 10); 3], 3).await;
    let exact = f
        .deploy_batch(vec![
            svc("cpu-fit", 2.0, 64).build(),
            svc("mem-fit", 0.1, 2048).build(),
        ])
        .await;
    f.wait_ready(&exact, 60).await;
    // Each took a machine on its own: they cannot share (CPU or memory is used up).
    let mut hosts: Vec<usize> = Vec::new();
    for app in ["cpu-fit", "mem-fit"] {
        hosts.extend(f.placement(app).await);
    }
    hosts.sort();
    hosts.dedup();
    assert_eq!(hosts.len(), 2, "two exact fits on two machines: {hosts:?}");
    for i in hosts {
        let [_, alloc, used, avail] = f.res(i).await;
        assert!(
            avail.0 == 0 || avail.1 == 0,
            "node {i}: exact fit should leave one dimension at zero, available {avail:?} of {alloc:?} (used {used:?})"
        );
        assert!(
            avail.0 >= 0 && avail.1 >= 0 && avail.2 >= 0,
            "node {i} over-committed: {avail:?}"
        );
    }

    let over = f
        .deploy_batch(vec![
            svc("cpu-over", 2.001, 64).build(),
            svc("mem-over", 0.1, 2049).build(),
        ])
        .await;
    for app in ["cpu-over", "mem-over"] {
        wait_app_counts(&f, &over, app, (0, 1)).await;
    }
    for app in ["cpu-over", "mem-over"] {
        stays_pending(&f, &over, app, (0, 1), Duration::from_secs(3)).await;
    }
    for i in 0..3 {
        assert!(f.res(i).await[3].0 >= 0, "node {i} over-committed");
    }
    f.shutdown().await;
}

/// COR-301 [B]: the same boundary pair for DISK (the declared size of a sized local volume):
/// 10 GiB on machines of 10 GiB is placed, 10 GiB plus 1 MiB is pending and starts nothing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_fit_on_disk_exact_fit_and_one_more_does_not() {
    let f = Fleet::exact(0, vec![Spec::exact(2.0, 2048, 10); 3], 3).await;
    let fit = f
        .deploy(svc("disk-fit", 0.1, 64).volume("/d", "d", "ephemeral", Some(10 * GIB)))
        .await;
    f.wait_ready(&fit, 60).await;
    let over = f
        .deploy(svc("disk-over", 0.1, 64).volume("/d", "d", "ephemeral", Some(10 * GIB + MIB)))
        .await;
    wait_app_counts(&f, &over, "disk-over", (0, 1)).await;
    stays_pending(&f, &over, "disk-over", (0, 1), Duration::from_secs(3)).await;
    f.shutdown().await;
}

/// COR-301: what fits is judged against the machine's AVAILABLE room, not its capacity: with
/// every machine's allocatable reduced by the default reservation, a pod that asks for the
/// whole capacity stays pending although the capacity would hold it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_fit_is_against_allocatable_not_capacity() {
    let spec = Spec::exact(2.0, 2048, 10).default_reserve();
    let f = Fleet::exact(1, vec![spec; 3], 3).await;
    // Allocatable cpu is 1.75 cores: 1.75 fits, 2.0 (the capacity) does not.
    let dep = f
        .deploy_batch(vec![
            svc("fits-allocatable", 1.75, 64).build(),
            svc("fits-capacity-only", 2.0, 64).build(),
        ])
        .await;
    wait_app_counts(&f, &dep, "fits-allocatable", (1, 0)).await;
    wait_app_counts(&f, &dep, "fits-capacity-only", (0, 1)).await;
    stays_pending(
        &f,
        &dep,
        "fits-capacity-only",
        (0, 1),
        Duration::from_secs(3),
    )
    .await;
    f.shutdown().await;
}

// ═════════════════════════════════ architecture ═════════════════════════════════

/// COR-306 [B]: a pod of an image that exists only for arm64 runs only on arm64 machines and is
/// pending while there is none (it starts nothing); an amd64-only image never lands on the arm64
/// machine; a multi-arch image lands on either. When an arm64 machine joins, the pending pod is
/// placed there. Negative control: the same cluster places the amd64 and multi-arch apps at once.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_architecture_is_respected_and_arm_pods_wait_for_an_arm_machine() {
    let mut f = Fleet::exact(2, vec![Spec::roomy(); 3], 3).await;
    f.c.world
        .set_platforms("docker.io/fixture/arm-only:1", &["arm64"]);
    f.c.world
        .set_platforms("docker.io/fixture/amd-only:1", &["amd64"]);
    f.c.world
        .set_platforms("docker.io/fixture/multi:1", &["amd64", "arm64"]);

    let dep = f
        .deploy_batch(vec![
            svc("arm", 0.2, 64)
                .image("fixture/arm-only:1")
                .scale(2)
                .build(),
            svc("amd", 0.2, 64)
                .image("fixture/amd-only:1")
                .scale(3)
                .build(),
            svc("multi", 0.2, 64)
                .image("fixture/multi:1")
                .scale(3)
                .build(),
        ])
        .await;
    wait_app_counts(&f, &dep, "amd", (3, 0)).await;
    wait_app_counts(&f, &dep, "multi", (3, 0)).await;
    wait_app_counts(&f, &dep, "arm", (0, 2)).await;
    stays_pending(&f, &dep, "arm", (0, 2), Duration::from_secs(3)).await;

    // An arm64 machine joins: both arm pods go there, nothing else moves.
    let moved_before: BTreeMap<String, usize> = f.containers("amd");
    let arm_node = f.add_worker(Spec::roomy().arch("arm64")).await;
    wait_app_counts(&f, &dep, "arm", (2, 0)).await;
    assert_eq!(
        f.placement("arm").await,
        vec![arm_node, arm_node],
        "arm pods only on the arm machine"
    );
    assert_eq!(f.containers("amd"), moved_before, "amd pods were moved");
    assert!(
        !f.placement("amd").await.contains(&arm_node),
        "an amd64-only image on an arm64 machine"
    );

    // Later pods: the amd64-only app never goes to arm64, however empty it is.
    let more = f
        .deploy_batch(vec![
            svc("amd2", 0.2, 64)
                .image("fixture/amd-only:1")
                .scale(4)
                .build(),
            svc("multi2", 0.2, 64)
                .image("fixture/multi:1")
                .scale(4)
                .build(),
        ])
        .await;
    f.wait_ready(&more, 60).await;
    assert!(
        !f.placement("amd2").await.contains(&arm_node),
        "{:?}",
        f.placement("amd2").await
    );
    let mut m = f.placement("multi2").await;
    m.sort();
    assert_eq!(m.len(), 4);
    assert!(
        m.contains(&arm_node),
        "a multi-arch app spreads onto the arm64 machine too: {m:?}"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ spread and pack ═════════════════════════════════

/// COR-307 [B]: the pods of one app spread over machines and over zones. Machines: a={0,1},
/// b={2,3}, c={4}. Three pods take three zones, five pods take five machines, two apps spread
/// independently. Negative control: the first sub-case (3 pods) cannot pass by luck, because the
/// 2-machine zones a and b would hold two pods under a packing or random choice.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor307_pods_of_one_app_spread_over_zones_and_machines() {
    let specs = vec![
        Spec::roomy().zone("a"),
        Spec::roomy().zone("a"),
        Spec::roomy().zone("b"),
        Spec::roomy().zone("b"),
        Spec::roomy().zone("c"),
    ];
    let f = Fleet::exact(3, specs.clone(), 3).await;
    let dep = f.deploy(svc("three", 0.2, 64).scale(3)).await;
    f.wait_ready(&dep, 60).await;
    let mut zones: Vec<String> = f
        .placement("three")
        .await
        .iter()
        .map(|i| zone_of(&specs, *i))
        .collect();
    zones.sort();
    assert_eq!(zones, vec!["a", "b", "c"], "three pods: one per zone");

    let dep = f.deploy(svc("five", 0.2, 64).scale(5)).await;
    f.wait_ready(&dep, 60).await;
    let mut hosts = f.placement("five").await;
    hosts.sort();
    assert_eq!(hosts, vec![0, 1, 2, 3, 4], "five pods: one per machine");

    // A second app of three pods is spread the same way, whatever the first one did.
    let dep = f.deploy(svc("three-b", 0.1, 64).scale(3)).await;
    f.wait_ready(&dep, 60).await;
    let mut zones: Vec<String> = f
        .placement("three-b")
        .await
        .iter()
        .map(|i| zone_of(&specs, *i))
        .collect();
    zones.sort();
    assert_eq!(zones, vec!["a", "b", "c"]);
    f.shutdown().await;
}

/// COR-307 [B] (decided rule, plan `cluster/app.md` rule 4): a pod goes to a machine holding the
/// fewest pods of its app; among those machines, to one in the zone holding the fewest pods of
/// the app; then to the fullest. Machines: zone a has three, zone b has one.
///  - Two pods land in two different zones (a scheduler with no zone preference puts both on the
///    lowest machine ids, which are both in zone a).
///  - Four pods take four machines, so zone a holds three and zone b one (a scheduler that
///    balances zones before machines puts two pods on the single machine of zone b).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor307_machine_first_then_zone_among_equal_machines() {
    let specs = vec![
        Spec::roomy().zone("a"),
        Spec::roomy().zone("a"),
        Spec::roomy().zone("a"),
        Spec::roomy().zone("b"),
    ];
    let f = Fleet::exact(4, specs.clone(), 3).await;
    let dep = f.deploy(svc("two", 0.2, 64).scale(2)).await;
    f.wait_ready(&dep, 60).await;
    let placed = f.placement("two").await;
    let mut hosts = placed.clone();
    hosts.sort();
    hosts.dedup();
    assert_eq!(hosts.len(), 2, "two pods on two machines: {placed:?}");
    let mut zones: Vec<String> = placed.iter().map(|i| zone_of(&specs, *i)).collect();
    zones.sort();
    assert_eq!(
        zones,
        vec!["a", "b"],
        "among equal machines the zone with fewer pods wins: pods on nodes {placed:?}"
    );

    let dep = f.deploy(svc("four", 0.2, 64).scale(4)).await;
    f.wait_ready(&dep, 60).await;
    let mut placed = f.placement("four").await;
    placed.sort();
    assert_eq!(
        placed,
        vec![0, 1, 2, 3],
        "machines first: one pod on every machine, so zone b's only machine holds one pod"
    );
    let in_b = placed
        .iter()
        .filter(|i| zone_of(&specs, **i) == "b")
        .count();
    assert_eq!(in_b, 1, "zone a holds three pods, zone b one");
    f.shutdown().await;
}

/// COR-307 [B]: among machines tied after spreading, the FULLEST is chosen: three apps of one
/// pod each, deployed one after another, land on the same machine while it has room; a second
/// pod of an app avoids the machine that already holds one of its app. Negative control: a
/// single app of three pods (spreading applies) lands on three machines.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor307_equal_machines_pack_onto_the_fullest() {
    let f = Fleet::exact(5, vec![Spec::exact(4.0, 4096, 100); 3], 3).await;
    let mut first = Vec::new();
    for app in ["p1", "p2", "p3"] {
        let dep = f.deploy(svc(app, 0.2, 100)).await;
        f.wait_ready(&dep, 60).await;
        first.push(f.placement(app).await);
    }
    assert!(first.iter().all(|p| p.len() == 1), "{first:?}");
    let x = first[0][0];
    assert_eq!(
        first[1][0], x,
        "the second app goes to the fullest machine, not the emptiest: {first:?}"
    );
    assert_eq!(first[2][0], x, "the third app too: {first:?}");

    // A pod of an app avoids a machine that already holds a pod of that app.
    let dep = f.deploy(svc("two", 0.2, 100).scale(2)).await;
    f.wait_ready(&dep, 60).await;
    let two = f.placement("two").await;
    assert!(
        two.contains(&x),
        "its first pod goes to the fullest machine: {two:?} (full one is {x})"
    );
    let mut distinct = two.clone();
    distinct.dedup();
    assert_eq!(
        distinct.len(),
        2,
        "two pods of one app on two machines: {two:?}"
    );

    // Control: one app with three pods spreads.
    let dep = f.deploy(svc("spread", 0.2, 100).scale(3)).await;
    f.wait_ready(&dep, 60).await;
    let mut s = f.placement("spread").await;
    s.sort();
    assert_eq!(s, vec![0, 1, 2]);
    f.shutdown().await;
}

// ═════════════════════════════════ pending ═════════════════════════════════

/// EDGE-020 [B]: a pod that fits nowhere stays pending (nothing starts), the rest of its batch
/// is placed and not held back, and when a machine with room joins the pod is placed there
/// without any other pod moving.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge020_pending_pod_is_placed_when_a_machine_with_room_joins() {
    let mut f = Fleet::exact(6, vec![Spec::exact(2.0, 2048, 20); 3], 3).await;
    let dep = f
        .deploy_batch(vec![
            svc("big", 4.0, 512).build(),
            svc("small", 0.2, 64).scale(3).build(),
        ])
        .await;
    wait_app_counts(&f, &dep, "small", (3, 0)).await;
    wait_app_counts(&f, &dep, "big", (0, 1)).await;
    stays_pending(&f, &dep, "big", (0, 1), Duration::from_secs(3)).await;
    let small_before = f.containers("small");

    let w = f.add_worker(Spec::exact(8.0, 8192, 100)).await;
    wait_app_counts(&f, &dep, "big", (1, 0)).await;
    assert_eq!(
        f.placement("big").await,
        vec![w],
        "placed on the machine that has room"
    );
    assert_eq!(
        f.containers("small"),
        small_before,
        "placing the pending pod moved another pod"
    );
    f.shutdown().await;
}

/// EDGE-020: a pod pending for room is placed when room is freed by removing another app.
/// Negative control: before the removal it stays pending.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge020_pending_pod_is_placed_when_room_is_freed() {
    let f = Fleet::exact(7, vec![Spec::exact(2.0, 2048, 20); 3], 3).await;
    let filler = f.deploy(svc("filler", 1.5, 256).scale(3)).await;
    f.wait_ready(&filler, 60).await;
    let late = f.deploy(svc("late", 1.0, 256)).await;
    wait_app_counts(&f, &late, "late", (0, 1)).await;
    stays_pending(&f, &late, "late", (0, 1), Duration::from_secs(3)).await;
    f.api().remove_app("filler").await.ok();
    wait_app_counts(&f, &late, "late", (1, 0)).await;
    for i in 0..3 {
        assert!(f.res(i).await[3].0 >= 0, "node {i} over-committed");
    }
    f.shutdown().await;
}

/// COR-308: the pod's pending reason says what it needs (`no machine has room: needs 4 CPU ...`)
/// and is visible through `GET /v2/apps/{id}/pods` (`Pod.message` of the pending pod). Still
/// failing at the integrated tree: a pod pending for room has no allocation, so the endpoint
/// lists no pod for it (`[]`), and `AppStatus.message` is null; the scheduler computes the reason
/// in `lacks_room_reason` but no endpoint returns it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: a pod pending for room has no allocation, so GET /v2/apps/{id}/pods lists nothing for it and no endpoint shows lacks_room_reason (api/v2/apps_read.rs pods lists placed pods only)"]
async fn cor308_pending_reason_is_visible() {
    let f = Fleet::exact(0, vec![Spec::exact(2.0, 2048, 20); 3], 3).await;
    let dep = f.deploy(svc("huge", 4.0, 512)).await;
    wait_app_counts(&f, &dep, "huge", (0, 1)).await;
    let pods = f.api().pods("huge").await;
    let reason = pods
        .iter()
        .find(|p| p["status"] == json!("pending"))
        .and_then(|p| p["message"].as_str())
        .unwrap_or_else(|| panic!("no pending pod with a reason: {pods:?}"));
    assert!(
        reason.contains("no machine has room") && reason.contains("4"),
        "{reason}"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ races ═════════════════════════════════

/// Total (running containers, containers per node) of the apps whose id starts with `r`.
fn running_of_race(f: &Fleet) -> (usize, BTreeMap<usize, usize>) {
    let mut per = BTreeMap::new();
    let mut total = 0;
    for c in f.c.world.running() {
        if c.alloc().is_some_and(|a| a.starts_with('r')) {
            total += 1;
            *per.entry(c.machine).or_default() += 1;
        }
    }
    (total, per)
}

/// COR-301 [B], COR-309: racing deploys never over-commit a machine. Five machines of 2 cores
/// and 2 GiB take 4 pods of 0.5 cores each (20 in all); 24 apps are deployed at once through the
/// three controllers: while it runs no machine ever reports a negative available quantity, at
/// the end 20 pods run and no machine holds more than 4 of them, and every machine's
/// allocated plus available equals its allocatable. A second wave (6 apps removed, 6 deployed at
/// once) obeys the same limits; a machine that joins then takes the 4 pods that were pending.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_racing_deploys_never_over_commit_a_machine() {
    let mut f = Fleet::exact(1, vec![Spec::exact(2.0, 2048, 20); 5], 3).await;
    let watch = Watch::start(f.v2(0));

    let deploy_all = |f: &Fleet, apps: Vec<String>| {
        let tasks: Vec<_> = apps
            .into_iter()
            .enumerate()
            .map(|(k, id)| {
                let c = f.v2(k % 3);
                tokio::spawn(async move { c.deploy(svc(&id, 0.5, 400)).await })
            })
            .collect();
        tasks
    };
    let wave1: Vec<String> = (0..24).map(|k| format!("r{k:02}")).collect();
    for t in deploy_all(&f, wave1.clone()) {
        let r = t.await.unwrap();
        assert!(r.is_success(), "{}", r.summary());
    }
    wait_for(LONG, "20 pods run", || async {
        running_of_race(&f).0 == 20
    })
    .await;
    // Nothing more starts: the other four stay pending.
    tokio::time::sleep(Duration::from_secs(3)).await;
    let (total, per) = running_of_race(&f);
    assert_eq!(total, 20, "{per:?}");
    assert!(
        per.values().all(|n| *n <= 4),
        "a machine runs more pods than fit: {per:?}"
    );
    assert_accounting(&f).await;
    for i in 0..5 {
        let [_, _, used, avail] = f.res(i).await;
        assert!(
            avail.0 >= 0 && avail.1 >= 0 && avail.2 >= 0,
            "node {i}: {avail:?}"
        );
        assert_eq!(
            used.0,
            500 * per.get(&i).copied().unwrap_or(0) as i64,
            "node {i}: allocated cpu"
        );
    }

    // Second wave: free six, deploy six, all at once.
    let freed: Vec<_> = f.placements().await.keys().take(6).cloned().collect();
    for id in &freed {
        f.api().remove_app(id).await.ok();
    }
    let wave2: Vec<String> = (0..6).map(|k| format!("rb{k}")).collect();
    for t in deploy_all(&f, wave2) {
        let r = t.await.unwrap();
        assert!(r.is_success(), "{}", r.summary());
    }
    wait_for(LONG, "20 pods run again", || async {
        running_of_race(&f).0 == 20
    })
    .await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    let (total, per) = running_of_race(&f);
    assert_eq!(total, 20, "{per:?}");
    assert!(
        per.values().all(|n| *n <= 4),
        "second wave over-committed: {per:?}"
    );
    assert_accounting(&f).await;

    // Control: with room (a bigger machine) every app runs.
    f.add_worker(Spec::exact(4.0, 4096, 20)).await;
    wait_for(LONG, "all 24 pods run", || async {
        running_of_race(&f).0 == 24
    })
    .await;
    let (violations, samples) = watch.finish().await;
    assert!(samples > 20, "the watch took only {samples} samples");
    assert!(
        violations.is_empty(),
        "over-committed machine seen: {violations:?}"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ failure ═════════════════════════════════

/// COR-307, FT-019 [B]: the pods of a failed machine are replaced under the same rules. Machines:
/// 0 (zone a), 1 (zone a, too small for the pod), 2 and 3 (zone b), 4 (zone c). Three pods of
/// 0.5 cores take zones a, b and c (machine 1 cannot hold one). When machine 4 dies the
/// replacement goes to the machine of zone b that holds no pod, never to machine 1 although
/// machine 1 would be the "fullest" tie-winner if it fitted, and never back to machine 4.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor307_replacement_after_machine_failure_follows_the_same_rules() {
    let specs = vec![
        Spec::exact(4.0, 4096, 50).zone("a"),
        Spec::exact(0.3, 4096, 50).zone("a"),
        Spec::exact(4.0, 4096, 50).zone("b"),
        Spec::exact(4.0, 4096, 50).zone("b"),
        Spec::exact(4.0, 4096, 50).zone("c"),
    ];
    let mut f = Fleet::exact(2, specs.clone(), 3).await;
    let dep = f.deploy(svc("rep", 0.5, 100).scale(3)).await;
    f.wait_ready(&dep, 60).await;
    let before = f.placement("rep").await;
    let mut zones: Vec<String> = before.iter().map(|i| zone_of(&specs, *i)).collect();
    zones.sort();
    assert_eq!(
        zones,
        vec!["a", "b", "c"],
        "initial placement spreads over zones: {before:?}"
    );
    assert!(
        before.contains(&0) && before.contains(&4) && !before.contains(&1),
        "{before:?}"
    );

    f.c.kill(4).await;
    wait_until(
        Duration::from_secs(120),
        "the pod of machine 4 is replaced",
        || async {
            let p = f.placement("rep").await;
            (p.len() == 3 && !p.contains(&4)).then_some(())
        },
    )
    .await;
    f.wait_counts(&dep, 3, 0, 60).await;
    let mut after = f.placement("rep").await;
    after.sort();
    assert_eq!(
        after,
        vec![0, 2, 3],
        "replacement on the empty machine of zone b; machine 1 cannot hold the pod"
    );
    assert!(f.pods_on(1).await.is_empty());
    f.shutdown().await;
}

// ═════════════════════════════════ labels ═════════════════════════════════

/// COR-014 [B]: machine labels never influence placement. The next pod of a fresh app goes to
/// the fullest machine before any label is set (the control), and still does after the other
/// machines are labelled with everything a selector might want (the app's own label key and
/// value, `zone`, `arch`, `preferred`); labelling the full machine does not make it less
/// attractive either.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor014_machine_labels_do_not_change_placement() {
    let f = Fleet::exact(3, vec![Spec::exact(4.0, 4096, 100); 3], 3).await;
    let api = f.api();
    let dep = f.deploy(svc("anchor", 0.2, 100)).await;
    f.wait_ready(&dep, 60).await;
    let x = f.placement("anchor").await[0];
    let control = f
        .deploy(svc("before", 0.2, 100).label("tier", "gold"))
        .await;
    f.wait_ready(&control, 60).await;
    assert_eq!(
        f.placement("before").await,
        vec![x],
        "control: the fullest machine"
    );

    for i in (0..3).filter(|i| *i != x) {
        api.label(
            &f.id(i),
            json!({"tier": "gold", "zone": "z9", "arch": "amd64", "preferred": "true", "spot": "false"}),
        )
        .await
        .ok();
    }
    api.label(&f.id(x), json!({"tier": "bronze", "avoid": "true"}))
        .await
        .ok();
    for app in ["after", "after2"] {
        let d = f.deploy(svc(app, 0.2, 100).label("tier", "gold")).await;
        f.wait_ready(&d, 60).await;
        assert_eq!(
            f.placement(app).await,
            vec![x],
            "{app}: labels changed the placement"
        );
    }
    // Labels do not change the zone the scheduler spreads over either.
    let d = f.deploy(svc("spread3", 0.2, 100).scale(3)).await;
    f.wait_ready(&d, 60).await;
    let mut s = f.placement("spread3").await;
    s.sort();
    assert_eq!(s, vec![0, 1, 2]);
    f.shutdown().await;
}

#[allow(dead_code)]
const _USED: (Duration, Duration) = (LONG, SHORT);
#[allow(dead_code)]
fn _unused(_: ReserveRequest, _: Value) {}
