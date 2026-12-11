//! Membership and lifecycle through `/v2` and the local socket, on in-process clusters
//! (docs/api/v2.md §11.4, §11.13 `leave`, §12.2 `app.*` and `machine.*`, §16; plan
//! `cluster/machines.md`): machine leave of a voter, of the leader, of a worker, refusals that
//! protect quorum and local data, the lifecycle events of `apps.stop` and `apps.start`, joins with
//! a token that is not valid for the cluster, machine events after an outage, and crash-loop
//! accounting. Rubric records are named in each test's doc comment; `[B]` marks a record
//! `docs/testing/BETA-BLOCKERS.md` lists as a launch blocker.
//!
//! Helpers: `support/v2_membership.rs` (this file's own) on top of `support/v2_machines.rs`
//! (`Fleet`, lanes). Test ids (address ranges) 160-167 are the lanes, 168 and 169 the second
//! cluster of the foreign-token test. At most four clusters run at once.
//!
//! The fake runtime gained `FakeWorld::set_stop_delay` (test side only): `stop` of a matching
//! container takes that long, as when a process traps or ignores SIGTERM.
//!
//! Each test ends with its negative control or says where it is. Run:
//! `cg test --locked --features integration-faults,legacy-v1 --test v2_membership`.

#[path = "support/v2_machines.rs"]
mod mach;
#[path = "support/v2_membership.rs"]
mod mem;
mod support;

use mach::svc;
use mem::*;
use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::api::ForwardRequest;
use nabedra_container_apps::cluster::keys;
use nabedra_container_apps::swim::Liveness;
use nabedra_container_apps::types::{Command, OperationalState, ReserveRequest};
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::fakes::Op;
use support::v2::*;
use support::wait_until;

fn message(r: &Resp) -> String {
    r.json["error"]["message"]
        .as_str()
        .unwrap_or("")
        .to_ascii_lowercase()
}

/// The pods of `app` as `(machine id, status)`.
async fn placed(api: &V2, app: &str) -> Vec<(Option<String>, String)> {
    api.pods(app)
        .await
        .iter()
        .map(|p| {
            (
                p["machine_id"].as_str().map(str::to_string),
                p["status"].as_str().unwrap_or("").to_string(),
            )
        })
        .collect()
}

// ═════════════════════════════ leave ═════════════════════════════

/// What a voter's leave looked like from a machine that stays.
struct Left {
    stats: WriteStats,
    timeline: Vec<Sample>,
    old: String,
    /// When the leave was sent.
    asked_at: Instant,
}

/// After machine `v` asked to leave: it is gone from the list, `app` keeps `desired` ready pods
/// none of them on `v`, its containers are gone, `machine.left` was committed once (and for no
/// other machine), every machine that stays is listed and active, and the controllers that stay
/// serve a write read back through another one.
async fn assert_left_cleanly(
    f: &mach::Fleet,
    via: usize,
    v: usize,
    app: &str,
    desired: u64,
    cursor: u64,
) {
    let api = f.v2(via);
    let vid = f.id(v);
    wait_machine_gone(&api, &vid).await;
    wait_app_ready(&api, app, desired).await;
    let pods = placed(&api, app).await;
    assert_eq!(pods.len() as u64, desired, "pods of {app}: {pods:?}");
    assert!(
        pods.iter()
            .all(|(m, s)| m.as_deref() != Some(vid.as_str()) && s == "ready"),
        "a pod of {app} is still on the machine that left, or not ready: {pods:?}"
    );
    wait_until(
        WAIT,
        "the left machine's containers are removed",
        || async { f.c.world.running_on(v).is_empty().then_some(()) },
    )
    .await;
    // `machine.left` once, for that machine and no other.
    let es = events_after_quiet(&api, cursor, &["machine.*"], Duration::from_secs(2)).await;
    let left: Vec<&Value> = es
        .iter()
        .filter(|e| e["type"] == json!("machine.left"))
        .collect();
    assert_eq!(left.len(), 1, "machine.left events: {left:#?}");
    assert_eq!(machine_of(left[0]), Some(vid.as_str()));
    assert_eq!(left[0]["data"], json!({"machine_id": vid}));
    // Negative control: the machines that stay are all listed, active, and left nothing behind.
    let ms = api.list_all("/v2/machines", &[]).await;
    assert_eq!(
        ms.len(),
        f.enrolled().len() - 1,
        "machines listed: {:?}",
        ms.iter()
            .map(|m| (&m["id"], &m["status"]))
            .collect::<Vec<_>>()
    );
    for m in &ms {
        assert_ne!(m["id"], json!(vid));
        assert_eq!(
            m["status"],
            json!("active"),
            "machine {} after the leave",
            m["id"]
        );
    }
    // The controllers that stay keep serving reads and writes.
    let survivors: Vec<usize> = (0..f.controllers).filter(|i| *i != v).collect();
    for (k, i) in survivors.iter().enumerate() {
        let name = format!("after-leave-{i}");
        let r = f
            .v2(*i)
            .put(&format!("/v2/secrets/{name}"), json!({"value": "x"}))
            .await;
        assert_eq!(r.status, 200, "write through node {i}: {}", r.summary());
        let other = survivors[(k + 1) % survivors.len()];
        wait_until(WAIT, &format!("node {other} reads {name}"), || {
            let api = f.v2(other);
            let name = name.clone();
            async move {
                let r = api.get(&format!("/v2/secrets/{name}")).await;
                (r.status == 200 && r.json["version"] == json!(1)).then_some(())
            }
        })
        .await;
    }
}

/// A voter (the leader when `leader_leaves`) leaves. Four controllers (three voters and a
/// standby) and a worker; five pods of `web` spread over all five machines.
async fn a_voter_leaves(lane_no: usize, leader_leaves: bool) -> Left {
    let f = fleet(lane_no, 4, 1, None).await;
    wait_learners(&f, 0, 1).await;
    let l = leader_idx(&f, 0).await;
    let voters = voter_idxs(&f, l).await;
    assert_eq!(voters.len(), 3, "voters: {voters:?}");
    let v = if leader_leaves {
        l
    } else {
        *voters.iter().find(|i| **i != l).unwrap()
    };
    let via = *voters.iter().find(|i| **i != v).unwrap();
    let api = f.v2(via);
    let standby = api
        .list_all("/v2/machines", &[])
        .await
        .iter()
        .find(|m| m["raft_role"] == json!("learner"))
        .and_then(|m| m["id"].as_str().map(str::to_string))
        .expect("a standby controller");

    api.deploy(svc("web", 0.1, 64).scale(5)).await.ok();
    wait_app_ready(&api, "web", 5).await;
    let vid = f.id(v);
    let on_v = placed(&api, "web")
        .await
        .iter()
        .filter(|(m, _)| m.as_deref() == Some(vid.as_str()))
        .count();
    assert!(
        on_v >= 1,
        "precondition: the leaving machine holds a ready pod"
    );
    let c0 = cursor(&api).await;

    let writer = Writer::start(api.clone(), "gap", Duration::from_millis(25));
    let timeline = Timeline::start(api.clone(), Duration::from_millis(25));
    tokio::time::sleep(Duration::from_millis(400)).await;

    let asked_at = Instant::now();
    let r = leave(&f, v).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    assert_eq!(r.json, json!({"machine_id": vid, "state": "leaving"}));

    assert_left_cleanly(&f, via, v, "web", 5, c0).await;
    // The standby took the seat: three voters, none of them the machine that left.
    wait_until(
        WAIT,
        "three voters again, the standby among them",
        || async {
            let (_, voters) = status_of(&api).await?;
            (voters.len() == 3 && !voters.contains(&vid) && voters.contains(&standby)).then_some(())
        },
    )
    .await;
    tokio::time::sleep(Duration::from_millis(400)).await;
    let stats = writer.finish().await;
    let timeline = timeline.finish().await;
    f.shutdown().await;
    Left {
        stats,
        timeline,
        old: vid,
        asked_at,
    }
}

/// COO-014 [B: COR-018, EDGE-006], COO-001, COR-105 (`machine.left`): a voting controller that is
/// not the leader leaves through its own socket: the answer is `200 leaving` at once; it is drained,
/// removed from the machine list, replaced by the standby (three voters again); `machine.left` is
/// emitted once; the other machines keep serving reads and writes and `web` keeps five ready pods.
/// Control: the machines that stay are all listed and active and no other `machine.left` exists.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_follower_voter_leaves_and_the_standby_takes_its_seat() {
    let left = a_voter_leaves(0, false).await;
    // Writes through a machine that stays never failed for long.
    assert!(
        left.stats.longest_failure_window < Duration::from_secs(5),
        "follower leave: longest failed-write window {:?}",
        left.stats.longest_failure_window
    );
    eprintln!(
        "follower leave {}: {} writes, {} failed, max gap {:?}, longest failure window {:?}",
        left.old,
        left.stats.writes.len(),
        left.stats.failed,
        left.stats.max_gap,
        left.stats.longest_failure_window
    );
}

