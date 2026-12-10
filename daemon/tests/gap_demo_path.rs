//! Gap tests of the beta-blocker records of the demo path (cluster bootstrap and enrolment, the
//! status, machine reconciliation, accounting, logs, backup): the criteria that no other test file
//! shows. Every test drives a cluster of real nodes in this process through the public `/v2` API
//! (TLS with the admin key) and the local Unix socket; Docker, the host network and the proxy are
//! the behavioural fakes of `support/fakes.rs`. Test ids 200-207 (lanes of `mach::lane`).
//!
//! A test is named after its record (`cor066_...`) and carries the negative control the record
//! asks for in the cheapest honest form: a control cluster state, or a check of the oracle on a
//! state that breaks the rule (a "build" that breaks a rule cannot be made from outside the
//! daemon). Seeded loops run the largest count that fits in a few minutes; the counts are in each
//! doc comment and in `notes/coverage/u7-demo-path.md`.
//!
//! What only real machines can show (processes exiting on SIGTERM, `docker ps` on a VM, host
//! network state, a host reboot, a TLS impostor in front of a member) is `scripts/live/blockers.sh`.

#![allow(dead_code, unused_imports)]

#[path = "support/v2_connections_webhooks.rs"]
mod cw;
#[path = "support/gap_demo_path.rs"]
mod gap;
#[path = "support/v2_machines.rs"]
mod mach;
#[path = "support/v2_membership.rs"]
mod mem;
mod support;

use gap::Role;
use mach::{Fleet, Spec, svc};
use nabedra_container_apps::cluster::{InitOptions, keys};
use nabedra_container_apps::types::LogSource;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;
use std::time::{Duration, Instant};
use support::Rng;
use support::v2::*;
use support::v2_auth::{inner_bearer, joiner, raw_join, raw_join_bearer, scan_tree};
use support::wait_until;

const GIB: u64 = 1 << 30;
const MIB: u64 = 1 << 20;

fn rev_of(v: &Value) -> u64 {
    v["revision"]
        .as_u64()
        .unwrap_or_else(|| panic!("no numeric revision in {v}"))
}

/// A cluster of three controllers (three voters), in lane `lane_no`.
async fn three_controllers(lane_no: usize) -> Fleet {
    let mut f = gap::fleet(lane_no, 3).await;
    gap::join(&mut f, 1, Role::Controller, false, None).await;
    gap::join(&mut f, 2, Role::Controller, false, None).await;
    f.c.wait_voters(3).await;
    f
}

// ═════════════════════════════ COR-007 ═════════════════════════════

/// COR-007: `nca init` on an uninitialised machine creates a cluster whose only voter and leader
/// is this machine. Before the init the daemon says `initialised: false`; within 30 s after it,
/// `GET /v2/cluster/status` (the printed `nca_v1.` key, over TLS) shows the cluster's name, one
/// voter equal to the leader, `machine_count` 1, `app_count` 0, `pod_count` 0 and a quorum;
/// `GET /v2/machines/{id}` shows the machine `active`; a one-pod app deploys (a revision above the
/// status revision) and its pod is `ready` on this machine within 60 s; the counts then read 1, 1,
/// 1. Init contacts no other machine: the cluster has one node. Negative control: before the init
/// the status is not served, and a made-up key is refused over TLS (the check can see "not
/// working").
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor007_init_creates_a_one_voter_cluster_that_runs_its_first_app() {
    gap::use_ids();
    let mut f = Fleet::empty(7, 1, false).await;
    f.c.start(0).await;
    let pre = V2::node_local(&f.c, 0).get("/v2/local/status").await;
    assert_eq!(pre.status, 200, "{}", pre.summary());
    assert_eq!(
        pre.json["initialised"],
        json!(false),
        "before the init: {}",
        pre.json
    );

    let t0 = Instant::now();
    f.init0(Default::default()).await;
    let me = f.id(0);
    assert!(
        f.admin.starts_with("nca_v1."),
        "the init key is a nca_v1 key"
    );
    let api = f.v2(0);
    let status = wait_until(
        Duration::from_secs(30),
        "the status of the new cluster",
        || {
            let api = api.clone();
            async move {
                let r = api.cluster_status().await;
                (r.status == 200 && !r.json["leader_id"].is_null()).then_some(r.json)
            }
        },
    )
    .await;
    assert!(
        t0.elapsed() < Duration::from_secs(30),
        "init and the first status took {:?}",
        t0.elapsed()
    );
    assert_eq!(status["name"], json!(format!("t{}", f.c.test_id)));
    assert_eq!(status["voter_ids"], json!([me]), "{status}");
    assert_eq!(status["leader_id"], json!(me), "{status}");
    assert_eq!(status["quorum_available"], json!(true), "{status}");
    assert_eq!(
        (
            status["machine_count"].as_u64(),
            status["app_count"].as_u64(),
            status["pod_count"].as_u64()
        ),
        (Some(1), Some(0), Some(0)),
        "{status}"
    );
    assert!(
        status["id"].as_str().is_some_and(|s| s.len() == 36),
        "a cluster id: {status}"
    );
    let m = api.get(&format!("/v2/machines/{me}")).await.ok();
    assert_eq!(m["status"], json!("active"), "{m}");
    assert_eq!(m["role"], json!("controller"), "{m}");
    assert_eq!(m["raft_role"], json!("leader"), "{m}");
    let local = V2::node_local(&f.c, 0).get("/v2/local/status").await.ok();
    assert_eq!(local["role"], json!("voter"), "{local}");

    // Control: a key that was never issued is refused.
    let bad = V2::node_tls(&f.c, 0, Some("nca_v1.AAAAAAAA.BBBBBBBB"))
        .cluster_status()
        .await;
    assert!(
        matches!(bad.status, 401 | 403),
        "a made-up key was answered {}",
        bad.summary()
    );

    // The first app: a revision, then a ready pod on this machine within 60 s.
    let dep = api.deploy(svc("web", 0.1, 64)).await.ok();
    assert!(
        rev_of(&dep) > rev_of(&status),
        "the deployment revision {dep} is not above the status revision"
    );
    let t1 = Instant::now();
    mem::wait_app_ready(&api, "web", 1).await;
    assert!(t1.elapsed() < Duration::from_secs(60), "{:?}", t1.elapsed());
    let pods = api.pods("web").await;
    assert_eq!(pods.len(), 1, "{pods:?}");
    assert_eq!(pods[0]["machine_id"], json!(me), "{:?}", pods[0]);
    assert_eq!(pods[0]["ready"], json!(true), "{:?}", pods[0]);
    let after = api.cluster_status().await.ok();
    assert_eq!(
        (
            after["machine_count"].as_u64(),
            after["app_count"].as_u64(),
            after["pod_count"].as_u64()
        ),
        (Some(1), Some(1), Some(1)),
        "{after}"
    );
    f.shutdown().await;
}

// ═════════════════════════════ COR-011 ═════════════════════════════

/// COR-011: `nca init` and two `nca join` with `controller` invites, nothing else: within 30 s of
/// the second join returning, `voter_ids` through each of the three machines equals the three
/// machine ids and a leader is named; then one deploy through each machine's endpoint (in a seeded
/// order) returns a deployment whose revision is above the previous one, and every app comes up.
/// 3 seeds (the record asks for 50; each seed is a fresh three-node cluster of about 20 s).
/// Negative control: after the first join (two controllers) the voter list still has one voter,
/// so the check does fail on a cluster that has not reached three.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor011_three_enrolled_controllers_show_three_voters_and_every_endpoint_deploys() {
    for seed in 0..3u64 {
        let mut rng = Rng::new(0xC011 + seed);
        let mut f = gap::fleet(5, 3).await;
        gap::join(&mut f, 1, Role::Controller, false, None).await;
        let (_, voters) = mem::status_of(&f.v2(0)).await.expect("status");
        assert_eq!(
            voters.len(),
            1,
            "seed {seed}: two controllers are not yet three voters: {voters:?}"
        );
        gap::join(&mut f, 2, Role::Controller, false, None).await;
        let second = Instant::now();
        let mut want: Vec<String> = (0..3).map(|i| f.id(i)).collect();
        want.sort();
        for via in 0..3 {
            let api = f.v2(via);
            wait_until(
                Duration::from_secs(30),
                &format!("seed {seed}: three voters and a leader through node {via}"),
                || {
                    let api = api.clone();
                    let want = want.clone();
                    async move {
                        let (leader, voters) = mem::status_of(&api).await?;
                        (voters == want && leader.is_some()).then_some(())
                    }
                },
            )
            .await;
        }
        assert!(
            second.elapsed() < Duration::from_secs(30),
            "seed {seed}: {:?} after the second join",
            second.elapsed()
        );

        let mut order = vec![0usize, 1, 2];
        gap::shuffle(&mut order, &mut rng);
        let mut prev = f.v2(0).revision().await;
        let mut scales = BTreeMap::new();
        for via in order {
            let scale = 1 + rng.below(2) as u32;
            let id = format!("c{via}");
            let dep = f.v2(via).deploy(svc(&id, 0.1, 64).scale(scale)).await.ok();
            let rev = rev_of(&dep);
            assert!(
                rev > prev,
                "seed {seed}: the deploy through node {via} gave revision {rev}, not above {prev}"
            );
            prev = rev;
            scales.insert(id, scale as u64);
        }
        let api = f.v2(0);
        for (id, scale) in &scales {
            mem::wait_app_ready(&api, id, *scale).await;
        }
        assert_eq!(api.revision().await, prev, "seed {seed}");
        f.shutdown().await;
    }
}

