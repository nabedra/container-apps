//! Placement only on machines known to be alive (decision 56, 1.1.0; docs/api/v2.md §9 "Placement
//! and failure detection", `Pod.message` of a pending pod, §11.9 drain, §11.10 runs, §15 handlers;
//! rubric FT-029 for what must not be released early).
//!
//! What the daemon does (`scheduler/liveness.rs`, `scheduler/mod.rs` `unplaced_reason`,
//! `reconciler` `Command::ReleaseUnacknowledged`): the leader keeps a liveness view that is never
//! committed. A machine it has not heard from within one failure-detection period, or that SWIM
//! or Raft report suspect, gets no new placement (app pods, drain move copies, cron run attempts,
//! handler attempts). A stateless app pod placed on a machine that never acknowledged it (no start
//! receipt) is released at once when the machine is suspected and placed again elsewhere; a pod
//! the machine started waits for the committed `reschedule_delay`.
//!
//! # The harness
//!
//! Every cluster is built by `uh::fleet` (support/v2_usage.rs) with `reschedule_delay` at 60 s, the
//! production value (the other usage and fault files use 2 s), so what a test sees within 10 s is
//! decision 56 and not the committed `unreachable` rule. Failure detection runs on the harness
//! timers: SWIM period 100 ms times 5 suspicion periods, election timeout 300 to 600 ms, so one
//! failure-detection period is 0.6 s (5 s in production). There is no delay injection in the
//! harness, only kill, power-off and partition: a "merely slow" machine is a machine cut off for
//! less than that period (300 and 450 ms). A machine whose start is "not acknowledged" is a
//! machine whose container creation the fake Docker holds (`FakeWorld::hold_create`), so the
//! daemon never sends the start receipt, and which is then cut off (a partition is what the leader
//! sees of a killed machine; stopping a daemon that has a held runtime call open is not what is
//! under test).
//!
//! Timings are printed as `LIVENESS <name> key=value ...` lines (run with `--nocapture`).
//!
//! Test ids 126-131 (lanes 0..=5 of `uh::fleet`).

#![cfg(feature = "integration-faults")]

#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_usage.rs"]
mod uh;
use mach::{Fleet, Spec};
use nabedra_container_apps::types::now_ms;
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::v2::*;
use support::wait_until;
use uh::*;

async fn sleep(ms: u64) {
    tokio::time::sleep(Duration::from_millis(ms)).await;
}

/// A controller too small for any pod of these tests.
fn tiny_ctl() -> Spec {
    Spec::exact(0.25, 512, 20)
}

/// A worker: 4 cores, 4 GiB, 50 GiB.
fn worker() -> Spec {
    Spec::exact(4.0, 4096, 50)
}

/// The production `reschedule_delay`.
fn cfg() -> Cfg {
    Cfg {
        reschedule_ms: Some(60_000),
        ..Cfg::default()
    }
}

/// A tiny controller (node 0) and `workers` workers (nodes `1..=workers`).
async fn cluster(lane: usize, workers: usize) -> Fleet {
    let mut specs = vec![tiny_ctl()];
    specs.extend((0..workers).map(|_| worker()));
    fleet(lane, specs, 1, cfg()).await
}

/// The daemon of node `i` is killed (with `power`, its containers go with it).
async fn kill(f: &mut Fleet, i: usize, power: bool) {
    f.c.kill(i).await;
    if power {
        f.c.world.power_off(i);
    }
}

async fn revive(f: &mut Fleet, i: usize) {
    f.c.start(i).await;
    f.wait_local(i).await;
}

/// `PUT /v2/apps/{id}` until it is accepted: a controller without a leader (right after a
/// fail-over) answers with a server error or a redirect and the caller retries.
async fn deploy_retry(api: &V2, app: impl Into<Value>) -> Value {
    let app: Value = app.into();
    let start = Instant::now();
    loop {
        let r = api.deploy(app.clone()).await;
        if (200..300).contains(&r.status) {
            return r.json;
        }
        let retry = r.status == 0 || r.status >= 500 || matches!(r.status, 307 | 308 | 421);
        assert!(
            retry && start.elapsed() < Duration::from_secs(30),
            "deploy refused after {:?}: {}",
            start.elapsed(),
            r.summary()
        );
        sleep(150).await;
    }
}