/// COO-014, COO-016, COR-018 [B], EDGE-006 [B], COR-105: the leader leaves. Leadership is handed
/// over first: a survivor sees another leader before the machine disappears from the voters, and
/// writes through a surviving controller never fail for longer than an election would cause; then
/// as for a follower. The measured longest gap between two accepted writes is printed.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_leader_leaves_after_handing_leadership_over() {
    let left = a_voter_leaves(1, true).await;
    let s = &left.stats;
    eprintln!(
        "LEADER LEAVE {}: {} writes, {} failed, MAX WRITE GAP {:?}, longest failure window {:?}",
        left.old,
        s.writes.len(),
        s.failed,
        s.max_gap,
        s.longest_failure_window
    );
    for line in s.failures() {
        eprintln!("LEADER LEAVE failed write: {line}");
    }
    // A new leader was seen before the old one left the voters, and the leader the survivors
    // report when it left is not the one that left.
    let tl = &left.timeline;
    let since = |i: usize| tl[i].at.saturating_duration_since(left.asked_at);
    eprintln!(
        "LEADER LEAVE: another leader seen {:?} after the request, the old one out of the voters {:?} after it",
        tl.iter()
            .position(|x| x.leader.as_ref().is_some_and(|l| *l != left.old))
            .map(since),
        tl.iter()
            .position(|x| !x.voters.is_empty() && !x.voters.contains(&left.old))
            .map(since)
    );
    let removed = tl
        .iter()
        .position(|x| !x.voters.is_empty() && !x.voters.contains(&left.old))
        .expect("the timeline saw the old leader leave the voters");
    let new_leader = tl
        .iter()
        .position(|x| x.leader.as_ref().is_some_and(|l| *l != left.old))
        .expect("the timeline saw another leader");
    assert!(
        new_leader <= removed,
        "the old leader left the voters (sample {removed}) before another leader was seen \
         (sample {new_leader}): leadership was not handed over first"
    );
    assert!(
        tl[removed].leader.as_ref().is_some_and(|l| *l != left.old),
        "when the old leader left the voters the leader was {:?}",
        tl[removed].leader
    );
    // The longest stretch the survivors named no leader at all.
    let mut leaderless = Duration::ZERO;
    let mut since: Option<Instant> = None;
    for x in tl {
        match (&x.leader, since) {
            (None, None) => since = Some(x.at),
            (Some(_), Some(s0)) => {
                leaderless = leaderless.max(x.at.duration_since(s0));
                since = None;
            }
            _ => {}
        }
    }
    eprintln!("LEADER LEAVE: longest leaderless stretch seen by a survivor {leaderless:?}");
    // An election takes at most 600 ms here (election_timeout_max) plus a heartbeat and the
    // forward back to the new leader: two seconds is generous; a leader removed without a
    // hand-over would add the failure detection on top.
    assert!(
        s.longest_failure_window < Duration::from_millis(2500),
        "a write kept failing for {:?} while the leader left",
        s.longest_failure_window
    );
    assert!(
        s.max_gap < Duration::from_millis(3000),
        "no write was accepted for {:?} while the leader left",
        s.max_gap
    );
}

/// COO-016, EDGE-303 (the quorum guard), COR-018: with three voters and one down, a leave of
/// one of the two others is refused (`409`, the message says the cluster would lose its quorum)
/// and changes nothing: it stays `active` and a voter, no `machine.left`, writes still work. Once
/// the third voter is back the same leave succeeds. Control: the second half.
///
/// The guard is the leader's (v2.md §11.13, decision 36): the voters left must answer the
/// leader's Raft heartbeats, acknowledging one sent after the check began (at most one minimum
/// election timeout). It reads neither the gossip (SWIM) liveness of the voter that is down nor
/// the committed reachability of its machine; this test waits for the committed `unreachable`
/// only so that the refusal is asked of a settled cluster.
/// `the_leave_guard_*` below ask within about 300 ms of the kill instead.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_leave_that_would_break_quorum_is_refused_until_the_third_voter_is_back() {
    let mut f = fleet(2, 3, 0, None).await;
    let l = leader_idx(&f, 0).await;
    let others: Vec<usize> = (0..3).filter(|i| *i != l).collect();
    let (v, d) = (others[0], others[1]);
    let d_id = f.c.nodes[d].id();
    let (lid, vid) = (f.id(l), f.id(v));
    f.c.kill(d).await;
    // Wait until the cluster has settled on the loss of the third voter (committed
    // reachability); the leave check itself is the leader's heartbeat acknowledgement.
    let api = f.v2(l);
    mach::wait_machine(
        &api,
        &f.id(d),
        "the third voter is committed unreachable",
        60,
        |m| m["status"] == json!("unreachable"),
    )
    .await;
    let c0 = cursor(&api).await;

    let r = leave(&f, v).await;
    r.expect_error(409, "conflict");
    let msg = message(&r);
    assert!(
        msg.contains("quorum"),
        "the refusal does not say why: {msg}"
    );
    // Nothing changed.
    let m = api.get(&format!("/v2/machines/{vid}")).await.ok();
    assert_eq!(m["status"], json!("active"), "{m}");
    assert_eq!(m["raft_role"].is_null(), false, "{m}");
    assert_eq!(voter_idxs(&f, l).await.len(), 3);
    let es = events_after_quiet(
        &api,
        c0,
        &["machine.left", "machine.drained"],
        Duration::from_secs(2),
    )
    .await;
    assert!(es.is_empty(), "events after a refused leave: {es:#?}");
    let w = api
        .put("/v2/secrets/during-refusal", json!({"value": "x"}))
        .await;
    assert_eq!(
        w.status,
        200,
        "the cluster still has its quorum: {}",
        w.summary()
    );
    assert_eq!(
        f.v2(v).get(&format!("/v2/machines/{lid}")).await.status,
        200
    );

    // The third voter comes back: the same leave is accepted.
    f.c.start(d).await;
    f.wait_local(d).await;
    wait_until(
        WAIT,
        "the third voter is alive again for the leaving one",
        || async {
            (f.c.nodes[v].cluster().swim.liveness(d_id) == Some(Liveness::Alive)).then_some(())
        },
    )
    .await;
    let r = wait_until(
        WAIT,
        "the leave is accepted once the third voter is back",
        || async {
            let r = leave(&f, v).await;
            (r.status == 200).then_some(r)
        },
    )
    .await;
    assert_eq!(r.json["state"], json!("leaving"));
    wait_machine_gone(&api, &vid).await;
    wait_until(WAIT, "two voters remain", || async {
        let (_, voters) = status_of(&api).await?;
        (voters.len() == 2 && !voters.contains(&vid)).then_some(())
    })
    .await;
    let w = api
        .put("/v2/secrets/after-leave", json!({"value": "x"}))
        .await;
    assert_eq!(w.status, 200, "{}", w.summary());
    let es = events_after_quiet(&api, c0, &["machine.left"], Duration::from_secs(1)).await;
    assert_eq!(es.len(), 1, "{es:#?}");
    f.shutdown().await;
}

/// EDGE-005 [B]: the only voter cannot leave: `409`, the message says why, it stays `active`, no
/// `machine.left`, and the cluster takes a write right after.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_only_voter_cannot_leave() {
    let f = fleet(6, 1, 0, None).await;
    let api = f.v2(0);
    let c0 = cursor(&api).await;
    let id = f.id(0);
    let r = leave(&f, 0).await;
    r.expect_error(409, "conflict");
    let msg = message(&r);
    assert!(msg.contains("only voter"), "{msg}");
    let m = api.get(&format!("/v2/machines/{id}")).await.ok();
    assert_eq!(m["status"], json!("active"));
    let es = events_after_quiet(&api, c0, &["machine.*"], Duration::from_secs(2)).await;
    assert!(es.is_empty(), "{es:#?}");
    assert_eq!(
        api.put("/v2/secrets/after", json!({"value": "x"}))
            .await
            .status,
        200
    );
    f.shutdown().await;
}

/// EDGE-302 [B] (leave half), COR-018: a machine that stores a local persistent volume cannot
/// leave, as it cannot be drained: `409` within 10 s, the machine stays `active`, its container ids
/// are the same three seconds later, the pod is still ready, no `machine.left`. The message names
/// the app and the volume (EDGE-302: "names the app and the volume").
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_machine_holding_a_local_persistent_volume_cannot_leave() {
    let f = fleet(3, 3, 0, None).await;
    let api = f.v2(0);
    api.deploy(svc("pg", 0.1, 64).volume("/data", "pgdata", "persistent", Some(1 << 30)))
        .await
        .ok();
    wait_app_ready(&api, "pg", 1).await;
    let (machine, _) = placed(&api, "pg").await.remove(0);
    let machine = machine.expect("the pod is placed");
    let m = f.idx_of(&machine).expect("a node");
    let before: Vec<String> =
        f.c.world
            .running_on(m)
            .iter()
            .map(|c| c.id.clone())
            .collect();
    assert!(!before.is_empty());
    let c0 = cursor(&api).await;
    // Control: the drain is refused for the same reason.
    let d = api.drain(&machine, None).await;
    d.expect_error(409, "conflict");

    let t0 = Instant::now();
    let r = leave(&f, m).await;
    let took = t0.elapsed();
    assert_eq!(
        r.status,
        409,
        "a leave of the machine that stores the volume: {}",
        r.summary()
    );
    r.expect_error(409, "conflict");
    assert!(took < Duration::from_secs(10), "the refusal took {took:?}");
    tokio::time::sleep(Duration::from_secs(3)).await;
    let now = api.get(&format!("/v2/machines/{machine}")).await.ok();
    assert_eq!(now["status"], json!("active"), "{now}");
    let after: Vec<String> =
        f.c.world
            .running_on(m)
            .iter()
            .map(|c| c.id.clone())
            .collect();
    assert_eq!(before, after, "containers changed after a refused leave");
    wait_app_ready(&api, "pg", 1).await;
    let es = events_after_quiet(
        &api,
        c0,
        &["machine.left", "machine.drained"],
        Duration::from_secs(1),
    )
    .await;
    assert!(es.is_empty(), "{es:#?}");
    let msg = message(&r);
    assert!(
        msg.contains("pg") && msg.contains("pgdata"),
        "the refusal does not name the app and the volume: {msg}"
    );
    f.shutdown().await;
}