// ═════════════════════════════ COO-012 ═════════════════════════════

/// COO-012: with controllers and workers joining in a seeded interleaved order (eight joiners:
/// six controllers and two workers), after every join (sampled until the cluster has converged and
/// for 1 s after) there are at most three voters and at most two standbys, no worker is a voter
/// or a standby, the cluster has one voter until three controllers have joined and then three
/// voters, standbys appear only from the fourth controller, and the voters the machines report
/// equal the ones `GET /v2/cluster/status` lists. Then a voter leaves: the standby takes its seat
/// and the bounds hold again. 2 seeds (the record asks for 12 machines and 100 seeds; a node costs
/// about 3 s to join). Negative control: the oracle `bound_violation` is applied to states that
/// break each bound (four voters, three standbys, a worker among the standbys) and must flag them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn coo012_voter_set_is_bounded_and_no_worker_is_admitted() {
    // Negative control of the oracle.
    let none = BTreeSet::new();
    let mut bad = gap::Roles::default();
    bad.voters = (0..4).collect();
    assert!(gap::bound_violation(&bad, &none).is_some(), "four voters");
    bad.voters = (0..3).collect();
    bad.standbys = (3..6).collect();
    assert!(
        gap::bound_violation(&bad, &none).is_some(),
        "three standbys"
    );
    bad.standbys = (3..5).collect();
    assert!(
        gap::bound_violation(&bad, &BTreeSet::from([4])).is_some(),
        "a worker among the standbys"
    );
    assert!(gap::bound_violation(&bad, &none).is_none(), "a legal state");

    for seed in 0..2u64 {
        coo012_seed(seed).await;
    }
}

async fn coo012_seed(seed: u64) {
    let mut rng = Rng::new(0xC0012 + seed);
    let mut order = vec![Role::Controller; 6];
    order.extend([Role::Worker; 2]);
    gap::shuffle(&mut order, &mut rng);
    let mut f = gap::fleet(2, 9).await;
    let mut joined = vec![0usize];
    let mut workers: BTreeSet<usize> = BTreeSet::new();
    let mut controllers = 1usize;
    let mut converged = gap::Roles::default();
    for (k, role) in order.iter().enumerate() {
        let idx = k + 1;
        gap::join(&mut f, idx, *role, false, None).await;
        joined.push(idx);
        match role {
            Role::Worker => {
                workers.insert(idx);
            }
            Role::Controller => controllers += 1,
        }
        let want_voters = if controllers >= 3 { 3 } else { 1 };
        // Controllers beyond the voters wait as standbys (at most two), from the second one on.
        let want_standbys = controllers.saturating_sub(want_voters).min(2);
        let start = Instant::now();
        let mut hold_until: Option<Instant> = None;
        loop {
            let r = gap::roles_of(&f, &joined).await;
            if let Some(v) = gap::bound_violation(&r, &workers) {
                panic!("seed {seed}, join {idx} ({role:?}, {controllers} controllers): {v}");
            }
            if controllers < 3 {
                assert_eq!(
                    r.voters.len(),
                    1,
                    "seed {seed}, join {idx}: {controllers} controllers must leave one voter: {r:?}"
                );
            }
            let done = r.voters.len() == want_voters
                && r.standbys.len() == want_standbys
                && r.self_leaders.len() == 1;
            if done {
                converged = r;
                let until =
                    *hold_until.get_or_insert_with(|| Instant::now() + Duration::from_secs(1));
                if Instant::now() >= until {
                    break;
                }
            } else {
                assert!(
                    hold_until.is_none(),
                    "seed {seed}, join {idx}: the converged membership changed again: {r:?}"
                );
                assert!(
                    start.elapsed() < Duration::from_secs(60),
                    "seed {seed}, join {idx} ({role:?}): {controllers} controllers, want {want_voters} voters and {want_standbys} standbys, have {r:?}"
                );
            }
            tokio::time::sleep(Duration::from_millis(120)).await;
        }
        // The voters the machines name are the voters the cluster lists, and `raft_role` agrees.
        let v = *converged.voters.iter().next().expect("a voter");
        let api = f.v2(v);
        let (_, listed) = mem::status_of(&api).await.expect("cluster status");
        let mut own: Vec<String> = converged.voters.iter().map(|i| f.id(*i)).collect();
        own.sort();
        assert_eq!(listed, own, "seed {seed}, join {idx}");
        let ms = api.list_all("/v2/machines", &[]).await;
        let raft: BTreeMap<String, Option<String>> = ms
            .iter()
            .map(|m| {
                (
                    m["id"].as_str().unwrap_or("").to_string(),
                    m["raft_role"].as_str().map(str::to_string),
                )
            })
            .collect();
        for w in &workers {
            assert_eq!(
                raft.get(&f.id(*w)),
                Some(&None),
                "seed {seed}: worker {w} has a raft role: {raft:?}"
            );
        }
        let learners = raft
            .values()
            .filter(|r| r.as_deref() == Some("learner"))
            .count();
        let seated = raft.values().filter(|r| r.is_some()).count();
        assert_eq!(learners, want_standbys, "seed {seed}, join {idx}: {raft:?}");
        assert_eq!(
            seated,
            want_voters + want_standbys,
            "seed {seed}, join {idx}: {raft:?}"
        );
    }

    // A follower voter leaves; the standby takes its seat; the bounds hold again.
    let leader = converged.self_leaders[0];
    let leaving = *converged
        .voters
        .iter()
        .find(|v| **v != leader)
        .expect("a follower voter");
    let via = *converged
        .voters
        .iter()
        .find(|v| **v != leaving)
        .expect("another voter");
    let r = mem::leave(&f, leaving).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    mem::wait_machine_gone(&f.v2(via), &f.id(leaving)).await;
    joined.retain(|i| *i != leaving);
    controllers -= 1;
    let start = Instant::now();
    loop {
        let r = gap::roles_of(&f, &joined).await;
        if let Some(v) = gap::bound_violation(&r, &workers) {
            panic!("seed {seed}, after the leave: {v}");
        }
        if r.voters.len() == 3 && r.standbys.len() == controllers.saturating_sub(3).min(2) {
            assert!(!r.voters.contains(&leaving), "{r:?}");
            break;
        }
        assert!(
            start.elapsed() < Duration::from_secs(60),
            "seed {seed}: no replacement voter after the leave: {r:?}"
        );
        tokio::time::sleep(Duration::from_millis(150)).await;
    }
    f.shutdown().await;
}

// ═════════════════════════════ COR-125 ═════════════════════════════

