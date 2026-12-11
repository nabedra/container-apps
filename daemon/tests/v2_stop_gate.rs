//! The stop gate (decision 55; rubric COR-213, a launch blocker: "zero failed requests during a
//! rolling update"; v2.md §9 `Pod` status `draining`/`stopped`, §12.2 `pod.stopped`; plan
//! `cluster/app/pod_spec.md` "Stopping"): a pod that leaves service leaves every machine's
//! resolver and proxy FIRST; its container is sent SIGTERM only once every reachable machine
//! dropped it (at most 5 s after the retirement), and the 30 s grace starts at SIGTERM.
//!
//! What is measured, per retired pod (`support/v2_stop_gate.rs`): the time each machine's
//! resolver table and proxy route set stopped listing the pod's address, the SIGTERM time from
//! the fake runtime's call log, and the pod's status in the samples between them. The order
//! check is "no stretch during which any machine listed the address ends after SIGTERM, none is
//! open at SIGTERM". It runs on every retire below, and each run also feeds the negative control
//! (the same recorded history with SIGTERM moved to 1 ms before the last withdrawal is
//! refused).
//!
//! - COR-213, one test per cause (`cor213_cause_*`): rollout retire, scale-down by deploy,
//!   scale-down by the autoscaler, machine drain, `apps.stop`, app removal, `apps.restart`,
//!   rollback.
//! - COR-213, the edges (`cor213_edge_*`): a machine committed unreachable is not waited for; a
//!   suspected machine does not hold the gate; a silent machine the cluster does not suspect
//!   holds the stop 5 s, no longer; a leader change and a restart of the pod's host daemon in
//!   the middle of the gate; a restart in the middle of the grace; a one-machine cluster; a pod
//!   that never became ready; a cron run attempt; 20 stops at once with one that ignores
//!   SIGTERM. The grace given to the runtime is read in the restart test: the first stop of a
//!   retired pod, after its gate, gets the full 30 s.
//! - COR-213 gate cost (`cor213_cost_*`): the wait from the last machine's withdrawal to SIGTERM,
//!   median and maximum, for clusters of 2 to 5 machines (`GATE_COST` lines).
//! - `cor213_negative_control_*`: the order check refuses a history with SIGTERM too early.
//!
//! Not covered: `on_drain`/`on_stop` hooks (the 1.1.0 API has none; they exist for legacy-v1
//! blueprints only), a declared `grace_period` (the v2 `App` has no such field: app pods always
//! get 30 s), the grace after a 5 s hold of the gate (a recording runtime on the host of a pod, in a
//! cluster with a silent machine, would not be given any room: the restarted node measures the
//! host again; not solved in two attempts), the real DNS server table (read from the view it is built from) and a real proxy.
//!
//! Ids 230-237 (loopback `127.<id>.x.y`) are this file's lanes. Run:
//! `cg test --locked --features integration-faults,legacy-v1 --test v2_stop_gate`.

#[path = "support/v2_machines.rs"]
mod mach;
#[path = "support/v2_stop_gate.rs"]
mod sg;
mod support;

use nabedra_container_apps::types::{Command, InstanceId, InstanceStatus, PeerRoute, now_ms};
use serde_json::json;
use sg::*;
use std::net::IpAddr;
use std::time::{Duration, Instant};
use support::fakes::FakeHealth;
use support::v2::*;
use support::wait_until;

/// The controllers that are up, as clients.
fn clients(f: &mach::Fleet) -> Vec<V2> {
    (0..f.controllers)
        .filter(|i| f.c.nodes[*i].up())
        .map(|i| f.v2(i))
        .collect()
}

/// `fleet(lane, n)` running `web` with `scale` pods, all ready.
async fn serving(lane: usize, n: usize, scale: u32) -> mach::Fleet {
    let f = fleet(lane, n).await;
    f.api().deploy(web("web", scale)).await.ok();
    wait_serving(&f.api(), "web", scale, 120).await;
    f
}

fn ms(d: Duration) -> u128 {
    d.as_millis()
}

// ═════════════════════════════ every cause of a retire ═════════════════════════════

/// COR-213 [B], rollout retire (decision 55, v2.md §9 `draining`): a three-pod app on three
/// machines is updated from v1 to v2. Each of the three old pods leaves the resolver and the
/// proxy of all three machines, reads `draining` in the samples between that and SIGTERM, and is
/// sent SIGTERM no earlier than the last machine's withdrawal and once only. Every replacement
/// first appears in DNS and ingress after the 10 s hold measured from its committed ready event.
/// The corresponding old copy stays listed until the handoff (`HOLD` lines).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cause_rollout_retire() {
    let f = serving(0, 3, 3).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.settle().await;
    let before = cap.before.clone();
    let clock = Instant::now();
    let wall_ms = now_ms();
    cap.mark();
    f.api().deploy(web_v("web", 3, 2)).await.ok();
    let run = cap.finish(3, secs(180)).await;
    let gates = run.check_sampled("rollout", 3, &["draining"]);
    let events = f.api().events_after(0, &["pod.ready"]).await;
    let pods = pod_refs(&f, "web").await;
    for old in &before {
        let next = pods
            .iter()
            .find(|p| p.slot == old.slot && p.generation > old.generation)
            .expect("slot has a replacement pod");
        let ready_at = events
            .iter()
            .find(|e| e["data"]["pod_id"] == json!(next.id))
            .and_then(|e| e["timestamp"].as_i64())
            .expect("replacement readiness was committed");
        let first = run
            .changes
            .iter()
            .find(|c| c.at >= clock && c.listed && c.ip == next.ip)
            .expect("replacement was listed");
        let hold_ms = wall_ms + ms(first.at.duration_since(clock)) as i64 - ready_at;
        eprintln!(
            "HOLD slot={} ready_to_first_listing_ms={hold_ms}",
            next.slot
        );
        assert!(
            hold_ms >= 9_975,
            "replacement listed during healthy hold: {hold_ms} ms"
        );
        for &machine in &run.machines {
            for plane in [Plane::Resolver, Plane::Proxy] {
                let old_off = run
                    .changes
                    .iter()
                    .find(|c| {
                        c.at >= clock
                            && c.machine == machine
                            && c.plane == plane
                            && !c.listed
                            && c.ip == old.ip
                    })
                    .expect("old pod was withdrawn");
                let next_on = run
                    .changes
                    .iter()
                    .find(|c| {
                        c.at >= clock
                            && c.machine == machine
                            && c.plane == plane
                            && c.listed
                            && c.ip == next.ip
                    })
                    .expect("replacement was listed");
                assert!(
                    next_on.at <= old_off.at,
                    "slot had no backend on node {machine} ({plane:?})"
                );
            }
        }
    }
    let first = gates.iter().min_by_key(|g| g.sigterm).unwrap();
    assert!(
        first.span() <= Duration::from_millis(1_500),
        "SIGTERM came {:?} after the withdrawal",
        first.span()
    );
    wait_serving(&f.api(), "web", 3, 30).await;
    f.shutdown().await;
}