/// IDM-003 [B: COR-018], COR-105: a second leave of a machine that is already leaving is answered
/// the same way and commits nothing: one `machine.left`, an unchanged voter set (the machine is a
/// standby), no second replacement. After the removal `DELETE /v2/machines/{id}` answers
/// `removed: false` and `GET` is `404`; a leave sent to the daemon that is gone either meets
/// no listener or an answer that is not a server error and changes nothing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_second_leave_is_answered_the_same_and_changes_nothing() {
    let f = fleet(4, 4, 1, None).await;
    wait_learners(&f, 0, 1).await;
    let l = leader_idx(&f, 0).await;
    let api = f.v2(l);
    let ms = api.list_all("/v2/machines", &[]).await;
    let sid = ms
        .iter()
        .find(|m| m["raft_role"] == json!("learner"))
        .and_then(|m| m["id"].as_str().map(str::to_string))
        .expect("a standby");
    let s = f.idx_of(&sid).unwrap();
    // Its pods take three seconds to stop, so the machine is `leaving` for a while.
    f.c.world.set_stop_delay("web/", Duration::from_secs(3));
    api.deploy(svc("web", 0.1, 64).scale(5)).await.ok();
    wait_app_ready(&api, "web", 5).await;
    assert!(
        placed(&api, "web")
            .await
            .iter()
            .any(|(m, _)| m.as_deref() == Some(sid.as_str())),
        "precondition: the standby holds a pod"
    );
    let voters = voter_idxs(&f, l).await;
    let c0 = cursor(&api).await;

    let first = leave(&f, s).await;
    assert_eq!(first.status, 200, "{}", first.summary());
    let again = leave(&f, s).await;
    assert_eq!(again.status, 200, "a repeated leave: {}", again.summary());
    assert_eq!(again.json, first.json);
    let m = api.get(&format!("/v2/machines/{sid}")).await;
    if m.status == 200 {
        assert_ne!(m.json["status"], json!("active"), "{}", m.json);
    }

    wait_machine_gone(&api, &sid).await;
    assert_eq!(
        voter_idxs(&f, l).await,
        voters,
        "the voter set changed for a standby's leave"
    );
    wait_app_ready(&api, "web", 5).await;
    let es = events_after_quiet(&api, c0, &["machine.*"], Duration::from_secs(2)).await;
    assert_eq!(
        machine_events(&es, "machine.left", &sid).len(),
        1,
        "machine.left events: {es:#?}"
    );
    assert_eq!(
        es.iter()
            .filter(|e| e["type"] == json!("machine.left"))
            .count(),
        1
    );
    assert!(
        machine_events(&es, "machine.drained", &sid).len() <= 1,
        "{es:#?}"
    );

    // After the removal.
    let del = api.remove_machine(&sid, false).await;
    assert_eq!(del.ok(), json!({"removed": false}));
    assert_eq!(api.get(&format!("/v2/machines/{sid}")).await.status, 404);
    let path = f.c.nodes[s].cfg.socket_path.clone();
    if tokio::net::UnixStream::connect(&path).await.is_ok() {
        let late =
            tokio::spawn(async move { V2::local(path).post("/v2/local/leave", json!({})).await });
        if let Ok(r) = late.await {
            assert!(r.status < 500, "a leave after the removal: {}", r.summary());
        }
    }
    let es = events_after_quiet(&api, c0, &["machine.left"], Duration::from_secs(1)).await;
    assert_eq!(
        es.len(),
        1,
        "a late leave committed another machine.left: {es:#?}"
    );
    f.shutdown().await;
}

/// COR-018 [B], decision 36, COR-105, COR-016 [B] (end state): a worker leaves by itself through its
/// own socket: it forwards the one command that sets itself leaving, is drained and removed,
/// `machine.left` is emitted once, `web` keeps its pods ready on the other machines, and the voters
/// are unchanged.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_worker_leaves_by_itself() {
    let f = fleet(5, 3, 1, None).await;
    let w = 3;
    let api = f.v2(0);
    let voters = voter_idxs(&f, 0).await;
    let wid = f.id(w);
    // A freshly joined worker takes a pod only once it reads active, has been heard from and has
    // room: deploy after that, and say how long the placement on it took.
    let eligible_in = wait_can_take_a_pod(&f, w).await;
    api.deploy(svc("web", 0.1, 64).scale(4)).await.ok();
    let placed_in = wait_pod_placed_on(&api, "web", &wid, 60).await;
    eprintln!(
        "worker leave: eligible {eligible_in:?} after its join, a pod placed on it {placed_in:?} after the deploy"
    );
    wait_app_ready(&api, "web", 4).await;
    assert!(
        placed(&api, "web")
            .await
            .iter()
            .any(|(m, _)| m.as_deref() == Some(wid.as_str())),
        "precondition: the worker holds a ready pod"
    );
    let c0 = cursor(&api).await;
    let r = leave(&f, w).await;
    assert_eq!(r.status, 200, "a worker's leave: {}", r.summary());
    assert_eq!(r.json, json!({"machine_id": wid, "state": "leaving"}));
    assert_left_cleanly(&f, 0, w, "web", 4, c0).await;
    assert_eq!(
        voter_idxs(&f, 0).await,
        voters,
        "a worker's leave changed the voters"
    );
    f.shutdown().await;
}

/// IDM-003 (reworded), COR-018 [B], COR-105, decision 36, v2.md 11.4 and 11.13: after a machine
/// left, its own daemon says so (`GET /v2/local/status`: not initialised, `left` with the old
/// machine and cluster ids and the time, and a message with the way back), a second and a third
/// leave on its socket answer `left` and commit nothing (one `machine.left` in all), it serves
/// no cluster route, `DELETE /v2/machines/{id}` of the gone machine answers `removed: false`,
/// and `GET` of it is `404`. A join token then enrols the same host again: it gets a NEW machine
/// id (the old one never comes back), is `active`, says it is initialised without a `left`
/// record, and the scheduler places pods on it again.
///
/// Negative control: the machine that stays are all `active` and no other `machine.left` exists;
/// the old id is never listed again after the join.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_machine_that_left_says_so_answers_a_second_leave_and_joins_again_with_a_new_id() {
    let mut f = fleet(2, 4, 0, None).await;
    wait_learners(&f, 0, 1).await;
    let l = leader_idx(&f, 0).await;
    let api = f.v2(l);
    let cluster_id = api.cluster_status().await.ok()["id"].clone();
    let sid = api
        .list_all("/v2/machines", &[])
        .await
        .iter()
        .find(|m| m["raft_role"] == json!("learner"))
        .and_then(|m| m["id"].as_str().map(str::to_string))
        .expect("a standby controller");
    let s = f.idx_of(&sid).unwrap();
    // A freshly joined machine takes a pod only once it reads active, has been heard from and has
    // room: deploy after that, and say how long the placement on it took.
    let eligible_in = wait_can_take_a_pod(&f, s).await;
    api.deploy(svc("web", 0.1, 64).scale(6)).await.ok();
    let placed_in = wait_pod_placed_on(&api, "web", &sid, 60).await;
    eprintln!(
        "machine that left: eligible {eligible_in:?} after its join, a pod placed on it {placed_in:?} after the deploy"
    );
    wait_app_ready(&api, "web", 6).await;
    assert!(
        placed(&api, "web")
            .await
            .iter()
            .any(|(m, _)| m.as_deref() == Some(sid.as_str())),
        "precondition: the standby holds a pod"
    );
    let c0 = cursor(&api).await;

    let first = leave(&f, s).await;
    assert_eq!(first.status, 200, "{}", first.summary());
    wait_machine_gone(&api, &sid).await;
    wait_app_ready(&api, "web", 6).await;
    restart_after_leave(&mut f, s).await;

    // It says it left.
    let local = V2::node_local(&f.c, s);
    let st = local.get("/v2/local/status").await;
    assert_eq!(st.status, 200, "{}", st.summary());
    assert_eq!(st.json["initialised"], json!(false), "{}", st.json);
    assert_eq!(st.json["left"]["machine"], json!(sid), "{}", st.json);
    assert_eq!(st.json["left"]["cluster_id"], cluster_id, "{}", st.json);
    assert!(
        st.json["left"]["left_at"]
            .as_i64()
            .is_some_and(|t| t > 1_700_000_000_000),
        "left_at is not a time in ms: {}",
        st.json
    );
    let said = st.json["message"].as_str().unwrap_or("").to_lowercase();
    assert!(
        said.contains("left") && said.contains("nca join"),
        "the status message does not say the machine left and how to join again: {}",
        st.json
    );

    // A second and a third leave answer the same, once and for all, and commit nothing.
    for round in 1..=2 {
        let again = local.post("/v2/local/leave", json!({})).await;
        assert_eq!(
            again.status,
            200,
            "leave #{}: {}",
            round + 1,
            again.summary()
        );
        assert_eq!(again.json["state"], json!("left"), "{}", again.json);
        assert_eq!(again.json["machine_id"], json!(sid), "{}", again.json);
    }
    let es = events_after_quiet(&api, c0, &["machine.*"], Duration::from_secs(2)).await;
    assert_eq!(
        machine_events(&es, "machine.left", &sid).len(),
        1,
        "machine.left events: {es:#?}"
    );
    assert_eq!(
        es.iter()
            .filter(|e| e["type"] == json!("machine.left"))
            .count(),
        1,
        "{es:#?}"
    );
    // The cluster's side: removing the gone machine again is `removed: false`, `GET` is 404.
    for force in [false, true] {
        let del = api.remove_machine(&sid, force).await;
        assert_eq!(del.ok(), json!({"removed": false}), "force={force}");
    }
    assert_eq!(api.get(&format!("/v2/machines/{sid}")).await.status, 404);
    // Its socket serves no cluster route any more.
    let apps = local.get("/v2/apps").await;
    assert_ne!(
        apps.status,
        200,
        "a machine that left lists apps: {}",
        apps.summary()
    );
    for m in api.list_all("/v2/machines", &[]).await {
        assert_eq!(
            m["status"],
            json!("active"),
            "machine {} after the leave",
            m["id"]
        );
    }

    // The same host joins again: a new machine id, active, and pods are placed on it.
    let token = api.invite_machine("worker", None, 1).await;
    let new = f
        .try_join_token(s, &token.value, ReserveRequest::default())
        .await
        .expect("a machine that left joins again with a new token");
    let joined_at = Instant::now();
    let nid = new.to_string();
    assert_ne!(nid, sid, "the machine that left got its old id back");
    f.bounce(s).await;
    mach::wait_machine(
        &api,
        &nid,
        "the machine that joined again is active",
        60,
        |m| m["status"] == json!("active"),
    )
    .await;
    let st = V2::node_local(&f.c, s).get("/v2/local/status").await;
    assert_eq!(st.json["initialised"], json!(true), "{}", st.json);
    assert_eq!(st.json["machine"], json!(nid), "{}", st.json);
    assert!(
        st.json.get("left").is_none(),
        "a joined machine still says it left: {}",
        st.json
    );
    assert!(
        !listed(&api).await.contains(&sid),
        "the old machine id is listed again after the join"
    );
    // The machine is eligible: a pod is placed on it at once (COR-010: "once the command returns
    // the machine is eligible"). Its daemon was restarted a moment ago, and the failure detection
    // may suspect it for a moment (a suspected machine's pods are placed again elsewhere,
    // decision 56), so the check is that the scheduler places a pod that stays on it: the app
    // grows by one pod until one of them runs on it, within 60 s of the join.
    let eligible_in = wait_can_take_a_pod(&f, s).await;
    let mut scale = 8u32;
    api.deploy(svc("again", 0.1, 64).scale(scale)).await.ok();
    let first_placed_in = wait_pod_placed_on(&api, "again", &nid, 60).await;
    eprintln!(
        "machine that joined again: eligible {eligible_in:?} after it read active, a first pod placed on it {first_placed_in:?} after the deploy"
    );
    let on_it = |pods: &[Value]| {
        pods.iter()
            .filter(|p| p["machine_id"] == json!(nid) && p["ready"] == json!(true))
            .count()
    };
    let stayed_in = loop {
        wait_app_ready(&api, "again", scale as u64).await;
        if on_it(&api.pods("again").await) >= 1 {
            break joined_at.elapsed();
        }
        assert!(
            joined_at.elapsed() < Duration::from_secs(60),
            "no pod of `again` is ready on the machine that joined again ({nid}) 60 s after its join: {:?}\nits record: {}\nmachine events: {:#?}",
            placed(&api, "again").await,
            api.get(&format!("/v2/machines/{nid}")).await.json,
            api.events_after(0, &["machine.*"]).await
        );
        scale += 1;
        api.deploy(svc("again", 0.1, 64).scale(scale)).await.ok();
        tokio::time::sleep(Duration::from_millis(500)).await;
    };
    eprintln!(
        "machine that joined again: a pod of `again` ready on it {stayed_in:?} after its join (the app grew from 8 to {scale} pods)"
    );
    f.shutdown().await;
}