/// One look at the status through every controller that answers it; an empty string when every
/// rule of COR-125 holds, else the first one that does not.
async fn status_check(
    f: &Fleet,
    nodes: &[usize],
    machines: u64,
    apps: u64,
    pods: u64,
    rev: Option<u64>,
) -> String {
    let mut answering = Vec::new();
    for &i in nodes {
        if let Some(s) = gap::local_status(f, i).await
            && s["voter"] == json!(true)
        {
            answering.push(i);
        }
    }
    if answering.is_empty() {
        return "no controller answers".into();
    }
    let roles = gap::roles_of(f, nodes).await;
    if roles.self_leaders.len() != 1 {
        return format!(
            "machines naming themselves leader: {:?}",
            roles.self_leaders
        );
    }
    let leader = f.id(roles.self_leaders[0]);
    let mut want_voters: Vec<String> = roles.voters.iter().map(|i| f.id(*i)).collect();
    want_voters.sort();
    let mut seen: Vec<Value> = Vec::new();
    for &i in &answering {
        let Some(s) = gap::status_json(f, i).await else {
            return format!("node {i}: GET /v2/cluster/status is not a 200");
        };
        let api = f.v2(i);
        let lm = gap::machine_ids(&api).await.len() as u64;
        let la = api.list_apps().await.len() as u64;
        let lp = gap::all_pods(&api).await.len() as u64;
        let c = |k: &str| s[k].as_u64().unwrap_or(u64::MAX);
        if (c("machine_count"), c("app_count"), c("pod_count")) != (lm, la, lp) {
            return format!(
                "node {i}: status counts {}/{}/{} (machines/apps/pods) against the full lists {lm}/{la}/{lp}",
                c("machine_count"),
                c("app_count"),
                c("pod_count")
            );
        }
        if (lm, la, lp) != (machines, apps, pods) {
            return format!("node {i}: lists {lm}/{la}/{lp}, expected {machines}/{apps}/{pods}");
        }
        if s["leader_id"] != json!(leader) {
            return format!(
                "node {i}: leader_id {} but {leader} names itself",
                s["leader_id"]
            );
        }
        let mut voters: Vec<String> = s["voter_ids"]
            .as_array()
            .map(|a| {
                a.iter()
                    .filter_map(|v| v.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        voters.sort();
        if voters != want_voters {
            return format!("node {i}: voter_ids {voters:?}, the machines say {want_voters:?}");
        }
        if s["quorum_available"] != json!(true) {
            return format!("node {i}: quorum_available {}", s["quorum_available"]);
        }
        if let Some(r) = rev
            && c("revision") != r
        {
            return format!(
                "node {i}: revision {} but the newest commit returned {r}",
                c("revision")
            );
        }
        seen.push(s);
    }
    for s in &seen[1..] {
        if *s != seen[0] {
            return format!("the controllers disagree: {} and {s}", seen[0]);
        }
    }
    String::new()
}

async fn step(
    f: &Fleet,
    label: &str,
    nodes: &[usize],
    machines: u64,
    apps: u64,
    pods: u64,
    rev: Option<u64>,
) {
    gap::settle(45, label, || {
        status_check(f, nodes, machines, apps, pods, rev)
    })
    .await;
}

/// COR-125 (the status is `GET /v2/cluster/status`, answered by every controller: a worker has no
/// state, decision 49): ten steps (init, three controller joins, a worker join, a two-app deploy,
/// a scale up, a scale down, an app removal, the worker's leave); after each, once no write is in
/// flight, every controller that answers gives the same status: `revision` equals the revision of
/// the newest committing call (joins and a leave commit none), `voter_ids` equals the voters the
/// machines report, `leader_id` is the machine that names itself leader, `quorum_available` is
/// true, and `machine_count`, `app_count`, `pod_count` equal the lengths of the full machine, app
/// and pod lists and the truth the test knows. 1 run of 10 steps (the record asks for 20 seeds).
/// Negative control: the lengths are also compared with the known truth, so a count that were
/// stuck at its previous value fails the step that changed it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor125_status_equals_committed_state_after_each_of_ten_steps() {
    let mut f = gap::fleet(6, 5).await;
    let mut nodes = vec![0usize];
    step(&f, "1 init", &nodes, 1, 0, 0, None).await;
    let r0 = f.v2(0).revision().await;

    for (n, idx) in [(2, 1usize), (3, 2), (4, 3)] {
        gap::join(&mut f, idx, Role::Controller, false, None).await;
        nodes.push(idx);
        step(
            &f,
            &format!("{n} controller {idx} joins"),
            &nodes,
            idx as u64 + 1,
            0,
            0,
            Some(r0),
        )
        .await;
    }
    gap::join(&mut f, 4, Role::Worker, false, None).await;
    step(&f, "5 a worker joins", &nodes, 5, 0, 0, Some(r0)).await;

    let api = f.v2(0);
    let dep = api
        .deploy_batch(vec![
            svc("a", 0.1, 64).scale(2).build(),
            svc("b", 0.1, 64).build(),
        ])
        .await
        .ok();
    let r6 = rev_of(&dep);
    assert!(r6 > r0, "{dep}");
    mem::wait_app_ready(&api, "a", 2).await;
    mem::wait_app_ready(&api, "b", 1).await;
    step(&f, "6 deploy a (2) and b (1)", &nodes, 5, 2, 3, Some(r6)).await;

    let r7 = rev_of(&api.deploy(svc("a", 0.1, 64).scale(4)).await.ok());
    assert!(r7 > r6);
    mem::wait_app_ready(&api, "a", 4).await;
    step(&f, "7 scale a up to 4", &nodes, 5, 2, 5, Some(r7)).await;

    let r8 = rev_of(&api.deploy(svc("a", 0.1, 64).scale(1)).await.ok());
    assert!(r8 > r7);
    mem::wait_app_ready(&api, "a", 1).await;
    step(&f, "8 scale a down to 1", &nodes, 5, 2, 2, Some(r8)).await;

    let removed = api.remove_app("b").await.ok();
    let r9 = rev_of(&removed);
    assert!(r9 > r8, "{removed}");
    step(&f, "9 remove b", &nodes, 5, 1, 1, Some(r9)).await;

    let left = mem::leave(&f, 4).await;
    assert_eq!(left.status, 200, "{}", left.summary());
    mem::wait_machine_gone(&api, &f.id(4)).await;
    step(&f, "10 the worker leaves", &nodes, 4, 1, 1, Some(r9)).await;
    f.shutdown().await;
}

/// COR-125: "`pod_count` equals the length of the full pod list". A pod that fits nowhere is
/// listed by `GET /v2/apps/{id}/pods` as `pending` (decision 31) but has no allocation row, and
/// the count reads the allocation rows (`state::tokens::cluster_counts`). Nothing else differs:
/// one app, one machine, a pod that asks for 1000 cores.
#[ignore = "PRODUCT: pod_count counts allocation rows, so a pending pod (listed by apps.pods, decision 31) is not counted: status says pod_count 0 while the pod list has 1 entry (api/v2/info.rs via state/tokens.rs cluster_counts)"]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor125_pod_count_equals_the_listed_pods_when_a_pod_is_pending() {
    let f = gap::fleet(7, 1).await;
    let api = f.v2(0);
    api.deploy(svc("big", 1000.0, 64)).await.ok();
    let pods = wait_until(Duration::from_secs(30), "the pending pod is listed", || {
        let api = api.clone();
        async move {
            let p = api.pods("big").await;
            (p.len() == 1 && p[0]["status"] == json!("pending")).then_some(p)
        }
    })
    .await;
    let all = gap::all_pods(&api).await;
    assert_eq!(all.len(), pods.len());
    let status = api.cluster_status().await.ok();
    assert_eq!(
        status["pod_count"].as_u64(),
        Some(all.len() as u64),
        "pod_count against the full pod list {all:?}: {status}"
    );
    f.shutdown().await;
}

// ═════════════════════════════ EDGE-001 ═════════════════════════════

/// EDGE-001: on a cluster of exactly one machine, after `nca init` only, every command answers
/// within 2 s with a success (none `unavailable`): a deploy with a `health` path and a route, a
/// redeploy with a larger scale, a rolling update, `secrets.set`, an app with a local persistent
/// volume, a manual cron trigger, a scheduled cron, a cluster webhook and a backup. Afterwards
/// every pod is ready, the rolling update shows at most one surge pod, the triggered run ends
/// `succeeded`, the scheduled cron records a run (the interval is one minute on the real clock),
/// the webhook receiver gets a delivery and the backup is a file; `voter_ids` has one machine
/// throughout. Negative control: two controllers join and are then stopped, so the cluster needs
/// more than one machine to commit; the same write then answers `unavailable` (503), which the
/// checker above treats as a failure.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge001_a_one_machine_cluster_does_everything_alone() {
    gap::use_ids();
    let mut f = Fleet::empty(0, 3, false).await;
    for n in &mut f.c.nodes {
        cw::hooks(&mut n.cfg);
    }
    f.init0(Default::default()).await;
    let me = f.id(0);
    let api = f.v2(0);
    let world = f.c.world.clone();
    let receiver = cw::Receiver::start().await;
    let one_voter = |what: &'static str| {
        let api = api.clone();
        let me = me.clone();
        async move {
            let s = api.cluster_status().await;
            assert_eq!(s.status, 200, "{what}: {}", s.summary());
            assert_eq!(s.json["voter_ids"], json!([me]), "{what}: {}", s.json);
            assert_eq!(s.json["quorum_available"], json!(true), "{what}");
        }
    };
    one_voter("after the init").await;

    // The scheduled cron first: its minute passes while the rest runs.
    world.exit_after("fixture/tick@", 0, Duration::from_millis(300));
    world.exit_after("fixture/job@", 0, Duration::from_millis(300));
    let tick_at = Instant::now();
    gap::quick(
        "deploy a scheduled cron",
        api.put("/v2/crons/tick", gap::cron("tick", Some("1m"))),
    )
    .await;

    let web = |scale: u32, image: &str| {
        app_json("web")
            .image(image)
            .health("/h")
            .route("web.example.com", "/")
            .scale(scale)
            .build()
    };
    gap::quick(
        "deploy web with health and a route",
        api.put("/v2/apps/web", web(1, "fixture/web:1")),
    )
    .await;
    mem::wait_app_ready(&api, "web", 1).await;
    one_voter("after the first deploy").await;

    gap::quick(
        "redeploy with a larger scale",
        api.put("/v2/apps/web", web(2, "fixture/web:1")),
    )
    .await;
    mem::wait_app_ready(&api, "web", 2).await;

    let dep = gap::quick(
        "rolling update",
        api.put("/v2/apps/web", web(2, "fixture/web:2")),
    )
    .await
    .json;
    let dep_id = dep["id"].as_str().expect("deployment id").to_string();
    let (mut peak, started) = (0u64, Instant::now());
    loop {
        let s = api.app_status("web").await.ok();
        peak = peak.max(s["running_pods"].as_u64().unwrap_or(0));
        let d = api.deployment_status(&dep_id).await;
        if d.json["state"] == json!("ready") {
            break;
        }
        assert!(
            started.elapsed() < Duration::from_secs(120),
            "the rolling update did not finish: {}",
            d.summary()
        );
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    assert!(peak >= 2, "the update was observed (peak {peak})");
    assert!(
        peak <= 3,
        "more than one surge pod: {peak} pods of web at once"
    );

    gap::quick(
        "secrets.set",
        api.put("/v2/secrets/s1", json!({"value": "v"})),
    )
    .await;
    gap::quick(
        "deploy an app with a local persistent volume",
        api.put(
            "/v2/apps/vol",
            svc("vol", 0.1, 64)
                .volume("/data", "data", "persistent", Some(GIB))
                .build(),
        ),
    )
    .await;
    mem::wait_app_ready(&api, "vol", 1).await;

    gap::quick(
        "deploy a manual cron",
        api.put("/v2/crons/job", gap::cron("job", None)),
    )
    .await;
    let run = gap::quick(
        "trigger a cron run",
        api.post("/v2/crons/job/runs", json!({})),
    )
    .await
    .json;
    let run_id = run["id"].as_str().expect("run id").to_string();
    wait_until(
        Duration::from_secs(60),
        "the triggered run succeeds",
        || {
            let api = api.clone();
            let run_id = run_id.clone();
            async move {
                let r = api.get(&format!("/v2/runs/{}", enc(&run_id))).await;
                assert_ne!(r.json["state"], json!("failed"), "{}", r.summary());
                (r.json["state"] == json!("succeeded")).then_some(())
            }
        },
    )
    .await;

    gap::quick(
        "deploy a cluster webhook",
        api.wh_put(cw::wh_json("hook", &receiver.url, &["app.*"], "s1")),
    )
    .await;
    gap::quick(
        "deploy an app the webhook hears about",
        api.put("/v2/apps/evt", svc("evt", 0.1, 64).build()),
    )
    .await;
    wait_until(
        Duration::from_secs(30),
        "the receiver gets a delivery",
        || {
            let receiver = &receiver;
            async move { (receiver.count() >= 1).then_some(()) }
        },
    )
    .await;

    let backup = gap::quick("backup", api.get("/v2/backup")).await;
    assert!(
        backup.body.len() > 64,
        "the backup is {} bytes",
        backup.body.len()
    );
    one_voter("after every write").await;

    // The scheduled occurrence: a run within three minutes of the deploy (one minute interval).
    let runs = wait_until(
        Duration::from_secs(170),
        "the scheduled cron records a run",
        || {
            let api = api.clone();
            async move {
                let runs = api.list_all("/v2/runs", &[("cron_id", "tick")]).await;
                (!runs.is_empty()).then_some(runs)
            }
        },
    )
    .await;
    let waited = tick_at.elapsed();
    eprintln!("EDGE-001: the scheduled cron recorded its first run {waited:?} after its deploy");
    let first = runs[0]["id"].as_str().expect("run id").to_string();
    wait_until(
        Duration::from_secs(60),
        "the scheduled run ends succeeded",
        || {
            let api = api.clone();
            let first = first.clone();
            async move {
                let r = api.get(&format!("/v2/runs/{}", enc(&first))).await;
                (r.json["state"] == json!("succeeded")).then_some(())
            }
        },
    )
    .await;
    one_voter("at the end").await;

    // Negative control: a cluster that needs a second machine answers `unavailable`.
    gap::join(&mut f, 1, Role::Controller, false, None).await;
    gap::join(&mut f, 2, Role::Controller, false, None).await;
    f.c.wait_voters(3).await;
    f.c.kill(1).await;
    f.c.kill(2).await;
    let mut seen = None;
    let start = Instant::now();
    while start.elapsed() < Duration::from_secs(40) {
        let r = api.put("/v2/secrets/ctl", json!({"value": "x"})).await;
        if r.status == 503 {
            seen = r.error().map(|e| e.code);
            break;
        }
        tokio::time::sleep(Duration::from_millis(300)).await;
    }
    assert_eq!(
        seen.as_deref(),
        Some("unavailable"),
        "a write without a quorum must answer unavailable (the control of this test)"
    );
    f.shutdown().await;
}