/// Waits until `n` pods of `app` are ready; returns them.
async fn wait_ready_n(api: &V2, app: &str, n: usize, secs: u64) -> Vec<Value> {
    wait_until(
        Duration::from_secs(secs),
        &format!("{n} ready pods of {app}"),
        || async move {
            let r = api.get(&format!("/v2/apps/{}/pods", enc(app))).await;
            if r.status != 200 {
                return None;
            }
            let ready: Vec<Value> = r
                .items()
                .into_iter()
                .filter(|p| p["status"] == json!("ready"))
                .collect();
            (ready.len() >= n).then_some(ready)
        },
    )
    .await
}

/// The pods of `app` that wait for a machine.
async fn pending(api: &V2, app: &str) -> Vec<Value> {
    let r = api.get(&format!("/v2/apps/{}/pods", enc(app))).await;
    r.items()
        .into_iter()
        .filter(|p| p["machine_id"].is_null())
        .collect()
}

/// The message of the pending pod of `app` once it contains `needle`.
async fn message_with(api: &V2, app: &str, needle: &str, secs: u64) -> String {
    let start = Instant::now();
    let mut last = String::from("(no pending pod)");
    loop {
        if let Some(p) = pending(api, app).await.first() {
            last = p["message"].as_str().unwrap_or("(null)").to_string();
            if last.contains(needle) {
                return last;
            }
        }
        assert!(
            start.elapsed() < Duration::from_secs(secs),
            "the pending pod of {app} never said {needle:?} within {secs} s; last message: {last:?}"
        );
        sleep(250).await;
    }
}

fn lives_of(ls: &[Life], app: &str) -> Vec<Life> {
    ls.iter().filter(|l| l.app == app).cloned().collect()
}

// ───────────────────────────── a deploy right after a machine was lost ─────────────────────────────

/// Decision 56 [leader]: three controllers with room for pods; the leader is killed and an app of
/// six pods is deployed through a survivor as soon as one accepts it. The new leader has not heard
/// the old one acknowledge its replication, so it gets no pod: no pod of the app is ever placed on
/// the dead machine, all six are ready on the survivors, and the time from the kill to the last
/// ready is reported. Control: the machine is placeable (a nine-pod app gets pods on it) once it is
/// back and has answered, so its empty state above was the rule and not a lack of room.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn decision56_a_deploy_right_after_the_leader_was_killed_places_nothing_on_it() {
    let mut f = fleet(0, vec![Spec::roomy(); 3], 3, cfg()).await;
    let leader = f.c.leader().await;
    let dead = f.id(leader);
    let alive: Vec<usize> = (0..3).filter(|i| *i != leader).collect();
    let api = f.v2(alive[0]);
    kill(&mut f, leader, true).await;
    let t0 = Instant::now();
    deploy_retry(&api, uapp("lv-lead", 0.5, 128, 6)).await;
    let accepted = t0.elapsed();
    let ready = wait_ready_n(&api, "lv-lead", 6, 40).await;
    let to_ready = t0.elapsed();
    let ls = lives_of(&lives(&api).await, "lv-lead");
    println!(
        "LIVENESS leader_kill_deploy accepted_ms={} ready_ms={} placed_on_dead={}",
        accepted.as_millis(),
        to_ready.as_millis(),
        ls.iter().filter(|l| l.machine == dead).count()
    );
    assert!(
        ls.iter().all(|l| l.machine != dead),
        "a pod was placed on the killed leader {dead}: {ls:?}"
    );
    assert!(
        ready.iter().all(|p| p["machine_id"] != json!(dead)),
        "a ready pod sits on the killed leader {dead}: {ready:?}"
    );
    assert!(
        to_ready < Duration::from_secs(30),
        "six pods took {to_ready:?} to be ready after the leader was killed"
    );
    // Control: the machine answers again and, within 20 s of its restart, receives pods (a fresh
    // three-pod app every second spreads one pod per machine once it is placeable).
    revive(&mut f, leader).await;
    let t1 = Instant::now();
    let mut tries = 0;
    let got = loop {
        tries += 1;
        let name = format!("lv-back{tries}");
        deploy_retry(&api, uapp(&name, 0.2, 64, 3)).await;
        wait_ready_n(&api, &name, 3, 40).await;
        let ls = lives_of(&lives(&api).await, &name);
        if ls.iter().any(|l| l.machine == dead) {
            break Some(t1.elapsed());
        }
        if t1.elapsed() > Duration::from_secs(20) {
            break None;
        }
        sleep(1_000).await;
    };
    println!(
        "LIVENESS leader_back_placeable after_restart_ms={:?} apps_tried={tries}",
        got.map(|d| d.as_millis())
    );
    assert!(
        got.is_some(),
        "the returned controller {dead} received no pod of {tries} three-pod apps in 20 s after its restart"
    );
    f.shutdown().await;
}