/// COR-018 [B], COR-016 [B] (end state), COR-105, decision 36 and 33, v2.md 11.13: the worker
/// leave end to end. A worker's socket serves the local routes only (`403` for a cluster call);
/// with its own certificate it can forward exactly one command to a voter, its own machine set
/// to leaving, and nothing else (another machine's leave, its own leave with labels, a state
/// other than leaving, its own leave inside a batch: each `403`, and no machine changes);
/// `nca machine leave` on it then takes `200 leaving`, `web` keeps six ready pods on the other
/// machines, `machine.left` is emitted once, the worker's containers are gone and its daemon
/// stops itself; restarted, it says it left and its certificate is refused by the voters.
/// Negative control: the machines other than the worker stay `active` through every probe, and
/// the worker still `active` right before its own leave.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_worker_leave_goes_end_to_end_and_a_worker_may_forward_nothing_else() {
    let mut f = fleet(4, 3, 1, None).await;
    let w = 3;
    let api = f.v2(0);
    let voters = voter_idxs(&f, 0).await;
    let wid = f.id(w);
    // A freshly joined worker takes a pod only once it reads active, has been heard from and has
    // room: deploy after that, and say how long the placement on it took.
    let eligible_in = wait_can_take_a_pod(&f, w).await;
    api.deploy(svc("web", 0.1, 64).scale(6)).await.ok();
    let placed_in = wait_pod_placed_on(&api, "web", &wid, 60).await;
    eprintln!(
        "worker leave end to end: eligible {eligible_in:?} after its join, a pod placed on it {placed_in:?} after the deploy"
    );
    wait_app_ready(&api, "web", 6).await;
    assert!(
        placed(&api, "web")
            .await
            .iter()
            .any(|(m, s)| m.as_deref() == Some(wid.as_str()) && s == "ready"),
        "precondition: the worker holds a ready pod"
    );

    // A worker's socket serves the local routes only.
    let wl = V2::node_local(&f.c, w);
    wl.get("/v2/apps").await.expect_error(403, "forbidden");
    assert_eq!(wl.get("/v2/local/status").await.status, 200);

    // The one command a worker may forward, and the ones it may not.
    let (own, other) = (f.c.nodes[w].id(), f.c.nodes[1].id());
    let ident = &f.c.nodes[w].cluster().identity;
    let peer = support::Admin::tls_with_cert(
        f.c.nodes[0].advertise(),
        &ident.cert.cert_pem,
        &ident.cert.key_pem,
    );
    let set = |id, state, labels| Command::SetMachineState {
        id,
        state,
        reachable: None,
        joined: None,
        labels,
    };
    let forward = |command: Command| {
        serde_json::to_value(ForwardRequest {
            command,
            idempotency: None,
        })
        .unwrap()
    };
    let labels: nabedra_container_apps::types::Labels =
        [("probe".to_string(), "x".to_string())].into();
    for (what, command) in [
        (
            "the leave of another machine",
            set(other, Some(OperationalState::Leaving), None),
        ),
        (
            "its own leave with labels",
            set(own, Some(OperationalState::Leaving), Some(labels)),
        ),
        (
            "a state other than leaving for itself",
            set(own, Some(OperationalState::Cordoned), None),
        ),
        (
            "its own leave inside a batch",
            Command::Batch {
                commands: vec![set(own, Some(OperationalState::Leaving), None)],
            },
        ),
    ] {
        let got = peer.post("/peer/v1/propose", forward(command)).await;
        match got {
            Err(e) => assert_eq!(
                e.code,
                ErrorCode::Forbidden,
                "{what}: refused with another code: {e}"
            ),
            Ok(v) => panic!("a worker forwarded {what} and it was accepted: {v}"),
        }
    }
    for i in 0..4 {
        assert_eq!(
            f.machine_status(i).await,
            "active",
            "machine {i} changed state after the refused forwards"
        );
    }
    assert_eq!(voter_idxs(&f, 0).await, voters);

    // The leave itself, through the worker's own socket.
    let c0 = cursor(&api).await;
    let r = leave(&f, w).await;
    assert_eq!(r.status, 200, "a worker's leave: {}", r.summary());
    assert_eq!(r.json, json!({"machine_id": wid, "state": "leaving"}));
    assert_left_cleanly(&f, 0, w, "web", 6, c0).await;
    assert_eq!(
        voter_idxs(&f, 0).await,
        voters,
        "a worker's leave changed the voters"
    );

    // Its daemon stops and comes back as a machine that left.
    restart_after_leave(&mut f, w).await;
    let local = V2::node_local(&f.c, w);
    let st = local.get("/v2/local/status").await;
    assert_eq!(st.json["initialised"], json!(false), "{}", st.json);
    assert_eq!(st.json["left"]["machine"], json!(wid), "{}", st.json);
    assert_ne!(local.get("/v2/apps").await.status, 200);
    let view = format!("/peer/v1/view?machine={wid}&cursor=0&base=0&sections=0&reach=0");
    assert!(
        peer.get(&view).await.is_err(),
        "the certificate of the machine that left is still accepted by a voter"
    );
    f.shutdown().await;
}

// ═════════════════════════════ lifecycle events of stop and start ═════════════════════════════

/// COR-103 [B: COR-035], COR-105-style app events: `apps.stop` emits exactly one `app.stopped`
/// (`{"app_id"}` only); stopping a stopped app emits nothing; `apps.start` emits `app.ready` once
/// the pods are ready (`ready_pods` 2, the app's generation); starting a running app emits nothing.
/// Control: nothing is emitted before the stop.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn stop_and_start_emit_exactly_the_documented_events() {
    let f = fleet(7, 1, 0, None).await;
    let api = f.v2(0);
    api.deploy(svc("web", 0.1, 64).scale(2)).await.ok();
    wait_app_ready(&api, "web", 2).await;
    let c0 = cursor(&api).await;
    let none = events_after_quiet(&api, c0, &["app.*"], Duration::from_secs(1)).await;
    assert!(
        none.is_empty(),
        "control: events before any action: {none:#?}"
    );

    assert_eq!(api.app_action("web", "stop").await.status, 200);
    wait_app_stopped(&api, "web").await;
    wait_until(WAIT, "containers of web are gone", || async {
        f.c.world.running_of("web/").is_empty().then_some(())
    })
    .await;
    let es = events_after_quiet(&api, c0, &["app.*"], Duration::from_millis(1500)).await;
    assert_eq!(app_types(&es, "web"), ["app.stopped"], "{es:#?}");
    assert_eq!(es[0]["data"], json!({"app_id": "web"}));
    assert_eq!(es[0]["app_id"], json!("web"));

    // A stop of a stopped app: no event.
    assert_eq!(api.app_action("web", "stop").await.status, 200);
    let es = events_after_quiet(&api, c0, &["app.*"], Duration::from_secs(1)).await;
    assert_eq!(app_types(&es, "web"), ["app.stopped"], "{es:#?}");

    // A start: `app.ready` when the pods are ready.
    assert_eq!(api.app_action("web", "start").await.status, 200);
    let status = wait_app_ready(&api, "web", 2).await;
    let es = events_after_quiet(&api, c0, &["app.*"], Duration::from_millis(1500)).await;
    assert_eq!(
        app_types(&es, "web"),
        ["app.stopped", "app.ready"],
        "{es:#?}"
    );
    assert_eq!(es[1]["data"]["ready_pods"], json!(2), "{}", es[1]);
    assert_eq!(
        es[1]["data"]["generation"], status["generation"],
        "{}",
        es[1]
    );

    // A start of a running app: no event.
    assert_eq!(api.app_action("web", "start").await.status, 200);
    let es = events_after_quiet(&api, c0, &["app.*"], Duration::from_secs(1)).await;
    assert_eq!(
        app_types(&es, "web"),
        ["app.stopped", "app.ready"],
        "{es:#?}"
    );
    f.shutdown().await;
}