// ═════════════════════════════ COR-066 ═════════════════════════════

fn gapp(id: &str, tag: u32, scale: u32) -> AppJson {
    svc(id, 0.05, 32)
        .image(&format!("fixture/{id}:{tag}"))
        .scale(scale)
}

/// COR-066: over seeded sequences of deploy, scale, rolling update or restart, stop, start,
/// remove and machine drain on three controllers, a sampler (every 25 ms) compares the running
/// containers that carry the allocation labels with the allocation rows committed on the three
/// voters: no container runs for an allocation neither read of the rows lists (read before and
/// after the containers) and no machine holds two containers for one slot and generation. Non
/// vacuous: at least 50 container starts per seed and at least 100 samples. 2 seeds (the record
/// asks for 100; a rolling update alone takes 20 s because of the 10 s healthy hold). Negative
/// control: the judge is run on a container whose allocation was never committed and on two
/// containers of one allocation and must report them; the live run is the one that lists the
/// containers of real VMs every 2 s.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor066_a_machine_starts_only_listed_allocations_over_seeded_lifecycles() {
    // The oracle sees what it is meant to see.
    let key = ("ghost/main/0".to_string(), "m".to_string(), 1u64, 5u64);
    let rows = BTreeSet::from([key.clone()]);
    let (unlisted, _) = gap::judge(&[(0, key.clone())], &BTreeSet::new(), &BTreeSet::new());
    assert_eq!(
        unlisted.len(),
        1,
        "a container with no committed allocation"
    );
    let (unlisted, doubles) = gap::judge(&[(0, key.clone())], &rows, &BTreeSet::new());
    assert!(
        unlisted.is_empty() && doubles.is_empty(),
        "a listed allocation"
    );
    let (_, doubles) = gap::judge(&[(0, key.clone()), (0, key.clone())], &rows, &rows);
    assert_eq!(doubles.len(), 1, "two containers of one allocation");

    for seed in 0..2u64 {
        cor066_seed(seed).await;
    }
}

async fn cor066_seed(seed: u64) {
    let mut rng = Rng::new(0xC066 + seed * 7919);
    let f = three_controllers(1).await;
    let ids: Vec<String> = (0..3).map(|i| f.id(i)).collect();
    let dbs: Vec<PathBuf> = (0..3).map(|i| f.c.nodes[i].cfg.state_db()).collect();
    let world = f.c.world.clone();
    let sampler = gap::Sampler::start(world.clone(), dbs.clone(), ids.clone());
    let api = f.v2(0);

    let mut scale = 5 + rng.below(2) as u32;
    let mut tag = 1u32;
    let mut r_tag = 1u32;
    api.deploy(gapp("ga", tag, scale)).await.ok();
    api.deploy(gapp("gr", r_tag, 2)).await.ok();
    mem::wait_app_ready(&api, "ga", scale as u64).await;
    mem::wait_app_ready(&api, "gr", 2).await;

    let mut ops = vec![
        "scale_down",
        "scale_up",
        "stop_start",
        "roll",
        "remove_redeploy",
    ];
    gap::shuffle(&mut ops, &mut rng);
    ops.push("drain");
    ops.push("stop_start");
    for op in ops {
        match op {
            "scale_down" => {
                scale = 1 + rng.below(2) as u32;
                api.deploy(gapp("ga", tag, scale)).await.ok();
                mem::wait_app_ready(&api, "ga", scale as u64).await;
            }
            "scale_up" => {
                scale = 4 + rng.below(3) as u32;
                api.deploy(gapp("ga", tag, scale)).await.ok();
                mem::wait_app_ready(&api, "ga", scale as u64).await;
            }
            "stop_start" => {
                api.app_action("ga", "stop").await.ok();
                mem::wait_app_stopped(&api, "ga").await;
                api.app_action("ga", "start").await.ok();
                mem::wait_app_ready(&api, "ga", scale as u64).await;
            }
            "roll" => {
                let dep = if rng.chance(0.5) {
                    r_tag += 1;
                    api.deploy(gapp("gr", r_tag, 2)).await.ok()
                } else {
                    api.app_action("gr", "restart").await.ok()
                };
                let id = dep["id"].as_str().expect("deployment id").to_string();
                api.wait_ready(&id, Duration::from_secs(120)).await;
                mem::wait_app_ready(&api, "gr", 2).await;
            }
            "remove_redeploy" => {
                api.remove_app("ga").await.ok();
                wait_until(
                    Duration::from_secs(60),
                    "the containers of ga are gone",
                    || {
                        let world = world.clone();
                        async move { world.running_of("ga/").is_empty().then_some(()) }
                    },
                )
                .await;
                scale = 5;
                tag += 1;
                api.deploy(gapp("ga", tag, scale)).await.ok();
                mem::wait_app_ready(&api, "ga", scale as u64).await;
            }
            "drain" => {
                let k = 1 + rng.below(2) as usize;
                let r = api.drain(&ids[k], None).await;
                assert!(r.is_success(), "{}", r.summary());
                mach::wait_drain_over(&api, &ids[k], 120).await;
                mem::wait_app_ready(&api, "ga", scale as u64).await;
                mem::wait_app_ready(&api, "gr", 2).await;
            }
            other => unreachable!("{other}"),
        }
    }
    let mut extra = 0;
    if gap::starts(&world) < 50 {
        // A seed that drew small scales needs more starts: six replicas per stop and start.
        scale = 6;
        api.deploy(gapp("ga", tag, scale)).await.ok();
        mem::wait_app_ready(&api, "ga", scale as u64).await;
    }
    while gap::starts(&world) < 50 && extra < 8 {
        api.app_action("ga", "stop").await.ok();
        mem::wait_app_stopped(&api, "ga").await;
        api.app_action("ga", "start").await.ok();
        mem::wait_app_ready(&api, "ga", scale as u64).await;
        extra += 1;
    }
    let starts = gap::starts(&world);
    let report = sampler.finish().await;
    eprintln!(
        "COR-066 seed {seed}: {starts} starts, {} samples, at most {} labelled containers at once",
        report.samples, report.max_running
    );
    assert!(
        starts >= 50,
        "seed {seed}: only {starts} container starts (vacuous)"
    );
    assert!(
        report.samples >= 100,
        "seed {seed}: only {} samples",
        report.samples
    );
    assert!(
        report.unlisted.is_empty(),
        "seed {seed}: containers started for allocations no voter lists: {:?}",
        report.unlisted
    );
    assert!(
        report.doubles.is_empty(),
        "seed {seed}: two containers for one allocation: {:?}",
        report.doubles
    );
    f.shutdown().await;
}

// ═════════════════════════════ RES-006 ═════════════════════════════

fn req(cpu: f64, mib: u64) -> (i64, i64) {
    ((cpu * 1000.0).round() as i64, (mib * MIB) as i64)
}

fn total(items: &[(i64, (i64, i64))]) -> (i64, i64) {
    items
        .iter()
        .fold((0, 0), |a, (n, r)| (a.0 + n * r.0, a.1 + n * r.1))
}