/// Decision 56 [worker]: a worker is killed and an app of six pods is deployed at once (A), then,
/// after two seconds, a second one (B). B is placed after the machine was suspected for certain
/// (0.6 s here): not one of its pods is ever placed on the dead worker. A is placed within the one
/// failure-detection period in which the machine still counts as heard from, so the rule allows a
/// pod on it, but each such pod has no start receipt and is released and placed again at once:
/// nothing of A stays on the dead worker, all of it is ready elsewhere. Times to ready reported.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn decision56_a_deploy_right_after_a_worker_was_killed_ends_up_on_the_others() {
    let mut f = cluster(1, 3).await;
    let api = f.api();
    let dead = f.id(2);
    kill(&mut f, 2, true).await;
    let t0 = Instant::now();
    deploy_retry(&api, uapp("lw-a", 0.5, 128, 6)).await;
    let ready = wait_ready_n(&api, "lw-a", 6, 30).await;
    let a_ready = t0.elapsed();
    let ls = lives_of(&lives(&api).await, "lw-a");
    let on_dead: Vec<&Life> = ls.iter().filter(|l| l.machine == dead).collect();
    println!(
        "LIVENESS worker_kill_deploy_at_once ready_ms={} placed_on_dead={} released={}",
        a_ready.as_millis(),
        on_dead.len(),
        on_dead.iter().filter(|l| l.stopped.is_some()).count()
    );
    assert!(
        ready.iter().all(|p| p["machine_id"] != json!(dead)),
        "a ready pod of lw-a sits on the dead worker {dead}: {ready:?}"
    );
    assert!(
        on_dead.iter().all(|l| l.ready.is_none()),
        "a pod of lw-a on the dead worker was ready: {on_dead:?}"
    );
    assert!(
        a_ready < Duration::from_secs(15),
        "six pods took {a_ready:?} to be ready after a worker was killed"
    );
    sleep(2_000).await;
    let t1 = Instant::now();
    deploy_retry(&api, uapp("lw-b", 0.5, 128, 6)).await;
    wait_ready_n(&api, "lw-b", 6, 30).await;
    let b_ready = t1.elapsed();
    let ls = lives_of(&lives(&api).await, "lw-b");
    println!(
        "LIVENESS worker_kill_deploy_after_2s ready_ms={} placed_on_dead={}",
        b_ready.as_millis(),
        ls.iter().filter(|l| l.machine == dead).count()
    );
    assert!(
        ls.iter().all(|l| l.machine != dead),
        "a pod of lw-b, deployed 2 s after its machine died, was placed on it: {ls:?}"
    );
    assert!(
        b_ready < Duration::from_secs(10),
        "six pods took {b_ready:?} to be ready on the live workers"
    );
    f.shutdown().await;
}

// ───────────────────────────── a pod its machine never acknowledged ─────────────────────────────

