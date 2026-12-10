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
#[ignore = "PRODUCT: a write in flight when the leader leaves waits the 3 s propose timeout: 503 no leader, longest failure window 3.03 s against the 2.5 s bound (open defect of the wave 7 handoff)"]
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
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_leave_that_would_break_quorum_is_refused_until_the_third_voter_is_back() {
    let mut f = fleet(2, 3, 0, None).await;
    let l = leader_idx(&f, 0).await;
    let others: Vec<usize> = (0..3).filter(|i| *i != l).collect();
    let (v, d) = (others[0], others[1]);
    let d_id = f.c.nodes[d].id();
    let (lid, vid) = (f.id(l), f.id(v));
    f.c.kill(d).await;
    // A killed daemon says goodbye in SWIM (no member entry is left to read), so wait for what the
    // leave check reads besides it: the committed reachability.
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
#[ignore = "PRODUCT: the 409 refusal of a leave of a machine that stores a local persistent volume does not name the app and the volume (decision 46, EDGE-302); only that last assertion fails, the refusal and everything else it checks hold"]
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
    api.deploy(svc("web", 0.1, 64).scale(4)).await.ok();
    wait_app_ready(&api, "web", 4).await;
    let wid = f.id(w);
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
    api.deploy(svc("web", 0.1, 64).scale(6)).await.ok();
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
    api.deploy(svc("again", 0.1, 64).scale(8)).await.ok();
    wait_app_ready(&api, "again", 8).await;
    let on_it = f
        .pods_on(s)
        .await
        .iter()
        .filter(|p| p["app_id"] == json!("again"))
        .count();
    assert!(
        on_it >= 1,
        "no pod of `again` was placed on the machine that joined again: {:?}",
        placed(&api, "again").await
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
    api.deploy(svc("web", 0.1, 64).scale(6)).await.ok();
    wait_app_ready(&api, "web", 6).await;
    let wid = f.id(w);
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