/// Waits (45 s: the reschedule delay plus the stop grace plus slack) until every machine's
/// `allocated` equals the sum of its allocation rows and the cluster-wide sum equals `expected`,
/// the requests of the pods the declarations ask for.
async fn quiesce(f: &Fleet, label: &str, expected: (i64, i64)) {
    let up = (0..3)
        .find(|i| f.c.nodes[*i].up())
        .expect("a controller is up");
    gap::settle(45, label, || async move {
        let api = f.v2(up);
        let db = f.c.nodes[up].cfg.state_db();
        let mut sum = (0i64, 0i64);
        for i in f.enrolled() {
            let id = f.id(i);
            let Some((cpu, mem, _)) = gap::allocated(&api, &id).await else {
                continue;
            };
            let (rc, rm, _) = gap::row_sums(&db, &id);
            if (cpu, mem) != (rc, rm) {
                return format!(
                    "machine {id}: allocated {cpu} mCPU and {mem} B, its rows hold {rc} and {rm}"
                );
            }
            sum = (sum.0 + cpu, sum.1 + mem);
        }
        gap::leak(expected, sum)
    })
    .await;
}

/// RES-006: a reservation is freed on every release path. On three controllers and a worker
/// (4 cores, 4 GiB each): an app whose start keeps failing is removed (with a leader restart in
/// the middle and a second, duplicated remove); an app is scaled down with the same request sent
/// twice under one idempotency key; an app is stopped twice; a rollout that fails to start its
/// new pods is rolled back; a cron run attempt finishes; a machine that hosts pods is removed with
/// `force`; and finally every app is removed. At quiescence after each path every machine's
/// `allocated` equals the sum of the requests of its remaining allocation rows and the cluster
/// total equals the requests of the pods the declarations still ask for (so no row outlives its
/// instance); after the last removal it is zero. 1 run (the record asks for 50 seeds on 5 nodes);
/// the "machine crash mid-start" fault is not injected. Negative control: the oracle `leak` flags
/// a total one pod above the declarations, and the total is non-zero before each release.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res006_allocated_equals_the_requests_of_the_remaining_rows_after_every_release_path() {
    assert!(
        !gap::leak((100, 10), (100, 20)).is_empty(),
        "the oracle sees a leak"
    );
    assert!(gap::leak((1, 2), (1, 2)).is_empty());

    let specs = vec![Spec::exact(4.0, 4096, 50); 4];
    let mut f = gap::sized_fleet(3, specs, 3).await;
    let world = f.c.world.clone();
    let keep = req(0.1, 64);
    let mut rng = Rng::new(0x5E5006);

    // The one app that stays to the end.
    let api = f.api();
    api.deploy(svc("keep", 0.1, 64).scale(2)).await.ok();
    mem::wait_app_ready(&api, "keep", 2).await;
    quiesce(&f, "keep alone", total(&[(2, keep)])).await;
    let held = gap::allocated(&api, &f.id(0)).await.unwrap().0
        + gap::allocated(&api, &f.id(1)).await.unwrap().0
        + gap::allocated(&api, &f.id(2)).await.unwrap().0
        + gap::allocated(&api, &f.id(3)).await.unwrap().0;
    assert!(held > 0, "something is allocated before the first release");

    // 1. A start that keeps failing, then apps.remove; a leader restart in between.
    let bad = req(0.2, 64);
    world.fail_starts("fixture/bad", u32::MAX);
    api.deploy(svc("bad", 0.2, 64).image("fixture/bad:1").scale(2))
        .await
        .ok();
    wait_until(
        Duration::from_secs(30),
        "the failing starts are attempted",
        || {
            let world = world.clone();
            async move {
                let failed = world
                    .calls()
                    .iter()
                    .filter(|c| c.op == support::Op::StartFailed)
                    .count();
                (failed >= 2).then_some(())
            }
        },
    )
    .await;
    quiesce(&f, "bad is declared", total(&[(2, keep), (2, bad)])).await;
    let leader = mem::leader_idx(&f, 0).await;
    f.bounce(leader).await;
    let api = f.api();
    let first = api.remove_app("bad").await;
    assert!(first.is_success(), "{}", first.summary());
    let second = api.remove_app("bad").await;
    assert!(
        second.is_success(),
        "a duplicated release: {}",
        second.summary()
    );
    world.clear_failures();
    quiesce(&f, "1: a failing start, then remove", total(&[(2, keep)])).await;

    // 2. A scale down sent twice under one idempotency key.
    let n = 3 + rng.below(2) as i64;
    api.deploy(svc("sd", 0.1, 64).scale(n as u32)).await.ok();
    mem::wait_app_ready(&api, "sd", n as u64).await;
    quiesce(&f, "sd is up", total(&[(2, keep), (n, keep)])).await;
    for _ in 0..2 {
        let r = api
            .call("PUT", "/v2/apps/sd")
            .json(svc("sd", 0.1, 64).scale(1).build())
            .key("res006-scale-down")
            .send()
            .await;
        assert!(r.is_success(), "{}", r.summary());
    }
    mem::wait_app_ready(&api, "sd", 1).await;
    quiesce(&f, "2: a scale down", total(&[(2, keep), (1, keep)])).await;

    // 3. A stop, asked twice.
    for _ in 0..2 {
        let r = api.app_action("sd", "stop").await;
        assert!(r.is_success(), "{}", r.summary());
    }
    mem::wait_app_stopped(&api, "sd").await;
    quiesce(&f, "3: a stop", total(&[(2, keep)])).await;

    // 4. A rollout whose new pods never start, rolled back.
    let dep = api
        .deploy(svc("rb", 0.1, 64).image("fixture/rb:1").scale(2))
        .await
        .ok();
    let rev1 = rev_of(&dep);
    mem::wait_app_ready(&api, "rb", 2).await;
    let v2 = f.c.world.resolve("docker.io/fixture/rb:2");
    world.fail_starts(&v2, u32::MAX);
    let mark = world.last_seq();
    api.deploy(svc("rb", 0.1, 64).image("fixture/rb:2").scale(2))
        .await
        .ok();
    wait_until(
        Duration::from_secs(40),
        "the new generation fails to start",
        || {
            let world = world.clone();
            async move {
                world
                    .calls_since(mark)
                    .iter()
                    .any(|c| c.op == support::Op::StartFailed)
                    .then_some(())
            }
        },
    )
    .await;
    let rolled = api
        .post("/v2/apps/rb:rollback", json!({"revision": rev1}))
        .await;
    assert!(rolled.is_success(), "{}", rolled.summary());
    world.clear_failures();
    mem::wait_app_ready(&api, "rb", 2).await;
    quiesce(
        &f,
        "4: a failed rollout rolled back",
        total(&[(2, keep), (2, keep)]),
    )
    .await;

    // 5. A cron run attempt that finishes.
    world.exit_after("fixture/job@", 0, Duration::from_millis(300));
    api.put("/v2/crons/job", gap::cron("job", None)).await.ok();
    let run = api.post("/v2/crons/job/runs", json!({})).await;
    assert_eq!(run.status, 201, "{}", run.summary());
    let run_id = run.json["id"].as_str().expect("run id").to_string();
    wait_until(Duration::from_secs(60), "the run ends", || {
        let api = api.clone();
        let run_id = run_id.clone();
        async move {
            let r = api.get(&format!("/v2/runs/{}", enc(&run_id))).await;
            matches!(
                r.json["state"].as_str(),
                Some("succeeded" | "failed" | "cancelled")
            )
            .then_some(())
        }
    })
    .await;
    quiesce(
        &f,
        "5: a finished cron attempt",
        total(&[(2, keep), (2, keep)]),
    )
    .await;

    // 6. A machine that hosts pods is removed with force.
    api.deploy(svc("fm", 0.1, 64).scale(4)).await.ok();
    mem::wait_app_ready(&api, "fm", 4).await;
    assert!(
        !f.pods_on(3).await.is_empty(),
        "the worker hosts a pod of fm"
    );
    let gone = f.id(3);
    let r = api.remove_machine(&gone, true).await;
    assert!(r.is_success(), "{}", r.summary());
    mem::wait_machine_gone(&api, &gone).await;
    mem::wait_app_ready(&api, "fm", 4).await;
    quiesce(
        &f,
        "6: a forced removal",
        total(&[(2, keep), (2, keep), (4, keep)]),
    )
    .await;
    let (cpu, mem_bytes, rows) = gap::row_sums(&f.c.nodes[0].cfg.state_db(), &gone);
    assert_eq!(
        (cpu, mem_bytes, rows),
        (0, 0, 0),
        "rows left on the removed machine"
    );

    // 7. Everything removed: nothing is allocated anywhere.
    for app in ["keep", "rb", "fm"] {
        let r = api.remove_app(app).await;
        assert!(r.is_success(), "{}", r.summary());
    }
    quiesce(&f, "7: every app removed", (0, 0)).await;
    f.shutdown().await;
}

// ═════════════════════════════ COR-010 ═════════════════════════════

/// COR-010: a joiner's `join` exits 0 within 30 s through the leader and through a follower voter
/// (which comes first depends on the seed; a worker cannot be the peer: see below); each new machine is listed
/// `active`, with its address, role, architecture and daemon version equal to what the machine
/// reports, `ingress` true when joined with `--ingress` and false otherwise; every machine already
/// enrolled is full (a filler leaves 0.1 cores or less) and the app with `scale=1` that fits only
/// the new machine has its pod ready on it within 60 s of the join. 2 seeds on 5 nodes (the
/// record asks for 20 seeds). Negative control: before the join the probe app is not placed
/// anywhere (nothing fits), and the new machine is absent from the list.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor010_a_joined_machine_is_listed_with_its_facts_and_takes_the_pod_that_fits_only_it() {
    for seed in 0..2u64 {
        cor010_seed(seed).await;
    }
}