/// COR-213 [B], scale-down by deploy: `web` x3 deployed again with `scale: 1` retires two pods
/// at once; each is withdrawn everywhere before SIGTERM and reads `draining` in between.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cause_scale_down_by_deploy() {
    let f = serving(1, 3, 3).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.settle().await;
    cap.mark();
    f.api().deploy(web("web", 1)).await.ok();
    let run = cap.finish(2, secs(60)).await;
    run.check_sampled("scale_down_deploy", 2, &["draining"]);
    f.shutdown().await;
}

/// COR-213 [B], scale-down by the autoscaler: an app with `min 1 max 3` and a CPU rule scales to
/// three pods under load (fake CPU 200 % of the request) and back to one when the load drops;
/// the two pods the autoscaler retires are withdrawn everywhere before SIGTERM.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cause_scale_down_by_autoscaler() {
    let f = fleet(2, 3).await;
    f.c.world.set_cpu_default(400);
    let app = web("web", 1).set(
        "scale",
        json!({"min": 1, "max": 3, "rules": [{"type": "cpu", "target": 50.0}],
               "scale_up_cooldown": 500, "scale_down_cooldown": 500}),
    );
    f.api().deploy(app).await.ok();
    wait_serving(&f.api(), "web", 3, 120).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.settle().await;
    cap.mark();
    f.c.world.set_cpu_default(5);
    let run = cap.finish(2, secs(90)).await;
    run.check_sampled("scale_down_autoscaler", 2, &["draining"]);
    f.shutdown().await;
}

/// COR-213 [B], drain retire: three workers each run a pod of `web` (three tiny voters take
/// none); one worker is drained; its pod is replaced elsewhere, then withdrawn everywhere (the
/// drained machine too) before SIGTERM.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cause_machine_drain() {
    let f = fleet_tiny_voters(3, 3).await;
    f.api().deploy(web("web", 3)).await.ok();
    wait_serving(&f.api(), "web", 3, 120).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    let victim = cap.before[0].machine;
    cap.settle().await;
    cap.mark();
    let r = f.api().drain(&f.id(victim), Some(120_000)).await;
    assert!(r.status < 300, "drain: {}", r.summary());
    let (api, victim_id) = (f.api(), f.id(victim));
    let (world, seq0, before) = (f.c.world.clone(), cap.seq0, cap.before.clone());
    let diag = tokio::spawn(async move {
        tokio::time::sleep(secs(70)).await;
        eprintln!(
            "DIAG drain stops {:?} before {:?}",
            sigterms(&world, seq0)
                .iter()
                .map(|s| (s.name.clone(), s.ip, s.machine))
                .collect::<Vec<_>>(),
            before
                .iter()
                .map(|p| (p.id.clone(), p.ip, p.machine))
                .collect::<Vec<_>>()
        );
        let pods = pods_now(&api, "web").await;
        eprintln!(
            "DIAG drain pods={:?} drain={}",
            pods.iter()
                .map(|p| (
                    p["id"].clone(),
                    p["machine_id"].clone(),
                    p["status"].clone()
                ))
                .collect::<Vec<_>>(),
            api.drain_status(&victim_id).await
        );
    });
    let run = cap.finish(1, secs(120)).await;
    diag.abort();
    let gates = run.check_sampled("drain", 1, &["draining"]);
    assert_eq!(
        gates[0].host, victim,
        "the pod of the drained machine retired"
    );
    f.shutdown().await;
}

/// COR-213 [B], `apps.stop`: the three pods read `stopped` (not `draining`) between their
/// withdrawal and SIGTERM, and are withdrawn everywhere first.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cause_apps_stop() {
    let f = serving(4, 3, 3).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.settle().await;
    cap.mark();
    f.api().app_action("web", "stop").await.ok();
    let run = cap.finish(3, secs(60)).await;
    run.check_sampled("apps_stop", 3, &["stopped"]);
    f.shutdown().await;
}

/// COR-213 [B], app removal: `DELETE /v2/apps/web` retires three pods; each is withdrawn
/// everywhere before SIGTERM. What a pod of a removed app reads in between is not written down
/// (`apps.pods` answers 404; `machines.pods` lists it); `draining` or `stopped` is accepted and
/// printed.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cause_app_removal() {
    let f = serving(5, 3, 3).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.settle().await;
    cap.mark();
    f.api().remove_app("web").await.ok();
    let run = cap.finish(3, secs(60)).await;
    run.check_sampled("app_removal", 3, &["draining", "stopped"]);
    f.shutdown().await;
}

