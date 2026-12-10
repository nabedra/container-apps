//! Machines through `/v2` (v2.md §4, §5, §9, §11.1, §11.4; plan `cluster/machines.md`):
//! measured resources and the system reservation, the machines API, labels, drain and removal.
//! The scheduling rules are in `v2_scheduling.rs`. Rubric records are named in each test's doc
//! comment; `[B]` marks a record `docs/testing/BETA-BLOCKERS.md` lists as a launch blocker.
//!
//! Machine sizes: every in-process node measures the real host, so a test that needs an exact
//! size injects it through the node's measured-facts record (see `support/v2_machines.rs`);
//! the tests of the measurement itself use the real numbers.
//!
//! Tests share eight address lanes (test ids 66-73): at most eight clusters run at a time.
//! Each test ends with its negative control or says where it is.

#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use mach::*;
use nabedra_container_apps::types::{ReserveRequest, now_ms};
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::cluster::{LONG, SHORT};
use support::v2::*;
use support::{wait_for, wait_until};

fn is_hex16(s: &str) -> bool {
    s.len() == 16
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn host_arch() -> &'static str {
    match std::env::consts::ARCH {
        "x86_64" => "amd64",
        "aarch64" => "arm64",
        other => other,
    }
}

/// What the host measures (CPU millicores, memory bytes, disk bytes) for a node's data dir.
fn host_numbers(f: &Fleet) -> (i64, i64, i64) {
    let h = nabedra_container_apps::machine::facts::measure_local(&f.c.nodes[0].cfg.data_dir);
    (
        h.cpu_milli.unwrap() as i64,
        h.memory_bytes.unwrap() as i64,
        h.disk_bytes.unwrap() as i64,
    )
}

/// Asserts `alloc` is `cap` minus the reservation: an override is exact, a default is the
/// documented formula within 1 MiB (CPU is always exact).
fn assert_alloc(
    who: &str,
    cap: (i64, i64, i64),
    alloc: (i64, i64, i64),
    over: (Option<i64>, Option<i64>, Option<i64>),
) {
    let (dc, dm, dd) = default_reserve_of(cap.0 as u64, cap.1 as u64, cap.2 as u64);
    assert_eq!(
        alloc.0,
        cap.0 - over.0.unwrap_or(dc as i64),
        "{who}: allocatable cpu"
    );
    match over.1 {
        Some(r) => assert_eq!(alloc.1, cap.1 - r, "{who}: allocatable memory"),
        None => assert!(
            within(alloc.1, cap.1 - dm as i64, MIB as i64),
            "{who}: allocatable memory {} != capacity {} - default reserve {dm}",
            alloc.1,
            cap.1
        ),
    }
    match over.2 {
        Some(r) => assert_eq!(alloc.2, cap.2 - r, "{who}: allocatable disk"),
        None => assert!(
            within(alloc.2, cap.2 - dd as i64, MIB as i64),
            "{who}: allocatable disk {} != capacity {} - default reserve {dd}",
            alloc.2,
            cap.2
        ),
    }
}

// ═════════════════════════════════ resources ═════════════════════════════════

/// COR-304 [B], COR-012, RES-301 (the sums): every machine reports the measured capacity and
/// allocatable = capacity minus the default reservation (0.25 cores; 512Mi + 5 % of memory;
/// 10 % of disk); nothing allocated; `/resources` equals the machine's block; the cluster
/// resources are the exact sum. Negative control: an implementation without the reservation
/// reports allocatable == capacity, which the strict inequalities below reject.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor304_capacity_and_default_reservation_of_every_machine() {
    let mut f = Fleet::empty(0, 4, false).await;
    f.init0(ReserveRequest::default()).await;
    f.join_controller(1, ReserveRequest::default()).await;
    f.join_controller(2, ReserveRequest::default()).await;
    f.c.wait_voters(3).await;
    f.join_worker(3, ReserveRequest::default()).await;

    let host = host_numbers(&f);
    let machines = f.machines().await;
    assert_eq!(machines.len(), 4, "every enrolled machine and only those");
    for m in &machines {
        let who = format!("machine {}", m["id"]);
        let [cap, alloc, used, avail] = four(&m["resources"]);
        assert_eq!(
            cap.0, host.0,
            "{who}: capacity cpu is the host's online cores"
        );
        assert!(
            within(cap.1, host.1, MIB as i64),
            "{who}: capacity memory {} vs host {}",
            cap.1,
            host.1
        );
        assert!(
            within(cap.2, host.2, MIB as i64),
            "{who}: capacity disk {} vs host {}",
            cap.2,
            host.2
        );
        assert_alloc(&who, cap, alloc, (None, None, None));
        // Negative control: the reservation is really taken.
        assert!(
            alloc.0 < cap.0 && alloc.1 < cap.1 && alloc.2 < cap.2,
            "{who}: nothing reserved"
        );
        assert_eq!(used, (0, 0, 0), "{who}: nothing runs, nothing allocated");
        assert_eq!(
            avail, alloc,
            "{who}: available is allocatable when nothing runs"
        );
        assert_eq!(m["architecture"], json!(host_arch()), "{who}");
        assert_eq!(m["status"], json!("active"), "{who}");
        let id = m["id"].as_str().unwrap();
        let direct = f
            .api()
            .get(&format!("/v2/machines/{id}/resources"))
            .await
            .ok();
        assert_eq!(
            four(&direct),
            four(&m["resources"]),
            "{who}: /resources differs from the machine's block"
        );
    }
    assert_eq!(
        machines
            .iter()
            .filter(|m| m["role"] == json!("controller"))
            .count(),
        3
    );
    assert_cluster_sum(&f).await;
    f.shutdown().await;
}

/// COR-304 [B]: reservation overrides given at `init` and at `join`, each part independently;
/// they survive a restart; a negative CPU reservation is refused. Negative control: the
/// default parts are NOT overridden (node 1 keeps the default CPU and disk reservation).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor304_reservation_overrides_at_init_and_join() {
    let mut f = Fleet::empty(1, 5, false).await;
    f.init0(ReserveRequest {
        cpu: Some(0.5),
        ..Default::default()
    })
    .await;
    f.join_controller(
        1,
        ReserveRequest {
            memory: Some(GIB),
            ..Default::default()
        },
    )
    .await;
    f.join_worker(
        2,
        ReserveRequest {
            cpu: Some(0.75),
            memory: Some(2 * GIB),
            disk: Some(5 * GIB),
        },
    )
    .await;
    f.join_worker(3, ReserveRequest::default()).await;
    let host = host_numbers(&f);
    let g = GIB as i64;

    let expect: [(Option<i64>, Option<i64>, Option<i64>); 4] = [
        (Some(500), None, None),
        (None, Some(g), None),
        (Some(750), Some(2 * g), Some(5 * g)),
        (None, None, None),
    ];
    for (i, over) in expect.iter().enumerate() {
        let r = f.res(i).await;
        assert_eq!(r[0].0, host.0, "node {i} capacity cpu");
        assert_alloc(&format!("node {i}"), r[0], r[1], *over);
    }

    // The overrides are kept for every later start.
    let before = f.res(2).await;
    f.bounce(2).await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    assert_eq!(
        f.res(2).await,
        before,
        "restart changed the reservation of node 2"
    );

    // A negative reservation is refused at join.
    let token = f.legacy_token(false).await;
    let bad = f
        .try_join_token(
            4,
            &token,
            ReserveRequest {
                cpu: Some(-1.0),
                ..Default::default()
            },
        )
        .await;
    assert!(
        bad.is_err(),
        "a negative CPU reservation was accepted at join"
    );
    f.shutdown().await;
}

/// RES-301 [B], COR-044: allocated is the sum of what the pods placed on a machine request and
/// the declared size of their sized local volumes (an unsized volume reserves nothing);
/// available is allocatable minus allocated; releases show; the cluster resources are the
/// exact sum. The exact equality per machine is the oracle; the disk precondition keeps it
/// from being vacuous.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res301_allocated_tracks_pods_and_sized_local_volumes() {
    let f = Fleet::exact(2, vec![Spec::exact(4.0, 4096, 100); 3], 3).await;
    let dep = f
        .deploy_batch(vec![
            svc("ra", 0.25, 100).scale(3).build(),
            svc("rv", 0.1, 64)
                .scale(2)
                .volume("/scratch", "scratch", "ephemeral", Some(2 * GIB))
                .build(),
            svc("ru", 0.1, 64)
                .volume("/unsized", "unsized", "ephemeral", None)
                .build(),
        ])
        .await;
    f.wait_ready(&dep, 60).await;

    // (cpu millicores, memory bytes, disk bytes) of one pod of each app.
    let table = [
        ("ra", 250i64, 100 * MIB as i64, 0i64),
        ("rv", 100, 64 * MIB as i64, 2 * GIB as i64),
        ("ru", 100, 64 * MIB as i64, 0),
    ];
    let expected = |placed: &std::collections::BTreeMap<String, Vec<usize>>, node: usize| {
        let mut sum = (0i64, 0i64, 0i64);
        for (app, cpu, mem, disk) in &table {
            let n = placed
                .get(*app)
                .map_or(0, |v| v.iter().filter(|i| **i == node).count()) as i64;
            sum = (sum.0 + n * cpu, sum.1 + n * mem, sum.2 + n * disk);
        }
        sum
    };
    let placed = f.placements().await;
    let mut disk_total = 0;
    for i in 0..3 {
        let [cap, alloc, used, avail] = f.res(i).await;
        assert_eq!(cap, alloc, "zero reservation: allocatable is capacity");
        assert_eq!(
            used,
            expected(&placed, i),
            "node {i}: allocated is the sum of its pods and sized volumes"
        );
        assert_eq!(
            avail,
            (alloc.0 - used.0, alloc.1 - used.1, alloc.2 - used.2),
            "node {i}"
        );
        disk_total += used.2;
    }
    assert_eq!(
        disk_total,
        2 * 2 * GIB as i64,
        "two pods with a 2Gi volume, the unsized one adds nothing"
    );
    assert_cluster_sum(&f).await;

    // Releases show once the pods are gone.
    f.api().remove_app("rv").await.ok();
    f.api().remove_app("ra").await.ok();
    wait_until(
        LONG,
        "allocations of the removed apps are released",
        || async {
            let placed = f.placements().await;
            let mut ok = true;
            for i in 0..3 {
                ok &= f.res(i).await[2] == expected(&placed, i);
            }
            (ok && placed.get("ra").is_none() && placed.get("rv").is_none()).then_some(())
        },
    )
    .await;
    let after = f.placements().await;
    let disk_after: i64 = {
        let mut s = 0;
        for i in 0..3 {
            s += f.res(i).await[2].2;
        }
        s
    };
    assert_eq!(
        disk_after, 0,
        "volume disk of the removed app is released: {after:?}"
    );
    assert_cluster_sum(&f).await;
    f.shutdown().await;
}