async fn cor010_seed(seed: u64) {
    let mut rng = Rng::new(0xC010 + seed);
    gap::use_ids();
    let mut f = Fleet::empty(4, 5, true).await;
    f.init0(Default::default()).await;
    gap::join(&mut f, 1, Role::Controller, false, None).await;
    gap::join(&mut f, 2, Role::Controller, false, None).await;
    f.c.wait_voters(3).await;
    let specs: Vec<Spec> = (0..5).map(|_| Spec::exact(1.0, 1024, 20)).collect();
    f.inject_all(&specs[..3], 0).await;
    let api = f.v2(0);

    // Every machine is full.
    let fill_cpu = 0.9 + rng.below(5) as f64 * 0.01;
    api.deploy(svc("fill", fill_cpu, 800).scale(3)).await.ok();
    mem::wait_app_ready(&api, "fill", 3).await;
    assert_eq!(
        f.placement("fill").await,
        vec![0, 1, 2],
        "seed {seed}: one filler per machine"
    );

    // The probe fits nowhere yet.
    api.deploy(svc("probe", 0.5, 256)).await.ok();
    wait_until(Duration::from_secs(20), "the probe is pending", || {
        let api = api.clone();
        async move {
            let p = api.pods("probe").await;
            (p.len() == 1 && p[0]["status"] == json!("pending")).then_some(())
        }
    })
    .await;
    assert_eq!(
        gap::machine_ids(&api).await.len(),
        3,
        "seed {seed}: the joiner is absent"
    );

    // Machine 3 joins with --ingress through the leader or a follower voter.
    let leader = mem::leader_idx(&f, 0).await;
    let followers: Vec<usize> = mem::voter_idxs(&f, leader)
        .await
        .into_iter()
        .filter(|i| *i != leader)
        .collect();
    let peer = if seed % 2 == 0 { leader } else { followers[0] };
    let t = Instant::now();
    let id3 = gap::join(&mut f, 3, Role::Worker, true, Some(peer))
        .await
        .to_string();
    assert!(
        t.elapsed() < Duration::from_secs(30),
        "seed {seed}: the join took {:?}",
        t.elapsed()
    );
    let m = api.get(&format!("/v2/machines/{id3}")).await.ok();
    assert_eq!(m["status"], json!("active"), "seed {seed}: {m}");
    assert_eq!(m["role"], json!("worker"), "{m}");
    assert_eq!(m["ingress"], json!(true), "{m}");
    assert_eq!(
        m["address"],
        json!(f.c.nodes[3].advertise().to_string()),
        "{m}"
    );
    assert_eq!(
        m["daemon_version"],
        json!(nabedra_container_apps::VERSION),
        "{m}"
    );
    assert_eq!(m["architecture"], json!(gap::host_arch()), "{m}");
    f.inject(3, &specs[3]).await;
    f.wait_applied(3, &specs[3]).await;
    mem::wait_app_ready(&api, "probe", 1).await;
    assert!(
        t.elapsed() < Duration::from_secs(60),
        "seed {seed}: ready {:?} after the join",
        t.elapsed()
    );
    assert_eq!(
        f.placement("probe").await,
        vec![3],
        "seed {seed}: the pod is on the new machine"
    );

    // Machine 4 joins without --ingress, through the other kind of controller than machine 3 did.
    // (A join through a worker is refused: the worker's certificate is not signed by the cluster CA
    // that the token pins; that run's message is in notes/coverage/u7-demo-path.md.)
    let peer2 = if seed % 2 == 0 { followers[0] } else { leader };
    api.deploy(svc("probe2", 0.6, 256)).await.ok();
    wait_until(
        Duration::from_secs(20),
        "the second probe is pending",
        || {
            let api = api.clone();
            async move {
                let p = api.pods("probe2").await;
                (p.len() == 1 && p[0]["status"] == json!("pending")).then_some(())
            }
        },
    )
    .await;
    let t = Instant::now();
    let id4 = gap::join(&mut f, 4, Role::Worker, false, Some(peer2))
        .await
        .to_string();
    assert!(
        t.elapsed() < Duration::from_secs(30),
        "seed {seed}: the join through a member took {:?}",
        t.elapsed()
    );
    let m = api.get(&format!("/v2/machines/{id4}")).await.ok();
    assert_eq!(m["status"], json!("active"), "seed {seed}: {m}");
    assert_eq!(m["ingress"], json!(false), "{m}");
    assert_eq!(
        m["address"],
        json!(f.c.nodes[4].advertise().to_string()),
        "{m}"
    );
    f.inject(4, &specs[4]).await;
    f.wait_applied(4, &specs[4]).await;
    mem::wait_app_ready(&api, "probe2", 1).await;
    assert!(
        t.elapsed() < Duration::from_secs(60),
        "seed {seed}: ready {:?} after the join",
        t.elapsed()
    );
    assert_eq!(f.placement("probe2").await, vec![4], "seed {seed}");
    f.shutdown().await;
}

// ═════════════════════════════ COR-018 ═════════════════════════════

/// COR-018 (in 1.1.0 `nca machine leave` takes no ID: it leaves this machine, `POST
/// /v2/local/leave`): three controllers and a worker hold eight pods of `web` (the worker at
/// least two ready ones); the pod CIDR holds exactly four /24 blocks. The worker leaves: within 120
/// s it is absent from the machine list on each remaining controller, `GET` answers 404, `web` has
/// its eight ready pods on the three others, the voters are unchanged, the fake Docker holds no
/// running container on it, and a fifth machine that joins afterwards receives exactly the freed
/// block. 2 seeds (the record asks for 50). Negative control: before the leave the block is held
/// by the worker and the other three blocks are distinct from it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor018_a_worker_with_pods_leaves_and_its_block_goes_to_the_next_join() {
    for seed in 0..2u64 {
        let mut f = Fleet::empty(6, 5, false).await;
        let opts = InitOptions {
            name: format!("t{}", f.c.test_id),
            advertise: f.c.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/22".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve: Default::default(),
        };
        f.c.init_with(0, opts).await;
        f.admin = admin_credential(&f.c);
        f.controllers = 1;
        gap::join(&mut f, 1, Role::Controller, false, None).await;
        gap::join(&mut f, 2, Role::Controller, false, None).await;
        f.c.wait_voters(3).await;
        gap::join(&mut f, 3, Role::Worker, false, None).await;
        let api = f.v2(0);
        let scale = 8 + seed as u32 * 4;
        api.deploy(svc("web", 0.1, 64).scale(scale)).await.ok();
        mem::wait_app_ready(&api, "web", scale as u64).await;
        let on_worker = f.pods_on(3).await;
        assert!(
            on_worker.len() >= 2,
            "seed {seed}: {} pod(s) on the worker",
            on_worker.len()
        );
        assert!(
            on_worker.iter().all(|p| p["ready"] == json!(true)),
            "seed {seed}: {on_worker:?}"
        );

        let db = f.c.nodes[0].cfg.state_db();
        let worker = f.id(3);
        let block = gap::block_of(&db, &worker).expect("the worker holds a block");
        let others: BTreeSet<String> = (0..3)
            .filter_map(|i| gap::block_of(&db, &f.id(i)))
            .collect();
        assert_eq!(others.len(), 3, "seed {seed}: {others:?}");
        assert!(
            !others.contains(&block),
            "seed {seed}: the worker's block {block} is shared"
        );
        let voters_before = mem::voter_idxs(&f, 0).await;

        let r = mem::leave(&f, 3).await;
        assert_eq!(r.status, 200, "{}", r.summary());
        let t = Instant::now();
        for via in 0..3 {
            mem::wait_machine_gone(&f.v2(via), &worker).await;
        }
        assert_eq!(
            api.get(&format!("/v2/machines/{worker}")).await.status,
            404,
            "seed {seed}"
        );
        mem::wait_app_ready(&api, "web", scale as u64).await;
        let placed = f.placement("web").await;
        assert!(
            !placed.contains(&3),
            "seed {seed}: a pod of web is still on the worker: {placed:?}"
        );
        wait_until(
            Duration::from_secs(60),
            "the worker's containers are removed",
            || {
                let world = f.c.world.clone();
                async move { world.running_on(3).is_empty().then_some(()) }
            },
        )
        .await;
        assert!(
            t.elapsed() < Duration::from_secs(120),
            "seed {seed}: {:?}",
            t.elapsed()
        );
        assert_eq!(
            mem::voter_idxs(&f, 0).await,
            voters_before,
            "seed {seed}: the voters changed"
        );

        // The freed block goes to the next join (the CIDR has no other).
        gap::join(&mut f, 4, Role::Worker, false, None).await;
        let id4 = f.id(4);
        assert_eq!(
            gap::block_of(&db, &id4).as_deref(),
            Some(block.as_str()),
            "seed {seed}: the fifth machine did not receive the freed block"
        );
        f.shutdown().await;
    }
}

// ═════════════════════════════ COR-034 ═════════════════════════════