/// COR-213 [B], `apps.restart`: all three pods are retired and replaced; each old pod is
/// withdrawn everywhere before SIGTERM and reads `draining` in between.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cause_apps_restart() {
    let f = serving(6, 3, 3).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.settle().await;
    cap.mark();
    f.api().app_action("web", "restart").await.ok();
    let run = cap.finish(3, secs(180)).await;
    run.check_sampled("apps_restart", 3, &["draining"]);
    wait_serving(&f.api(), "web", 3, 60).await;
    f.shutdown().await;
}

/// COR-213 [B], rollback: v1 then v2 are deployed and ready; `apps:rollback` to the v1 revision
/// retires the three v2 pods (a rollout in the other direction); each is withdrawn everywhere
/// before SIGTERM.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cause_rollback() {
    let f = fleet(7, 3).await;
    let api = f.api();
    let d1 = api.deploy(web("web", 3)).await.ok();
    let rev1 = d1["revision"].as_u64().expect("revision");
    wait_serving(&api, "web", 3, 120).await;
    let g1 = pod_refs(&f, "web").await[0].generation;
    api.deploy(web_v("web", 3, 2)).await.ok();
    wait_until(secs(180), "v2 rolled out", || {
        let f = &f;
        async move {
            let pods = pod_refs(f, "web").await;
            (pods.len() == 3 && pods.iter().all(|p| p.generation > g1)).then_some(())
        }
    })
    .await;
    wait_serving(&api, "web", 3, 120).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.settle().await;
    cap.mark();
    let r = api
        .post("/v2/apps/web:rollback", json!({"revision": rev1}))
        .await;
    assert!(r.status < 300, "rollback: {}", r.summary());
    let run = cap.finish(3, secs(180)).await;
    run.check_sampled("rollback", 3, &["draining"]);
    f.shutdown().await;
}

// ═════════════════════════════ the edges ═════════════════════════════

/// Three tiny voters (nodes 0-2), one machine that takes pods (node 3), a tiny worker X (node 4)
/// that is cut off from every voter, in both directions, and a tiny worker Y (node 5) that is not;
/// SWIM still reaches X through nodes 3 and 5 (with only one relay, stopping it would make X
/// suspect): X is joined, reachable and not suspected, and its status reports never arrive.
/// Waits until X has read `active` for 4 s in a row (the precondition of every test that uses it).
async fn silent_fleet(lane: usize) -> mach::Fleet {
    let mut specs = vec![tiny(); 3];
    specs.push(big());
    specs.push(tiny());
    specs.push(tiny());
    let f = build(lane, specs, 3, None).await;
    silent(f).await
}

async fn silent(f: mach::Fleet) -> mach::Fleet {
    for v in 0..3 {
        f.c.partition_pair(4, v);
    }
    silent_stable(&f).await;
    f
}

/// Waits until X (node 4) has read `active` for 4 s in a row.
async fn silent_stable(f: &mach::Fleet) {
    let mut since = Instant::now();
    let start = Instant::now();
    while since.elapsed() < secs(4) {
        if f.machine_status(4).await != "active" {
            since = Instant::now();
        }
        assert!(
            start.elapsed() < secs(60),
            "precondition: the silent machine never stayed unsuspected for 4 s"
        );
        tokio::time::sleep(Duration::from_millis(300)).await;
    }
}

/// COR-213 edge: a machine committed `unreachable` is not waited for. A worker is cut off and
/// reads `unreachable`; `web` is placed on the other three machines; a scale-down then retires two
/// pods; SIGTERM follows the withdrawal on the reachable machines by at most 1.5 s (a gate that
/// waited for the unreachable one would take 5 s), and the unreachable machine's own listing is
/// left out of the order check (it cannot withdraw anything).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_unreachable_machine_is_not_waited_for() {
    let f = build(0, vec![big(); 4], 3, None).await;
    f.c.partition(3);
    wait_until(secs(60), "node 3 reads unreachable", || async {
        (f.machine_status(3).await == "unreachable").then_some(())
    })
    .await;
    f.api().deploy(web("web", 3)).await.ok();
    wait_serving(&f.api(), "web", 3, 120).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    assert!(
        cap.before.iter().all(|p| p.machine != 3),
        "a pod is on the unreachable machine: {:?}",
        cap.before
    );
    cap.restrict(vec![0, 1, 2]);
    cap.settle().await;
    cap.mark();
    f.api().deploy(web("web", 1)).await.ok();
    let run = cap.finish(2, secs(60)).await.without(&[3]);
    let gates = run.check_sampled("unreachable", 2, &["draining"]);
    for g in &gates {
        assert!(
            g.wait() <= Duration::from_millis(1_500) && g.span() <= Duration::from_millis(1_500),
            "SIGTERM {:?} after the withdrawal: the gate waited for the unreachable machine",
            g.span()
        );
    }
    f.shutdown().await;
}

/// COR-213 edge: a suspected machine does not hold the gate. A tiny worker is cut off and reads
/// `suspect` (the leader commits it unreachable only after `reschedule_delay`, here 30 s); a
/// scale-down then retires two pods, and each is sent SIGTERM within 1 s of its withdrawal on the
/// reachable machines (the gate passes within about 200 ms; the bound leaves the host's 150 ms
/// reconcile pass and the view delivery).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_suspected_machine_passes_the_gate_at_once() {
    let mut specs = vec![big(); 3];
    specs.push(tiny());
    let f = build(1, specs, 3, Some(secs(30))).await;
    f.api().deploy(web("web", 3)).await.ok();
    wait_serving(&f.api(), "web", 3, 120).await;
    f.c.partition(3);
    wait_until(secs(30), "node 3 reads suspect", || async {
        (f.machine_status(3).await == "suspect").then_some(())
    })
    .await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.restrict(vec![0, 1, 2]);
    assert_eq!(f.machine_status(3).await, "suspect", "still only suspected");
    cap.settle().await;
    cap.mark();
    f.api().deploy(web("web", 1)).await.ok();
    let run = cap.finish(2, secs(60)).await.without(&[3]);
    let gates = run.check_sampled("suspected", 2, &["draining"]);
    for g in &gates {
        assert!(
            g.span() <= secs(1),
            "SIGTERM {:?} after the withdrawal with a suspected machine (the gate waited for it)",
            g.span()
        );
    }
    assert_eq!(
        f.machine_status(3).await,
        "suspect",
        "the machine was committed unreachable during the test: the case was not the one meant"
    );
    f.shutdown().await;
}