/// COR-103, COR-213 [B] (what the daemon can show in process): containers that take two seconds to
/// stop (a process that traps SIGTERM): `app.stopped` is emitted exactly once, when `apps.status`
/// reports no running pod, also while the containers still run, and nothing more arrives after
/// they are gone. Control: the containers do run at the moment the event is seen (the delay worked).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn stop_with_slow_containers_emits_one_app_stopped() {
    let f = fleet(6, 1, 0, None).await;
    f.c.world.set_stop_delay("slow/", Duration::from_secs(2));
    let api = f.v2(0);
    api.deploy(svc("slow", 0.1, 64).scale(2)).await.ok();
    wait_app_ready(&api, "slow", 2).await;
    let c0 = cursor(&api).await;
    assert_eq!(api.app_action("slow", "stop").await.status, 200);
    wait_app_event(&api, c0, "app.stopped", "slow").await;
    let s = api.app_status("slow").await.ok();
    assert_eq!(s["stopped"], json!(true), "{s}");
    assert_eq!(s["running_pods"], json!(0), "{s}");
    let running_then = f.c.world.running_of("slow/").len();
    wait_until(WAIT, "the slow containers are gone", || async {
        f.c.world.running_of("slow/").is_empty().then_some(())
    })
    .await;
    let es = events_after_quiet(&api, c0, &["app.*"], Duration::from_secs(2)).await;
    assert_eq!(app_types(&es, "slow"), ["app.stopped"], "{es:#?}");
    eprintln!("containers still running when app.stopped was seen: {running_then}");
    assert!(
        running_then > 0,
        "control: app.stopped came after the containers ended, so the stop delay was not exercised"
    );
    f.shutdown().await;
}

/// COR-103, COR-035 [B]: a start that arrives while the containers are still ending (inside the
/// stop grace): the events are exactly `app.stopped` then `app.ready`, none lost, none doubled,
/// and the app ends with two ready pods and no old container. Control: the containers run when the
/// start is sent.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_start_inside_the_stop_grace_gives_stopped_then_ready_once_each() {
    let f = fleet(5, 1, 0, None).await;
    f.c.world.set_stop_delay("slow/", Duration::from_secs(3));
    let api = f.v2(0);
    api.deploy(svc("slow", 0.1, 64).scale(2)).await.ok();
    wait_app_ready(&api, "slow", 2).await;
    let c0 = cursor(&api).await;
    assert_eq!(api.app_action("slow", "stop").await.status, 200);
    wait_app_event(&api, c0, "app.stopped", "slow").await;
    let running = f.c.world.running_of("slow/").len();
    assert!(
        running > 0,
        "control: the containers ended before the start was sent"
    );
    assert_eq!(api.app_action("slow", "start").await.status, 200);
    wait_app_ready(&api, "slow", 2).await;
    wait_until(WAIT, "only the new containers run", || async {
        (f.c.world.running_of("slow/").len() == 2).then_some(())
    })
    .await;
    let es = events_after_quiet(&api, c0, &["app.*"], Duration::from_secs(4)).await;
    assert_eq!(
        app_types(&es, "slow"),
        ["app.stopped", "app.ready"],
        "{es:#?}"
    );
    assert_eq!(es[1]["data"]["ready_pods"], json!(2), "{}", es[1]);
    f.shutdown().await;
}

/// COR-103, COR-105-style single cause single event, FT: the leader is killed while a stop is in
/// flight (the client retries the same idempotency key through a survivor): exactly one
/// `app.stopped` in the replicated log, seen alike by the survivors and by the machine that comes
/// back, with containers that take two seconds to stop.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_leader_kill_during_a_stop_loses_no_event_and_doubles_none() {
    let mut f = fleet(4, 3, 0, None).await;
    f.c.world.set_stop_delay("slow/", Duration::from_secs(2));
    let l = leader_idx(&f, 0).await;
    let via = (0..3).find(|i| *i != l).unwrap();
    let api = f.v2(via);
    api.deploy(svc("slow", 0.1, 64).scale(3)).await.ok();
    wait_app_ready(&api, "slow", 3).await;
    let c0 = cursor(&api).await;

    let key = fresh_key();
    let stopper = {
        let api = api.clone();
        let key = key.clone();
        async move {
            for _ in 0..80 {
                let r = api
                    .call("POST", "/v2/apps/slow:stop")
                    .json(json!({}))
                    .key(&key)
                    .send()
                    .await;
                if r.status == 200 {
                    return r;
                }
                tokio::time::sleep(Duration::from_millis(250)).await;
            }
            panic!("the stop never succeeded");
        }
    };
    let killer = async {
        tokio::time::sleep(Duration::from_millis(5)).await;
        f.c.kill(l).await;
    };
    let (r, ()) = tokio::join!(stopper, killer);
    assert_eq!(r.status, 200);
    wait_app_stopped(&api, "slow").await;
    // The killed daemon's own containers run on (its daemon is gone, as when a real one dies).
    wait_until(
        WAIT,
        "the slow containers of the machines that run are gone",
        || async {
            f.c.world
                .running_of("slow/")
                .iter()
                .all(|c| c.machine == l)
                .then_some(())
        },
    )
    .await;
    let es = events_after_quiet(&api, c0, &["app.*"], Duration::from_secs(2)).await;
    assert_eq!(app_types(&es, "slow"), ["app.stopped"], "{es:#?}");

    // The old leader comes back, stops its containers and holds the same history.
    f.c.start(l).await;
    f.wait_local(l).await;
    wait_until(WAIT, "every slow container is gone", || async {
        f.c.world.running_of("slow/").is_empty().then_some(())
    })
    .await;
    let back = f.v2(l);
    wait_until(WAIT, "the returned machine holds the event", || async {
        let r = back.get("/v2/events").await;
        if r.status != 200 {
            return None;
        }
        let got: Vec<u64> = back
            .events_after(c0, &["app.*"])
            .await
            .iter()
            .filter_map(|e| e["id"].as_u64())
            .collect();
        (got == es
            .iter()
            .filter_map(|e| e["id"].as_u64())
            .collect::<Vec<_>>())
        .then_some(())
    })
    .await;
    f.shutdown().await;
}

// ═════════════════════════════ joins with a token that is not valid ═════════════════════════════

fn says_token_is_not_valid(msg: &str) -> bool {
    [
        "does not belong",
        "no longer valid",
        "expired",
        "revoked",
        "not valid",
        "invalid",
    ]
    .iter()
    .any(|p| msg.contains(p))
}

async fn token_uses_left(api: &V2, id: &str) -> Option<u64> {
    api.list_all("/v2/tokens", &[])
        .await
        .iter()
        .find(|t| t["id"] == json!(id))
        .and_then(|t| t["uses_left"].as_u64())
}

/// EDGE-201, SEC-202-style token binding, `foreign_ca`: a join token of cluster A used against
/// cluster B fails within a few seconds with a message that says the token does not belong to this
/// cluster (or is no longer valid), never a retry for minutes; nothing is enrolled on either side and
/// A's token is not used up. Control: the same token still joins cluster A.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_join_token_of_another_cluster_fails_at_once_and_enrols_nothing() {
    let (_g, id) = lane(0).await;
    let (mut a, a_key) = two_node_cluster(id).await;
    let (mut b, b_key) = two_node_cluster(OTHER_ID).await;
    let a_api = V2::node_tls(&a, 0, Some(&a_key));
    let b_api = V2::node_tls(&b, 0, Some(&b_key));
    let token = a_api.invite_machine("worker", None, 1).await;

    let t0 = Instant::now();
    let err = b
        .try_join(1, 0, &token.value)
        .await
        .expect_err("a token of cluster A joined cluster B");
    let took = t0.elapsed();
    let msg = err.to_string().to_ascii_lowercase();
    assert!(
        took < Duration::from_secs(10),
        "the refusal took {took:?}: {msg}"
    );
    assert!(
        msg.contains("does not belong") || msg.contains("no longer valid"),
        "the message does not say the token is not this cluster's: {msg}"
    );
    assert!(!msg.contains(&token.value), "the token is in the message");
    // Nothing enrolled, nothing consumed.
    assert!(b.nodes[1].machine.is_none());
    let node = b.nodes[1].node.as_ref().unwrap();
    assert!(node.local.get(keys::MACHINE_ID).unwrap().is_none());
    assert_eq!(
        listed(&b_api).await.len(),
        1,
        "cluster B enrolled a machine"
    );
    assert_eq!(
        listed(&a_api).await.len(),
        1,
        "cluster A enrolled a machine"
    );
    assert_eq!(token_uses_left(&a_api, &token.id).await, Some(1));

    // Control: the token is valid, at its own cluster.
    let joined = a
        .try_join(1, 0, &token.value)
        .await
        .expect("the token joins cluster A");
    assert_eq!(listed(&a_api).await.len(), 2);
    assert!(listed(&a_api).await.contains(&joined.to_string()));
    a.shutdown_all().await;
    b.shutdown_all().await;
}

/// EDGE-201, IDM-204: a join token that has expired is refused within a few seconds with a message
/// that says so; nothing is enrolled. Control: a fresh token joins.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_expired_join_token_fails_at_once_and_enrols_nothing() {
    let (_g, id) = lane(7).await;
    let (mut a, key) = two_node_cluster(id).await;
    let api = V2::node_tls(&a, 0, Some(&key));
    let short = api
        .create_token("join-as-worker", Some(1_000), Some(1))
        .await;
    tokio::time::sleep(Duration::from_millis(1_800)).await;

    let t0 = Instant::now();
    let err = a
        .try_join(1, 0, &short.value)
        .await
        .expect_err("an expired token joined");
    let msg = err.to_string().to_ascii_lowercase();
    assert!(
        t0.elapsed() < Duration::from_secs(10),
        "the refusal took {:?}: {msg}",
        t0.elapsed()
    );
    assert!(says_token_is_not_valid(&msg), "{msg}");
    assert!(a.nodes[1].machine.is_none());
    assert_eq!(listed(&api).await.len(), 1);

    let fresh = api.invite_machine("worker", None, 1).await;
    a.try_join(1, 0, &fresh.value)
        .await
        .expect("a fresh token joins");
    assert_eq!(listed(&api).await.len(), 2);
    a.shutdown_all().await;
}