/// COR-034: `cluster.deploy(web, worker)` with `web` at scale 2 and `worker` at scale 3, made once
/// on three healthy controllers, commits one revision (a batch), and with no further call the
/// deployment is `ready` within 30 s: every app has its desired pods ready, each pod has a
/// machine, a generation and a digest-pinned image, the fake Docker holds exactly one running
/// container per pod and on the machine the pod names, and no pod is pending, failed or unknown.
/// 6 trials, each with its own app ids on one cluster (the record asks for 50 seeds). Negative
/// control: each trial adds five pods, so a check that read stale state would count the pods of
/// the earlier trials.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor034_a_two_app_batch_reaches_five_ready_pods_with_one_container_each() {
    let f = three_controllers(7).await;
    let api = f.v2(1);
    let ids: Vec<String> = (0..3).map(|i| f.id(i)).collect();
    for trial in 0..6 {
        let (web, worker) = (format!("web{trial}"), format!("worker{trial}"));
        let rev0 = api.revision().await;
        let dep = api
            .deploy_batch(vec![
                svc(&web, 0.05, 32).scale(2).build(),
                svc(&worker, 0.05, 32).scale(3).build(),
            ])
            .await
            .ok();
        assert_eq!(
            rev_of(&dep),
            rev0 + 1,
            "trial {trial}: one revision for the batch: {dep}"
        );
        let dep_id = dep["id"].as_str().expect("deployment id").to_string();
        let t = Instant::now();
        // The client may leave now: nothing below sends another write.
        let ready = api.wait_ready(&dep_id, Duration::from_secs(30)).await;
        assert!(
            t.elapsed() < Duration::from_secs(30),
            "trial {trial}: {:?}",
            t.elapsed()
        );
        assert_eq!(ready["state"], json!("ready"), "{ready}");
        for (app, n) in [(&web, 2usize), (&worker, 3usize)] {
            let pods = api.pods(app).await;
            assert_eq!(pods.len(), n, "trial {trial}: pods of {app}: {pods:?}");
            let mut want: BTreeSet<(String, String)> = BTreeSet::new();
            for p in &pods {
                assert_eq!(p["status"], json!("ready"), "trial {trial}: {p}");
                assert_eq!(p["ready"], json!(true), "{p}");
                assert!(p["generation"].as_u64().is_some(), "{p}");
                assert!(
                    p["image"].as_str().is_some_and(|i| i.contains("@sha256:")),
                    "an image that is not pinned: {p}"
                );
                let machine = p["machine_id"].as_str().expect("machine_id").to_string();
                assert!(ids.contains(&machine), "{p}");
                want.insert((p["id"].as_str().unwrap().to_string(), machine));
            }
            // One running container per pod, on its machine, named by the pod's allocation.
            let running = f.c.world.running_of(&format!("{app}/"));
            assert_eq!(
                running.len(),
                n,
                "trial {trial}: containers of {app}: {running:?}"
            );
            let have: BTreeSet<(String, String)> = running
                .iter()
                .map(|c| {
                    let at = c
                        .spec
                        .labels
                        .get(nabedra_container_apps::types::labels::ALLOCATED_AT)
                        .cloned()
                        .unwrap_or_default();
                    let alloc = c.alloc().unwrap_or_default();
                    let slot = alloc.rsplit('/').next().unwrap_or("").to_string();
                    (format!("{app}:{slot}:{at}"), ids[c.machine].clone())
                })
                .collect();
            assert_eq!(
                have, want,
                "trial {trial}: the containers are not the pods of {app}"
            );
        }
        let s = api.cluster_status().await.ok();
        assert_eq!(s["pod_count"], json!((trial + 1) * 5), "trial {trial}: {s}");
    }
    f.shutdown().await;
}

// ═════════════════════════════ COR-037 ═════════════════════════════

/// COR-037: apps `a1` and `a2` at scale 3 on three controllers, `a1` with a container on each
/// machine. `apps.remove("a1")`: within 60 s no machine holds a container of `a1` (each was
/// stopped before it was removed), `GET /v2/apps/a1` is `not_found`, `a2`'s containers are the same
/// ones, exactly one `app.deleted` event names `a1`, and removing `a1` again succeeds with
/// `removed: false` and the revision unchanged. Negative control: before the removal `a1` has a
/// running container on each machine, so "no container" is not vacuous.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor037_remove_stops_and_removes_every_container_on_every_machine() {
    let f = three_controllers(7).await;
    let api = f.v2(0);
    let world = f.c.world.clone();
    api.deploy(svc("a1", 0.1, 64).scale(3)).await.ok();
    api.deploy(svc("a2", 0.1, 64).scale(3)).await.ok();
    mem::wait_app_ready(&api, "a1", 3).await;
    mem::wait_app_ready(&api, "a2", 3).await;
    let on: BTreeSet<usize> = world.running_of("a1/").iter().map(|c| c.machine).collect();
    assert_eq!(
        on,
        BTreeSet::from([0, 1, 2]),
        "a1 has a container on each machine"
    );
    let a2: BTreeSet<String> = world
        .running_of("a2/")
        .iter()
        .map(|c| c.id.clone())
        .collect();
    assert_eq!(a2.len(), 3);
    let cursor0 = mem::cursor(&api).await;

    let t = Instant::now();
    let first = api.remove_app("a1").await.ok();
    assert_eq!(first["removed"], json!(true), "{first}");
    wait_until(
        Duration::from_secs(60),
        "no container of a1 is left",
        || {
            let world = world.clone();
            async move {
                let left = world
                    .live_containers()
                    .into_iter()
                    .filter(|c| c.alloc().is_some_and(|a| a.starts_with("a1/")))
                    .count();
                (left == 0).then_some(())
            }
        },
    )
    .await;
    assert!(t.elapsed() < Duration::from_secs(60));
    // Every container of a1 was stopped before it was removed.
    let calls = world.calls();
    for c in world
        .containers()
        .iter()
        .filter(|c| c.alloc().is_some_and(|a| a.starts_with("a1/")))
    {
        let seq = |op: support::Op| {
            calls
                .iter()
                .filter(|k| {
                    k.op == op
                        && k.container.as_deref() == Some(c.spec.name.as_str())
                        && k.machine == c.machine
                })
                .map(|k| k.seq)
                .min()
        };
        let (stop, remove) = (seq(support::Op::Stop), seq(support::Op::Remove));
        assert!(
            matches!((stop, remove), (Some(s), Some(r)) if s < r),
            "container {} of a1: stop {stop:?}, remove {remove:?}",
            c.spec.name
        );
    }
    let gone = api.get_app("a1").await;
    gone.expect_error(404, "not_found");
    let a2_after: BTreeSet<String> = world
        .running_of("a2/")
        .iter()
        .map(|c| c.id.clone())
        .collect();
    assert_eq!(a2_after, a2, "the containers of a2 changed");
    let deleted: Vec<Value> = mem::events(&api, cursor0, &["app.deleted"])
        .await
        .into_iter()
        .filter(|e| mem::app_of(e) == Some("a1"))
        .collect();
    assert_eq!(deleted.len(), 1, "app.deleted events of a1: {deleted:?}");

    let rev = api.revision().await;
    let again = api.remove_app("a1").await;
    assert!(again.is_success(), "{}", again.summary());
    assert_eq!(again.json["removed"], json!(false), "{}", again.json);
    assert_eq!(api.revision().await, rev);
    f.shutdown().await;
}

// ═════════════════════════════ COR-062 ═════════════════════════════

/// COR-062: a pod that writes 600 numbered lines, alternating stdout and stderr, and one 16 KiB
/// line in the middle: read through the two controllers that do not run the pod, the lines come
/// back in the order written, from both streams, with no gap and no duplicate, each carrying the
/// pod id and the stream the runtime recorded, and the 16 KiB line whole (16384 bytes). The fake
/// Docker records the lines at once, so the 100 ms cadence and the 5 s latency are the live run's.
/// Negative control: the read through the hosting controller returns the same lines, and the
/// expected sequence has 601 distinct messages, so a gap or a duplicate changes the comparison.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor062_six_hundred_lines_and_a_16_kib_line_arrive_whole_in_order_through_any_endpoint() {
    let f = three_controllers(6).await;
    let api = f.v2(0);
    api.deploy(svc("lg", 0.05, 32)).await.ok();
    mem::wait_app_ready(&api, "lg", 1).await;
    let pods = api.pods("lg").await;
    assert_eq!(pods.len(), 1);
    let pod_id = pods[0]["id"].as_str().unwrap().to_string();
    let host = f
        .idx_of(pods[0]["machine_id"].as_str().unwrap())
        .expect("the host");
    let ctr =
        f.c.world
            .running_of("lg/")
            .into_iter()
            .next()
            .expect("a container");
    let base = nabedra_container_apps::types::now_ms() - 120_000;
    let big = format!("big:{}", "x".repeat(16 * 1024 - 4));
    assert_eq!(big.len(), 16 * 1024);
    let mut want: Vec<(String, String)> = Vec::new();
    for i in 0..601usize {
        let (stream, source) = if i % 2 == 0 {
            ("stdout", LogSource::Stdout)
        } else {
            ("stderr", LogSource::Stderr)
        };
        let message = if i == 300 {
            big.clone()
        } else {
            format!("line {i:04} {stream}")
        };
        f.c.world
            .append_log(&ctr.id, source, base + i as i64 * 100, &message);
        want.push((stream.to_string(), message));
    }
    // The fake adds one fixed line of its own when the container starts; the lines written here
    // follow it. Compare the tail of each read with what was written.
    for via in 0..3 {
        let r = f
            .v2(via)
            .raw_stream(
                "/v2/apps/lg/logs",
                &[("pod_id", pod_id.as_str())],
                5000,
                Duration::from_secs(20),
            )
            .await;
        assert_eq!(r.status, 200, "through node {via}: {}", r.summary());
        let lines = r.lines();
        assert!(
            lines.len() >= 601,
            "through node {via}: {} lines",
            lines.len()
        );
        let tail: Vec<(String, String)> = lines[lines.len() - 601..]
            .iter()
            .map(|l| {
                assert_eq!(l["pod_id"], json!(pod_id), "{l}");
                (
                    l["stream"].as_str().unwrap_or("").to_string(),
                    l["message"].as_str().unwrap_or("").to_string(),
                )
            })
            .collect();
        assert_eq!(tail.len(), want.len());
        for (k, (got, exp)) in tail.iter().zip(&want).enumerate() {
            assert_eq!(got.0, exp.0, "through node {via}: line {k}: stream");
            assert!(
                got.1 == exp.1,
                "through node {via}: line {k}: message of {} bytes differs from the {} bytes written",
                got.1.len(),
                exp.1.len()
            );
        }
        eprintln!(
            "COR-062 through node {via} (host is node {host}): {} lines",
            lines.len()
        );
    }
    f.shutdown().await;
}