/// COR-213 edge: a machine that is joined, reachable and not suspected, but whose reports never
/// arrive (see [`silent_fleet`]), holds the stop for 5 s after the withdrawal: SIGTERM comes no
/// earlier than the last reachable machine's withdrawal, and between 4.4 s and 6.5 s after the
/// pod first read `draining` (5 s gate, the leader's 200 ms pass tick, the view delivery and the
/// host's 150 ms pass). The measured value is printed (`SILENT`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_silent_machine_holds_the_stop_five_seconds() {
    let f = silent_fleet(2).await;
    f.api().deploy(web("web", 2)).await.ok();
    wait_serving(&f.api(), "web", 2, 120).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.restrict(vec![0, 1, 2, 3, 5]);
    cap.settle().await;
    cap.mark();
    f.api().deploy(web("web", 1)).await.ok();
    let run = cap.finish(1, secs(60)).await.without(&[4]);
    let gates = run.check_sampled("silent", 1, &["draining"]);
    let g = &gates[0];
    let commit = g.commit.expect("the pod was read as draining");
    let held = g.sigterm.duration_since(commit);
    eprintln!(
        "SILENT retirement_read_to_sigterm_ms={} last_withdrawal_to_sigterm_ms={} \
         first_withdrawal_to_sigterm_ms={}",
        ms(held),
        ms(g.wait()),
        ms(g.span())
    );
    assert!(
        held >= Duration::from_millis(4_400),
        "SIGTERM {held:?} after the pod read draining: the gate did not wait for the silent machine"
    );
    assert!(
        held <= Duration::from_millis(6_500),
        "SIGTERM {held:?} after the pod read draining: the gate waited longer than 5 s"
    );
    assert_eq!(f.machine_status(4).await, "active", "X stayed unsuspected");
    f.shutdown().await;
}

/// COR-213 edge: the leader changes in the middle of the gate. With the silent machine the gate
/// stays open for 5 s; 1 s after the pod read `draining` the leader is cut off; the other two
/// voters elect a leader, which carries the gate on: SIGTERM comes once, after every reachable
/// machine's withdrawal, and not later than 5 s plus the election and the pass ticks after the
/// retirement (here 10 s).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_a_leader_change_in_the_middle_of_the_gate() {
    let f = silent_fleet(4).await;
    f.api().deploy(web("web", 2)).await.ok();
    wait_serving(&f.api(), "web", 2, 120).await;
    let leader = f.c.leader().await;
    let others: Vec<V2> = (0..3).filter(|i| *i != leader).map(|i| f.v2(i)).collect();
    let mut cap = Capture::begin(&f, "web", others.clone()).await;
    cap.restrict(vec![0, 1, 2, 3, 5]);
    cap.settle().await;
    cap.mark();
    others[0].deploy(web("web", 1)).await.ok();
    let host = f.id(3);
    wait_until(secs(20), "the pod reads draining", || {
        let c = others[0].clone();
        let host = host.clone();
        async move {
            let r = c.get(&format!("/v2/machines/{host}/pods?limit=1000")).await;
            r.items()
                .iter()
                .any(|p| p["status"] == json!("draining"))
                .then_some(())
        }
    })
    .await;
    let draining_at = Instant::now();
    tokio::time::sleep(secs(1)).await;
    f.c.partition(leader);
    let run = cap.finish(1, secs(60)).await.without(&[4, leader]);
    f.c.heal(leader);
    let gates = run.check_sampled("leader_change", 1, &["draining"]);
    let held = gates[0].sigterm.duration_since(draining_at);
    eprintln!(
        "LEADER old={leader} draining_read_to_sigterm_ms={}",
        ms(held)
    );
    assert!(
        held >= Duration::from_millis(3_500) && held <= secs(10),
        "SIGTERM {held:?} after the retirement"
    );
    f.shutdown().await;
}

/// COR-213 edge: the daemon of the pod's host restarts in the middle of the gate. The gate is
/// held open by the silent machine; the host daemon is stopped 1 s after the pod read `draining`
/// and started again 1 s later. The container is sent SIGTERM once, by the restarted daemon (so
/// after the stop of the first one), after every machine's withdrawal including the host's own (its
/// resolver and proxy are observed again from the restart).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_the_host_daemon_restarts_in_the_middle_of_the_gate() {
    let mut f = silent_fleet(5).await;
    f.api().deploy(web("web", 2)).await.ok();
    wait_serving(&f.api(), "web", 2, 120).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.restrict(vec![0, 1, 2, 3, 5]);
    cap.settle().await;
    cap.mark();
    f.api().deploy(web("web", 1)).await.ok();
    let host = f.id(3);
    let api = f.v2(0);
    wait_until(secs(20), "the pod reads draining", || {
        let c = api.clone();
        let host = host.clone();
        async move {
            let r = c.get(&format!("/v2/machines/{host}/pods?limit=1000")).await;
            r.items()
                .iter()
                .any(|p| p["status"] == json!("draining"))
                .then_some(())
        }
    })
    .await;
    let draining_at = Instant::now();
    tokio::time::sleep(secs(1)).await;
    cap.observer().detach(3);
    let down_at = Instant::now();
    f.c.kill(3).await;
    tokio::time::sleep(secs(1)).await;
    f.c.start(3).await;
    f.wait_local(3).await;
    cap.observer().attach(&f, 3);
    let run = cap.finish(1, secs(60)).await.without(&[4]);
    let gates = run.check_sampled("host_restart", 1, &["draining"]);
    let held = gates[0].sigterm.duration_since(draining_at);
    eprintln!("HOSTRESTART draining_read_to_sigterm_ms={}", ms(held));
    assert!(
        gates[0].sigterm > down_at,
        "SIGTERM came {held:?} after the retirement, before the host daemon was stopped: the gate was not open when it went down"
    );
    assert_eq!(run.all_stops.len(), 1, "stops: {:?}", run.all_stops);
    f.shutdown().await;
}