/// EDGE-201, IDM-204: a revoked join token is refused within a few seconds with a message that says
/// so; nothing is enrolled. Control: before the revocation the same token is valid (it is listed
/// with its use left), and a fresh token joins afterwards.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_revoked_join_token_fails_at_once_and_enrols_nothing() {
    let (_g, id) = lane(6).await;
    let (mut a, key) = two_node_cluster(id).await;
    let api = V2::node_tls(&a, 0, Some(&key));
    let t = api.invite_machine("worker", None, 1).await;
    assert_eq!(token_uses_left(&api, &t.id).await, Some(1));
    assert_eq!(
        api.delete(&format!("/v2/tokens/{}", t.id)).await.ok(),
        json!({"revoked": true})
    );

    let t0 = Instant::now();
    let err = a
        .try_join(1, 0, &t.value)
        .await
        .expect_err("a revoked token joined");
    let msg = err.to_string().to_ascii_lowercase();
    assert!(
        t0.elapsed() < Duration::from_secs(10),
        "the refusal took {:?}: {msg}",
        t0.elapsed()
    );
    assert!(says_token_is_not_valid(&msg), "{msg}");
    assert!(a.nodes[1].machine.is_none());
    assert_eq!(listed(&api).await.len(), 1);

    let fresh = api.invite_machine("worker", None, 1).await;
    a.try_join(1, 0, &fresh.value)
        .await
        .expect("a fresh token joins");
    a.shutdown_all().await;
}

// ═════════════════════════════ machine events after an outage ═════════════════════════════

fn quick_unreachable(cfg: &mut nabedra_container_apps::NodeConfig) {
    cfg.reschedule_delay = Duration::from_secs(2);
}

fn slow_unreachable(cfg: &mut nabedra_container_apps::NodeConfig) {
    cfg.reschedule_delay = Duration::from_secs(20);
}

fn patient_unreachable(cfg: &mut nabedra_container_apps::NodeConfig) {
    cfg.reschedule_delay = Duration::from_secs(4);
}

/// Waits until nothing machine-related was emitted for a second and returns the cursor.
async fn quiet_cursor(api: &V2) -> u64 {
    loop {
        let c = cursor(api).await;
        tokio::time::sleep(Duration::from_millis(1500)).await;
        if cursor(api).await == c {
            return c;
        }
    }
}

/// COR-105 [B], FT-302-style: a worker that is cut off until it is committed unreachable and then
/// comes back emits exactly one `machine.lost` and one `machine.ready`, in that order, and no other
/// machine emits either. Control: the other machines stay `active` throughout.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_machine_committed_unreachable_and_back_emits_one_lost_and_one_ready() {
    let f = fleet(3, 3, 1, Some(quick_unreachable)).await;
    let api = f.v2(0);
    let w = 3;
    let wid = f.id(w);
    let c0 = quiet_cursor(&api).await;

    f.c.partition(w);
    mach::wait_machine(&api, &wid, "the worker is committed unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    f.c.heal(w);
    mach::wait_machine(&api, &wid, "the worker is active again", 60, |m| {
        m["status"] == json!("active")
    })
    .await;
    let es = events_after_quiet(&api, c0, &["machine.*"], Duration::from_secs(2)).await;
    let kinds = |kind: &str| machine_events(&es, kind, &wid);
    assert_eq!(kinds("machine.lost").len(), 1, "{es:#?}");
    assert_eq!(kinds("machine.ready").len(), 1, "{es:#?}");
    assert!(kinds("machine.lost")[0]["id"].as_u64() < kinds("machine.ready")[0]["id"].as_u64());
    for other in [0, 1, 2] {
        let oid = f.id(other);
        for k in ["machine.lost", "machine.ready", "machine.suspected"] {
            assert!(
                machine_events(&es, k, &oid).is_empty(),
                "{k} for machine {other}, which was never cut off: {es:#?}"
            );
        }
    }
    f.shutdown().await;
}

/// COR-105, FT-302-style: a worker that was only suspected (cut off for a moment, long before the
/// unreachable delay) and recovered emits neither `machine.lost` nor `machine.ready`, and its status
/// never reads `unreachable`. Non-vacuous: its liveness was seen not alive by a controller.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_machine_that_was_only_suspect_emits_neither_lost_nor_ready() {
    let f = fleet(2, 3, 1, Some(slow_unreachable)).await;
    let api = f.v2(0);
    let w = 3;
    let wid = f.id(w);
    let wmid = f.c.nodes[w].id();
    let c0 = quiet_cursor(&api).await;
    let watch = StatusWatch::start(api.clone(), wid.clone());

    f.c.partition(w);
    wait_until(WAIT, "a controller suspects the worker", || async {
        matches!(
            f.c.nodes[0].cluster().swim.liveness(wmid),
            Some(Liveness::Suspect | Liveness::Dead)
        )
        .then_some(())
    })
    .await;
    f.c.heal(w);
    wait_until(WAIT, "the worker is alive again", || async {
        (f.c.nodes[0].cluster().swim.liveness(wmid) == Some(Liveness::Alive)).then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    let seen = watch.finish().await;
    assert!(
        !seen.iter().any(|s| s == "unreachable"),
        "statuses seen: {seen:?}"
    );
    let es = events_after_quiet(&api, c0, &["machine.*"], Duration::from_secs(1)).await;
    for k in ["machine.lost", "machine.ready"] {
        assert!(machine_events(&es, k, &wid).is_empty(), "{k}: {es:#?}");
    }
    f.shutdown().await;
}

/// COR-105, FT-302: a worker enrolled while the leader's term is old (older than the unreachable
/// delay) and whose daemon is silent for a moment right after enrolment is not marked lost by a
/// term-start timer: its events are exactly `machine.joined` and `machine.ready`, and its status
/// never reads `unreachable`. Control: a machine that stays away past the delay is `lost`
/// (`a_machine_committed_unreachable_and_back_emits_one_lost_and_one_ready`, same delay mechanism).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_worker_enrolled_in_an_old_term_is_not_marked_lost_by_a_term_start_timer() {
    let mut f = fleet_with_spare(1, 3, 0, 1, Some(patient_unreachable)).await;
    // The leader's term started long before the delay (4 s) that ends here.
    tokio::time::sleep(Duration::from_secs(5)).await;
    let api = f.v2(0);
    let token = api.invite_machine("worker", None, 1).await.value;
    let c0 = cursor(&api).await;
    let w = 3;
    let wid = f
        .try_join_token(w, &token, ReserveRequest::default())
        .await
        .expect("the worker enrols")
        .to_string();
    // Its daemon restarts right after enrolment: silent for a moment.
    f.c.kill(w).await;
    tokio::time::sleep(Duration::from_millis(1500)).await;
    f.c.start(w).await;
    f.wait_local(w).await;
    let watch = StatusWatch::start(api.clone(), wid.clone());
    tokio::time::sleep(Duration::from_secs(7)).await;
    let seen = watch.finish().await;
    assert!(
        !seen.iter().any(|s| s == "unreachable"),
        "statuses seen: {seen:?}"
    );
    mach::wait_machine(&api, &wid, "the worker is active", 30, |m| {
        m["status"] == json!("active")
    })
    .await;
    let es = events_after_quiet(&api, c0, &["machine.*"], Duration::from_secs(1)).await;
    let mine: Vec<String> = es
        .iter()
        .filter(|e| machine_of(e) == Some(wid.as_str()))
        .filter_map(|e| e["type"].as_str().map(str::to_string))
        .collect();
    assert_eq!(mine, ["machine.joined", "machine.ready"], "{es:#?}");
    f.shutdown().await;
}

// ═════════════════════════════ crash-loop accounting ═════════════════════════════

/// The number of exits a pod message reports: `container exited with code 3` is one,
/// `... (4 exits)` is four.
fn exits_in(message: &str) -> Option<u32> {
    message.contains("exited with code").then_some(())?;
    match message.rsplit_once('(') {
        Some((_, tail)) => tail
            .split_once(" exits)")
            .and_then(|(n, _)| n.parse().ok())
            .or(Some(1)),
        None => Some(1),
    }
}

/// COR-212 [B] (crash loop half), FT-202 [B], COR-103: a container whose process exits with code 3
/// every 300 ms: every exit is reported, not only the first (the pod message counts them), the
/// deployment is `failed` with a message naming a crash loop once at least three exits were
/// reported, the pod message names the exit code and the count, and `pod.failed` carries the code.
/// A container that then stays up recovers: the pod is `ready` with no message.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_crash_looping_container_has_every_exit_reported_and_recovers_when_it_stays_up() {
    let f = fleet(5, 1, 0, None).await;
    let world = f.c.world.clone();
    world.exit_after("crashy", 3, Duration::from_millis(300));
    let api = f.v2(0);
    let c0 = cursor(&api).await;
    let dep = api
        .deploy(svc("loop", 0.1, 64).image("fixture/crashy:1"))
        .await
        .ok();
    let dep_id = dep["id"].as_str().expect("deployment id").to_string();

    let t0 = Instant::now();
    let mut max_exits = 0u32;
    let mut counts = std::collections::BTreeSet::new();
    let mut failed_with: Option<(u32, String)> = None;
    let mut pod_message = String::new();
    loop {
        let pods = api.pods("loop").await;
        if let Some(m) = pods
            .iter()
            .filter_map(|p| p["message"].as_str())
            .find(|m| exits_in(m).is_some())
        {
            pod_message = m.to_string();
            let n = exits_in(m).unwrap();
            counts.insert(n);
            max_exits = max_exits.max(n);
        }
        let d = api.deployment_status(&dep_id).await.ok();
        if d["state"] == json!("failed") && failed_with.is_none() {
            failed_with = Some((max_exits, d["message"].as_str().unwrap_or("").to_string()));
        }
        if max_exits >= 5 && failed_with.is_some() {
            break;
        }
        assert!(
            t0.elapsed() < Duration::from_secs(60),
            "after 60 s: exits reported {counts:?}, deployment {d}, pod message {pod_message:?}"
        );
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    eprintln!("crash loop: reported counts {counts:?}, deployment failed at {failed_with:?}");
    let (at, why) = failed_with.unwrap();
    assert!(
        at >= 3,
        "the deployment failed after {at} exits reported (a crash loop is three)"
    );
    assert!(why.contains("crash-loop"), "{why}");
    assert!(why.contains("code 3"), "{why}");
    assert!(
        pod_message.contains("code 3") && pod_message.contains("exits)"),
        "{pod_message}"
    );
    // Not just the first exit: a count above one was seen, and the count tracks real restarts.
    let starts = world
        .calls()
        .iter()
        .filter(|c| c.op == Op::Start && c.alloc.as_deref().is_some_and(|a| a.starts_with("loop/")))
        .count() as u32;
    assert!(
        max_exits + 2 >= starts && max_exits <= starts,
        "{max_exits} exits reported for {starts} container starts"
    );
    let failed = events(&api, c0, &["pod.failed"]).await;
    assert!(
        failed.iter().any(|e| e["data"]["exit_code"] == json!(3)),
        "no pod.failed with exit code 3: {failed:#?}"
    );

    // It stays up now: the pod recovers.
    world.exit_after("crashy", 0, Duration::from_secs(3600));
    let ok = wait_until(
        WAIT,
        "the pod is ready once the process stays up",
        || async {
            let pods = api.pods("loop").await;
            let p = pods.iter().find(|p| p["status"] == json!("ready"))?;
            p["message"].is_null().then_some(p.clone())
        },
    )
    .await;
    assert_eq!(ok["ready"], json!(true));
    wait_app_ready(&api, "loop", 1).await;
    f.shutdown().await;
}