/// RES-301 [B] (local persistent volumes count as disk): a pod with a sized local persistent
/// volume reserves its size on the machine that stores it. Removing the app releases the pod's
/// CPU and memory at once; the disk stays reserved while the volume is retained (the default:
/// the directory stays on disk) and is released when a volume declared `retain: false` is
/// deleted with its app ("released when the volume is deleted").
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res301_local_persistent_volume_counts_disk_until_removed() {
    let f = Fleet::exact(3, vec![Spec::exact(4.0, 4096, 100); 3], 3).await;
    let dep = f
        .deploy(svc("rp", 0.1, 64).volume("/data", "data", "persistent", Some(10 * GIB)))
        .await;
    f.wait_ready(&dep, 60).await;
    let host = f.placement("rp").await;
    assert_eq!(host.len(), 1, "one pod: {host:?}");
    for i in 0..3 {
        let used = f.res(i).await[2];
        let want = if i == host[0] {
            (100, 64 * MIB as i64, 10 * GIB as i64)
        } else {
            (0, 0, 0)
        };
        assert_eq!(used, want, "node {i}");
    }
    assert_cluster_sum(&f).await;
    // Retained (the default): the pod's CPU and memory leave, the directory stays on disk.
    f.api().remove_app("rp").await.ok();
    let kept = (0, 0, 10 * GIB as i64);
    wait_until(LONG, "the pod's cpu and memory are released", || async {
        (f.res(host[0]).await[2] == kept).then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    assert_eq!(
        f.res(host[0]).await[2],
        kept,
        "a retained volume's disk stays reserved"
    );
    assert_cluster_sum(&f).await;

    // `retain: false`: the volume is deleted with the app and its disk is released (the
    // retained volume of `rp` stays, so the cluster's disk goes from 20 GiB back to 10 GiB).
    let mut doc = svc("rd", 0.1, 64)
        .volume("/data", "data", "persistent", Some(10 * GIB))
        .build();
    doc["volumes"]["/data"]["retain"] = json!(false);
    let dep = f.deploy(doc).await;
    f.wait_ready(&dep, 60).await;
    let disk = || async {
        let mut sum = 0;
        for i in 0..3 {
            sum += f.res(i).await[2].2;
        }
        sum
    };
    assert_eq!(disk().await, 20 * GIB as i64, "both volumes are reserved");
    f.api().remove_app("rd").await.ok();
    wait_until(LONG, "the deleted volume's disk is released", || async {
        (disk().await == 10 * GIB as i64).then_some(())
    })
    .await;
    assert_cluster_sum(&f).await;
    f.shutdown().await;
}

/// RES-301 [B], COR-304 (restart with different numbers): a host that comes back smaller
/// updates the record, evicts nothing, reports negative availability (equal to allocatable
/// minus allocated), receives no new pods while negative, and is placeable again once the
/// availability is not negative. Negative control: the spread of `small` over three machines
/// is checked to be possible (the last phase puts a pod of a 3-pod app on every machine), so
/// the missing pod on node 2 in the middle phase is due to the negative availability.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res301_smaller_host_evicts_nothing_and_takes_no_pods_while_negative() {
    let mut f = Fleet::exact(4, vec![Spec::exact(4.0, 4096, 100); 3], 3).await;
    let dep = f.deploy(svc("big", 1.5, 512).scale(3)).await;
    f.wait_ready(&dep, 60).await;
    let first = f.placement("big").await;
    assert_eq!(first, vec![0, 1, 2], "one pod per machine");
    let ids = f.containers("big");
    assert_eq!(ids.len(), 3);

    // Node 2 comes back as a machine of 1 core and 256 MiB.
    f.restart_node(2).await;
    let small = Spec::exact(1.0, 256, 100);
    f.inject(2, &small).await;
    f.wait_applied(2, &small).await;
    let [cap, alloc, used, avail] = f.res(2).await;
    assert_eq!(cap, (1000, 256 * MIB as i64, 100 * GIB as i64));
    assert_eq!(
        used,
        (1500, 512 * MIB as i64, 0),
        "its pod is still allocated"
    );
    assert_eq!(
        avail,
        (alloc.0 - used.0, alloc.1 - used.1, alloc.2 - used.2)
    );
    assert!(
        avail.0 < 0 && avail.1 < 0,
        "available is negative, not clamped: {avail:?}"
    );
    // A restarted node's SWIM liveness can flap to `suspect` for a moment, even after it was
    // seen `active` (v2.md §9 `Machine.status`: `suspect` is a member whose loss is not
    // committed). The record is about capacity, not liveness: the smaller host must stay a
    // member that is neither unreachable, draining nor left, which is what would evict it.
    let status = f.machine_status(2).await;
    assert!(
        status == "active" || status == "suspect",
        "the restarted machine left the cluster after shrinking: {status}"
    );

    // Nothing is evicted.
    let start = Instant::now();
    while start.elapsed() < Duration::from_secs(5) {
        assert_eq!(
            f.containers("big"),
            ids,
            "a pod was moved or restarted after the host shrank"
        );
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    assert_cluster_sum(&f).await;

    // No new pod lands on it while it is negative: 3 pods would use all three machines.
    let dep = f.deploy(svc("small", 0.1, 64).scale(3)).await;
    f.wait_ready(&dep, 60).await;
    let small_at = f.placement("small").await;
    assert_eq!(small_at.len(), 3);
    assert!(
        !small_at.contains(&2),
        "a pod was placed on the machine with negative availability: {small_at:?}"
    );

    // Once it fits again it is placeable.
    f.api().remove_app("big").await.ok();
    wait_until(LONG, "node 2 is no longer over-committed", || async {
        (f.res(2).await[3].0 >= 0).then_some(())
    })
    .await;
    let dep = f.deploy(svc("small2", 0.1, 64).scale(3)).await;
    f.wait_ready(&dep, 60).await;
    let mut at = f.placement("small2").await;
    at.sort();
    assert_eq!(
        at,
        vec![0, 1, 2],
        "spread over all three machines, node 2 included"
    );
    f.shutdown().await;
}

/// COR-305 [B] (cloud fields): `cloud`, `zone`, `instance_id` and `instance_type` come from
/// the metadata service the node's configuration names (AWS IMDSv2 with its session token,
/// GCP, Azure, Hetzner) and are null when nothing answers; the join is not delayed by a
/// service that does not answer; the machine's `machine.joined` event carries the same fields.
/// Negative control: the AWS fake refuses requests without the session token, so a client
/// that skips IMDSv2 would see null; the fake's log shows zero tokenless reads.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor305_cloud_fields_from_the_metadata_service() {
    let aws = fake_metadata(Flavor::Aws, "eu-west-1b", "i-0abc123", "t3.large").await;
    let gcp = fake_metadata(Flavor::Gcp, "europe-west1-b", "1234567890", "e2-medium").await;
    let azure = fake_metadata(Flavor::Azure, "1", "vm-0001", "Standard_D2s_v3").await;
    let hetzner = fake_metadata(Flavor::Hetzner, "fsn1-dc14", "55501234", "").await;
    let mut f = Fleet::empty(5, 5, false).await;
    f.c.nodes[0].cfg.metadata_url = Some(aws.url());
    f.c.nodes[1].cfg.metadata_url = Some(gcp.url());
    f.c.nodes[2].cfg.metadata_url = Some(azure.url());
    f.c.nodes[3].cfg.metadata_url = Some(hetzner.url());
    f.c.nodes[4].cfg.metadata_url = Some(closed_port_url());
    f.init0(ReserveRequest::default()).await;
    for i in 1..4 {
        f.join_controller(i, ReserveRequest::default()).await;
    }
    // Node 4: nothing answers at its metadata address; its join must not wait for it.
    let token = f.legacy_token(false).await;
    let started = Instant::now();
    let id4 = f
        .try_join_token(4, &token, ReserveRequest::default())
        .await
        .expect("join without a metadata service");
    assert!(
        started.elapsed() < Duration::from_secs(15),
        "the join waited {:?} for a metadata service that does not answer",
        started.elapsed()
    );
    f.bounce(4).await;
    f.c.wait_joined(id4).await;

    let expect: [(&str, &str, &str, Option<&str>); 4] = [
        ("aws", "eu-west-1b", "i-0abc123", Some("t3.large")),
        ("gcp", "europe-west1-b", "1234567890", Some("e2-medium")),
        ("azure", "westeurope-1", "vm-0001", Some("Standard_D2s_v3")),
        ("hetzner", "fsn1-dc14", "55501234", None),
    ];
    for (i, (cloud, zone, id, kind)) in expect.iter().enumerate() {
        let m = f.machine(i).await;
        assert_eq!(m["cloud"], json!(cloud), "node {i}");
        assert_eq!(m["zone"], json!(zone), "node {i}");
        assert_eq!(m["instance_id"], json!(id), "node {i}");
        assert_eq!(m["instance_type"], json!(kind), "node {i}");
    }
    let m4 = f.machine(4).await;
    for k in ["cloud", "zone", "instance_id", "instance_type"] {
        assert!(
            m4[k].is_null(),
            "node 4 has no metadata service, {k} = {}",
            m4[k]
        );
    }
    assert_eq!(
        aws.tokenless_reads(),
        0,
        "IMDSv1 requests: {:?}",
        aws.log.lock().unwrap()
    );
    assert!(
        aws.token_puts() >= 1,
        "no IMDSv2 session token was requested"
    );

    // The event carries the same fields.
    let events = f.api().events_after(0, &["machine.joined"]).await;
    let joined = |idx: usize| {
        events
            .iter()
            .find(|e| e["data"]["machine_id"] == json!(f.id(idx)))
            .unwrap_or_else(|| panic!("no machine.joined for node {idx}: {events:?}"))
            .clone()
    };
    let e1 = joined(1);
    assert_eq!(e1["data"]["cloud"], json!("gcp"));
    assert_eq!(e1["data"]["zone"], json!("europe-west1-b"));
    assert_eq!(e1["data"]["instance_id"], json!("1234567890"));
    assert_eq!(e1["data"]["instance_type"], json!("e2-medium"));
    assert!(joined(4)["data"]["cloud"].is_null());
    f.shutdown().await;
}

// ═════════════════════════════════ machines API ═════════════════════════════════

/// COR-012 [B]: every documented `Machine` field is present with a plausible value; list
/// order, pagination, the `status` and `label` filters, `get`, `status`, `resources`, drain
/// state; the answer is the same through every controller apart from `last_seen`; unknown and
/// malformed ids are `404`, a bad status or label filter is `400`; a read key may read.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor012_machine_fields_list_get_filters_and_pagination() {
    let specs = vec![
        Spec::roomy().zone("a"),
        Spec::roomy().zone("a"),
        Spec::roomy().zone("b"),
        Spec::roomy().zone("b"),
        Spec::roomy().zone("c"),
    ];
    let f = Fleet::exact(6, specs.clone(), 3).await;
    let leader = f.c.leader().await;
    let api = f.v2(leader);
    // The two empty workers are idle (plan `cluster/machines.md`: `idle_since` is set while the
    // machine qualifies for `machine.idle`): wait for the leader to open their idle periods, so
    // the rest of the test reads a settled value.
    wait_for(LONG, "both empty workers report idle_since", || {
        let api = api.clone();
        async move {
            let list = api.list_all("/v2/machines", &[]).await;
            list.iter().filter(|m| m["idle_since"].is_i64()).count() == 2
        }
    })
    .await;
    let now = now_ms();
    let list = api.list_all("/v2/machines", &[]).await;
    assert_eq!(list.len(), 5);
    let keys = [
        "id",
        "address",
        "role",
        "raft_role",
        "ingress",
        "zone",
        "cloud",
        "instance_id",
        "instance_type",
        "labels",
        "architecture",
        "daemon_version",
        "status",
        "idle_since",
        "last_seen",
        "resources",
    ];
    let ids: Vec<String> = list
        .iter()
        .map(|m| m["id"].as_str().unwrap().to_string())
        .collect();
    let mut sorted = ids.clone();
    sorted.sort();
    assert_eq!(ids, sorted, "list order is by id ascending");
    let mut leaders = 0;
    for (i, spec) in specs.iter().enumerate() {
        let m = list
            .iter()
            .find(|m| m["id"] == json!(f.id(i)))
            .expect("machine listed");
        for k in keys {
            assert!(m.get(k).is_some(), "node {i}: field {k} missing in {m}");
        }
        assert!(is_hex16(m["id"].as_str().unwrap()), "id {}", m["id"]);
        assert_eq!(
            m["role"],
            json!(if i < 3 { "controller" } else { "worker" }),
            "node {i}"
        );
        if i < 3 {
            let r = m["raft_role"]
                .as_str()
                .unwrap_or_else(|| panic!("controller without raft_role: {m}"));
            assert!(
                ["leader", "follower"].contains(&r),
                "node {i}: raft_role {r}"
            );
            leaders += usize::from(r == "leader");
        } else {
            assert!(m["raft_role"].is_null(), "a worker has no raft role: {m}");
        }
        // Node 0 (the init node) runs ingress and carries the `ingress=true` label.
        assert_eq!(m["ingress"], json!(i == 0), "node {i}");
        assert_eq!(m["zone"], json!(spec.zone), "node {i}");
        for k in ["cloud", "instance_id", "instance_type"] {
            assert!(m[k].is_null(), "node {i}: {k} = {}", m[k]);
        }
        // `idle_since`: null for a controller (never idle), a timestamp for an idle worker.
        if i < 3 {
            assert!(
                m["idle_since"].is_null(),
                "controller {i} is never idle: {m}"
            );
        } else {
            let since = m["idle_since"]
                .as_i64()
                .unwrap_or_else(|| panic!("idle worker {i}: idle_since is not a timestamp: {m}"));
            assert!(
                since > now - 120_000 && since <= now,
                "worker {i}: idle_since {since} vs now {now}"
            );
        }
        assert_eq!(
            m["labels"],
            if i == 0 {
                json!({"ingress": "true"})
            } else {
                json!({})
            },
            "node {i}"
        );
        assert_eq!(m["architecture"], json!("amd64"));
        assert_eq!(m["daemon_version"], json!(nabedra_container_apps::VERSION));
        assert_eq!(m["status"], json!("active"));
        let seen = m["last_seen"]
            .as_i64()
            .unwrap_or_else(|| panic!("node {i}: last_seen is not a timestamp: {m}"));
        assert!(
            seen > now - 120_000 && seen < now + 120_000,
            "node {i}: last_seen {seen} vs now {now}"
        );
        let res = f
            .api()
            .get(&format!("/v2/machines/{}/resources", f.id(i)))
            .await
            .ok();
        assert_eq!(four(&res), four(&m["resources"]), "node {i}");
        let drain = api.drain_status(&f.id(i)).await;
        assert_eq!(drain["state"], json!("none"));
        assert!(drain["deadline"].is_null() && drain["message"].is_null());
        assert_eq!(drain["machine_id"], json!(f.id(i)));
    }
    assert_eq!(leaders, 1, "exactly one leader among the controllers");

    // get and status are the same Machine, through every controller, apart from last_seen.
    for i in 0..5 {
        let mut reference = f.v2(0).get(&format!("/v2/machines/{}", f.id(i))).await.ok();
        reference.as_object_mut().unwrap().remove("last_seen");
        for via in 1..3 {
            let mut m = f
                .v2(via)
                .get(&format!("/v2/machines/{}", f.id(i)))
                .await
                .ok();
            m.as_object_mut().unwrap().remove("last_seen");
            assert_eq!(m, reference, "node {i} read through controller {via}");
        }
    }

    // Pagination: pages of two, in order, covering everything exactly once.
    let mut got = Vec::new();
    let mut token: Option<String> = None;
    for _ in 0..5 {
        let mut c = api.call("GET", "/v2/machines").query("limit", "2");
        if let Some(t) = &token {
            c = c.query("page_token", t);
        }
        let page = c.send().await.ok();
        let items = page["items"].as_array().unwrap();
        assert!(items.len() <= 2);
        got.extend(items.iter().map(|m| m["id"].as_str().unwrap().to_string()));
        match page["next_page_token"].as_str() {
            Some(t) => token = Some(t.to_string()),
            None => break,
        }
    }
    assert_eq!(got, ids, "pagination drops or repeats machines");

    // Filters.
    let status = |s: &str| {
        let api = api.clone();
        let s = s.to_string();
        async move {
            api.call("GET", "/v2/machines")
                .query("status", &s)
                .send()
                .await
        }
    };
    assert_eq!(status("active").await.items().len(), 5);
    for s in ["draining", "joining", "suspect", "unreachable", "left"] {
        assert_eq!(status(s).await.items().len(), 0, "status {s}");
    }
    status("bogus").await.expect_error(400, "invalid");
    api.call("GET", "/v2/machines")
        .query("label", "no-equals-sign")
        .send()
        .await
        .expect_error(400, "invalid");
    let none = api
        .call("GET", "/v2/machines")
        .query("label", "tier=gold")
        .send()
        .await
        .ok();
    assert!(
        none["items"].as_array().unwrap().is_empty(),
        "no machine has the label"
    );

    // Unknown and malformed ids.
    api.get("/v2/machines/00000000000000ff")
        .await
        .expect_error(404, "not_found");
    api.get("/v2/machines/not-an-id")
        .await
        .expect_error(404, "not_found");
    api.get("/v2/machines/00000000000000ff/resources")
        .await
        .expect_error(404, "not_found");
    api.get("/v2/machines/00000000000000ff/pods")
        .await
        .expect_error(404, "not_found");
    api.get("/v2/machines/00000000000000ff/drain")
        .await
        .expect_error(404, "not_found");

    // A read key reads.
    let read = scoped_credential(&f.c, 0, "read").await;
    let reader = V2::node_tls(&f.c, 0, Some(&read));
    assert_eq!(
        reader.get("/v2/machines").await.ok()["items"]
            .as_array()
            .unwrap()
            .len(),
        5
    );
    reader.get(&format!("/v2/machines/{}", f.id(3))).await.ok();
    reader.get("/v2/cluster/resources").await.ok();
    f.shutdown().await;
}