/// COR-213 edge: a daemon restart in the middle of the grace. Every container of the host
/// ignores SIGTERM ([`Recording`]); a scale-down sends the retired pod SIGTERM with the 30 s
/// grace; 3 s later the host daemon is stopped and started again. It resumes the stop with the
/// grace that is left (30 s minus the time since SIGTERM, within 1 s), the container is gone about
/// 30 s after the FIRST SIGTERM (not 30 s after the restart), the runtime saw the original stop
/// and one resumed stop and no third, and the pod has one `pod.stopped` event. (`on_drain` and
/// `on_stop` hooks belong to legacy-v1 blueprints; the 1.1.0 API has none, so "not run twice" is
/// not observable here.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_a_restart_in_the_middle_of_the_grace_resumes_with_what_is_left() {
    let mut f = fleet_tiny_voters(6, 1).await;
    let rec = Recording::new(&["fixture/"]);
    start_wrapped(&mut f, 3, &rec).await;
    f.api().deploy(web("web", 2)).await.ok();
    wait_serving(&f.api(), "web", 2, 120).await;
    let before: Vec<String> = pod_refs(&f, "web")
        .await
        .into_iter()
        .map(|p| p.id)
        .collect();
    let cursor = {
        let ev = f.api().list_all("/v2/events", &[]).await;
        ev.last().and_then(|e| e["id"].as_u64()).unwrap_or(0)
    };
    f.api().deploy(web("web", 1)).await.ok();
    let first = wait_until(secs(60), "the retired pod was sent SIGTERM", || async {
        rec.calls().first().cloned()
    })
    .await;
    assert_eq!(first.1, secs(30), "the grace of the first stop");
    tokio::time::sleep(secs(3)).await;
    start_wrapped(&mut f, 3, &rec).await;
    let second = wait_until(
        secs(30),
        "the restarted daemon resumes the stop",
        || async { rec.calls().get(1).cloned() },
    )
    .await;
    assert_eq!(second.0, first.0, "the same container");
    let spent = second.2.duration_since(first.2);
    let want = secs(30).saturating_sub(spent);
    eprintln!(
        "RESUME first_grace_ms={} second_grace_ms={} spent_ms={} expected_left_ms={}",
        ms(first.1),
        ms(second.1),
        ms(spent),
        ms(want)
    );
    assert!(
        second.1 <= want + secs(1) && second.1 + secs(1) >= want,
        "the resumed stop was given {:?}, with {want:?} left",
        second.1
    );
    let gone_at = wait_until(secs(60), "the container is gone", || async {
        f.c.world
            .containers()
            .into_iter()
            .find(|c| c.id == first.0)
            .filter(|c| !c.running())
            .map(|_| Instant::now())
    })
    .await;
    let total = gone_at.duration_since(first.2);
    eprintln!("RESUME gone_after_first_sigterm_ms={}", ms(total));
    assert!(
        total >= secs(28) && total <= secs(33),
        "the container was gone {total:?} after the first SIGTERM (30 s grace, resumed)"
    );
    assert_eq!(rec.calls().len(), 2, "stop calls: {:?}", rec.calls());
    tokio::time::sleep(secs(2)).await;
    let after: Vec<String> = pod_refs(&f, "web")
        .await
        .into_iter()
        .map(|p| p.id)
        .collect();
    let retired: Vec<&String> = before.iter().filter(|p| !after.contains(p)).collect();
    assert_eq!(retired.len(), 1, "before {before:?} after {after:?}");
    let events = f.api().events_after(cursor, &["pod.stopped"]).await;
    let n = events
        .iter()
        .filter(|e| e["data"]["pod_id"] == json!(retired[0]))
        .count();
    assert_eq!(n, 1, "pod.stopped events of {}: {events:?}", retired[0]);
    f.shutdown().await;
}

/// COR-213 edge: a one-machine cluster passes the gate at once (there is no other machine to
/// wait for): a scale-down retires one pod and SIGTERM follows its withdrawal within 700 ms.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_a_one_machine_cluster_passes_at_once() {
    let f = build(7, vec![big()], 1, None).await;
    f.api().deploy(web("web", 2)).await.ok();
    wait_serving(&f.api(), "web", 2, 120).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.settle().await;
    cap.mark();
    f.api().deploy(web("web", 1)).await.ok();
    let run = cap.finish(1, secs(60)).await;
    let gates = run.check("one_machine", 1, &["draining"]);
    let g = &gates[0];
    eprintln!("ONE_MACHINE withdrawal_to_sigterm_ms={}", ms(g.span()));
    assert!(
        g.span() <= Duration::from_millis(700),
        "SIGTERM {:?} after the withdrawal on a one-machine cluster",
        g.span()
    );
    f.shutdown().await;
}