// ═════════════════════════════ SEC-002 ═════════════════════════════

async fn join_digest(f: &Fleet, admin: &V2) -> Value {
    let joined = admin.events_after(0, &["machine.joined"]).await.len();
    let db_rows: Vec<(i64, i64)> = (0..3)
        .map(|i| gap::machine_rows(&f.c.nodes[i].cfg.state_db()))
        .collect();
    json!({
        "revision": admin.revision().await,
        "tokens": admin.token_ids().await,
        "machines": admin.machine_ids().await,
        "joined_events": joined,
        "rows_and_blocks": db_rows,
    })
}

/// One refused join: `bearer` is sent through node `via` for a fresh installation; the answer is
/// `401 unauthenticated`; machines, tokens, address blocks, revision and `machine.joined` events
/// are as before.
async fn refused(f: &Fleet, via: usize, bearer: &str, n: u8, what: &str) {
    let admin = f.v2((via + 1) % 3);
    let before = join_digest(f, &admin).await;
    let j = joiner(&f.c, n);
    let r = raw_join_bearer(&f.v2(via), Some(bearer), &j).await;
    r.expect_error(401, "unauthenticated");
    let after = join_digest(f, &admin).await;
    assert_eq!(before, after, "{what}: a refused join changed the cluster");
}

/// SEC-002: on three voters, for each of the two scopes (worker and controller invites) and for
/// three seeds (the endpoint the joiner talks to is node 0, 1 and 2 in turn: the leader and the
/// followers), a fresh `install_id` joining with an expired token, a revoked token, an exhausted
/// token (`max_uses` 1, used once), an unknown token id and a malformed token is answered
/// `401 unauthenticated` and nothing changes (revision, token list, machine list, address blocks,
/// `machine.joined` events). The join-retry exception is shown too: the installation that used the
/// last use retries with the same token and gets its identity back. Negative control: the first
/// use of the same single-use token succeeds (the token is valid until it is used up).
/// Not shown here: the refusal under a leader change, and over a lost reply (live).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec002_an_invalid_join_token_is_unauthenticated_and_changes_nothing() {
    let f = three_controllers(5).await;
    let admin = f.v2(0);
    let mut n = 1u8;
    let mut next = || {
        n += 1;
        n
    };
    for seed in 0..3usize {
        let via = seed;
        for role in [Role::Worker, Role::Controller] {
            let r = role.invite();
            let what = |case: &str| format!("seed {seed}, {r} token, {case}");

            // Expired.
            let t = admin.invite(r, None, Some(1_000), Some(1)).await;
            tokio::time::sleep(Duration::from_millis(1_800)).await;
            refused(&f, via, &inner_bearer(&t.value), next(), &what("expired")).await;

            // Revoked.
            let t = admin.invite(r, None, Some(600_000), Some(1)).await;
            let del = admin.delete(&format!("/v2/tokens/{}", t.id)).await;
            assert!(del.is_success(), "{}", del.summary());
            refused(&f, via, &inner_bearer(&t.value), next(), &what("revoked")).await;

            // Exhausted: the first installation uses the one use (the control), a second is refused,
            // and the first one's retry still gets its identity.
            let t = admin.invite(r, None, Some(600_000), Some(1)).await;
            let first = joiner(&f.c, next());
            let used = raw_join(&f.v2(via), &t.value, &first).await;
            assert_eq!(
                used.status,
                200,
                "{}: the valid token is refused: {}",
                what("exhausted"),
                used.summary()
            );
            refused(&f, via, &inner_bearer(&t.value), next(), &what("exhausted")).await;
            let retry = raw_join(&f.v2(via), &t.value, &first).await;
            assert_eq!(
                retry.status,
                200,
                "{}: the retry rule: {}",
                what("exhausted"),
                retry.summary()
            );
            assert_eq!(
                retry.json["machine"], used.json["machine"],
                "the retry returns the same identity"
            );

            // Unknown id: a well-formed bearer with an id nobody was given.
            let t = admin.invite(r, None, Some(600_000), Some(1)).await;
            let inner = inner_bearer(&t.value);
            let secret = inner.splitn(4, '_').nth(3).expect("secret").to_string();
            let unknown = format!("nca_tok_{}_{secret}", "0".repeat(12));
            refused(&f, via, &unknown, next(), &what("unknown id")).await;

            // Malformed.
            for bad in ["garbage", "nca_tok_", "nca_tok_zz_zz", "ncaj_notatoken"] {
                refused(&f, via, bad, next(), &what(&format!("malformed {bad:?}"))).await;
            }
        }
    }
    f.shutdown().await;
}

// ═════════════════════════════ SEC-005 ═════════════════════════════

/// SEC-005: workers receive no cluster signing or decryption authority. On three controllers and
/// two workers, the cluster's real CA key, worker CA key and data key (read from a controller's
/// own `local.db`) are the sentinels: the scan of everything under each worker's directory, before
/// and after a restart, finds none of them; the answer to a worker's `POST /v2/join` (and to its
/// retry after a "lost" reply) holds none and carries no `control_plane` block; a retry of the
/// same installation with a controller token does not make it a controller. Negative control: the
/// same scan of a controller's directory finds all three kinds, so the scan can see them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec005_a_worker_never_holds_the_cluster_signing_or_decryption_keys() {
    // Three controllers (nodes 0-2) and two workers (nodes 3 and 4).
    let mut f = gap::fleet(6, 5).await;
    gap::join(&mut f, 1, Role::Controller, false, None).await;
    gap::join(&mut f, 2, Role::Controller, false, None).await;
    f.c.wait_voters(3).await;
    gap::join(&mut f, 3, Role::Worker, false, None).await;
    gap::join(&mut f, 4, Role::Worker, false, None).await;
    let extra = 4usize;

    let local = &f.c.nodes[0].node.as_ref().expect("controller up").local;
    let mut needles: Vec<(String, Vec<u8>)> = Vec::new();
    for (label, key) in [
        ("cluster CA key", keys::CA_KEY),
        ("worker CA key", keys::WORKER_CA_KEY),
        ("data key", keys::DATA_KEY),
    ] {
        let raw = local
            .get(key)
            .ok()
            .flatten()
            .unwrap_or_else(|| panic!("a controller holds the {label}"));
        needles.extend(gap::needles_of(label, &raw));
    }
    assert!(needles.len() >= 6, "{} needles", needles.len());

    // Control: a controller's directory holds all three kinds.
    let control = scan_tree(&f.c.nodes[1].dir, &needles);
    for kind in ["cluster CA key", "worker CA key", "data key"] {
        assert!(
            control.iter().any(|h| h.contains(kind)),
            "the scan of a controller does not find the {kind}: {control:?}"
        );
    }

    let workers = [3usize, extra];
    for w in workers {
        let hits = scan_tree(&f.c.nodes[w].dir, &needles);
        assert!(
            hits.is_empty(),
            "worker node {w} holds cluster authority: {hits:?}"
        );
    }

    // The join answers: a worker token, a lost reply and its retry, then a controller token.
    let admin = f.v2(0);
    let wtoken = admin.invite("worker", None, Some(600_000), Some(2)).await;
    let ctoken = admin
        .invite("controller", None, Some(600_000), Some(2))
        .await;
    let j = joiner(&f.c, 40);
    let answers = [
        raw_join(&f.v2(1), &wtoken.value, &j).await,
        raw_join(&f.v2(2), &wtoken.value, &j).await,
    ];
    for (k, a) in answers.iter().enumerate() {
        assert_eq!(a.status, 200, "answer {k}: {}", a.summary());
        assert!(
            a.json.get("control_plane").is_none(),
            "answer {k} carries a control plane block"
        );
        let bytes = support::v2_auth::answer_bytes(a);
        let found = support::v2_auth::find_needles(&bytes, &needles);
        assert!(
            found.is_empty(),
            "answer {k} holds cluster authority: {found:?}"
        );
    }
    assert_eq!(
        answers[0].json["machine"], answers[1].json["machine"],
        "a retry keeps the identity"
    );
    let id = answers[0].json["machine"]
        .as_str()
        .expect("machine id")
        .to_string();
    let swapped = raw_join(&f.v2(0), &ctoken.value, &j).await;
    if swapped.is_success() {
        assert!(
            swapped.json.get("control_plane").is_none(),
            "a retry with a controller token gave the worker control-plane keys"
        );
    }
    let m = admin.get(&format!("/v2/machines/{id}")).await.ok();
    assert_eq!(
        m["role"],
        json!("worker"),
        "the retry changed the role: {m}"
    );

    // After a restart the worker still holds none.
    for w in workers {
        f.bounce(w).await;
        let hits = scan_tree(&f.c.nodes[w].dir, &needles);
        assert!(hits.is_empty(), "worker node {w} after a restart: {hits:?}");
    }
    f.shutdown().await;
}