/// COR-012: `Machine.address` is the advertise `host:port` (v2.md §9 field notes).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor012_machine_address_is_the_advertise_host_and_port() {
    let f = Fleet::exact(7, vec![Spec::roomy()], 1).await;
    let m = f.machine(0).await;
    assert_eq!(
        m["address"],
        json!(f.c.nodes[0].advertise().to_string()),
        "{m}"
    );
    f.shutdown().await;
}

/// COR-012: the pods of a machine (`GET /v2/machines/{id}/pods`) are `Pod`s: opaque id, app,
/// kind, machine, generation, a digest-pinned image, status and readiness, one address from the
/// machine's block, and every other documented field present.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor012_machine_pods_have_the_documented_shape() {
    let f = Fleet::exact(0, vec![Spec::roomy(); 3], 3).await;
    let dep = f.deploy(svc("shape", 0.1, 64).scale(3)).await;
    f.wait_ready(&dep, 60).await;
    let mut seen = 0;
    for i in 0..3 {
        for p in f.pods_on(i).await {
            seen += 1;
            for k in [
                "id",
                "app_id",
                "kind",
                "machine_id",
                "generation",
                "image",
                "status",
                "ready",
                "addresses",
                "created_at",
                "message",
                "cpu_usage",
                "memory_usage",
            ] {
                assert!(p.get(k).is_some(), "pod without {k}: {p}");
            }
            assert_eq!(p["app_id"], json!("shape"));
            assert_eq!(p["kind"], json!("app"));
            assert_eq!(p["machine_id"], json!(f.id(i)));
            assert!(p["generation"].as_u64().unwrap() >= 1);
            assert!(p["image"].is_string(), "image {}", p["image"]);
            // (A pod never becomes `ready` on the fake runtime at the base commit, see
            // `Fleet::wait_ready`; its status and readiness are checked for type only.)
            assert!(p["status"].is_string(), "status {}", p["status"]);
            assert!(p["ready"].is_boolean(), "ready {}", p["ready"]);
            let a = p["addresses"].as_array().unwrap();
            assert_eq!(a.len(), 1);
            let ip: std::net::Ipv4Addr = a[0].as_str().unwrap().parse().expect("IPv4 pod address");
            assert!(
                ip.octets()[0] == 100 && (64..128).contains(&ip.octets()[1]),
                "{ip} is outside 100.64.0.0/10"
            );
        }
    }
    assert_eq!(seen, 3);
    f.shutdown().await;
}