// ═════════════════════════════ the fixes of wave 9 (tester q2) ═════════════════════════════

// ───────────────────────────── refusals name every app and volume ─────────────────────────────

/// Names that occur nowhere in the refusal's boilerplate (`data`, `volume`, `app` do).
const REFUSED_APPS: [&str; 2] = ["zq-alpha", "zq-beta"];
const REFUSED_VOLUMES: [&str; 3] = ["vol-ember", "vol-flint", "vol-garnet"];
/// An app on the same machine without a volume: the control that the message does not list
/// everything that runs there.
const PLAIN_APP: &str = "zq-plain";

/// A declaration whose volumes are deleted with their app (the default is `retain: true`).
fn without_retain(mut app: AppJson) -> AppJson {
    if let Some(volumes) = app.0["volumes"].as_object_mut() {
        for v in volumes.values_mut() {
            v["retain"] = json!(false);
        }
    }
    app
}

/// What the test calls again once the apps are gone.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Finally {
    Drain,
    Leave,
}

fn assert_names_every_app_and_volume(call: &str, r: &Resp) {
    r.expect_error(409, "conflict");
    let msg = message(r);
    for name in REFUSED_APPS.iter().chain(REFUSED_VOLUMES.iter()) {
        assert!(
            msg.contains(name),
            "{call}: the refusal does not name `{name}`: {msg}"
        );
    }
    assert!(
        !msg.contains(PLAIN_APP),
        "{call}: the refusal names the app without a volume: {msg}"
    );
}

/// EDGE-302 [B] (decision 46, v2.md §11.4 and §11.13): machine `target` stores the local
/// persistent volumes of two apps (`zq-alpha` has two, `zq-beta` one) next to an app without
/// any. `machines.drain` and the machine's own `leave` are refused with a `409` that names both
/// apps and all three volumes and not the plain app; nothing moves (same containers, `active`, no
/// drain episode, no `machine.*` event); once the apps are removed the `finally` call succeeds.
/// Every machine kind answers the same message: voter and worker check committed state or their
/// own view, a standby forwards. Control: the plain app is not named; the call after the removal.
async fn refusals_case(
    lane_no: usize,
    controllers: usize,
    workers: usize,
    target: usize,
    refused: &[Finally],
    finally: Finally,
) {
    use mach::Spec;
    let tiny = || Spec::exact(0.1, 64, 10);
    let mut specs: Vec<Spec> = (0..controllers + workers).map(|_| tiny()).collect();
    specs[target] = Spec::roomy();
    let f = sized_fleet(lane_no, specs, controllers).await;
    if controllers == 4 {
        wait_learners(&f, 0, 1).await;
    }
    let api = f.v2(0);
    let tid = f.id(target);
    let big = |id: &str| svc(id, 0.2, 128);
    let gib = Some(1u64 << 30);
    api.deploy(without_retain(
        big(REFUSED_APPS[0])
            .volume("/a", REFUSED_VOLUMES[0], "persistent", gib)
            .volume("/b", REFUSED_VOLUMES[1], "persistent", gib),
    ))
    .await
    .ok();
    api.deploy(without_retain(big(REFUSED_APPS[1]).volume(
        "/a",
        REFUSED_VOLUMES[2],
        "persistent",
        gib,
    )))
    .await
    .ok();
    api.deploy(big(PLAIN_APP)).await.ok();
    for app in REFUSED_APPS.iter().chain([&PLAIN_APP]) {
        wait_app_ready(&api, app, 1).await;
        let pods = placed(&api, app).await;
        assert_eq!(
            pods[0].0.as_deref(),
            Some(tid.as_str()),
            "precondition: {app} runs on the machine under test: {pods:?}"
        );
    }
    // Let every machine's view carry the volume rows (a standby or worker checks its own view).
    tokio::time::sleep(Duration::from_secs(3)).await;
    let before: Vec<String> =
        f.c.world
            .running_on(target)
            .iter()
            .map(|c| c.id.clone())
            .collect();
    assert!(before.len() >= 3, "{before:?}");
    let c0 = cursor(&api).await;

    if refused.contains(&Finally::Drain) {
        let d = api.drain(&tid, None).await;
        eprintln!("REFUSAL drain of machine {target}: {}", message(&d));
        assert_names_every_app_and_volume("machines.drain", &d);
    }
    if refused.contains(&Finally::Leave) {
        let l = leave(&f, target).await;
        eprintln!("REFUSAL leave of machine {target}: {}", message(&l));
        assert_names_every_app_and_volume("the machine's own leave", &l);
    }

    // Nothing moved.
    tokio::time::sleep(Duration::from_secs(2)).await;
    let m = api.get(&format!("/v2/machines/{tid}")).await.ok();
    assert_eq!(m["status"], json!("active"), "{m}");
    assert_eq!(api.drain_status(&tid).await["state"], json!("none"));
    let after: Vec<String> =
        f.c.world
            .running_on(target)
            .iter()
            .map(|c| c.id.clone())
            .collect();
    assert_eq!(before, after, "containers changed after the refusals");
    for app in REFUSED_APPS.iter().chain([&PLAIN_APP]) {
        wait_app_ready(&api, app, 1).await;
    }
    let es = events_after_quiet(&api, c0, &["machine.*"], Duration::from_secs(1)).await;
    assert!(es.is_empty(), "events after the refusals: {es:#?}");

    // The apps go, and their volumes with them (`retain: false`; a retained volume keeps the
    // refusal, v2.md §11.4); the same call is accepted.
    for app in REFUSED_APPS.iter().chain([&PLAIN_APP]) {
        let r = api.remove_app(app).await;
        assert!(r.status < 300, "{}", r.summary());
    }
    let still = std::cell::Cell::new(0u32);
    let ok = wait_until(
        WAIT,
        "the call is accepted once the apps are removed",
        || async {
            let r = match finally {
                Finally::Drain => api.drain(&tid, Some(60_000)).await,
                Finally::Leave => leave(&f, target).await,
            };
            let want = if finally == Finally::Drain { 202 } else { 200 };
            if r.status != want {
                still.set(still.get() + 1);
                eprintln!("REFUSAL after the removal ({:?}): {}", finally, r.summary());
            }
            (r.status == want).then_some(r)
        },
    )
    .await;
    eprintln!(
        "REFUSAL {:?} accepted after {} refusals following the removal: {}",
        finally,
        still.get(),
        ok.json
    );
    if finally == Finally::Leave {
        wait_machine_gone(&api, &tid).await;
    }
    f.shutdown().await;
}

/// EDGE-302 [B], decision 46: a worker; the call asked again at the end is the drain.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_refusals_name_every_app_and_volume_of_a_worker_then_its_drain_succeeds() {
    refusals_case(0, 1, 1, 1, &[Finally::Drain], Finally::Drain).await;
}

/// EDGE-302 [B], decision 46, decision 36: a worker (forwards its leave); the final call is its
/// leave.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_refusals_name_every_app_and_volume_of_a_worker_then_its_leave_succeeds() {
    refusals_case(1, 1, 1, 1, &[Finally::Leave], Finally::Leave).await;
}

/// EDGE-302 [B], decision 46: a voting controller (its own Raft instance checks committed
/// state); the final call is its leave.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_refusals_name_every_app_and_volume_of_a_voter_then_its_leave_succeeds() {
    refusals_case(
        2,
        4,
        0,
        1,
        &[Finally::Drain, Finally::Leave],
        Finally::Leave,
    )
    .await;
}

/// EDGE-302 [B], decision 46: a standby controller (forwards its leave, checks its view).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_refusals_name_every_app_and_volume_of_a_standby_then_its_leave_succeeds() {
    refusals_case(4, 4, 0, 3, &[Finally::Leave], Finally::Leave).await;
}

// ───────────────────────────── a leader leaves under writes ─────────────────────────────

/// The longest a failed write may take to be answered.
const FAST: Duration = Duration::from_millis(2000);

fn rot(took_ms: u64, status: u16, version: Option<u64>) -> Rot {
    let t = Instant::now();
    Rot {
        started: t,
        finished: t + Duration::from_millis(took_ms),
        status,
        version,
        code: String::new(),
    }
}

/// The negative control of the exactly-once judge of the hand-over tests: a lost write, a
/// doubled one, a write that took effect after a `503`, a slow failure and a version that does not
/// grow are each seen; a clean stream and an ambiguous `504` that did take effect are not.
#[test]
fn the_counter_judge_sees_a_lost_a_doubled_a_slow_and_a_resurrected_write() {
    let clean = [
        rot(10, 200, Some(2)),
        rot(10, 503, None),
        rot(10, 200, Some(3)),
    ];
    assert!(judge_counter(&clean, 3, FAST).is_empty());
    let unknown = [rot(10, 200, Some(2)), rot(10, 504, None)];
    assert!(
        judge_counter(&unknown, 3, FAST).is_empty(),
        "a 504 may have been applied"
    );
    assert!(
        judge_counter(&unknown, 2, FAST).is_empty(),
        "a 504 may not have been applied"
    );
    assert!(!judge_counter(&clean, 2, FAST).is_empty(), "a lost write");
    assert!(
        !judge_counter(&clean, 4, FAST).is_empty(),
        "an unanswered or doubled write"
    );
    let doubled = [rot(10, 200, Some(2)), rot(10, 200, Some(2))];
    assert!(
        !judge_counter(&doubled, 3, FAST).is_empty(),
        "a version acknowledged twice"
    );
    let slow = [rot(10, 200, Some(2)), rot(5000, 503, None)];
    assert!(!judge_counter(&slow, 2, FAST).is_empty(), "a slow failure");
    let wrong = [rot(10, 500, None)];
    assert!(!judge_counter(&wrong, 1, FAST).is_empty(), "a 500");
}