/// COR-082: the ingress retains the overlay peer of a withdrawn pod through SIGTERM and
/// drops it after the pod is removed. Node 0 is the ingress and only the workers can run
/// the old and new copies, on separate machines.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_a_withdrawn_pods_machine_stays_a_peer_until_the_pod_is_gone() {
    let one_pod = || mach::Spec::exact(0.3, 256, 10);
    let f = build(2, vec![tiny(), one_pod(), one_pod()], 1, None).await;
    for worker in [1, 2] {
        f.api()
            .label(&f.id(worker), json!({"ingress": null}))
            .await
            .ok();
    }
    f.api().deploy(web("web", 1)).await.ok();
    wait_serving(&f.api(), "web", 1, 120).await;
    let old = pod_refs(&f, "web").await[0].clone();
    assert_ne!(old.machine, 0, "node 0 takes no pod");
    let host = f.id(old.machine);
    let net = &f.c.nodes[0].net;
    let has_peer = |peers: &[PeerRoute]| peers.iter().any(|p| p.machine.to_string() == host);
    let first = wait_until(
        secs(30),
        "ingress peers with the old pod's worker",
        || async {
            let installs = net.ensures.lock().unwrap();
            installs
                .last()
                .filter(|(_, peers)| has_peer(peers))
                .map(|_| installs.len() - 1)
        },
    )
    .await;

    let world = &f.c.world;
    world.set_stop_delay("fixture/web", secs(5));
    let seq = world.last_seq();
    f.api().deploy(web_v("web", 1, 2)).await.ok();
    wait_until(secs(120), "the withdrawn pod receives SIGTERM", || async {
        sigterms(world, seq)
            .into_iter()
            .find(|stop| stop.ip == Some(old.ip))
    })
    .await;
    assert!(
        net.ensures.lock().unwrap()[first..]
            .iter()
            .all(|(_, peers)| has_peer(peers)),
        "ingress dropped the overlay peer before the old pod left service"
    );
    assert!(
        world
            .running_on(old.machine)
            .iter()
            .any(|c| c.spec.ip == Some(old.ip)),
        "the old pod is still in its stop grace period"
    );
    let pods = pod_refs(&f, "web").await;
    let new = pods
        .iter()
        .find(|p| p.generation != old.generation)
        .expect("one replacement pod");
    assert_ne!(new.machine, old.machine);

    wait_until(
        secs(30),
        "ingress drops the peer once the old pod is gone",
        || async {
            net.last_peers()
                .filter(|(_, peers)| !has_peer(peers))
                .map(|_| ())
        },
    )
    .await;
    assert!(
        world
            .containers()
            .iter()
            .any(|c| { c.machine == old.machine && c.spec.ip == Some(old.ip) && c.removed }),
        "the ingress peer is gone after the old container is removed"
    );
    f.shutdown().await;
}

/// COR-082: losing the old copy cannot promote its replacement early, and a readiness
/// failure of the replacement starts a fresh hold. The other slot stays in service.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor082_traffic_hold_survives_old_copy_loss_and_resets_after_readiness_loss() {
    let one_pod = || mach::Spec::exact(0.3, 256, 10);
    let f = build(4, vec![tiny(), one_pod(), one_pod(), one_pod()], 1, None).await;
    let api = f.api();
    api.deploy(web("web", 2)).await.ok();
    wait_serving(&api, "web", 2, 120).await;
    let before = pod_refs(&f, "web").await;
    let generation = before[0].generation;
    api.deploy(web_v("web", 2, 2)).await.ok();
    let next = wait_until(secs(60), "replacement passes readiness", || async {
        let rows = pods_now(&api, "web").await;
        pod_refs(&f, "web").await.into_iter().find(|p| {
            p.generation > generation
                && rows
                    .iter()
                    .any(|r| r["id"] == json!(p.id) && r["ready"] == json!(true))
        })
    })
    .await;

    let old = before.iter().find(|p| p.slot == next.slot).unwrap();
    let initially_ready = Instant::now();
    let surviving = before.iter().find(|p| p.slot != next.slot).unwrap();
    let raft = f.c.nodes[0].cluster().raft.as_ref().unwrap();
    f.c.partition(old.machine);
    raft.propose(
        Command::SetMachineState {
            id: f.c.nodes[old.machine].id(),
            state: None,
            reachable: Some(false),
            joined: None,
            labels: None,
        },
        None,
    )
    .await
    .expect("leader available")
    .expect("old worker marked unreachable");
    wait_until(secs(5), "the lost copy is removed", || async {
        pod_refs(&f, "web")
            .await
            .iter()
            .all(|p| p.id != old.id)
            .then_some(())
    })
    .await;

    let proxy = &f.c.nodes[0].proxy;
    let old_ip = IpAddr::V4(old.ip);
    let surviving_ip = IpAddr::V4(surviving.ip);
    let next_ip = IpAddr::V4(next.ip);
    let upstreams = || {
        proxy
            .last_routes()
            .into_iter()
            .flat_map(|route| route.upstreams)
            .map(|addr| addr.ip())
            .collect::<std::collections::BTreeSet<_>>()
    };
    wait_until(
        secs(5),
        "ingress updates after losing the old copy",
        || async {
            let ips = upstreams();
            (!ips.contains(&old_ip) && ips.contains(&surviving_ip)).then_some(())
        },
    )
    .await;
    assert!(
        !upstreams().contains(&next_ip),
        "the lost copy bypassed the hold"
    );

    // The production probe tolerates three failures five seconds apart. Apply the same
    // machine status transitions directly so the loss is committed within the first hold.
    let instance = InstanceId::new("web", "main", next.slot);
    let instance = &instance;
    let allocated_at = next.id.rsplit(':').next().unwrap().parse().unwrap();
    let machine = f.c.nodes[next.machine].id();
    let generation = next.generation;
    let transition = |status| async move {
        raft.propose(
            Command::Batch {
                commands: vec![
                    Command::RecordPodDetail {
                        instance: instance.clone(),
                        generation,
                        machine,
                        allocated_at,
                        status,
                        message: None,
                    },
                    Command::RecordStatus {
                        instance: instance.clone(),
                        generation,
                        machine,
                        allocated_at,
                        status,
                    },
                ],
            },
            None,
        )
        .await
        .expect("leader available")
        .expect("replacement readiness committed");
    };
    transition(InstanceStatus::Starting).await;
    assert!(
        initially_ready.elapsed() < secs(10),
        "the loss was outside the first hold"
    );
    wait_until(secs(35), "the replacement loses readiness", || async {
        pods_now(&api, "web")
            .await
            .iter()
            .any(|p| p["id"] == json!(next.id) && p["ready"] == json!(false))
            .then_some(())
    })
    .await;
    let recovered = Instant::now();
    transition(InstanceStatus::Ready).await;
    wait_until(
        secs(35),
        "held replacement starts serving without the old copy",
        || async {
            let ips = upstreams();
            assert!(
                ips.contains(&surviving_ip),
                "the surviving slot stopped serving"
            );
            ips.contains(&next_ip).then_some(())
        },
    )
    .await;
    assert!(
        recovered.elapsed() >= secs(10),
        "the recovered copy skipped its fresh hold"
    );
    f.shutdown().await;
}