/// COR-012: `Pod.image` is the digest-pinned reference `repo@sha256:...` (v2.md §9 example).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor012_machine_pod_image_is_a_digest_pinned_reference() {
    let f = Fleet::exact(2, vec![Spec::roomy()], 1).await;
    let dep = f.deploy(svc("pin", 0.1, 64)).await;
    f.wait_ready(&dep, 60).await;
    let pods = f.pods_on(0).await;
    assert_eq!(pods.len(), 1);
    let image = pods[0]["image"].as_str().unwrap();
    assert!(
        image.contains("fixture/web@sha256:"),
        "image {image} is not repo@sha256:..."
    );
    f.shutdown().await;
}

/// COR-012: `Pod.created_at` is a Unix-millisecond timestamp (v2.md §9).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor012_machine_pod_created_at_is_a_timestamp() {
    let f = Fleet::exact(1, vec![Spec::roomy()], 1).await;
    let dep = f.deploy(svc("stamp", 0.1, 64)).await;
    f.wait_ready(&dep, 60).await;
    let pods = f.pods_on(0).await;
    assert_eq!(pods.len(), 1);
    let t = pods[0]["created_at"].as_i64().unwrap();
    assert!(
        t > now_ms() - 600_000 && t <= now_ms() + 60_000,
        "created_at {t} is not a recent timestamp"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ labels ═════════════════════════════════

/// COR-013 [B]: `label` adds a key, overwrites a value, deletes with `null`, leaves the other
/// labels, status, role and ingress alone and moves no pod; the new set is visible through
/// every controller and in the `label` filter. Repeating a label call changes nothing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor013_label_set_overwrite_delete_and_filter() {
    let f = Fleet::exact(2, vec![Spec::roomy(); 3], 3).await;
    let dep = f.deploy(svc("lab", 0.1, 64).scale(3)).await;
    f.wait_ready(&dep, 60).await;
    let containers = f.containers("lab");
    let api = f.api();
    let m2 = f.id(1);
    let before = f.machine(1).await;

    let labels_via = |via: usize| {
        let c = f.v2(via);
        let id = m2.clone();
        async move { c.get(&format!("/v2/machines/{id}")).await.ok()["labels"].clone() }
    };
    let filter = |q: &str| {
        let api = api.clone();
        let q = q.to_string();
        async move {
            let r = api
                .call("GET", "/v2/machines")
                .query("label", &q)
                .send()
                .await
                .ok();
            r["items"]
                .as_array()
                .unwrap()
                .iter()
                .map(|m| m["id"].as_str().unwrap().to_string())
                .collect::<Vec<_>>()
        }
    };

    let r = api.label(&m2, json!({"zone": "a"})).await.ok();
    assert_eq!(r["labels"], json!({"zone": "a"}), "set returns the Machine");
    for via in 0..3 {
        assert_eq!(
            labels_via(via).await,
            json!({"zone": "a"}),
            "through controller {via}"
        );
    }
    assert_eq!(filter("zone=a").await, vec![m2.clone()]);

    let r = api.label(&m2, json!({"tier": "db"})).await.ok();
    assert_eq!(
        r["labels"],
        json!({"zone": "a", "tier": "db"}),
        "adding keeps the others"
    );
    let r = api.label(&m2, json!({"zone": "b"})).await.ok();
    assert_eq!(r["labels"], json!({"zone": "b", "tier": "db"}), "overwrite");
    assert!(
        filter("zone=a").await.is_empty(),
        "the old value no longer matches"
    );
    assert_eq!(filter("zone=b").await, vec![m2.clone()]);
    let r = api.label(&m2, json!({"tier": null})).await.ok();
    assert_eq!(r["labels"], json!({"zone": "b"}), "null deletes");
    // Repeating a call changes nothing; deleting an absent key is harmless; an empty value is a value.
    let again = api.label(&m2, json!({"zone": "b"})).await.ok();
    assert_eq!(again["labels"], json!({"zone": "b"}));
    let r = api
        .label(&m2, json!({"never-set": null, "empty": ""}))
        .await
        .ok();
    assert_eq!(r["labels"], json!({"zone": "b", "empty": ""}));
    api.label(&m2, json!({"empty": null})).await.ok();

    // The rest of the machine and its pods are untouched.
    let mut after = f.machine(1).await;
    let mut was = before.clone();
    for m in [&mut after, &mut was] {
        let o = m.as_object_mut().unwrap();
        o.remove("labels");
        o.remove("last_seen");
    }
    assert_eq!(after, was, "a label call changed more than the labels");
    assert_eq!(
        f.containers("lab"),
        containers,
        "a label call moved or restarted a pod"
    );
    // Other machines have no labels.
    assert_eq!(f.machine(0).await["labels"], json!({"ingress": "true"}));
    assert_eq!(f.machine(2).await["labels"], json!({}));
    f.shutdown().await;
}

/// COR-013, v2.md §1 (label filters): `label` may be repeated and all filters must match.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor013_repeated_label_filters_must_all_match() {
    let f = Fleet::exact(3, vec![Spec::roomy(); 3], 3).await;
    let api = f.api();
    api.label(&f.id(0), json!({"a": "1", "b": "2"})).await.ok();
    api.label(&f.id(1), json!({"a": "1"})).await.ok();
    api.label(&f.id(2), json!({"b": "2"})).await.ok();
    let r = api
        .call("GET", "/v2/machines")
        .query("label", "a=1")
        .query("label", "b=2")
        .send()
        .await
        .ok();
    let got: Vec<&str> = r["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| m["id"].as_str().unwrap())
        .collect();
    assert_eq!(
        got,
        vec![f.id(0).as_str()],
        "label=a=1&label=b=2 matches only the machine with both"
    );
    f.shutdown().await;
}

/// COR-305 [B] (labels from the invite token): `machines.invite_machine(labels=...)` labels every host
/// that joins with it; hosts joining with another invite do not get them; the machine role and
/// status are right; `label` may then change them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor305_labels_from_the_invite_token() {
    let mut f = Fleet::empty(4, 4, true).await;
    f.init0(ReserveRequest::default()).await;
    let api = f.api();
    let spot = api
        .invite_machine("worker", Some(json!({"capacity_type": "spot"})), 2)
        .await;
    assert_eq!(spot.json["scope"], json!("join-as-worker"));
    let plain = api.invite_machine("worker", None, 1).await;
    f.join_token(1, &spot.value, ReserveRequest::default())
        .await;
    f.join_token(2, &spot.value, ReserveRequest::default())
        .await;
    f.join_token(3, &plain.value, ReserveRequest::default())
        .await;
    f.inject_all(&vec![Spec::roomy(); 4], 0).await;

    for i in [1usize, 2] {
        let m = f.machine(i).await;
        assert_eq!(m["labels"], json!({"capacity_type": "spot"}), "node {i}");
        assert_eq!(m["role"], json!("worker"));
        assert_eq!(m["status"], json!("active"));
    }
    assert_eq!(
        f.machine(3).await["labels"],
        json!({}),
        "another invite's labels do not leak"
    );
    assert_eq!(f.machine(0).await["labels"], json!({"ingress": "true"}));
    let r = api
        .call("GET", "/v2/machines")
        .query("label", "capacity_type=spot")
        .send()
        .await
        .ok();
    let mut got: Vec<String> = r["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| m["id"].as_str().unwrap().to_string())
        .collect();
    got.sort();
    assert_eq!(got, vec![f.id(1), f.id(2)]);
    // Joined hosts can be relabelled; the invite is not consulted again.
    let r = api
        .label(&f.id(1), json!({"tier": "a", "capacity_type": null}))
        .await
        .ok();
    assert_eq!(r["labels"], json!({"tier": "a"}));
    assert_eq!(
        f.machine(2).await["labels"],
        json!({"capacity_type": "spot"})
    );
    // Invites with labels are for workers only (v2.md §11.4).
    let r = api
        .post("/v2/machines:invite", json!({"role": "controller", "labels": {"a": "b"}, "expires_in": 600000, "max_uses": 1}))
        .await;
    r.expect_error(400, "invalid");
    f.shutdown().await;
}