/// A leader leaves while a stream of writes goes through each of the other controllers
/// (`to_leader` false) or to the leaving leader itself and one other controller (`true`). Four
/// controllers (three voters and a standby) and a worker.
async fn writes_during_a_leader_leave(lane_no: usize, to_leader: bool) {
    let f = fleet(lane_no, 4, 1, None).await;
    wait_learners(&f, 0, 1).await;
    let l = leader_idx(&f, 0).await;
    let lid = f.id(l);
    let others: Vec<usize> = (0..4).filter(|i| *i != l).collect();
    let admin = f.v2(others[0]);
    let streams: Vec<usize> = if to_leader {
        vec![l, others[1]]
    } else {
        others.clone()
    };
    for t in &streams {
        let r = admin
            .put(&format!("/v2/secrets/ctr-{t}"), json!({"value": "start"}))
            .await;
        assert_eq!(r.status, 200, "{}", r.summary());
    }
    let counters: Vec<Counter> = streams
        .iter()
        .map(|t| Counter::start(f.v2(*t), &format!("ctr-{t}"), Duration::from_millis(25)))
        .collect();
    // A write through a follower takes about 300 ms here (relay and apply): 2 s let each stream
    // be acknowledged more than the 5 times the precondition below asks for (0.7 s gave 4).
    tokio::time::sleep(Duration::from_millis(2000)).await;

    let asked = Instant::now();
    let r = leave(&f, l).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    wait_machine_gone(&admin, &lid).await;
    wait_until(WAIT, "three voters again", || async {
        let (leader, voters) = status_of(&admin).await?;
        (voters.len() == 3 && !voters.contains(&lid) && leader.is_some()).then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_millis(800)).await;
    let mut all: Vec<(usize, Vec<Rot>)> = Vec::new();
    for (t, c) in streams.iter().zip(counters) {
        all.push((*t, c.finish().await));
    }
    let mut problems: Vec<String> = Vec::new();
    for (t, rots) in &all {
        let name = format!("ctr-{t}");
        let version = wait_until(WAIT, &format!("{name} is readable"), || async {
            let r = admin.get(&format!("/v2/secrets/{name}")).await;
            (r.status == 200)
                .then(|| r.json["version"].as_u64())
                .flatten()
        })
        .await;
        let gap = longest_gap(rots, *t == l);
        let failed: Vec<&Rot> = rots.iter().filter(|r| r.status != 200).collect();
        let after_ask = rots
            .iter()
            .filter(|r| r.status == 200 && r.finished > asked)
            .count();
        eprintln!(
            "HANDOVER {} through node {t}{}: {} writes, {} acknowledged ({after_ask} after the leave call), {} failed {:?}, longest gap {gap:?}, final version {version}",
            if to_leader {
                "to the leader"
            } else {
                "to others"
            },
            if *t == l { " (the leaving leader)" } else { "" },
            rots.len(),
            rots.len() - failed.len(),
            failed.len(),
            failed
                .iter()
                .map(|r| (r.status, r.code.clone(), r.took()))
                .collect::<Vec<_>>(),
        );
        if let Some(slowest) = rots.iter().max_by_key(|r| r.took()) {
            eprintln!(
                "HANDOVER slowest write through node {t}: {:?}, sent {:?} after the leave call, answered {}",
                slowest.took(),
                slowest.started.saturating_duration_since(asked),
                slowest.status
            );
        }
        for p in judge_counter(rots, version, FAST) {
            problems.push(format!("node {t}: {p}"));
        }
        if gap >= Duration::from_millis(3000) {
            problems.push(format!("node {t}: no write was accepted for {gap:?}"));
        }
        let acked_before = rots
            .iter()
            .filter(|r| r.status == 200 && r.finished <= asked)
            .count();
        if acked_before < 5 {
            problems.push(format!(
                "node {t}: the stream was accepted only {acked_before} times before the leave"
            ));
        }
        if *t != l && failed.iter().any(|r| r.status == 0) {
            problems.push(format!(
                "node {t} refused a connection but it did not leave"
            ));
        }
    }
    assert!(problems.is_empty(), "{problems:#?}");
    f.shutdown().await;
}

/// COR-018 [B], EDGE-006 [B], decision 36: a steady write stream through each of the other three
/// controllers (two voters and the standby) while the leader leaves. No failed write takes
/// more than 2 s to answer, none is answered with anything but 503 or 504, no gap between accepted
/// writes reaches 3 s, and each stream's secret ended at the version its acknowledged writes
/// made (none lost, none twice). The measured gaps are printed.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor018_edge006_writes_through_the_other_controllers_survive_a_leader_leave() {
    writes_during_a_leader_leave(5, false).await;
}

/// COR-018 [B], EDGE-006 [B]: the same with the stream sent to the leaving leader itself (and one
/// to another controller as the control): the leader hands leadership over and keeps forwarding
/// until its daemon stops; a connection refused after that counts as an unknown write, and ends
/// the gap measurement.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor018_edge006_writes_sent_to_the_leaving_leader_are_answered_or_refused_fast() {
    writes_during_a_leader_leave(6, true).await;
}

// ───────────────────────────── the leave quorum guard ─────────────────────────────

/// COO-016, EDGE-303, decision 36, v2.md §11.13: three voters, one killed; within about 300 ms
/// (before gossip or the committed reachability knows) a leave of another voter is asked of the
/// follower and of the leader. Both are refused (`409`, the message says `quorum`), the cluster
/// keeps its leader and its three voters and accepts a write, no `machine.*` event; once the
/// dead voter is back the follower's leave is accepted. Control: the last step.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_leave_guard_refuses_a_leave_right_after_a_voter_died_and_accepts_it_when_it_is_back() {
    let mut f = fleet(7, 3, 0, None).await;
    let l = leader_idx(&f, 0).await;
    let others: Vec<usize> = (0..3).filter(|i| *i != l).collect();
    let (v, d) = (others[0], others[1]);
    let (lid, vid) = (f.id(l), f.id(v));
    let api = f.v2(l);
    let c0 = cursor(&api).await;
    f.c.kill(d).await;
    let killed = Instant::now();

    let r1 = leave(&f, v).await;
    let t1 = killed.elapsed();
    let r2 = leave(&f, l).await;
    let t2 = killed.elapsed();
    eprintln!(
        "LEAVE GUARD: the follower's leave answered {} after {t1:?}, the leader's {} after {t2:?} (both counted from the kill): {} / {}",
        r1.status,
        r2.status,
        message(&r1),
        message(&r2)
    );
    r1.expect_error(409, "conflict");
    r2.expect_error(409, "conflict");
    for (who, r) in [("the follower", &r1), ("the leader", &r2)] {
        assert!(
            message(r).contains("quorum"),
            "{who}'s refusal does not name the quorum: {}",
            message(r)
        );
    }
    assert!(
        t1 < Duration::from_millis(1500),
        "the first leave was asked {t1:?} after the kill and not within the guard window"
    );
    // Nothing changed: the same leader, three voters, writes accepted, both machines active.
    tokio::time::sleep(Duration::from_millis(1500)).await;
    let (leader, voters) = status_of(&api).await.expect("status");
    assert_eq!(leader.as_deref(), Some(lid.as_str()), "the leader changed");
    assert_eq!(voters.len(), 3, "{voters:?}");
    let w = api
        .put("/v2/secrets/during-guard", json!({"value": "x"}))
        .await;
    assert_eq!(w.status, 200, "{}", w.summary());
    for id in [&lid, &vid] {
        let m = api.get(&format!("/v2/machines/{id}")).await.ok();
        assert_eq!(m["status"], json!("active"), "{m}");
    }
    let es = events_after_quiet(&api, c0, &["machine.left"], Duration::from_secs(1)).await;
    assert!(es.is_empty(), "machine.left after refused leaves: {es:#?}");

    // Control: the dead voter is back, the same leave is accepted.
    f.c.start(d).await;
    f.wait_local(d).await;
    let r = wait_until(
        WAIT,
        "the leave is accepted once the third voter is back",
        || async {
            let r = leave(&f, v).await;
            (r.status == 200).then_some(r)
        },
    )
    .await;
    assert_eq!(r.json["state"], json!("leaving"));
    wait_machine_gone(&api, &vid).await;
    f.shutdown().await;
}

/// COO-016, decision 36, §11.13: the guard counts voters only. Five controllers (three voters,
/// two standbys; `nca` seats three voters at most, so a cluster of five voters cannot be built
/// here): a standby is killed and a voter's leave asked right after is accepted at once.
/// Control: the previous test, where the dead machine is a voter.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_leave_guard_ignores_a_dead_standby_controller() {
    let mut f = fleet(3, 5, 0, None).await;
    wait_learners(&f, 0, 2).await;
    let l = leader_idx(&f, 0).await;
    let voters = voter_idxs(&f, l).await;
    let standby = (0..5).find(|i| !voters.contains(i)).expect("a standby");
    let v = *voters.iter().find(|i| **i != l).unwrap();
    let vid = f.id(v);
    let api = f.v2(l);
    f.c.kill(standby).await;
    let killed = Instant::now();
    let r = leave(&f, v).await;
    eprintln!(
        "LEAVE GUARD (dead standby): leave answered {} {} after {:?}",
        r.status,
        r.json,
        killed.elapsed()
    );
    assert_eq!(r.status, 200, "{}", r.summary());
    assert_eq!(r.json["state"], json!("leaving"));
    wait_machine_gone(&api, &vid).await;
    let w = api
        .put("/v2/secrets/after-standby-guard", json!({"value": "x"}))
        .await;
    assert_eq!(w.status, 200, "{}", w.summary());
    f.shutdown().await;
}