/// Decision 56 [release]: `lv-old` has a running pod on each worker. `lv-fresh` is placed on one
/// of them whose runtime holds the container creation, so no start receipt is ever sent; that
/// machine is cut off. The fresh pod is released and placed again on the other worker at once and
/// is ready there within 10 s (`reschedule_delay` is 60 s), while the old pod on the cut-off
/// machine, which the machine did start, stays where it is for the whole observation: it is
/// neither stopped nor replaced (the committed `unreachable` rule governs it). Times reported.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn decision56_a_pod_its_machine_never_acknowledged_is_placed_elsewhere_at_once() {
    let f = cluster(2, 2).await;
    let api = f.api();
    f.deploy(uapp("lv-old", 0.5, 128, 2)).await;
    let old = placed(&api, "lv-old", 2, 60).await;
    wait_ready_n(&api, "lv-old", 2, 30).await;
    let machines: std::collections::BTreeSet<String> = old
        .iter()
        .map(|p| p["machine_id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        machines.len(),
        2,
        "premise: one old pod on each worker: {old:?}"
    );
    let hold = f.c.world.hold_create("nca-lv-fresh-");
    f.deploy(uapp("lv-fresh", 0.5, 128, 1)).await;
    tokio::time::timeout(Duration::from_secs(20), hold.reached.notified())
        .await
        .expect("the creation of the fresh pod was reached");
    let first = placed(&api, "lv-fresh", 1, 20).await;
    let cut_id = first[0]["machine_id"].as_str().unwrap().to_string();
    let cut = f.idx_of(&cut_id).expect("node of the fresh pod");
    let other = if cut == 1 { 2 } else { 1 };
    let other_id = f.id(other);
    let old_on_cut: Vec<String> = old
        .iter()
        .filter(|p| p["machine_id"] == json!(cut_id))
        .map(|p| p["id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        old_on_cut.len(),
        1,
        "premise: an old pod on {cut_id}: {old:?}"
    );
    let t_cut = now_ms();
    let t0 = Instant::now();
    f.c.partition(cut);
    let (api_r, other_r) = (&api, &other_id);
    let second = wait_until(
        Duration::from_secs(10),
        "the fresh pod is placed again on the other worker and ready",
        || async move {
            let ls = lives_of(&lives(api_r).await, "lv-fresh");
            ls.into_iter()
                .find(|l| &l.machine == other_r && l.ready.is_some())
        },
    )
    .await;
    let elapsed = t0.elapsed();
    println!(
        "LIVENESS unacknowledged_pod placed_again_ms={} ready_ms={} wall_ms={}",
        second.placed - t_cut,
        second.ready.unwrap() - t_cut,
        elapsed.as_millis()
    );
    assert!(
        elapsed < Duration::from_secs(10),
        "the pod was ready elsewhere after {elapsed:?}, not within 10 s"
    );
    let ls = lives_of(&lives(&api).await, "lv-fresh");
    let first_life = ls.iter().find(|l| l.machine == cut_id).expect("first life");
    assert!(
        first_life.ready.is_none(),
        "the fresh pod on the cut-off machine was never started: {first_life:?}"
    );
    // The pod the machine did start waits out the 60 s delay: observed for 8 s.
    sleep(8_000).await;
    let ls = lives(&api).await;
    let mine = lives_of(&ls, "lv-old");
    assert_eq!(
        mine.len(),
        2,
        "the old pods were replaced or moved (60 s delay not elapsed): {mine:?}"
    );
    assert!(
        mine.iter().all(|l| l.stopped.is_none()),
        "an old pod was stopped before the delay: {mine:?}"
    );
    let pods = api.pods("lv-old").await;
    assert!(
        pods.iter()
            .any(|p| p["id"] == json!(old_on_cut[0]) && p["machine_id"] == json!(cut_id)),
        "the old pod {} is no longer on {cut_id}: {pods:?}",
        old_on_cut[0]
    );
    f.c.heal(cut);
    hold.release.notify_one();
    f.shutdown().await;
}

// ───────────────────────────── a pending pod, a returning machine, what is not released early ─────────────────────────────

/// Decision 56 [pending reason and return]: the second worker is cut off for 1.5 s, so it is
/// suspected. `lv-fill` (two pods of 1.9 cores) fits the first worker and gets both pods there;
/// `lv-more` (1 core) fits only the cut-off one: it stays pending with a `message` that says no
/// machine known to be alive has room and names the machine that is not answering (singular
/// form), not the first worker. Control: a pod no machine could ever hold says it lacks room and
/// does not name a machine. Then the machine answers again: `lv-more` is placed on it (time
/// reported) and `lv-fill` did not move.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn decision56_a_pending_pod_names_the_machine_that_is_not_answering_and_gets_it_back() {
    let f = cluster(4, 2).await;
    let api = f.api();
    let (w1, w2) = (f.id(1), f.id(2));
    f.c.partition(2);
    sleep(1_500).await;
    f.deploy(uapp("lv-fill", 1.9, 128, 2)).await;
    let fill = placed(&api, "lv-fill", 2, 30).await;
    assert!(
        fill.iter().all(|p| p["machine_id"] == json!(w1)),
        "no pod may go to the cut-off worker {w2}: {fill:?}"
    );
    f.deploy(uapp("lv-more", 1.0, 128, 1)).await;
    let msg = message_with(&api, "lv-more", "known to be alive", 20).await;
    println!("LIVENESS pending_message_one {msg:?}");
    assert!(
        msg.contains("no machine known to be alive has room"),
        "message: {msg}"
    );
    assert!(msg.contains(&w2), "the message names {w2}: {msg}");
    assert!(
        !msg.contains(&w1),
        "the message names the live machine {w1}: {msg}"
    );
    assert!(
        msg.contains("is not answering") && !msg.contains("machines "),
        "singular form: {msg}"
    );
    let st = api.app_status("lv-more").await.ok();
    assert!(
        st["message"]
            .as_str()
            .is_some_and(|m| m.contains("not answering") && m.contains(&w2)),
        "the app status carries the reason of its first pending pod: {st}"
    );
    // Control: a pod nothing could hold names no machine.
    f.deploy(uapp("lv-huge", 100.0, 128, 1)).await;
    let huge = message_with(&api, "lv-huge", "no machine has room", 20).await;
    assert!(
        !huge.contains("not answering")
            && !huge.contains("known to be alive")
            && !huge.contains(&w2),
        "a pod no machine can hold does not blame a silent machine: {huge}"
    );
    sleep(1_000).await;
    let t_heal = now_ms();
    f.c.heal(2);
    let (api_r, w2_r) = (&api, &w2);
    let got = wait_until(
        Duration::from_secs(20),
        "lv-more is placed on the machine that answers again",
        || async move {
            let ls = lives_of(&lives(api_r).await, "lv-more");
            ls.into_iter().find(|l| &l.machine == w2_r)
        },
    )
    .await;
    wait_ready_n(&api, "lv-more", 1, 20).await;
    println!(
        "LIVENESS returned_machine placed_after_heal_ms={}",
        got.placed - t_heal
    );
    let ls = lives_of(&lives(&api).await, "lv-fill");
    assert_eq!(ls.len(), 2, "lv-fill moved: {ls:?}");
    f.shutdown().await;
}