/// COR-213 edge: a pod that never became ready has no gate. With the silent machine (a gate for a
/// ready pod would hold 5 s) two pods that never pass readiness (`running`, not ready) are
/// stopped by removing the app: each is sent SIGTERM within 2.5 s of the call, and no resolver or
/// proxy ever listed them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_a_pod_that_never_became_ready_has_no_gate() {
    let f = silent_fleet(0).await;
    f.c.world.set_health(
        "fixture/nr",
        FakeHealth {
            ready: false,
            live: true,
        },
    );
    f.api().deploy(web("nr", 2)).await.ok();
    wait_until(secs(90), "two pods running and not ready", || async {
        let pods = pods_now(&f.api(), "nr").await;
        (pods.len() == 2
            && pods
                .iter()
                .all(|p| p["status"] == json!("running") && p["ready"] == json!(false)))
        .then_some(())
    })
    .await;
    let mut cap = Capture::begin(&f, "nr", clients(&f)).await;
    cap.mark();
    f.api().remove_app("nr").await.ok();
    let run = cap.finish(2, secs(30)).await;
    for s in &run.stops {
        let after = s.at.duration_since(run.cmd);
        eprintln!("NEVER_READY sigterm_ms_after_remove={}", ms(after));
        assert!(
            after <= Duration::from_millis(2_500),
            "a never-ready pod was stopped {after:?} after the call (a gate would hold it 5 s)"
        );
        let ip = s.ip.unwrap();
        assert!(
            run.changes.iter().all(|c| c.ip != ip),
            "a resolver or proxy listed the never-ready pod {ip}"
        );
    }
    f.shutdown().await;
}

/// COR-213 edge: a cron run attempt has no gate. With the silent machine a triggered run is
/// cancelled; its container is sent SIGTERM within 2.5 s of the cancel (a gate would hold 5 s).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_a_cron_run_attempt_has_no_gate() {
    let f = silent_fleet(1).await;
    let api = f.api();
    api.put(
        "/v2/crons/nightly",
        json!({"cron_id": "nightly", "schedule": null,
               "pod_spec": {"image": "fixture/nightly:1", "cpu": 0.05, "memory": 16 * 1024 * 1024}}),
    )
    .await
    .ok();
    let run_id = {
        let r = api.post("/v2/crons/nightly/runs", json!({})).await;
        assert_eq!(r.status, 201, "trigger: {}", r.summary());
        r.json["id"].as_str().expect("run id").to_string()
    };
    wait_until(secs(60), "the run is running", || {
        let api = api.clone();
        let id = run_id.clone();
        async move {
            let r = api.get(&format!("/v2/runs/{id}")).await;
            (r.json["state"] == json!("running")).then_some(())
        }
    })
    .await;
    let seq0 = f.c.world.last_seq();
    let cmd = Instant::now();
    let r = api
        .post(&format!("/v2/runs/{run_id}:cancel"), json!({}))
        .await;
    assert!(r.status < 300, "cancel: {}", r.summary());
    let stop = wait_until(secs(30), "the run's container was sent SIGTERM", || async {
        sigterms(&f.c.world, seq0)
            .into_iter()
            .find(|s| s.name.contains("nightly") || s.alloc.contains("nightly"))
    })
    .await;
    let after = stop.at.duration_since(cmd);
    eprintln!("CRON sigterm_ms_after_cancel={}", ms(after));
    assert!(
        after <= Duration::from_millis(2_500),
        "a cron run was stopped {after:?} after the cancel (a gate would hold it 5 s)"
    );
    f.shutdown().await;
}

/// COR-213 edge: 20 stops at once on one machine, one of which ignores SIGTERM for 8 s. The
/// app is stopped; every pod is withdrawn everywhere and sent SIGTERM once (nobody gets a second
/// SIGTERM); the nineteen others are removed within 2 s of their SIGTERM while the stubborn one is
/// still waiting out its grace.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_edge_twenty_stops_at_once_one_ignoring_sigterm() {
    let f = fleet_tiny_voters(2, 1).await;
    let app = mach::svc("tw", 0.1, 64)
        .image("fixture/tw:1")
        .scale(20)
        .route("tw.example.com", "/");
    f.api().deploy(app).await.ok();
    wait_serving(&f.api(), "tw", 20, 180).await;
    f.c.world.set_stop_delay("tw/main/7", secs(8));
    let mut cap = Capture::begin(&f, "tw", clients(&f)).await;
    cap.settle().await;
    cap.mark();
    let seq0 = cap.seq0;
    f.api().app_action("tw", "stop").await.ok();
    let run = cap.finish(20, secs(60)).await;
    let gates = run.check_sampled("twenty", 20, &["stopped"]);
    let spread = gates.iter().map(|g| g.sigterm).max().unwrap()
        - gates.iter().map(|g| g.sigterm).min().unwrap();
    eprintln!("TWENTY sigterm_spread_ms={}", ms(spread));
    // Every container is removed; the others within 2 s of their SIGTERM.
    wait_until(secs(30), "every container removed", || async {
        f.c.world.running_of("tw/main/").is_empty().then_some(())
    })
    .await;
    let removes: std::collections::BTreeMap<String, Instant> =
        f.c.world
            .calls_since(seq0)
            .into_iter()
            .filter(|c| c.op == support::fakes::Op::Remove)
            .filter_map(|c| Some((c.container?, c.at)))
            .collect();
    let mut worst = Duration::ZERO;
    for s in &run.stops {
        let removed = *removes
            .get(&s.name)
            .unwrap_or_else(|| panic!("{} never removed", s.name));
        let took = removed.duration_since(s.at);
        if s.alloc == "tw/main/7" {
            assert!(
                took >= secs(7),
                "the stubborn pod was removed after {took:?}"
            );
        } else {
            worst = worst.max(took);
        }
    }
    eprintln!("TWENTY slowest_of_the_nineteen_ms={}", ms(worst));
    assert!(
        worst <= secs(2),
        "a container that does not ignore SIGTERM took {worst:?} to be removed"
    );
    f.shutdown().await;
}