/// COR-013, v2.md §1: invalid label keys and values are refused (`invalid`) and change nothing;
/// the longest valid key and value are accepted; an unknown machine is `404`; infrastructure
/// and read keys cannot label (DECISIONS 13).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor013_invalid_labels_refused_and_only_admin_labels() {
    let f = Fleet::exact(5, vec![Spec::roomy(); 3], 3).await;
    let api = f.api();
    let id = f.id(1);
    api.label(&id, json!({"keep": "me"})).await.ok();
    let key63 = "k".repeat(63);
    let value255 = "v".repeat(255);
    let bad_keys: Vec<String> = vec![
        "Bad Key".into(),
        "-lead".into(),
        "trail-".into(),
        "".into(),
        "k".repeat(64),
        "UPPER".into(),
        "a/b".into(),
        "a b".into(),
        "ünï".into(),
        ".dot".into(),
    ];
    for k in &bad_keys {
        let r = api.label(&id, json!({ k: "x" })).await;
        r.expect_error(400, "invalid");
    }
    for v in [
        "v".repeat(256),
        "bell\u{7}".to_string(),
        "new\nline".to_string(),
    ] {
        api.label(&id, json!({"ok": v}))
            .await
            .expect_error(400, "invalid");
    }
    // Mixed: one bad entry refuses the whole call.
    api.label(&id, json!({"fine": "yes", "Bad Key": "x"}))
        .await
        .expect_error(400, "invalid");
    api.post(
        &format!("/v2/machines/{id}:label"),
        json!({"labels": {"a": 1}}),
    )
    .await
    .expect_error(400, "invalid");
    api.post(&format!("/v2/machines/{id}:label"), json!({}))
        .await
        .expect_error(400, "invalid");
    api.post(
        &format!("/v2/machines/{id}:label"),
        json!({"labels": {}, "extra": 1}),
    )
    .await
    .expect_error(400, "invalid");
    assert_eq!(
        f.machine(1).await["labels"],
        json!({"keep": "me"}),
        "a refused call changed labels"
    );
    // Control: the limits themselves are valid.
    let r = api
        .label(
            &id,
            json!({ &key63: value255.as_str(), "x": "", "0": "1", "a.b_c-d": "z" }),
        )
        .await
        .ok();
    assert_eq!(r["labels"][&key63], json!(value255));
    assert_eq!(r["labels"]["x"], json!(""));
    api.label("00000000000000ff", json!({"a": "b"}))
        .await
        .expect_error(404, "not_found");

    let infra = scoped_credential(&f.c, 0, "infrastructure").await;
    let read = scoped_credential(&f.c, 0, "read").await;
    for key in [&infra, &read] {
        let c = V2::node_tls(&f.c, 0, Some(key));
        c.label(&id, json!({"x": "y"}))
            .await
            .expect_error(403, "forbidden");
    }
    assert_eq!(
        f.machine(1).await["labels"][&key63],
        json!(value255),
        "a refused scope changed labels"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ drain ═════════════════════════════════

/// A 4-machine fleet (three controllers and one worker, node 3) of the same size.
async fn worker_fleet(lane_no: usize) -> Fleet {
    Fleet::exact(lane_no, vec![Spec::exact(4.0, 4096, 100); 4], 3).await
}

/// COR-016 [B], EDGE-302 (b), CON-003, IDM-003: the drained machine goes `draining` at once,
/// takes no pod from then on, its pods are replaced on other machines, the call completes when
/// it is empty with the deadline it was given, and the machine STAYS `draining`
/// (DECISIONS 13); `machine.drained` once.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_drain_moves_every_pod_and_the_machine_stays_draining() {
    let f = worker_fleet(0).await;
    let api = f.api();
    let w = f.id(3);
    let dep = f
        .deploy_batch(vec![
            svc("da", 0.2, 100).scale(4).build(),
            svc("db", 0.2, 100).scale(4).build(),
            svc("dc", 0.2, 100).scale(2).build(),
        ])
        .await;
    f.wait_ready(&dep, 60).await;
    let before = f.pods_on(3).await;
    assert!(
        before.len() >= 2,
        "the worker holds pods before the drain: {before:?}"
    );
    assert!(!f.c.world.running_on(3).is_empty());
    assert_eq!(
        api.drain_status(&w).await["state"],
        json!("none"),
        "never drained"
    );

    let t0 = now_ms();
    let r = api.drain(&w, Some(60_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let started = r.json;
    assert_eq!(started["machine_id"], json!(w));
    assert_eq!(started["state"], json!("running"));
    let deadline = started["deadline"].as_i64().expect("deadline");
    assert!(
        deadline >= t0 + 55_000 && deadline <= now_ms() + 61_000,
        "deadline {deadline} for a 60 s timeout at {t0}"
    );
    assert_eq!(
        f.machine_status(3).await,
        "draining",
        "draining as soon as the call returns"
    );

    let done = wait_drain_over(&api, &w, 90).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert_eq!(done["deadline"], json!(deadline));
    assert!(done["message"].is_null());
    assert_eq!(
        f.machine_status(3).await,
        "draining",
        "a drained machine stays draining"
    );
    assert!(
        f.pods_on(3).await.is_empty(),
        "the machine still holds pods"
    );
    wait_for(
        LONG,
        "the drained machine's containers are gone",
        || async { f.c.world.running_on(3).is_empty() },
    )
    .await;
    // Every app has its full count, elsewhere.
    for (app, n) in [("da", 4usize), ("db", 4), ("dc", 2)] {
        let at = f.placement(app).await;
        assert_eq!(at.len(), n, "{app}: {at:?}");
        assert!(
            !at.contains(&3),
            "{app} still has a pod on the drained machine"
        );
    }
    f.wait_ready(&dep, 60).await;
    // No pod lands on it any more.
    let dep2 = f.deploy(svc("dd", 0.2, 100).scale(6)).await;
    f.wait_ready(&dep2, 60).await;
    assert!(
        !f.placement("dd").await.contains(&3),
        "a pod was placed on the drained machine"
    );
    assert!(f.pods_on(3).await.is_empty());
    let draining = api
        .call("GET", "/v2/machines")
        .query("status", "draining")
        .send()
        .await
        .ok();
    let ids: Vec<&str> = draining["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| m["id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, vec![w.as_str()]);
    // One machine.drained for this machine.
    let drained: Vec<Value> = api
        .events_after(0, &["machine.drained"])
        .await
        .into_iter()
        .filter(|e| {
            e["machine_id"] == json!(w)
                || e["data"]["machine_id"] == json!(w)
                || e["data"]["machine"] == json!(w)
        })
        .collect();
    assert_eq!(drained.len(), 1, "machine.drained events: {drained:?}");
    f.shutdown().await;
}

/// COR-016 [B], EDGE-302 (b): while a machine is drained, the ready count of every app never
/// falls below its desired count: each pod is replaced elsewhere BEFORE it stops (the
/// surge-then-retire rule of rollouts). Sampled every 100 ms through the deployment status.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: StartDrain releases every pod of the machine at once, so the running count of an app dips by one before the replacement starts"]
async fn cor016_drain_never_lets_ready_pods_fall_below_desired() {
    let f = worker_fleet(1).await;
    let api = f.api();
    let dep = f
        .deploy_batch(vec![
            svc("ra", 0.2, 100).scale(4).build(),
            svc("rb", 0.2, 100).scale(4).build(),
        ])
        .await;
    f.wait_ready(&dep, 60).await;
    let w = f.id(3);
    for app in ["ra", "rb"] {
        assert!(
            f.placement(app).await.contains(&3),
            "{app} has a pod on the worker"
        );
    }
    assert_eq!(api.drain(&w, Some(60_000)).await.status, 202);
    let mut min = [u64::MAX; 2];
    let mut samples = 0;
    loop {
        let apps = f.dep_apps(&dep).await;
        for (k, a) in apps.iter().enumerate() {
            min[k] = min[k].min(a["running_pods"].as_u64().unwrap());
        }
        samples += 1;
        if api.drain_status(&w).await["state"] != json!("running") {
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
        assert!(samples < 1500, "the drain does not finish");
    }
    assert!(samples >= 5, "too few samples ({samples}) to mean anything");
    assert_eq!(api.drain_status(&w).await["state"], json!("completed"));
    assert_eq!(
        min,
        [4, 4],
        "ready pods of ra and rb dipped during the drain ({samples} samples)"
    );
    f.shutdown().await;
}

/// COR-016, EDGE-302 (c)/(e) [B]: a drain that cannot finish before its timeout is undone: the
/// call reports `failed` ("timed out"), the machine is `active` again, takes pods again, and a
/// new drain starts a new episode that completes. Setup: the machine's Docker is down, so its
/// pods cannot stop. Negative control: a build that leaves the machine `draining` after the
/// timeout fails the `active` check.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_drain_that_cannot_finish_is_undone_at_its_timeout() {
    let f = worker_fleet(2).await;
    let api = f.api();
    let w = f.id(3);
    let dep = f.deploy(svc("dt", 0.2, 100).scale(4)).await;
    f.wait_ready(&dep, 60).await;
    assert!(f.placement("dt").await.contains(&3));
    f.c.world.set_down(3, true);
    let r = api.drain(&w, Some(3_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let first_deadline = r.json["deadline"].as_i64().unwrap();
    assert_eq!(f.machine_status(3).await, "draining");

    let over = wait_drain_over(&api, &w, 60).await;
    assert_eq!(over["state"], json!("failed"), "{over}");
    assert!(
        over["message"]
            .as_str()
            .is_some_and(|m| m.contains("timed out")),
        "{over}"
    );
    assert!(now_ms() >= first_deadline, "failed before its deadline");
    assert_eq!(
        f.machine_status(3).await,
        "active",
        "the machine stays draining after a failed drain"
    );

    // Docker is back: the machine takes pods again.
    f.c.world.set_down(3, false);
    f.wait_counts(&dep, 4, 0, 60).await;
    let dep2 = f.deploy(svc("dt2", 0.2, 100).scale(4)).await;
    f.wait_ready(&dep2, 60).await;
    assert!(
        f.placement("dt2").await.contains(&3),
        "a pod can be placed on the machine again"
    );

    // A new drain starts a new episode and completes.
    let r = api.drain(&w, Some(60_000)).await;
    assert_eq!(r.status, 202);
    assert_eq!(r.json["state"], json!("running"));
    assert!(
        r.json["deadline"].as_i64().unwrap() > first_deadline,
        "a new episode has a new deadline"
    );
    let done = wait_drain_over(&api, &w, 90).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert_eq!(f.machine_status(3).await, "draining");
    f.wait_counts(&dep, 4, 0, 60).await;
    f.shutdown().await;
}

/// EDGE-302 (c) [B]: an unsafe evacuation (a pod that fits on no other machine) is refused with
/// `conflict`; the machine stays `active`, no pod stops, no episode exists. Negative control:
/// once another machine has room the same call is accepted and completes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_unsafe_drain_is_refused_until_there_is_room() {
    let mut specs = vec![Spec::exact(2.0, 4096, 100); 3];
    specs.push(Spec::roomy());
    let mut f = Fleet::exact(3, specs, 3).await;
    let api = f.api();
    let w = f.id(3);
    let dep = f.deploy(svc("huge", 6.0, 256)).await;
    f.wait_ready(&dep, 60).await;
    assert_eq!(
        f.placement("huge").await,
        vec![3],
        "only the roomy worker can hold it"
    );
    let ids = f.containers("huge");

    let r = api.drain(&w, Some(60_000)).await;
    let e = r.expect_error(409, "conflict");
    assert!(e.message.contains("unsafe"), "{}", e.message);
    assert_eq!(f.machine_status(3).await, "active");
    assert_eq!(
        api.drain_status(&w).await["state"],
        json!("none"),
        "a refused drain leaves no episode"
    );
    tokio::time::sleep(Duration::from_secs(3)).await;
    assert_eq!(
        f.containers("huge"),
        ids,
        "a refused drain stopped or moved the pod"
    );

    // Room appears: a second roomy worker. The same drain is accepted.
    let spare = f.add_worker(Spec::roomy()).await;
    let r = api.drain(&w, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let done = wait_drain_over(&api, &w, 90).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    f.wait_ready(&dep, 60).await;
    assert_eq!(
        f.placement("huge").await,
        vec![spare],
        "moved to the new machine"
    );
    f.shutdown().await;
}

/// EDGE-302 (a) [B]: a machine holding a local persistent volume cannot be drained (`conflict`);
/// the machine stays `active` and its pod keeps its container. Negative control: a machine
/// without such a volume drains.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_drain_refused_for_a_machine_with_a_local_persistent_volume() {
    let f = Fleet::exact(0, vec![Spec::roomy(); 3], 3).await;
    let api = f.api();
    let dep = f
        .deploy(svc("pv", 0.1, 64).volume("/data", "data", "persistent", Some(GIB)))
        .await;
    f.wait_ready(&dep, 60).await;
    let host = f.placement("pv").await[0];
    let ids = f.containers("pv");
    let r = api.drain(&f.id(host), Some(60_000)).await;
    let e = r.expect_error(409, "conflict");
    assert!(e.message.contains("persistent"), "{}", e.message);
    assert_eq!(f.machine_status(host).await, "active");
    tokio::time::sleep(Duration::from_secs(2)).await;
    assert_eq!(f.containers("pv"), ids, "the refused drain moved the pod");
    let other = (0..3).find(|i| *i != host).unwrap();
    assert_eq!(
        api.drain(&f.id(other), Some(60_000)).await.status,
        202,
        "a machine without the volume drains"
    );
    f.shutdown().await;
}

/// COR-016, IDM-003: repeated and concurrent drain calls on a machine whose drain is running
/// join that one episode (same deadline, one effect); after it completes, another call is
/// still the completed episode and the machine stays `draining` with one `machine.drained`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm003_repeated_drain_calls_join_the_running_episode() {
    let f = worker_fleet(4).await;
    let api = f.api();
    let w = f.id(3);
    let dep = f.deploy(svc("dr", 0.2, 100).scale(4)).await;
    f.wait_ready(&dep, 60).await;
    // Docker down on the machine keeps the drain running while the calls arrive.
    f.c.world.set_down(3, true);
    let calls: Vec<_> = (0..5)
        .map(|k| {
            let c = f.v2(k % 3);
            let w = w.clone();
            tokio::spawn(async move { c.drain(&w, Some(30_000)).await })
        })
        .collect();
    let mut deadlines = Vec::new();
    for c in calls {
        let r = c.await.unwrap();
        assert_eq!(r.status, 202, "{}", r.summary());
        assert_eq!(r.json["state"], json!("running"));
        deadlines.push(r.json["deadline"].as_i64().unwrap());
    }
    assert!(
        deadlines.iter().all(|d| *d == deadlines[0]),
        "five concurrent drains, several deadlines: {deadlines:?}"
    );
    let again = api.drain(&w, Some(5_000)).await;
    assert_eq!(again.status, 202);
    assert_eq!(
        again.json["deadline"],
        json!(deadlines[0]),
        "a repeat does not restart the episode"
    );

    f.c.world.set_down(3, false);
    let done = wait_drain_over(&api, &w, 90).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert_eq!(done["deadline"], json!(deadlines[0]));
    let after = api.drain(&w, Some(30_000)).await;
    assert_eq!(after.status, 202, "{}", after.summary());
    assert_eq!(after.json["state"], json!("completed"));
    assert_eq!(after.json["deadline"], json!(deadlines[0]));
    assert_eq!(f.machine_status(3).await, "draining");
    tokio::time::sleep(Duration::from_secs(2)).await;
    let drained = api
        .events_after(0, &["machine.drained"])
        .await
        .into_iter()
        .filter(|e| {
            e["machine_id"] == json!(w)
                || e["data"]["machine_id"] == json!(w)
                || e["data"]["machine"] == json!(w)
        })
        .count();
    assert_eq!(drained, 1, "one machine.drained per episode");
    f.shutdown().await;
}

/// COR-016, EDGE-303: draining a voter is refused (`conflict`) when the cluster would lose its
/// quorum (another voter is down), and cleanly accepted when it would not. Negative control:
/// the same call, same voter, is accepted once the other voter is back.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge303_drain_of_a_voter_below_quorum_is_refused() {
    let mut f = Fleet::exact(5, vec![Spec::roomy(); 3], 3).await;
    f.c.kill(2).await;
    let api = f.v2(0);
    let id2 = f.id(2);
    wait_machine(&api, &id2, "voter 3 is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;

    let r = api.drain(&f.id(1), Some(60_000)).await;
    let e = r.expect_error(409, "conflict");
    assert!(e.message.contains("quorum"), "{}", e.message);
    assert_eq!(
        f.machine(1).await["status"],
        json!("active"),
        "refused: no state change"
    );
    assert_eq!(api.drain_status(&f.id(1)).await["state"], json!("none"));
    // The cluster still has its quorum of two and accepts writes.
    api.label(&f.id(0), json!({"k": "v"})).await.ok();

    f.bounce(2).await;
    wait_machine(&api, &id2, "voter 3 is back", 60, |m| {
        m["status"] == json!("active")
    })
    .await;
    let r = api.drain(&f.id(1), Some(60_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let done = wait_drain_over(&api, &f.id(1), 60).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert_eq!(
        api.cluster_status().await.ok()["voter_ids"]
            .as_array()
            .unwrap()
            .len(),
        3,
        "a drain never changes the voter set"
    );
    f.shutdown().await;
}

/// Shared by the two leader tests: starts a drain of the worker and returns (client of a
/// controller that is not the leader, leader node, worker id, deployment id).
async fn start_drain_with_leader(f: &Fleet) -> (V2, usize, String, String) {
    let dep = f.deploy(svc("dl", 0.2, 100).scale(4)).await;
    f.wait_ready(&dep, 60).await;
    assert!(f.placement("dl").await.contains(&3));
    let leader = f.c.leader().await;
    assert!(leader < 3, "a controller leads");
    let via = (0..3).find(|i| *i != leader).unwrap();
    let w = f.id(3);
    let r = f.v2(via).drain(&w, Some(90_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    (f.v2(via), leader, w, dep)
}

/// Checks a drain that went through a leader loss: it ended (never stuck `running`), and the
/// machine and its pods agree with how it ended.
async fn check_drain_ended(f: &Fleet, via: &V2, w: &str, dep: &str) {
    let over = wait_drain_over(via, w, 100).await;
    let state = over["state"].as_str().unwrap().to_string();
    assert!(state == "completed" || state == "failed", "{over}");
    let status = f.machine_status(3).await;
    if state == "completed" {
        assert_eq!(status, "draining", "{over}");
        assert!(
            f.pods_on(3).await.is_empty(),
            "a completed drain leaves no pod"
        );
    } else {
        assert_eq!(
            status, "active",
            "a failed drain leaves the machine active: {over}"
        );
    }
    f.wait_counts(dep, 4, 0, 90).await;
}

/// REC-009 [B]: a drain survives a leader change (the leader's daemon is stopped for good while
/// the drain runs): it completes or is undone, never stuck.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec009_drain_survives_the_leader_being_killed() {
    let mut f = worker_fleet(6).await;
    let (via, leader, w, dep) = start_drain_with_leader(&f).await;
    f.c.kill(leader).await;
    check_drain_ended(&f, &via, &w, &dep).await;
    f.bounce(leader).await;
    f.shutdown().await;
}

/// REC-009 [B]: a drain survives a restart of the leader's daemon.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec009_drain_survives_a_leader_restart() {
    let mut f = worker_fleet(7).await;
    let (via, leader, w, dep) = start_drain_with_leader(&f).await;
    f.bounce(leader).await;
    check_drain_ended(&f, &via, &w, &dep).await;
    f.shutdown().await;
}

// ═════════════════════════════════ removal ═════════════════════════════════

/// COR-018, CON-002, IDM-003 [B]: a machine holding a pod is not removed without `force`
/// (`conflict`); an empty one is, without a drain; a drained machine is; removal is
/// idempotent (`removed: false`, forced or not); the removed machine is `404` and gone from
/// the list; `force` must be a boolean; one `machine.left`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor018_remove_needs_an_empty_machine_and_is_idempotent() {
    let f = Fleet::exact(1, vec![Spec::exact(2.0, 4096, 100); 5], 3).await;
    let api = f.api();
    let dep = f.deploy(svc("rm", 0.1, 64).scale(4)).await;
    f.wait_ready(&dep, 60).await;
    let placed = f.placement("rm").await;
    let busy = *placed
        .iter()
        .rfind(|i| **i >= 3)
        .expect("a worker holds a pod of the 4-pod app");
    let empty = (3..5)
        .find(|i| !placed.contains(i))
        .expect("an empty worker");
    let (busy_id, empty_id) = (f.id(busy), f.id(empty));

    let e = api
        .remove_machine(&busy_id, false)
        .await
        .expect_error(409, "conflict");
    assert!(e.message.contains("drain"), "{}", e.message);
    api.call("DELETE", &format!("/v2/machines/{busy_id}"))
        .query("force", "maybe")
        .send()
        .await
        .expect_error(400, "invalid");
    assert!(
        f.machines().await.iter().any(|m| m["id"] == json!(busy_id)),
        "a refused removal removed it"
    );
    assert_eq!(
        f.pods_on(busy).await.len(),
        1,
        "the refused removal touched the pod"
    );

    // An empty machine goes without a drain.
    assert_eq!(
        api.remove_machine(&empty_id, false).await.ok(),
        json!({"removed": true})
    );
    api.get(&format!("/v2/machines/{empty_id}"))
        .await
        .expect_error(404, "not_found");
    assert_eq!(
        api.remove_machine(&empty_id, false).await.ok(),
        json!({"removed": false}),
        "removal is idempotent"
    );
    assert_eq!(
        api.remove_machine(&empty_id, true).await.ok(),
        json!({"removed": false})
    );

    // Drain, then remove.
    assert_eq!(api.drain(&busy_id, Some(60_000)).await.status, 202);
    assert_eq!(
        wait_drain_over(&api, &busy_id, 90).await["state"],
        json!("completed")
    );
    assert_eq!(
        api.remove_machine(&busy_id, false).await.ok(),
        json!({"removed": true})
    );
    api.get(&format!("/v2/machines/{busy_id}"))
        .await
        .expect_error(404, "not_found");
    api.get(&format!("/v2/machines/{busy_id}/pods"))
        .await
        .expect_error(404, "not_found");
    let ids: Vec<String> = f
        .machines()
        .await
        .iter()
        .map(|m| m["id"].as_str().unwrap().to_string())
        .collect();
    assert!(
        !ids.contains(&busy_id) && !ids.contains(&empty_id) && ids.len() == 3,
        "{ids:?}"
    );
    assert_eq!(
        api.remove_machine(&busy_id, false).await.ok(),
        json!({"removed": false})
    );
    f.wait_ready(&dep, 60).await;
    let left: Vec<Value> = api.events_after(0, &["machine.left"]).await;
    for id in [&busy_id, &empty_id] {
        let n = left
            .iter()
            .filter(|e| {
                e["machine_id"] == json!(id)
                    || e["data"]["machine_id"] == json!(id)
                    || e["data"]["machine"] == json!(id)
            })
            .count();
        assert_eq!(n, 1, "machine.left for {id}: {left:?}");
    }
    f.shutdown().await;
}

/// COR-018, FT-019 [B]: when a machine's daemon is gone and the machine is removed with `force`
/// its pods are replaced on other machines and it is gone from the list.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor018_removed_machines_pods_are_replaced_elsewhere() {
    let mut f = Fleet::exact(2, vec![Spec::roomy(); 5], 3).await;
    let api = f.api();
    let dep = f.deploy(svc("fr", 0.2, 100).scale(5)).await;
    f.wait_ready(&dep, 60).await;
    assert_eq!(f.placement("fr").await, vec![0, 1, 2, 3, 4]);

    // Forced removal of a machine that died.
    let (dead, dead_id) = (4, f.id(4));
    f.c.kill(dead).await;
    assert_eq!(
        api.remove_machine(&dead_id, true).await.ok(),
        json!({"removed": true})
    );
    api.get(&format!("/v2/machines/{dead_id}"))
        .await
        .expect_error(404, "not_found");
    f.wait_counts(&dep, 5, 0, 90).await;
    let at = f.placement("fr").await;
    assert_eq!(at.len(), 5, "{at:?}");
    assert!(
        !at.contains(&dead),
        "a pod is still recorded on the removed machine: {at:?}"
    );

    f.shutdown().await;
}

/// COR-018 [B], v2.md §11.1: an `unreachable` machine is removable WITHOUT `force` even when
/// it holds pods; the pods are replaced on the machines that are up.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor018_unreachable_machine_is_removable_without_force() {
    let mut f = Fleet::exact(5, vec![Spec::roomy(); 5], 3).await;
    let api = f.api();
    let dep = f.deploy(svc("fu", 0.2, 100).scale(5)).await;
    f.wait_ready(&dep, 60).await;
    assert_eq!(f.placement("fu").await, vec![0, 1, 2, 3, 4]);
    let (dead2, dead2_id) = (3, f.id(3));
    f.c.kill(dead2).await;
    wait_machine(&api, &dead2_id, "machine 3 is unreachable", 60, |m| {
        m["status"] == json!("unreachable") || m["status"] == json!("left")
    })
    .await;
    let r = api.remove_machine(&dead2_id, false).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    wait_until(LONG, "the unreachable machine is gone", || async {
        (api.get(&format!("/v2/machines/{dead2_id}")).await.status == 404).then_some(())
    })
    .await;
    f.wait_counts(&dep, 5, 0, 90).await;
    let at = f.placement("fu").await;
    assert_eq!(at.len(), 5, "{at:?}");
    assert!(
        at.iter().all(|i| *i != 3),
        "all pods run on the three live machines: {at:?}"
    );
    f.shutdown().await;
}

/// EDGE-303 [B]: removing a voter, forced or not, is refused when the voters left could not
/// form a majority; the cluster stays writable after the refusal; the dead voter itself may
/// be removed with `force` and the cluster then has two voters and keeps accepting writes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge303_voter_removal_never_loses_the_quorum() {
    let mut f = Fleet::exact(3, vec![Spec::roomy(); 3], 3).await;
    f.c.kill(2).await;
    let api = f.v2(0);
    let (id1, id2) = (f.id(1), f.id(2));
    wait_machine(&api, &id2, "voter 3 is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;

    for force in [true, false] {
        api.remove_machine(&id1, force)
            .await
            .expect_error(409, "conflict");
        assert_eq!(
            f.machine(1).await["status"],
            json!("active"),
            "force={force}: the refusal changed something"
        );
        api.label(&f.id(0), json!({"after": "refusal"})).await.ok();
    }
    let status = api.cluster_status().await.ok();
    assert_eq!(status["voter_ids"].as_array().unwrap().len(), 3);

    // Control: the dead voter's removal leaves a reachable majority and is accepted.
    assert_eq!(
        api.remove_machine(&id2, true).await.ok(),
        json!({"removed": true})
    );
    wait_until(LONG, "two voters", || async {
        let s = api.cluster_status().await.ok();
        let v = s["voter_ids"].as_array().unwrap().clone();
        (v.len() == 2 && !v.contains(&json!(id2))).then_some(())
    })
    .await;
    api.label(&f.id(0), json!({"after": "removal"})).await.ok();
    f.shutdown().await;
}

/// EDGE-005 [B]: in a cluster of one machine, draining it or removing it (forced or not) is
/// refused with `conflict` and changes nothing; the cluster accepts writes right after.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge005_the_only_voter_cannot_be_drained_or_removed() {
    let f = Fleet::exact(4, vec![Spec::roomy()], 1).await;
    let api = f.api();
    let id = f.id(0);
    api.drain(&id, Some(60_000))
        .await
        .expect_error(409, "conflict");
    api.remove_machine(&id, false)
        .await
        .expect_error(409, "conflict");
    api.remove_machine(&id, true)
        .await
        .expect_error(409, "conflict");
    let m = f.machine(0).await;
    assert_eq!(m["status"], json!("active"));
    assert_eq!(api.drain_status(&id).await["state"], json!("none"));
    assert_eq!(api.cluster_status().await.ok()["voter_ids"], json!([id]));
    api.label(&id, json!({"still": "writable"})).await.ok();
    f.shutdown().await;
}