/// FT-029 [stateful pod]: a pod with a local persistent volume is placed on a machine whose runtime
/// holds the creation (no start receipt), and that machine is cut off for 4 s with room on the
/// other worker. The pod is not released: it keeps its machine and its life, nothing is created on
/// the other worker. When the machine answers and the creation goes on, the same pod becomes ready.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft029_a_stateful_pod_on_a_suspected_machine_is_not_released_early() {
    let f = cluster(1, 2).await;
    let api = f.api();
    let vol =
        json!({"/data": {"name": "d", "type": "persistent", "size": 64 * MIB, "retain": false}});
    let hold = f.c.world.hold_create("nca-lv-state-");
    f.deploy(uapp("lv-state", 0.5, 128, 1).set("volumes", vol))
        .await;
    tokio::time::timeout(Duration::from_secs(30), hold.reached.notified())
        .await
        .expect("the creation of the stateful pod was reached");
    let pod = placed(&api, "lv-state", 1, 20).await;
    let home = pod[0]["machine_id"].as_str().unwrap().to_string();
    let idx = f.idx_of(&home).unwrap();
    f.c.partition(idx);
    sleep(4_000).await;
    let ls = lives_of(&lives(&api).await, "lv-state");
    assert_eq!(ls.len(), 1, "the stateful pod was placed again: {ls:?}");
    assert!(
        ls[0].stopped.is_none(),
        "the stateful pod was released: {ls:?}"
    );
    let pods = api.pods("lv-state").await;
    assert!(
        pods.iter()
            .all(|p| p["machine_id"] == json!(home) || p["machine_id"].is_null()),
        "the stateful pod left {home}: {pods:?}"
    );
    assert!(
        f.c.world
            .containers()
            .iter()
            .filter(|c| c.spec.name.contains("nca-lv-state-"))
            .all(|c| c.machine == idx),
        "a container of the stateful pod exists on the other worker"
    );
    f.c.heal(idx);
    hold.release.notify_one();
    let ready = wait_ready_n(&api, "lv-state", 1, 30).await;
    assert_eq!(ready[0]["machine_id"], json!(home), "ready on its home");
    let ls = lives_of(&lives(&api).await, "lv-state");
    assert_eq!(ls.len(), 1, "one life in the end: {ls:?}");
    f.shutdown().await;
}