// ═════════════════════════════ the cost of the gate ═════════════════════════════

/// The wait from the last machine's withdrawal to SIGTERM on a cluster of `n` machines: two
/// rounds of `web` x8 scaled down to 1 (14 retired pods). Printed as `GATE_COST` (median and
/// maximum; from the last withdrawal, from the first, and from the command), asserted below 2 s
/// at the maximum (the unhindered gate; the 5 s fallback is not reached) and in order.
async fn cost(lane: usize, n: usize) {
    let f = fleet(lane, n).await;
    f.api().deploy(web("web", 1)).await.ok();
    wait_serving(&f.api(), "web", 1, 120).await;
    let mut after_last: Vec<Duration> = Vec::new();
    let mut after_first: Vec<Duration> = Vec::new();
    let mut after_cmd: Vec<Duration> = Vec::new();
    for round in 0..2 {
        f.api().deploy(web("web", 8)).await.ok();
        wait_serving(&f.api(), "web", 8, 180).await;
        let mut cap = Capture::begin(&f, "web", clients(&f)).await;
        cap.settle().await;
        cap.mark();
        f.api().deploy(web("web", 1)).await.ok();
        let run = cap.finish(7, secs(90)).await;
        let gates = run.check(&format!("cost{n}_round{round}"), 7, &["draining"]);
        for g in &gates {
            after_last.push(g.wait());
            after_first.push(g.span());
            after_cmd.push(g.sigterm.duration_since(g.cmd));
        }
        wait_serving(&f.api(), "web", 1, 60).await;
    }
    let last = median_max(&mut after_last);
    let first = median_max(&mut after_first);
    let cmd = median_max(&mut after_cmd);
    eprintln!(
        "GATE_COST machines={n} stops={} from_last_withdrawal_ms(median,max)=({},{}) \
         from_first_withdrawal_ms=({},{}) from_command_ms=({},{})",
        after_last.len(),
        ms(last.0),
        ms(last.1),
        ms(first.0),
        ms(first.1),
        ms(cmd.0),
        ms(cmd.1)
    );
    assert!(
        last.1 <= secs(2),
        "the gate cost {:?} at its worst on {n} machines",
        last.1
    );
    f.shutdown().await;
}

/// COR-213 gate cost, 2 machines.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cost_2_machines() {
    cost(3, 2).await;
}

/// COR-213 gate cost, 3 machines.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cost_3_machines() {
    cost(4, 3).await;
}

/// COR-213 gate cost, 4 machines.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cost_4_machines() {
    cost(5, 4).await;
}

/// COR-213 gate cost, 5 machines.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_cost_5_machines() {
    cost(6, 5).await;
}

// ═════════════════════════════ negative control ═════════════════════════════

/// COR-213 negative control: the order check is not vacuous. A scale-down on three machines is
/// recorded; the real history passes, and the same history with SIGTERM moved (a) to 1 ms before
/// the last machine's withdrawal, (b) to `LAG` + 1 ms before the command, before any withdrawal
/// however fast the product is (a withdrawal within `LAG` of the command would not count), (c)
/// with one machine's withdrawal deleted (it never dropped the address) is refused, each with a
/// message that names the machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_negative_control_an_early_sigterm_fails_the_order_check() {
    let f = serving(7, 3, 3).await;
    let mut cap = Capture::begin(&f, "web", clients(&f)).await;
    cap.settle().await;
    cap.mark();
    f.api().deploy(web("web", 1)).await.ok();
    let run = cap.finish(2, secs(60)).await;
    let gates = run.check_sampled("negative_control", 2, &["draining"]);
    for g in &gates {
        assert!(
            g.violations_at(g.sigterm).is_empty(),
            "the real history is in order"
        );
        let last = g.last_off.unwrap();
        let a = g.violations_at(last - LAG - Duration::from_millis(1));
        assert!(!a.is_empty(), "SIGTERM before the last withdrawal accepted");
        assert!(a.iter().all(|m| m.contains("machine")), "{a:?}");
        // (b) SIGTERM before the command: `LAG` + 1 ms earlier than the command, so that no
        // withdrawal (all of them follow the command) can fall inside the checker's tolerance
        // however fast the product withdraws: at that moment every machine's resolver and proxy
        // still list the pod, and every machine must be named.
        let b = g.violations_at(g.cmd - LAG - Duration::from_millis(1));
        let mut machines: Vec<usize> = g.listings.iter().map(|l| l.machine).collect();
        machines.sort_unstable();
        machines.dedup();
        assert!(
            b.len() >= 3 && machines.len() >= 3,
            "SIGTERM before the command should leave every machine listing the pod: {b:?}"
        );
        for m in &machines {
            assert!(
                b.iter().any(|v| v.starts_with(&format!("machine {m} "))),
                "SIGTERM before the command does not name machine {m}: {b:?}"
            );
        }
        let mut open = g.listings.clone();
        open[0].off = None;
        let c = order_violations(&open, g.sigterm);
        assert_eq!(c.len(), 1, "{c:?}");
        eprintln!(
            "NEGATIVE pod={} early_by_1ms={} at_command={} open_stretch={}",
            g.pod,
            a.len(),
            b.len(),
            c.len()
        );
    }
    f.shutdown().await;
}