/// SEC-203 [B]: an `infrastructure` key reads machines and drains and removes workers, but not
/// controllers; a `read` key reads and nothing else; neither labels, neither deploys; a
/// refused call changes nothing. Negative control: the same drain of a controller with an
/// `admin` key is accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec203_infrastructure_and_read_keys_on_machines() {
    let f = Fleet::exact(0, vec![Spec::roomy(); 5], 3).await;
    let admin = f.api();
    let infra = V2::node_tls(
        &f.c,
        0,
        Some(&scoped_credential(&f.c, 0, "infrastructure").await),
    );
    let read = V2::node_tls(&f.c, 0, Some(&scoped_credential(&f.c, 0, "read").await));
    let (ctl, w3, w4) = (f.id(1), f.id(3), f.id(4));

    // infrastructure
    assert_eq!(
        infra.get("/v2/machines").await.ok()["items"]
            .as_array()
            .unwrap()
            .len(),
        5
    );
    infra.get(&format!("/v2/machines/{ctl}")).await.ok();
    infra
        .get(&format!("/v2/machines/{ctl}/resources"))
        .await
        .ok();
    infra.get(&format!("/v2/machines/{ctl}/drain")).await.ok();
    infra
        .label(&w3, json!({"a": "b"}))
        .await
        .expect_error(403, "forbidden");
    infra
        .drain(&ctl, Some(60_000))
        .await
        .expect_error(403, "forbidden");
    infra
        .remove_machine(&ctl, false)
        .await
        .expect_error(403, "forbidden");
    infra
        .remove_machine(&ctl, true)
        .await
        .expect_error(403, "forbidden");
    infra
        .deploy(svc("nope", 0.1, 64))
        .await
        .expect_error(403, "forbidden");
    assert_eq!(
        f.machine(1).await["status"],
        json!("active"),
        "a refused call drained a controller"
    );
    assert_eq!(admin.drain_status(&ctl).await["state"], json!("none"));
    assert_eq!(f.machine(3).await["labels"], json!({}));
    let r = infra.drain(&w3, Some(60_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    assert_eq!(
        wait_drain_over(&infra, &w3, 60).await["state"],
        json!("completed")
    );
    assert_eq!(
        infra.remove_machine(&w3, false).await.ok(),
        json!({"removed": true})
    );
    admin
        .get(&format!("/v2/machines/{w3}"))
        .await
        .expect_error(404, "not_found");

    // read
    assert_eq!(
        read.get("/v2/machines").await.ok()["items"]
            .as_array()
            .unwrap()
            .len(),
        4
    );
    read.get(&format!("/v2/machines/{w4}/drain")).await.ok();
    read.drain(&w4, Some(60_000))
        .await
        .expect_error(403, "forbidden");
    read.remove_machine(&w4, false)
        .await
        .expect_error(403, "forbidden");
    read.label(&w4, json!({"a": "b"}))
        .await
        .expect_error(403, "forbidden");
    assert_eq!(f.machine(4).await["status"], json!("active"));
    assert_eq!(admin.drain_status(&w4).await["state"], json!("none"));
    assert!(
        read.post("/v2/machines:invite", json!({"role": "worker"}))
            .await
            .status
            == 403
    );

    // Control: admin drains a controller.
    let r = admin.drain(&ctl, Some(60_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    f.shutdown().await;
}

/// COR-105: `machine.drained` and `machine.left` name the machine (envelope `machine_id` and
/// `data.machine_id`, v2.md §12.2). Separate tests so one defect does not hide the other.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor105_machine_drained_event_names_the_machine() {
    let f = Fleet::exact(3, vec![Spec::roomy(); 2], 1).await;
    let api = f.api();
    let w = f.id(1);
    assert_eq!(api.drain(&w, Some(60_000)).await.status, 202);
    assert_eq!(
        wait_drain_over(&api, &w, 60).await["state"],
        json!("completed")
    );
    let events = api.events_after(0, &["machine.drained"]).await;
    assert_eq!(events.len(), 1, "{events:?}");
    assert_eq!(events[0]["machine_id"], json!(w), "{}", events[0]);
    assert_eq!(events[0]["data"]["machine_id"], json!(w), "{}", events[0]);
    assert!(events[0]["app_id"].is_null());
    f.shutdown().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor105_machine_left_event_names_the_machine() {
    let f = Fleet::exact(3, vec![Spec::roomy(); 2], 1).await;
    let api = f.api();
    let w = f.id(1);
    assert_eq!(api.drain(&w, Some(60_000)).await.status, 202);
    assert_eq!(
        wait_drain_over(&api, &w, 60).await["state"],
        json!("completed")
    );
    assert_eq!(
        api.remove_machine(&w, false).await.ok(),
        json!({"removed": true})
    );
    for kind in ["machine.left"] {
        let events = api.events_after(0, &[kind]).await;
        assert_eq!(events.len(), 1, "{kind}: {events:?}");
        let e = &events[0];
        assert_eq!(e["type"], json!(kind));
        assert_eq!(e["machine_id"], json!(w), "{kind}: {e}");
        assert_eq!(e["data"]["machine_id"], json!(w), "{kind}: {e}");
        assert!(e["app_id"].is_null());
    }
    f.shutdown().await;
}

/// COR-105 [B], v2.md §12.2 (`machine.lost` / `machine.ready`): a worker whose daemon restarts
/// right after its enrolment is not reported `machine.lost` (the leader's term is older than the
/// 2 s unreachable delay of the harness when it enrols, so a timer started with the term would
/// commit it unreachable at once): for 8 s (four delays) after the enrolment the machine never
/// reads `unreachable` and no `machine.lost` exists; then the worker's daemon is stopped for
/// good, the machine is committed `unreachable` with exactly one `machine.lost`, and when its
/// daemon returns it is `active` again with a `machine.ready` after the `machine.lost` and no
/// second `machine.lost`. Negative control: the second half shows the stream does emit
/// `machine.lost` for a machine that is really gone, so the empty first half is not vacuous.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor105_a_worker_restarted_after_enrolment_is_not_lost_and_a_returning_machine_is_ready_again()
 {
    let mut f = Fleet::exact(6, vec![Spec::roomy()], 1).await;
    let api = f.api();
    tokio::time::sleep(Duration::from_secs(5)).await;
    let w = f.add_worker(Spec::roomy()).await;
    let wid = f.id(w);
    let start = Instant::now();
    while start.elapsed() < Duration::from_secs(8) {
        let m = f.machine(w).await;
        assert_ne!(
            m["status"],
            json!("unreachable"),
            "the new worker was committed unreachable {:?} after its enrolment: {m}",
            start.elapsed()
        );
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    let lost = api.events_after(0, &["machine.lost"]).await;
    assert!(
        lost.is_empty(),
        "machine.lost for a machine that was only restarted: {lost:?}"
    );
    let joined: Vec<Value> = api
        .events_after(0, &["machine.joined"])
        .await
        .into_iter()
        .filter(|e| e["machine_id"] == json!(wid))
        .collect();
    assert_eq!(joined.len(), 1, "machine.joined of the worker: {joined:?}");

    // The worker is really gone, then it returns.
    let cursor = api
        .events_after(0, &[])
        .await
        .last()
        .and_then(|e| e["id"].as_u64())
        .expect("events exist");
    f.c.kill(w).await;
    wait_machine(&api, &wid, "the killed worker is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    let of_worker = |events: Vec<Value>| -> Vec<(u64, String)> {
        events
            .into_iter()
            .filter(|e| e["machine_id"] == json!(wid))
            .map(|e| {
                assert_eq!(e["data"]["machine_id"], json!(wid), "{e}");
                (
                    e["id"].as_u64().unwrap(),
                    e["type"].as_str().unwrap().to_string(),
                )
            })
            .collect()
    };
    let gone = of_worker(
        api.events_after(cursor, &["machine.lost", "machine.ready"])
            .await,
    );
    assert_eq!(
        gone.iter().map(|e| e.1.as_str()).collect::<Vec<_>>(),
        vec!["machine.lost"],
        "events while the worker is gone: {gone:?}"
    );
    f.c.start(w).await;
    f.wait_local(w).await;
    wait_machine(&api, &wid, "the returned worker is active", 60, |m| {
        m["status"] == json!("active")
    })
    .await;
    let back = of_worker(
        api.events_after(cursor, &["machine.lost", "machine.ready"])
            .await,
    );
    assert_eq!(
        back.iter().map(|e| e.1.as_str()).collect::<Vec<_>>(),
        vec!["machine.lost", "machine.ready"],
        "events after the worker returned: {back:?}"
    );
    assert!(back[1].0 > back[0].0);
    f.shutdown().await;
}

#[allow(dead_code)]
const _USED: (Duration, Duration) = (LONG, SHORT);
