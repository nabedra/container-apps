//! The cluster's side of machine autoscaling through `/v2` (plan `cluster/machines/autoscaling.md`,
//! v2.md §11.4 and §12.2): the `capacity.needed` and `machine.idle` events, `Machine.idle_since`,
//! and the bootstrap script `machines.invite` returns. Test ids 98-103 (DECISIONS 19).
//!
//! Rubric records covered (each test names its own): COR-308, COR-309, COR-310, EDGE-304,
//! FT-302, RES-302, SEC-301 (launch blockers) and the surge-pod and cron-run parts of RES-202 and
//! the plan. Records that need the volume provisioning package (external disks, zones of
//! persistent disks, `volume.*`) or handler pods are not testable on this tree: EDGE-304 (d), (e),
//! (g), (h), COR-310 (e), the `required_zone` value, the delivery of the same event to a webhook
//! receiver and a handler run (COR-308, COR-309 (d)).
//!
//! The daemon runs on the real clock, so the timings are shortened (`support/v2_capacity.rs`:
//! grace 3 s, repeat 9 s, idle 4 s) and every timing assertion compares the events' commit
//! `timestamp` with the wall clock of the request that caused the situation. A "no event yet"
//! assertion is the same query that finds the event a moment later (its negative control).
//!
//! The handler of the plan's loop is played by the test: it reads the event, calls
//! `machines.invite`, joins a machine with the token (or drains and removes the idle one).

#[path = "support/v2_capacity.rs"]
mod cap;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use cap::*;
use mach::*;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::{Duration, Instant};
use support::v2::*;
use support::wait_until;

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

fn ts(e: &Value) -> i64 {
    e["timestamp"].as_i64().expect("event timestamp")
}

fn cpu(v: &Value) -> f64 {
    v.as_f64().unwrap_or_else(|| panic!("not a number: {v}"))
}

/// The event's `id` is a number.
fn eid(e: &Value) -> u64 {
    e["id"].as_u64().expect("event id")
}

/// `sh-<n>` as `n`.
fn sh_n(id: &str) -> u64 {
    id.strip_prefix("sh-")
        .and_then(|n| n.parse().ok())
        .unwrap_or_else(|| panic!("not a shortage id: {id}"))
}

/// Asserts that no `capacity.needed` exists until `hold` has passed since `from`.
async fn none_for(api: &V2, from: Instant, hold: Duration, what: &str) {
    while from.elapsed() < hold {
        let e = events_try(api, &["capacity.needed"])
            .await
            .unwrap_or_default();
        assert!(
            e.is_empty(),
            "{what}: capacity.needed after {:?}: {:?}",
            from.elapsed(),
            brief(&e)
        );
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

/// Waits until `app` has `n` pods that are all ready: a draining copy that is not ready yet is
/// retired as soon as its move copy is placed (an old pod that serves nothing is retired at
/// once, by design), so a test that wants to see both copies starts the drain after this.
async fn wait_pods_ready(api: &V2, app: &str, n: usize) {
    wait_until(secs(30), &format!("{n} ready pods of {app}"), || {
        let api = api.clone();
        let app = app.to_string();
        async move {
            let pods = api.pods(&app).await;
            (pods.len() == n && pods.iter().all(|p| p["ready"] == json!(true))).then_some(())
        }
    })
    .await;
}

// ═════════════════════════════ capacity.needed ═════════════════════════════

/// COR-308 [B], SEC-301 (joining counts invites only): exactly one `capacity.needed` after the
/// grace, with the documented `data` keys and values. Three workers (two in zone `a` holding 4
/// pods of the pending apps, one in zone `b` holding 2), invites issued (one used, one expired,
/// one unused, a controller invite and an unconfirmed one that do not count), app `a` (1 cpu,
/// 2Gi, amd64) 2 pods pending plus app `b` (0.5 cpu, 1Gi, arm64-only) 1 pod pending: two apps in
/// one episode. Control for the "not before the grace" check: it is the same query that finds
/// the event a moment later.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_capacity_needed_payload_and_timing() {
    let mut f = fleet(0, vec![worker(2.0).zone("a"), worker(2.0).zone("a")], T).await;
    let api = f.api();
    f.c.world.set_platforms("docker.io/fixture/a:1", &["amd64"]);
    f.c.world.set_platforms("docker.io/fixture/b:1", &["arm64"]);

    let used = api.invite_with("worker", None, 600_000, 1, true).await;
    join_by_invite(&mut f, worker(2.0).zone("b"), &used.value, None).await;
    api.invite_with("worker", None, 1_500, 1, true).await; // expires before the event
    api.invite_with("worker", None, 600_000, 1, true).await; // the one unused invite
    api.invite_with("controller", None, 600_000, 1, true).await; // not a worker invite
    api.invite_with("worker", None, 600_000, 1, false).await; // never confirmed: unusable
    tokio::time::sleep(Duration::from_millis(1800)).await;

    let app_a = |n: u32| pod("a", 1.0, 2048).image("fixture/a:1").scale(n);
    deploy_and_wait(&api, app_a(6), (6, 0)).await;

    let t0 = now_ms();
    let started = Instant::now();
    api.deploy(app_a(8)).await.ok();
    api.deploy(pod("b", 0.5, 1024).image("fixture/b:1"))
        .await
        .ok();
    // Before the grace: nothing (the same query finds the event below).
    none_for(
        &api,
        started,
        Duration::from_millis(2400),
        "before 0.8 x capacity_grace",
    )
    .await;
    let events = wait_events(&api, "capacity.needed", 1, 15, "the first capacity.needed").await;
    let e = &events[0];

    assert!(
        ts(e) >= t0 + 3000 - 100,
        "emitted {} ms after the first pending pod, before the 3 s grace",
        ts(e) - t0
    );
    assert!(
        ts(e) <= t0 + 3000 + 3500,
        "emitted {} ms after the first pending pod: late for a 3 s grace",
        ts(e) - t0
    );
    assert_eq!(e["type"], "capacity.needed");
    assert!(
        e["app_id"].is_null() && e["machine_id"].is_null(),
        "envelope: {e}"
    );
    let d = &e["data"];
    assert_eq!(keys_of(d), needed_keys(), "documented data keys: {d}");
    assert!(sh_n(d["shortage_id"].as_str().unwrap()) >= 1);
    let since = field_ms(d, "pending_since");
    assert!(
        (since - t0).abs() <= 2500 && since <= ts(e),
        "pending_since {since} vs first pending {t0}, event {}",
        ts(e)
    );
    assert_eq!(d["pending_pods"], json!(3));
    assert!(
        (cpu(&d["requested"]["cpu"]) - 2.5).abs() < 1e-9,
        "requested {d}"
    );
    assert_eq!(d["requested"]["memory"], json!("5Gi"));
    assert_eq!(d["requested"]["disk"], json!("0"));
    assert!(
        (cpu(&d["largest_pod"]["cpu"]) - 1.0).abs() < 1e-9,
        "largest_pod {d}"
    );
    assert_eq!(d["largest_pod"]["memory"], json!("2Gi"));
    assert_eq!(d["largest_pod"]["disk"], json!("0"));
    assert_eq!(d["architectures"], json!(["amd64", "arm64"]));
    assert_eq!(
        d["preferred_zone"],
        json!("b"),
        "the zone with the fewest pods of apps a and b"
    );
    assert!(d["required_zone"].is_null());
    assert_eq!(
        d["joining"],
        json!(1),
        "one used, one expired, one controller, one unconfirmed: only the unused worker invite counts"
    );
    assert_eq!(d["machines"], json!(3), "workers, not controllers");

    // One event only, until the repeat (9 s) is near.
    stays_at(&api, "capacity.needed", 1, secs(4), "one event per episode").await;

    // The same event through a watch.
    let r = api
        .raw_stream(
            "/v2/events",
            &[
                ("types", "capacity.needed"),
                ("cursor", "0"),
                ("follow", "true"),
            ],
            1,
            secs(5),
        )
        .await;
    assert_eq!(
        r.lines().first(),
        Some(e),
        "watch delivers the committed event unchanged"
    );
    f.shutdown().await;
}

/// COR-308: the requested and largest disk include the declared size of local volumes (an
/// ephemeral volume of 20Gi on each of two pending pods: requested "40Gi", largest "20Gi").
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_requested_disk_counts_local_volume_sizes() {
    let f = fleet(1, vec![worker(2.0)], T).await;
    let api = f.api();
    api.deploy(
        pod("d", 3.0, 128)
            .volume("/d", "d", "ephemeral", Some(20 * GIB))
            .scale(2),
    )
    .await
    .ok();
    let events = wait_events(&api, "capacity.needed", 1, 15, "capacity.needed").await;
    let d = &events[0]["data"];
    assert_eq!(d["pending_pods"], json!(2));
    assert_eq!(d["requested"]["disk"], json!("40Gi"), "{d}");
    assert_eq!(d["largest_pod"]["disk"], json!("20Gi"), "{d}");
    f.shutdown().await;
}

/// COR-308, RES-302 [B]: pods that are placed or removed inside the grace produce no event;
/// then a pod that stays pending does (control: the same fixture, the same hold, an event).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_no_event_for_pods_placed_or_removed_inside_the_grace() {
    let f = fleet(2, vec![worker(2.0)], T).await;
    let api = f.api();
    // The worker is full: blk takes its 2 cores.
    deploy_and_wait(&api, pod("blk", 2.0, 256), (1, 0)).await;

    // Placed inside the grace: late (2 cores) is pending, blk goes away after 0.8 s, late runs.
    let started = Instant::now();
    api.deploy(pod("late", 2.0, 256)).await.ok();
    wait_counts(&api, "late", (0, 1), 10).await;
    tokio::time::sleep(Duration::from_millis(600)).await;
    api.remove_app("blk").await.ok();
    wait_counts(&api, "late", (1, 0), 10).await;
    assert!(
        started.elapsed() < secs(3),
        "the fixture must place late inside the 3 s grace: {:?}",
        started.elapsed()
    );
    // Removed inside the grace: gone is a pod nobody wants.
    let t2 = Instant::now();
    api.deploy(pod("huge", 3.0, 128)).await.ok();
    tokio::time::sleep(Duration::from_millis(700)).await;
    api.remove_app("huge").await.ok();
    none_for(
        &api,
        started,
        secs(8),
        "pods placed or removed inside the grace",
    )
    .await;
    let _ = t2;

    // Control: a pod that stays pending is reported once the grace passed.
    api.deploy(pod("stay", 3.0, 128)).await.ok();
    let events = wait_events(&api, "capacity.needed", 1, 15, "the control event").await;
    assert_eq!(events[0]["data"]["pending_pods"], json!(1));
    assert!((cpu(&events[0]["data"]["requested"]["cpu"]) - 3.0).abs() < 1e-9);
    f.shutdown().await;
}

/// RES-302 [B]: one `capacity.needed` per shortage episode and the three documented re-emits,
/// nothing else. Script (grace 3 s, repeat 12 s): two pods pending; the event; 6 s of scheduler
/// passes (60 at 100 ms) without a second one; growth (3 pods): second event, same id; a shrink:
/// no event; a machine joins and the pods still do not fit: third event, same id; the repeat:
/// fourth event 12 s after the third, same id; room appears and the pods are placed (the episode
/// ends, no event); a new shortage: one event with a new, larger id. Negative control: a build
/// that emits on every pass finds "no event" false in the 6 s quiet window.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res302_one_event_per_episode_and_the_three_reemits() {
    let t = Timing {
        repeat: secs(12),
        ..T
    };
    let mut f = fleet(3, vec![worker(2.0), worker(2.0)], t).await;
    let api = f.api();
    let p1 = |n: u32| pod("p1", 3.0, 128).scale(n);

    api.deploy(p1(2)).await.ok();
    let ev = wait_events(&api, "capacity.needed", 1, 15, "first event").await;
    let id = sid(&ev[0]);
    assert_eq!(ev[0]["data"]["pending_pods"], json!(2));
    assert_eq!(ev[0]["data"]["machines"], json!(2));
    // 6 s of scheduler passes: no further event.
    stays_at(
        &api,
        "capacity.needed",
        1,
        secs(6),
        "quiet passes of one episode",
    )
    .await;

    // (1) the shortage grows.
    api.deploy(p1(3)).await.ok();
    let ev = wait_events(&api, "capacity.needed", 2, 10, "growth re-emit").await;
    assert_eq!(sid(&ev[1]), id, "same episode, same shortage_id");
    assert_eq!(ev[1]["data"]["pending_pods"], json!(3));
    assert!(
        ts(&ev[1]) - ts(&ev[0]) < 10_000,
        "growth is not the 12 s repeat: {} ms",
        ts(&ev[1]) - ts(&ev[0])
    );
    assert_ne!(eid(&ev[0]), eid(&ev[1]), "each emission is a new event");

    // A shrinking shortage emits nothing.
    api.deploy(p1(2)).await.ok();
    stays_at(&api, "capacity.needed", 2, secs(3), "a shrinking shortage").await;

    // (2) a machine joins and the pods still do not fit (2 cores < 3).
    let invite = api.invite_with("worker", None, 600_000, 1, true).await;
    join_by_invite(&mut f, worker(2.0), &invite.value, None).await;
    let ev = wait_events(&api, "capacity.needed", 3, 15, "join re-emit").await;
    assert_eq!(sid(&ev[2]), id);
    assert_eq!(ev[2]["data"]["machines"], json!(3));
    assert_eq!(ev[2]["data"]["pending_pods"], json!(2));
    let last = ts(&ev[2]);
    let after_join = events_try(&api, &["capacity.needed"]).await.unwrap().len();
    assert_eq!(
        after_join,
        3,
        "one re-emit for the join, not one per record change: {:?}",
        brief(&ev)
    );

    // (3) capacity_repeat after the last emission.
    let ev = wait_events(&api, "capacity.needed", 4, 25, "repeat re-emit").await;
    assert_eq!(sid(&ev[3]), id);
    let gap = ts(&ev[3]) - last;
    assert!(
        (11_500..=15_500).contains(&gap),
        "repeat came {gap} ms after the last emission (12 s)"
    );

    // Room appears: a machine of 8 cores takes both 3-core pods. The episode ends without an event.
    let invite = api.invite_with("worker", None, 600_000, 1, true).await;
    join_by_invite(&mut f, worker(8.0), &invite.value, None).await;
    wait_counts(&api, "p1", (2, 0), 30).await;
    tokio::time::sleep(secs(2)).await;
    let n = events_try(&api, &["capacity.needed"]).await.unwrap().len();
    stays_at(&api, "capacity.needed", n, secs(5), "an ended episode").await;

    // A new shortage later: a new id, and the old id is never emitted again.
    api.deploy(pod("p2", 9.0, 128)).await.ok();
    let ev = wait_events(&api, "capacity.needed", n + 1, 15, "a new episode's event").await;
    let fresh = sid(&ev[n]);
    assert!(
        sh_n(&fresh) > sh_n(&id),
        "a new shortage gets a new id: {id} then {fresh}"
    );
    assert_eq!(ev[n]["data"]["pending_pods"], json!(1));
    f.shutdown().await;
}

/// RES-302, COR-308: an episode ends when its pods are no longer wanted (app removed, scaled down
/// to zero); the next shortage is a new episode with a new `shortage_id` and, after the episodes
/// ended, nothing is emitted for the old ids when `capacity_repeat` passes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res302_episode_ends_when_pods_are_not_wanted_and_ids_are_not_reused() {
    let f = fleet(4, vec![worker(2.0)], T).await;
    let api = f.api();

    api.deploy(pod("s1", 3.0, 128)).await.ok();
    let ev = wait_events(&api, "capacity.needed", 1, 15, "episode 1").await;
    let id1 = sid(&ev[0]);
    api.remove_app("s1").await.ok(); // removed
    tokio::time::sleep(Duration::from_millis(2500)).await;

    api.deploy(pod("s2", 3.0, 128).scale(2)).await.ok();
    let ev = wait_events(&api, "capacity.needed", 2, 15, "episode 2").await;
    let id2 = sid(&ev[1]);
    assert_ne!(id1, id2, "a new episode after the first ended");
    assert_eq!(
        ev[1]["data"]["pending_pods"],
        json!(2),
        "only s2: s1 is gone"
    );
    assert!(
        ev[1]["data"]["pending_since"].as_str().unwrap()
            > ev[0]["data"]["pending_since"].as_str().unwrap(),
        "pending_since restarts with the new episode"
    );
    api.deploy(pod("s2", 3.0, 128).scale(0)).await.ok(); // scaled down to zero
    tokio::time::sleep(Duration::from_millis(2500)).await;

    api.deploy(pod("s3", 3.0, 128)).await.ok();
    let ev = wait_events(&api, "capacity.needed", 3, 15, "episode 3").await;
    let id3 = sid(&ev[2]);
    assert!(
        sh_n(&id1) < sh_n(&id2) && sh_n(&id2) < sh_n(&id3),
        "ids {id1} {id2} {id3}"
    );
    api.deploy(pod("s3", 3.0, 128).scale(0)).await.ok();
    // Past capacity_repeat (9 s) with nothing pending: an open episode would be repeated.
    stays_at(
        &api,
        "capacity.needed",
        3,
        secs(12),
        "closed episodes are never repeated",
    )
    .await;
    f.shutdown().await;
}

/// COR-308 [B]: the architectures an `arm64`-only pod asks for are `["arm64"]` and a pod of an
/// `amd64`-only image added to the episode adds `amd64` (a growth: second event, same id).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_arm64_only_pod_asks_for_arm64() {
    let f = fleet(5, vec![worker(2.0)], T).await;
    let api = f.api();
    f.c.world
        .set_platforms("docker.io/fixture/arm:1", &["arm64"]);
    f.c.world
        .set_platforms("docker.io/fixture/amd:1", &["amd64"]);

    api.deploy(pod("arm", 0.5, 128).image("fixture/arm:1"))
        .await
        .ok();
    let ev = wait_events(&api, "capacity.needed", 1, 15, "arm event").await;
    assert_eq!(
        ev[0]["data"]["architectures"],
        json!(["arm64"]),
        "{}",
        ev[0]
    );
    assert_eq!(ev[0]["data"]["pending_pods"], json!(1));

    api.deploy(pod("amd", 3.0, 128).image("fixture/amd:1"))
        .await
        .ok();
    let ev = wait_events(
        &api,
        "capacity.needed",
        2,
        15,
        "growth with a new architecture",
    )
    .await;
    assert_eq!(sid(&ev[1]), sid(&ev[0]));
    assert_eq!(
        ev[1]["data"]["architectures"],
        json!(["amd64", "arm64"]),
        "{}",
        ev[1]
    );
    assert_eq!(ev[1]["data"]["pending_pods"], json!(2));
    f.shutdown().await;
}

/// COR-308, RES-202 (surge): the surge pod of a rollout that finds no room is a pending pod: it
/// is reported (1 pod, its own size), the old pods keep running (same containers) and the
/// deployment is `pending` (v2.md §10.2: no pod of the new generation is placed); when a machine joins the rollout completes and the episode
/// ends without another event.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_surge_pod_without_room_is_reported_and_old_pods_stay() {
    let mut f = fleet(0, vec![worker(1.0), worker(1.0), worker(1.0)], T).await;
    let api = f.api();
    let web = |v: &str| pod("web", 1.0, 128).env("V", v).scale(3);
    deploy_and_wait(&api, web("1"), (3, 0)).await;
    wait_until(secs(30), "three web containers run", || {
        let f = &f;
        async move { (f.containers("web").len() == 3).then_some(()) }
    })
    .await;
    // Every old pod must be Ready (an old pod that serves nothing is retired at once, by design).
    wait_until(secs(30), "three web pods are ready", || {
        let api = api.clone();
        async move {
            let pods = api.pods("web").await;
            (pods.len() == 3 && pods.iter().all(|p| p["ready"] == json!(true))).then_some(())
        }
    })
    .await;
    let before = f.containers("web");
    assert_eq!(before.len(), 3);

    let dep = api.deploy(web("2")).await.ok()["id"]
        .as_str()
        .unwrap()
        .to_string();
    let ev = wait_events(&api, "capacity.needed", 1, 20, "the surge pod's shortage").await;
    let d = &ev[0]["data"];
    assert!(d["pending_pods"].as_u64().unwrap() >= 1, "{d}");
    assert_eq!(d["largest_pod"]["memory"], json!("128Mi"), "{d}");
    assert_eq!(d["machines"], json!(3));
    // Old pods untouched, the rollout waits.
    let now = f.containers("web");
    assert_eq!(
        now,
        before,
        "no old pod was stopped to make room; pods {:?}; pod events {:?}; containers {:?}",
        api.pods("web").await,
        brief(&events_try(&api, &["pod.*"]).await.unwrap_or_default()),
        f.c.world
            .containers()
            .into_iter()
            .map(|c| format!("{} {:?} running={}", c.id, c.alloc(), c.running()))
            .collect::<Vec<_>>()
    );
    let st = api.deployment_status(&dep).await.ok();
    // Not ready, not failed: v2.md §10.2 rule 6 reads `pending` until a pod of the new
    // generation is placed, and none can be.
    assert_eq!(st["state"].as_str(), Some("pending"), "{st}");
    stays_at(
        &api,
        "capacity.needed",
        1,
        secs(3),
        "one event for the surge shortage",
    )
    .await;
    assert_eq!(f.containers("web"), before);

    // Room appears: the rollout completes.
    let invite = api.invite_with("worker", None, 600_000, 1, true).await;
    join_by_invite(&mut f, worker(1.0), &invite.value, None).await;
    api.wait_ready(&dep, secs(60)).await;
    let after = f.containers("web");
    assert_eq!(after.len(), 3);
    assert!(
        after.keys().all(|c| !before.contains_key(c)),
        "every pod is new: {after:?}"
    );
    let n = events_try(&api, &["capacity.needed"]).await.unwrap().len();
    stays_at(
        &api,
        "capacity.needed",
        n,
        secs(4),
        "the episode ended with the rollout",
    )
    .await;
    f.shutdown().await;
}

/// COR-308, RES-202 (surge payload): a rollout can hold one extra pod at a time (AtMostOneSurge,
/// plans/1.1.0/cluster/app.md "Rollouts" 1 and 3: "the extra pod is pending"), so the shortage of
/// a 3-replica rollout with no room is ONE pod of its own size, not one per replica.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_surge_shortage_is_one_extra_pod() {
    let f = fleet(0, vec![worker(1.0), worker(1.0), worker(1.0)], T).await;
    let api = f.api();
    let web = |v: &str| pod("web", 1.0, 128).env("V", v).scale(3);
    deploy_and_wait(&api, web("1"), (3, 0)).await;
    wait_until(secs(30), "three web pods are ready", || {
        let api = api.clone();
        async move {
            let pods = api.pods("web").await;
            (pods.len() == 3 && pods.iter().all(|p| p["ready"] == json!(true))).then_some(())
        }
    })
    .await;
    api.deploy(web("2")).await.ok();
    let ev = wait_events(&api, "capacity.needed", 1, 20, "the surge pod's shortage").await;
    let d = &ev[0]["data"];
    assert_eq!(d["pending_pods"], json!(1), "{d}");
    assert!((cpu(&d["requested"]["cpu"]) - 1.0).abs() < 1e-9, "{d}");
    assert_eq!(d["requested"]["memory"], json!("128Mi"), "{d}");
    f.shutdown().await;
}

/// COR-308 (cron runs): a cron run waiting for a machine with room counts as a pending pod
/// (pending_pods 1, its size); when a big enough machine joins the run starts and the episode ends.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_cron_run_waiting_for_room_counts() {
    let mut f = fleet(1, vec![worker(2.0)], T).await;
    let api = f.api();
    api.put("/v2/crons/big", cron_json("big", 3.0, 128))
        .await
        .ok();
    let run = api.post("/v2/crons/big/runs", json!({})).await;
    assert_eq!(run.status, 201, "{}", run.summary());
    let run_id = run.json["id"].as_str().unwrap().to_string();

    let ev = wait_events(&api, "capacity.needed", 1, 20, "the cron run's shortage").await;
    let d = &ev[0]["data"];
    assert_eq!(d["pending_pods"], json!(1), "{d}");
    assert!((cpu(&d["requested"]["cpu"]) - 3.0).abs() < 1e-9, "{d}");
    assert_eq!(d["requested"]["memory"], json!("128Mi"));
    assert_eq!(
        api.get(&format!("/v2/runs/{run_id}")).await.ok()["state"],
        json!("pending")
    );

    // A machine with room joins: the run starts.
    let invite = api.invite_with("worker", None, 600_000, 1, true).await;
    join_by_invite(&mut f, worker(4.0), &invite.value, None).await;
    wait_until(secs(30), "the run starts", || {
        let api = api.clone();
        let id = run_id.clone();
        async move {
            (api.get(&format!("/v2/runs/{id}")).await.json["state"] == json!("running"))
                .then_some(())
        }
    })
    .await;
    let n = events_try(&api, &["capacity.needed"]).await.unwrap().len();
    stays_at(&api, "capacity.needed", n, secs(4), "the run found room").await;
    api.post(&format!("/v2/runs/{run_id}:cancel"), json!({}))
        .await;
    f.shutdown().await;
}

/// EDGE-304 [B] (a), (b), (c), (f): pods a new machine cannot fix are not counted. Held for
/// 8 s each (more than two graces): a pod whose image cannot be pulled is placed (it occupies
/// room, so nothing is pending for room), a stopped app, a slot with a local persistent volume
/// whose machine is unreachable: zero events. Then one fixable pod: one event counting only it
/// (pending_pods 1, its size) although the unfixable pod is still pending. Cases (d) volume
/// waiting for the handler, (e) failed volume, (g) image becoming pullable, (h) zones of
/// persistent disks need the volume package and are not testable on this tree.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge304_pods_a_new_machine_cannot_fix_are_not_counted() {
    let f = fleet(2, vec![worker(2.0), worker(2.0)], T).await;
    let api = f.api();

    // (a) The image fails to pull: the pod is placed and fails there; nothing waits for room.
    f.c.world.fail_pulls("fixture/bad", u32::MAX);
    api.deploy(pod("bad", 0.5, 128).image("fixture/bad:1").scale(2))
        .await
        .ok();
    // (b) A stopped app.
    api.deploy(pod("stp", 3.0, 128).scale(2)).await.ok();
    api.app_action("stp", "stop").await.ok();
    let t = Instant::now();
    none_for(&api, t, secs(8), "(a) a pull failure and (b) a stopped app").await;

    // (f) One fixable pod next to the unfixable ones: only it is counted.
    api.deploy(pod("fix", 3.0, 128)).await.ok();
    let ev = wait_events(&api, "capacity.needed", 1, 20, "the fixable pod").await;
    assert_eq!(ev[0]["data"]["pending_pods"], json!(1), "{}", ev[0]);
    assert!(
        (cpu(&ev[0]["data"]["requested"]["cpu"]) - 3.0).abs() < 1e-9,
        "{}",
        ev[0]
    );
    f.shutdown().await;
}

/// EDGE-304 [B] (c), (f): a slot whose local persistent volume is on an unreachable machine
/// stays pending (it can only run there) and is not a shortage a new machine could fix: zero
/// events for 8 s; then one fixable pod: one event counting only it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge304_slot_pinned_to_an_unreachable_machine_is_not_counted() {
    let f = fleet(3, vec![worker(2.0), worker(2.0)], T).await;
    let api = f.api();
    api.deploy(pod("pv", 0.5, 128).volume("/data", "data", "persistent", Some(GIB)))
        .await
        .ok();
    wait_counts(&api, "pv", (1, 0), 30).await;
    let host = f.placement("pv").await[0];
    f.c.partition(host);
    let host_id = f.id(host);
    wait_machine(&api, &host_id, "the host of pv is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    // The pod is no longer served: its status is not running or ready (the daemon keeps its
    // allocation on the unreachable machine, so AppStatus may still count it as placed).
    wait_until(secs(40), "the pod of pv is not running", || {
        let api = api.clone();
        async move {
            let pods = api.pods("pv").await;
            (pods.len() == 1 && !matches!(pods[0]["status"].as_str(), Some("running" | "ready")))
                .then_some(())
        }
    })
    .await;
    let t = Instant::now();
    none_for(
        &api,
        t,
        secs(8),
        "(c) a slot pinned to an unreachable machine",
    )
    .await;

    api.deploy(pod("fix", 3.0, 128)).await.ok();
    let ev = wait_events(&api, "capacity.needed", 1, 20, "the fixable pod").await;
    assert_eq!(
        ev[0]["data"]["pending_pods"],
        json!(1),
        "the pinned pod is counted: {}",
        ev[0]
    );
    assert!((cpu(&ev[0]["data"]["requested"]["cpu"]) - 3.0).abs() < 1e-9);
    f.c.heal(host);
    f.shutdown().await;
}

// ═════════════════════════════ leader changes and restarts ═════════════════════════════

/// FT-302 (a) [B]: the grace clock is committed state. The settings are committed through the
/// daemon's configuration interface (`SetClusterConfig`: grace 6 s); a shortage opens; the leader
/// is killed at 4 s: exactly one event, 6 s after `pending_since` plus the election and one tick
/// (a clock restarted by the new leader would fire after 10 s); the new leader holds the same
/// settings. Negative control: the bound is 9 s, a clock restarted at 4 s fires at 10.5 s or later.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft302_leader_killed_mid_grace_event_arrives_once_on_the_committed_clock() {
    let mut f = fleet(3, vec![worker(2.0)], T).await;
    set_config(&f, "capacity_grace", 6000).await;
    let t0 = now_ms();
    let api = f.api();
    api.deploy(pod("p", 3.0, 128)).await.ok();
    tokio::time::sleep(Duration::from_millis(4000)).await;
    let l = f.c.leader().await;
    f.c.kill(l).await;
    let api = f.api();
    let ev = wait_events(
        &api,
        "capacity.needed",
        1,
        30,
        "the event after the leader change",
    )
    .await;
    let e = &ev[0];
    assert!(
        ts(e) >= t0 + 6000 - 200,
        "emitted {} ms after the first pending pod, before the 6 s grace",
        ts(e) - t0
    );
    assert!(
        ts(e) <= t0 + 9000,
        "emitted {} ms after the first pending pod: the new leader restarted the grace clock",
        ts(e) - t0
    );
    let since = field_ms(&e["data"], "pending_since");
    assert!(
        (since - t0).abs() <= 2500,
        "pending_since {since} is the first pending time {t0}, not the new leader's"
    );
    stays_at(&api, "capacity.needed", 1, secs(5), "exactly one event").await;
    // The new leader's committed settings.
    let survivor = (0..3).find(|i| *i != l).unwrap();
    let rows = support::db::rows(
        &f.c.nodes[survivor].cfg.state_db(),
        "SELECT key || '=' || value FROM cluster_config ORDER BY key",
    )
    .unwrap();
    let flat: Vec<String> = rows
        .into_iter()
        .flatten()
        .map(|s| s.trim_matches('\'').to_string())
        .collect();
    assert!(
        flat.contains(&"capacity_grace=6000".to_string()),
        "{flat:?}"
    );
    assert!(
        flat.contains(&"capacity_repeat=9000".to_string()),
        "{flat:?}"
    );
    f.bounce(l).await;
    f.shutdown().await;
}

/// FT-302 (b) [B], COR-309: after a `capacity.needed` and a `machine.idle` were emitted, killing
/// the leader and restarting it duplicates neither (repeat 60 s so no legitimate re-emit falls in
/// the window), and the machine.idle episode keeps its `idle_since`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft302_no_duplicate_events_after_a_leader_change() {
    let t = Timing {
        repeat: secs(60),
        ..T
    };
    let mut f = fleet(4, vec![worker(2.0), worker(2.0)], t).await;
    let api = f.api();
    api.deploy(pod("p", 3.0, 128)).await.ok();
    let cap = wait_events(&api, "capacity.needed", 1, 20, "capacity.needed").await;
    let idle = wait_events(&api, "machine.idle", 2, 20, "two machine.idle").await;
    let l = f.c.leader().await;
    f.c.kill(l).await;
    let api = f.api();
    wait_until(secs(30), "a new leader answers", || {
        let api = api.clone();
        async move { events_try(&api, &["capacity.needed"]).await.map(|_| ()) }
    })
    .await;
    stays_at(
        &api,
        "capacity.needed",
        1,
        secs(10),
        "no duplicate capacity.needed",
    )
    .await;
    stays_at(
        &api,
        "machine.idle",
        2,
        secs(1),
        "no duplicate machine.idle",
    )
    .await;
    f.bounce(l).await;
    stays_at(
        &f.api(),
        "capacity.needed",
        1,
        secs(5),
        "after the old leader returned",
    )
    .await;
    stays_at(
        &f.api(),
        "machine.idle",
        2,
        secs(1),
        "after the old leader returned",
    )
    .await;
    // Same events, same ids, same episode.
    assert_eq!(needed(&f.api()).await, cap);
    assert_eq!(idle_events(&f.api()).await, idle);
    f.shutdown().await;
}

/// FT-302 (c) [B]: without a quorum nothing commits, so no capacity.needed or machine.idle appears
/// on any node while all three voters are cut off from each other for 10 s (the shortage and the
/// idle machine are both due inside the window); after the heal exactly one of each appears, and
/// the idle episode kept its `idle_since` (the clock was counted from committed state, not
/// restarted by the partition).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft302_no_quorum_no_events_then_one_each_from_committed_state() {
    let f = fleet(5, vec![worker(2.0)], T).await;
    set_config(&f, "capacity_grace", 6000).await;
    set_config(&f, "idle_after", 7000).await;
    let api = f.api();
    let t0 = now_ms();
    api.deploy(pod("p", 3.0, 128)).await.ok();
    let id = f.id(3);
    let since = wait_until(secs(20), "the worker's idle episode opens", || {
        let api = api.clone();
        let id = id.clone();
        async move { idle_since(&api, &id).await }
    })
    .await;
    // The shortage episode must be committed before quorum is cut: its open proposal, in flight
    // under the partition, would time out and `pending_since` would start at the heal (the idle
    // episode above is already open, so its wait returns at once). The committed `shortage`
    // row (read from the leader's state database, as `v2_restore.rs` does) is the signal; the
    // capacity task opens it within one `capacity_interval` of the pending pod.
    let leader = f.c.leader().await;
    wait_until(secs(20), "the shortage episode is committed", || async {
        let open = support::db::rows(
            &f.c.nodes[leader].cfg.state_db(),
            "SELECT id FROM shortage WHERE closed_at IS NULL",
        )
        .unwrap_or_default();
        (!open.is_empty()).then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_millis(500)).await;
    for i in 0..3 {
        f.c.partition(i);
    }
    let cut = Instant::now();
    while cut.elapsed() < secs(11) {
        for i in 0..3 {
            let v = f.v2(i);
            for ty in ["capacity.needed", "machine.idle"] {
                if let Some(e) = events_try(&v, &[ty]).await {
                    assert!(
                        e.is_empty(),
                        "node {i} shows {ty} without a quorum after {:?}: {:?}",
                        cut.elapsed(),
                        brief(&e)
                    );
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    for i in 0..3 {
        f.c.heal(i);
    }
    let healed = now_ms();
    let api = f.api();
    let cap = wait_events(
        &api,
        "capacity.needed",
        1,
        40,
        "capacity.needed after the heal",
    )
    .await;
    let idle = wait_events(&api, "machine.idle", 1, 40, "machine.idle after the heal").await;
    assert!(
        ts(&cap[0]) >= healed - 500 && ts(&idle[0]) >= healed - 500,
        "an event committed during the partition"
    );
    assert!(ts(&cap[0]) <= healed + 12_000 && ts(&idle[0]) <= healed + 12_000);
    let pending_since = field_ms(&cap[0]["data"], "pending_since");
    assert!(
        (pending_since - t0).abs() <= 2500,
        "pending_since {pending_since} vs {t0}: the episode was restarted"
    );
    assert_eq!(
        field_ms(&idle[0]["data"], "idle_since"),
        since / 1000 * 1000,
        "the idle clock was restarted"
    );
    stays_at(
        &api,
        "capacity.needed",
        1,
        secs(5),
        "one capacity.needed after the heal",
    )
    .await;
    stays_at(
        &api,
        "machine.idle",
        1,
        secs(1),
        "one machine.idle after the heal",
    )
    .await;
    f.shutdown().await;
}

/// RES-302 [B], FT-302: a restart of every controller, one after the other (each restart moves the
/// leader), neither duplicates the event nor loses the episode (repeat 60 s): after them the
/// shortage still has its id; when a machine with room joins the episode ends, so the next
/// shortage has a new id and the old id is never emitted again (an episode opened before a leader
/// change is closed by the new leader).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res302_restart_of_every_controller_keeps_the_episode_and_a_new_leader_closes_it() {
    let t = Timing {
        repeat: secs(60),
        ..T
    };
    let mut f = fleet(0, vec![worker(2.0)], t).await;
    let api = f.api();
    api.deploy(pod("p", 3.0, 128).scale(2)).await.ok();
    let ev = wait_events(&api, "capacity.needed", 1, 20, "capacity.needed").await;
    let id = sid(&ev[0]);
    for i in 0..3 {
        f.bounce(i).await;
    }
    f.c.wait_voters(3).await;
    let api = f.api();
    stays_at(
        &api,
        "capacity.needed",
        1,
        secs(6),
        "every controller restarted",
    )
    .await;

    // Room appears under a new leader: the episode ends.
    let l = f.c.leader().await;
    f.c.kill(l).await;
    let api = f.api();
    let invite = api.invite_with("worker", None, 600_000, 1, true).await;
    join_by_invite(&mut f, worker(8.0), &invite.value, None).await;
    wait_counts(&f.api(), "p", (2, 0), 40).await;
    tokio::time::sleep(secs(2)).await;
    let api = f.api();
    let n = events_try(&api, &["capacity.needed"]).await.unwrap().len();
    stays_at(&api, "capacity.needed", n, secs(4), "the closed episode").await;
    api.deploy(pod("q", 9.0, 128)).await.ok();
    let ev = wait_events(&api, "capacity.needed", n + 1, 30, "a new shortage").await;
    assert!(
        sh_n(&sid(&ev[n])) > sh_n(&id),
        "a new shortage after the old one was closed gets a new id: {id} then {}",
        sid(&ev[n])
    );
    f.bounce(l).await;
    f.shutdown().await;
}

// ═════════════════════════════ machine.idle ═════════════════════════════

/// COR-309 [B] (a): an empty worker has `idle_since` at once, no `machine.idle` before
/// `idle_after`, exactly one after it with the documented `data` (values equal to the fixture:
/// instance id and type, zone, labels), and nothing more for 2.5 more idle periods; the daemon
/// takes no action (machines stay active, no drain, removal or pod event). Controllers never
/// have `idle_since` or an event.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor309_empty_worker_idle_event_payload_timing_and_no_action() {
    let f = fleet_with(
        1,
        vec![worker(2.0).zone("eu-west-1a"), worker(2.0)],
        T,
        false,
    )
    .await;
    let api = f.api();
    let w0 = f.id(3);
    let w1 = f.id(4);
    api.label(&w0, json!({"capacity_type": "spot"})).await.ok();
    inject_cloud(
        &f,
        3,
        &worker(2.0).zone("eu-west-1a"),
        "i-0abc123",
        "t3.large",
    )
    .await;
    let machines_before = f.machines().await;
    let baseline = events_try(&api, &[]).await.unwrap().len();

    // `idle_since` is set when a worker first qualifies (here during the build, while the
    // committed idle_after is ten minutes): the clock is committed state, so no event exists
    // yet although the episodes are older than the 4 s the test commits next.
    let ids = wait_idle_set(&api, 2, 15, "both empty workers have idle_since").await;
    assert_eq!(
        ids,
        BTreeSet::from([w0.clone(), w1.clone()]),
        "controllers are never idle"
    );
    let since0 = idle_since(&api, &w0).await.unwrap();
    assert!(since0 <= now_ms(), "idle_since {since0} is in the future");
    let t = Instant::now();
    while t.elapsed() < Duration::from_millis(2500) {
        let e = events_try(&api, &["machine.idle"])
            .await
            .unwrap_or_default();
        assert!(
            e.is_empty(),
            "machine.idle before idle_after (10 min): {:?}",
            brief(&e)
        );
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    let released = now_ms();
    release_idle(&f, T).await;
    wait_events(&api, "machine.idle", 2, 15, "both machine.idle events").await;
    stays_at(
        &api,
        "machine.idle",
        2,
        secs(10),
        "one event per machine and episode",
    )
    .await;
    let events = idle_events(&api).await;
    let e = idle_of(&api, &w0).await;
    assert_eq!(e.len(), 1, "{:?}", brief(&events));
    let e = &e[0];
    assert_eq!(e["type"], "machine.idle");
    assert_eq!(e["machine_id"], json!(w0), "envelope machine_id: {e}");
    let d = &e["data"];
    assert_eq!(keys_of(d), idle_keys(), "documented data keys: {d}");
    assert_eq!(d["machine_id"], json!(w0));
    assert_eq!(d["instance_id"], json!("i-0abc123"));
    assert_eq!(d["instance_type"], json!("t3.large"));
    assert_eq!(d["zone"], json!("eu-west-1a"));
    assert_eq!(d["pods"], json!(0));
    assert_eq!(d["labels"], json!({"capacity_type": "spot"}));
    assert_eq!(d["machines"], json!(2));
    let ev_since = field_ms(d, "idle_since");
    assert_eq!(
        ev_since,
        since0 / 1000 * 1000,
        "idle_since is the Machine's, as ISO-8601 with second precision"
    );
    assert!(
        ts(e) - since0 >= 4000 - 100,
        "event {} ms after idle_since, before idle_after 4 s",
        ts(e) - since0
    );
    assert!(
        ts(e) <= released.max(since0 + 4000) + 3500,
        "event {} ms after idle_since: late for idle_after 4 s",
        ts(e) - since0
    );
    // The other worker: nulls where nothing is known.
    let e1 = &idle_of(&api, &w1).await[0]["data"];
    assert!(e1["instance_id"].is_null() && e1["instance_type"].is_null() && e1["zone"].is_null());
    assert_eq!(e1["labels"], json!({}));

    // No action: every machine still active and the same, no drain/left/pod events.
    let after = f.machines().await;
    assert_eq!(after.len(), machines_before.len());
    for m in &after {
        assert_eq!(m["status"], json!("active"), "{m}");
    }
    let all = events_try(&api, &[]).await.unwrap();
    let new: Vec<&Value> = all.iter().skip(baseline).collect();
    for ev in &new {
        let ty = ev["type"].as_str().unwrap();
        assert!(
            ty == "machine.idle",
            "the cluster did something besides reporting: {ev}"
        );
    }
    f.shutdown().await;
}

/// COR-309 [B] (b), (c): an episode that ends before `idle_after` emits nothing; an episode that
/// emitted ends when a pod lands (`idle_since` back to null, no new event while it is busy) and a
/// later episode emits one new event after its own `idle_after` (two events in all, different
/// `idle_since`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor309_episode_ends_when_a_pod_lands_and_a_later_one_emits_again() {
    let f = fleet_with(2, vec![worker(2.0)], T, false).await;
    let api = f.api();
    let w = f.id(3);
    release_idle(&f, T).await;
    wait_idle_set(&api, 1, 15, "the worker is idle").await;
    // (b) A pod lands after 1 s of a 4 s episode: the episode ends, no event.
    tokio::time::sleep(secs(1)).await;
    deploy_and_wait(&api, pod("x", 0.5, 128), (1, 0)).await;
    wait_until(secs(10), "idle_since is cleared", || {
        let (api, w) = (api.clone(), w.clone());
        async move { idle_since(&api, &w).await.is_none().then_some(()) }
    })
    .await;
    let t = Instant::now();
    while t.elapsed() < secs(7) {
        let e = events_try(&api, &["machine.idle"])
            .await
            .unwrap_or_default();
        assert!(
            e.is_empty(),
            "machine.idle for a machine whose episode ended: {:?}",
            brief(&e)
        );
        assert!(
            idle_since(&api, &w).await.is_none(),
            "idle_since set on a machine running a pod"
        );
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    // The pod leaves: a new episode, one event after its own idle_after.
    api.remove_app("x").await.ok();
    let reopened = wait_until(secs(15), "idle_since set again", || {
        let (api, w) = (api.clone(), w.clone());
        async move { idle_since(&api, &w).await }
    })
    .await;
    let ev = wait_events(&api, "machine.idle", 1, 15, "the first event").await;
    assert!(
        (3900..=7500).contains(&(ts(&ev[0]) - reopened)),
        "event {} ms into a 4 s episode",
        ts(&ev[0]) - reopened
    );
    let first = ev[0]["data"]["idle_since"].clone();
    stays_at(&api, "machine.idle", 1, secs(6), "one event per episode").await;

    // (c) After the event a pod lands (the episode ends) and leaves (a later episode): a second event.
    deploy_and_wait(&api, pod("x", 0.5, 128), (1, 0)).await;
    wait_until(secs(10), "idle_since is cleared again", || {
        let (api, w) = (api.clone(), w.clone());
        async move { idle_since(&api, &w).await.is_none().then_some(()) }
    })
    .await;
    stays_at(&api, "machine.idle", 1, secs(5), "busy: no event").await;
    api.remove_app("x").await.ok();
    let ev = wait_events(&api, "machine.idle", 2, 20, "the second event").await;
    assert_ne!(
        ev[1]["data"]["idle_since"], first,
        "a new episode has its own idle_since"
    );
    assert_eq!(ev[1]["data"]["machine_id"], json!(w));
    stays_at(&api, "machine.idle", 2, secs(9), "two events in all").await;
    f.shutdown().await;
}

/// COR-309 (packing): with pods that fit on fewer machines the scheduler's preference for full
/// machines leaves two of three workers empty: four single-pod apps share one machine, the other
/// two become idle (event each, `pods` 0) while the machine with the pods does not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor309_packing_lets_machines_empty_out_and_they_become_idle() {
    let f = fleet_with(3, vec![worker(4.0), worker(4.0), worker(4.0)], T, false).await;
    let api = f.api();
    for i in 0..4 {
        deploy_and_wait(&api, pod(&format!("s{i}"), 0.5, 128), (1, 0)).await;
    }
    let placed = f.placements().await;
    let hosts: BTreeSet<usize> = placed.values().flatten().copied().collect();
    assert_eq!(
        hosts.len(),
        1,
        "four small single-pod apps pack onto one machine: {placed:?}"
    );
    let busy = f.id(*hosts.iter().next().unwrap());
    release_idle(&f, T).await;
    let idle = wait_idle_set(&api, 2, 15, "the two empty workers are idle").await;
    assert!(
        !idle.contains(&busy),
        "the machine with the pods is not idle"
    );
    let ev = wait_events(
        &api,
        "machine.idle",
        2,
        20,
        "an event for each empty machine",
    )
    .await;
    let got: BTreeSet<String> = ev
        .iter()
        .map(|e| e["data"]["machine_id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(got, idle);
    for e in &ev {
        assert_eq!(e["data"]["pods"], json!(0));
    }
    stays_at(
        &api,
        "machine.idle",
        2,
        secs(6),
        "nothing for the busy machine",
    )
    .await;
    idle_set_stays(&api, &idle, secs(1), "the idle set").await;
    f.shutdown().await;
}

/// COR-310 [B] (a) and the plan's loop for `machine.idle`: three workers of 4 cores each running
/// one 2-core pod (spread: one per machine): removing any one fits, removing two does not, so
/// exactly one machine is reported (`idle_since` on one machine, one event with `pods` 1), never
/// two. The handler (the test) drains it and removes it: the evacuated pod runs elsewhere, the
/// other pods' containers are untouched, no pod fails, and the two machines left are not reported
/// on the strength of each other's room. Control: `cor310_two_machines_removable_together_*`
/// reports two with the same machinery.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor310_exactly_one_of_three_is_reported_and_the_handler_removes_it() {
    let f = fleet_with(4, vec![worker(4.0), worker(4.0), worker(4.0)], T, false).await;
    let api = f.api();
    deploy_and_wait(&api, pod("u", 2.0, 256).scale(3), (3, 0)).await;
    assert_eq!(f.placement("u").await, vec![3, 4, 5], "one pod per worker");
    let before = f.containers("u");
    release_idle(&f, T).await;

    let idle = wait_idle_set(&api, 1, 20, "exactly one machine is idle").await;
    let ev = wait_events(&api, "machine.idle", 1, 20, "its event").await;
    idle_set_stays(&api, &idle, secs(6), "never two").await;
    stays_at(&api, "machine.idle", 1, secs(1), "one event").await;
    let x = idle.iter().next().unwrap().clone();
    assert_eq!(ev[0]["data"]["machine_id"], json!(x));
    assert_eq!(ev[0]["data"]["pods"], json!(1));
    assert_eq!(ev[0]["data"]["machines"], json!(3));

    // The handler: drain, then remove.
    let x_idx = f.idx_of(&x).unwrap();
    let r = api.drain(&x, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let drain = wait_drain_over(&api, &x, 60).await;
    assert_eq!(drain["state"], json!("completed"), "{drain}");
    let r = api.remove_machine(&x, false).await;
    assert_eq!(r.ok()["removed"], json!(true));
    assert_eq!(machine(&api, &x).await.status, 404);
    wait_counts(&api, "u", (3, 0), 60).await;
    let after = f.containers("u");
    for (cid, node) in &before {
        if *node != x_idx {
            assert_eq!(
                after.get(cid),
                Some(node),
                "the pod of machine {node} was disturbed"
            );
        }
    }
    assert!(
        after.values().all(|n| *n != x_idx),
        "no pod left on the removed machine"
    );
    assert!(
        events_try(&api, &["pod.failed"]).await.unwrap().is_empty(),
        "a pod failed"
    );
    // The two machines left do not report on the strength of each other's room.
    idle_set_stays(&api, &BTreeSet::new(), secs(8), "after the removal").await;
    stays_at(
        &api,
        "machine.idle",
        1,
        secs(1),
        "no new event after the removal",
    )
    .await;
    assert_eq!(
        f.machines()
            .await
            .iter()
            .filter(|m| m["role"] == json!("worker"))
            .count(),
        2
    );
    f.shutdown().await;
}

/// COR-310 [B] (b), the control of the one above: three workers of 4 cores each running one 1-core
/// pod: any two are removable together (the third has 3 free cores for 2 pods) so both are
/// reported, not three.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor310_two_machines_removable_together_are_both_reported() {
    let f = fleet_with(5, vec![worker(4.0), worker(4.0), worker(4.0)], T, false).await;
    let api = f.api();
    deploy_and_wait(&api, pod("v", 1.0, 256).scale(3), (3, 0)).await;
    assert_eq!(f.placement("v").await, vec![3, 4, 5], "one pod per worker");
    release_idle(&f, T).await;
    let idle = wait_idle_set(&api, 2, 20, "two machines are idle").await;
    let ev = wait_events(&api, "machine.idle", 2, 20, "an event for each").await;
    let got: BTreeSet<String> = ev
        .iter()
        .map(|e| e["data"]["machine_id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(got, idle);
    assert!(ev.iter().all(|e| e["data"]["pods"] == json!(1)));
    idle_set_stays(&api, &idle, secs(6), "two, never three").await;
    stays_at(&api, "machine.idle", 2, secs(1), "two events").await;
    f.shutdown().await;
}

/// COR-310 [B] (f): a worker whose only pod runs on a single architecture that no other machine
/// has is never idle (its pod could not move), while the empty amd64 workers are; when a second
/// arm64 machine joins, one of the two arm64 machines becomes idle too (control: the architecture
/// check was the reason).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor310_a_pod_that_needs_an_architecture_nobody_else_has_pins_its_machine() {
    let mut f = fleet_with(
        0,
        vec![worker(2.0), worker(2.0), worker(2.0).arch("arm64")],
        T,
        false,
    )
    .await;
    let api = f.api();
    f.c.world
        .set_platforms("docker.io/fixture/arm:1", &["arm64"]);
    deploy_and_wait(&api, pod("arm", 0.5, 128).image("fixture/arm:1"), (1, 0)).await;
    assert_eq!(f.placement("arm").await, vec![5]);
    release_idle(&f, T).await;
    let idle = wait_idle_set(&api, 2, 20, "the two empty amd64 workers are idle").await;
    assert_eq!(idle, BTreeSet::from([f.id(3), f.id(4)]));
    wait_events(&api, "machine.idle", 2, 20, "their events").await;
    idle_set_stays(&api, &idle, secs(6), "the arm64 machine is not idle").await;

    // Control: a second arm64 machine can take the pod.
    let invite = api.invite_with("worker", None, 600_000, 1, true).await;
    join_by_invite(&mut f, worker(2.0).arch("arm64"), &invite.value, None).await;
    let idle = wait_idle_set(&api, 3, 30, "one arm64 machine is idle now").await;
    let arm_idle: Vec<&String> = idle
        .iter()
        .filter(|m| **m == f.id(5) || **m == f.id(6))
        .collect();
    assert_eq!(
        arm_idle.len(),
        1,
        "exactly one of the two arm64 machines: {idle:?}"
    );
    f.shutdown().await;
}

/// COR-310 [B] (d): a machine holding a local persistent volume is never idle: first while its
/// pod runs (the pod could move, the volume cannot), then after the app was removed with the
/// volume retained (the machine is empty). The other empty workers are idle (control).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor310_machine_with_a_local_persistent_volume_is_never_idle() {
    let f = fleet_with(1, vec![worker(2.0), worker(2.0), worker(2.0)], T, false).await;
    let api = f.api();
    f.c.world
        .set_platforms("docker.io/fixture/vol:1", &["amd64"]);
    let mut app = pod("vol", 0.5, 128).image("fixture/vol:1").volume(
        "/data",
        "data",
        "persistent",
        Some(GIB),
    );
    app.0["volumes"]["/data"]["retain"] = json!(true);
    deploy_and_wait(&api, app, (1, 0)).await;
    let host = f.placement("vol").await[0];
    let host_id = f.id(host);
    let others: BTreeSet<String> = (3..6).filter(|i| *i != host).map(|i| f.id(i)).collect();
    release_idle(&f, T).await;
    let idle = wait_idle_set(&api, 2, 20, "the empty workers are idle").await;
    assert_eq!(
        idle, others,
        "the host of the volume is not idle while its pod runs"
    );
    wait_events(&api, "machine.idle", 2, 20, "their events").await;
    idle_set_stays(&api, &idle, secs(5), "while the pod runs").await;

    // The app goes, the volume stays (retained): the machine is empty but pinned.
    api.remove_app("vol").await.ok();
    wait_until(secs(30), "the pod is gone", || {
        let f = &f;
        async move { f.containers("vol").is_empty().then_some(()) }
    })
    .await;
    idle_set_stays(
        &api,
        &idle,
        secs(10),
        "a retained local volume pins its machine",
    )
    .await;
    let e = idle_events(&api).await;
    assert!(
        e.iter().all(|e| e["data"]["machine_id"] != json!(host_id)),
        "an event for the machine holding the volume: {:?}",
        brief(&e)
    );
    f.shutdown().await;
}

/// COR-309 [B]: a machine running a cron run is not idle (the run cannot be moved); the other
/// empty worker is (control).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor309_machine_running_a_cron_run_is_never_idle() {
    let f = fleet_with(2, vec![worker(2.0), worker(2.0)], T, false).await;
    let api = f.api();
    api.put("/v2/crons/cj", cron_json("cj", 0.5, 128))
        .await
        .ok();
    let run = api.post("/v2/crons/cj/runs", json!({})).await;
    assert_eq!(run.status, 201, "{}", run.summary());
    let run_id = run.json["id"].as_str().unwrap().to_string();
    wait_until(secs(30), "the run is running", || {
        let (api, id) = (api.clone(), run_id.clone());
        async move {
            (api.get(&format!("/v2/runs/{id}")).await.json["state"] == json!("running"))
                .then_some(())
        }
    })
    .await;
    let host =
        f.c.world
            .running()
            .into_iter()
            .find(|c| c.spec.image.0.contains("fixture/cj"))
            .expect("the run's container")
            .machine;
    assert!(host == 3 || host == 4, "the run is on a worker: {host}");
    let other = f.id(if host == 3 { 4 } else { 3 });
    release_idle(&f, T).await;
    let idle = wait_idle_set(&api, 1, 20, "the empty worker is idle").await;
    assert_eq!(
        idle,
        BTreeSet::from([other]),
        "the machine running the cron run is not idle"
    );
    wait_events(&api, "machine.idle", 1, 20, "its event").await;
    idle_set_stays(&api, &idle, secs(6), "while the run goes on").await;
    stays_at(&api, "machine.idle", 1, secs(1), "one event").await;
    api.post(&format!("/v2/runs/{run_id}:cancel"), json!({}))
        .await;
    f.shutdown().await;
}

/// COR-309: a draining machine is never reported idle, even though it is empty: the other empty
/// worker is (control). A drained machine stays `draining` until removed (DECISIONS 13).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor309_draining_machine_is_never_idle() {
    let f = fleet_with(3, vec![worker(2.0), worker(2.0)], T, false).await;
    let api = f.api();
    let (w0, w1) = (f.id(3), f.id(4));
    let r = api.drain(&w0, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    assert_eq!(
        wait_drain_over(&api, &w0, 30).await["state"],
        json!("completed")
    );
    release_idle(&f, T).await;
    let idle = wait_idle_set(&api, 1, 20, "the other worker is idle").await;
    assert_eq!(idle, BTreeSet::from([w1.clone()]));
    wait_events(&api, "machine.idle", 1, 20, "its event").await;
    idle_set_stays(&api, &idle, secs(6), "the draining machine stays out").await;
    let e = idle_events(&api).await;
    assert!(
        e.iter().all(|e| e["data"]["machine_id"] == json!(w1)),
        "{:?}",
        brief(&e)
    );
    assert_eq!(machine(&api, &w0).await.ok()["status"], json!("draining"));
    f.shutdown().await;
}

/// COR-309 [B], COR-310 [B], COR-016 [B]: a machine that is the target of a drain move (it holds
/// the move copy of a slot whose draining copy still runs elsewhere) is not reported idle: not
/// while both copies exist (the draining copy is not a copy that "stays", so the target holds the
/// only pod that must live on) and not after the draining copy was retired. The draining machine
/// is not idle either. The idle clock is released only after the move copy exists, so a target
/// that was empty before the drain (and idle) has its episode ended by the move copy, and an
/// episode opened again would report after `idle_after` (4 s). Negative control: when the app is
/// removed the same machine, now empty, is reported idle by the same machinery within the same
/// window, and the draining machine still is not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor309_the_target_of_a_drain_move_is_never_reported_idle() {
    let f = fleet_with(0, vec![worker(2.0), worker(2.0)], T, false).await;
    let api = f.api();
    deploy_and_wait(&api, pod("mv", 1.0, 128), (1, 0)).await;
    wait_pods_ready(&api, "mv", 1).await;
    let host = f.placement("mv").await[0];
    let target = if host == 3 { 4 } else { 3 };
    let (x, y) = (f.id(host), f.id(target));
    let r = api.drain(&x, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    // Both copies run at once (the surge): the pod is on both machines.
    let both = wait_until(
        secs(20),
        "the move copy runs next to the draining copy",
        || {
            let f = &f;
            async move {
                let c = f.containers("mv");
                (c.len() == 2).then_some(c)
            }
        },
    )
    .await;
    assert_eq!(
        both.values().copied().collect::<BTreeSet<_>>(),
        BTreeSet::from([host, target]),
        "one copy on each worker: {both:?}"
    );
    // The copy ended the target's idle episode; nothing reports idle from here on.
    wait_idle_set(&api, 0, 10, "the move copy ended the target's idle episode").await;
    release_idle(&f, T).await;
    // 12 s hold: more than idle_after twice, and across the 10 s the draining copy lives on.
    idle_set_stays(
        &api,
        &BTreeSet::new(),
        secs(12),
        "the target of a move is not idle",
    )
    .await;
    stays_at(
        &api,
        "machine.idle",
        0,
        secs(1),
        "no machine.idle for the target",
    )
    .await;
    let done = wait_drain_over(&api, &x, 60).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    let after = f.containers("mv");
    assert_eq!(
        after.values().copied().collect::<Vec<_>>(),
        vec![target],
        "the draining copy was retired: {after:?}"
    );
    idle_set_stays(
        &api,
        &BTreeSet::new(),
        secs(6),
        "the target holds the pod after the move",
    )
    .await;
    assert!(
        idle_events(&api).await.is_empty(),
        "a machine.idle for a machine of the move: {:?}",
        brief(&idle_events(&api).await)
    );

    // Control: with the app gone the target is empty and is reported by the same task.
    api.remove_app("mv").await.ok();
    let idle = wait_idle_set(&api, 1, 20, "the empty target is idle").await;
    assert_eq!(
        idle,
        BTreeSet::from([y.clone()]),
        "the draining {x} is never idle"
    );
    let ev = wait_events(&api, "machine.idle", 1, 20, "its event").await;
    assert_eq!(ev[0]["data"]["machine_id"], json!(y));
    assert_eq!(ev[0]["data"]["pods"], json!(0));
    f.shutdown().await;
}

/// COR-308 [B], RES-302, COR-016: the move copies of a drain are no shortage. Three workers of
/// 2 cores run one 1-core pod each; draining one places a move copy on another (1 core free on
/// each): for 14 s (grace 3 s, repeat 9 s) no `capacity.needed` is committed, while both copies
/// of the slot exist and after the draining copy is retired. Negative control, same cluster: a
/// pod that fits nowhere (3 cores) right after is reported at once, with `pending_pods` 1: only
/// it (the move copy that has room, and the slot that is moved, add nothing).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_move_copies_that_have_room_raise_no_capacity_needed() {
    let f = fleet(1, vec![worker(2.0), worker(2.0), worker(2.0)], T).await;
    let api = f.api();
    deploy_and_wait(&api, pod("mv", 1.0, 128).scale(3), (3, 0)).await;
    assert_eq!(f.placement("mv").await, vec![3, 4, 5], "one pod per worker");
    wait_pods_ready(&api, "mv", 3).await;
    let x = f.id(3);
    let started = Instant::now();
    let r = api.drain(&x, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let both = wait_until(
        secs(20),
        "the move copy runs next to the draining copy",
        || {
            let f = &f;
            async move {
                let c = f.containers("mv");
                (c.len() == 4).then_some(c)
            }
        },
    )
    .await;
    assert_eq!(
        both.values().filter(|n| **n == 3).count(),
        1,
        "the draining copy runs: {both:?}"
    );
    none_for(
        &api,
        started,
        secs(14),
        "move copies with room are no shortage",
    )
    .await;
    let done = wait_drain_over(&api, &x, 60).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    let after = f.containers("mv");
    assert_eq!(after.len(), 3, "three pods again: {after:?}");
    assert!(after.values().all(|n| *n != 3), "{after:?}");
    stays_at(&api, "capacity.needed", 0, secs(4), "after the drain").await;

    // Control: the event machinery sees a real shortage, and counts only that pod.
    api.deploy(pod("huge", 3.0, 128)).await.ok();
    let ev = wait_events(&api, "capacity.needed", 1, 20, "the real shortage").await;
    let d = &ev[0]["data"];
    assert_eq!(d["pending_pods"], json!(1), "{d}");
    assert!((cpu(&d["requested"]["cpu"]) - 3.0).abs() < 1e-9, "{d}");
    f.shutdown().await;
}

// ═════════════════════════════ the loop and the cluster's restraint ═════════════════════════════

/// The plan's loop for `capacity.needed`: the handler (the test) reads the event, sizes a machine
/// from `largest_pod`, calls `machines.invite`, and a host joins with the token. Two pods of 3
/// cores and workers of 2: the first machine (4 cores) takes one pod, the join re-emits (same
/// shortage, `machines` 2, pending 1) and the handler is asked again; the second machine takes
/// the other; the shortage closes with no further event.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn loop_a_handler_answers_capacity_needed_by_inviting_and_joining_until_it_closes() {
    let mut f = fleet(4, vec![worker(2.0)], T).await;
    let api = f.api();
    api.deploy(pod("big", 3.0, 128).scale(2)).await.ok();
    let mut ev = wait_events(&api, "capacity.needed", 1, 20, "capacity.needed").await;
    let id = sid(&ev[0]);
    let mut handled = 1;
    for round in 0..2 {
        let d = &ev[ev.len() - 1]["data"];
        assert_eq!(sid(&ev[ev.len() - 1]), id, "round {round}");
        assert_eq!(
            d["joining"],
            json!(0),
            "no invite is open when the handler is asked"
        );
        // Size the machine from the event: the smallest worker that fits the largest pod.
        let need = cpu(&d["largest_pod"]["cpu"]);
        assert!((need - 3.0).abs() < 1e-9);
        let invite = api.invite_with("worker", None, 600_000, 1, true).await;
        // The invite is `joining` for the next event.
        join_by_invite(&mut f, worker(4.0), &invite.value, None).await;
        if round == 0 {
            // One pod placed, one still pending: the join re-emits, same episode.
            wait_counts(&api, "big", (1, 1), 30).await;
            // A Repeat re-emit of the old shortage may land before the join's: the one the
            // handler acts on is the first that sees the new machine.
            ev = wait_until(secs(20), "the join re-emit (machines 2)", || {
                let api = api.clone();
                async move {
                    let all = needed(&api).await;
                    all.iter()
                        .any(|e| e["data"]["machines"] == json!(2))
                        .then_some(all)
                }
            })
            .await;
            let last = ev.last().unwrap();
            assert_eq!(last["data"]["machines"], json!(2), "{last}");
            // The Join re-emit is computed when the machine joins: before or after the scheduler
            // has placed the first pod on it.
            assert!(
                matches!(last["data"]["pending_pods"].as_u64(), Some(1 | 2)),
                "{last}"
            );
            handled = 2;
        }
    }
    wait_counts(&api, "big", (2, 0), 40).await;
    assert_eq!(handled, 2);
    let n = events_try(&api, &["capacity.needed"]).await.unwrap().len();
    stays_at(&api, "capacity.needed", n, secs(5), "the shortage closed").await;
    f.shutdown().await;
}

/// The cluster itself never adds or removes a machine: with a shortage (a pod no machine fits) and
/// two idle workers reported, 20 s pass (two re-emits of the shortage): the machines are the same,
/// all active, and no machine.joined, machine.left, machine.drained or machine.lost appears.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_cluster_never_adds_or_removes_a_machine_by_itself() {
    let f = fleet(5, vec![worker(2.0), worker(2.0)], T).await;
    let api = f.api();
    let before: BTreeSet<String> = f
        .machines()
        .await
        .iter()
        .map(|m| m["id"].as_str().unwrap().to_string())
        .collect();
    let baseline = events_try(&api, &[]).await.unwrap().len();
    api.deploy(pod("big", 3.0, 128)).await.ok();
    wait_events(&api, "capacity.needed", 1, 20, "capacity.needed").await;
    wait_events(&api, "machine.idle", 2, 20, "machine.idle x2").await;
    wait_events(
        &api,
        "capacity.needed",
        3,
        40,
        "two repeats of the shortage",
    )
    .await;
    let after = f.machines().await;
    let ids: BTreeSet<String> = after
        .iter()
        .map(|m| m["id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(ids, before, "a machine appeared or disappeared");
    assert!(
        after.iter().all(|m| m["status"] == json!("active")),
        "{after:?}"
    );
    let all = events_try(&api, &[]).await.unwrap();
    for e in all.iter().skip(baseline) {
        let ty = e["type"].as_str().unwrap();
        assert!(
            !ty.starts_with("machine.") || ty == "machine.idle",
            "the cluster acted on a machine: {e}"
        );
    }
    f.shutdown().await;
}

// ═════════════════════════════ secrets in events ═════════════════════════════

/// SEC-301 [B]: join tokens appear only in the issuance answer. A shortage with `joining` > 0
/// (invites with sentinel token values issued) and a `machine.idle` are emitted; every readable
/// answer (all events, tokens list, machines, apps, status, info), the watch stream and the
/// tables of every controller's state database contain none of the tokens' values, their payloads
/// or bearer secrets, nor the admin key. Negative control: the scanner flags the issuance answer.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec301_events_and_answers_never_carry_join_tokens_or_keys() {
    let f = fleet(0, vec![worker(2.0)], T).await;
    let api = f.api();
    let a = api.invite_with("worker", None, 600_000, 2, true).await;
    let b = api
        .invite_with("worker", Some(json!({"tier": "x"})), 600_000, 1, true)
        .await;
    let c = api.invite_with("controller", None, 600_000, 1, true).await;
    api.deploy(pod("big", 3.0, 128)).await.ok();
    let cap = wait_events(&api, "capacity.needed", 1, 20, "capacity.needed").await;
    assert_eq!(
        cap[0]["data"]["joining"],
        json!(3),
        "uses left on the two worker invites"
    );
    wait_events(&api, "machine.idle", 1, 20, "machine.idle").await;

    let mut needles: Vec<String> = Vec::new();
    for t in [&a, &b, &c] {
        needles.extend(secret_parts(&t.value));
    }
    assert!(
        needles.len() >= 9,
        "token value, payload and bearer for each: {needles:?}"
    );
    needles.push(admin_credential(&f.c));
    let mut stacks = everything_readable(&api).await;
    let watch = api
        .raw_stream(
            "/v2/events",
            &[("cursor", "0"), ("follow", "true")],
            5,
            secs(3),
        )
        .await;
    stacks.push(("watch stream".into(), watch.text()));
    for i in 0..3 {
        let dump = support::db::dump(&f.c.nodes[i].cfg.state_db()).expect("state db");
        for (table, rows) in dump {
            stacks.push((format!("node {i} table {table}"), rows.join("\n")));
        }
    }
    let leaks = scan(&stacks, &needles);
    assert!(leaks.is_empty(), "join token or key found in: {leaks:?}");
    let list = api.get("/v2/tokens").await.ok();
    for t in list["items"].as_array().unwrap() {
        assert!(t["value"].is_null() && t["bootstrap"].is_null(), "{t}");
    }
    // Negative control: the scanner flags the one place a token is allowed to appear.
    let issuance = vec![("issuance answer".to_string(), a.json.to_string())];
    assert_eq!(
        scan(&issuance, &needles),
        vec!["issuance answer".to_string()]
    );
    f.shutdown().await;
}

// ═════════════════════════════ the bootstrap script ═════════════════════════════

fn sh_n_ok(script: &str) -> (bool, String) {
    let dir = tempfile::tempdir().unwrap();
    let p = dir.path().join("s.sh");
    std::fs::write(&p, script).unwrap();
    let out = std::process::Command::new("/bin/sh")
        .arg("-n")
        .arg(&p)
        .output()
        .unwrap();
    (
        out.status.success(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

/// The plan's `Token.bootstrap` (v2.md §11.4, §11.6; DECISIONS 5): a POSIX `sh` script (`sh -n`
/// passes; the shebang says `sh`; a deliberately broken script fails `sh -n`: control) that names
/// this cluster (id), its address (the peer to join through) and the token, the default release
/// URL of the daemon's version and `NCA_INSTALL_URL`, `nca-linux-<arch>` and `SHA256SUMS`, runs
/// `nca install` and `nca join --token-stdin`, and holds no other secret (not the admin key). The
/// controller invite's script names the role. The token appears nowhere else in any response or
/// event, and the tokens list shows no value.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn bootstrap_script_is_valid_sh_names_the_cluster_and_holds_only_the_token() {
    let s = scripts().await;
    for (name, script) in [
        ("worker", &s.worker_script),
        ("controller", &s.controller_script),
    ] {
        let (ok, err) = sh_n_ok(script);
        assert!(ok, "{name} script: sh -n: {err}\n{script}");
        assert!(
            script.starts_with("#!/bin/sh\n"),
            "{name}: {}",
            script.lines().next().unwrap_or("")
        );
    }
    assert!(
        !sh_n_ok("if then fi (").0,
        "control: sh -n rejects a broken script"
    );
    let w = &s.worker_script;
    assert!(
        w.contains(&s.cluster_id) && !s.cluster_id.is_empty(),
        "the cluster id"
    );
    assert!(
        w.contains(&s.peer),
        "the address of the cluster {} in:\n{w}",
        s.peer
    );
    assert_eq!(
        w.matches(&s.worker_token).count(),
        1,
        "the token appears once"
    );
    for needle in [
        "NCA_INSTALL_URL",
        "nca-linux-",
        "SHA256SUMS",
        "nca install",
        "nca join",
        "--token-stdin",
    ] {
        assert!(w.contains(needle), "{needle} in:\n{w}");
    }
    assert!(
        w.contains("https://github.com/nabedra/container-apps/releases/download/v$NCA_VERSION")
            && w.contains(&format!("NCA_VERSION='{}'", s.version)),
        "default release URL of version {}:\n{w}",
        s.version
    );
    assert!(!w.contains(&s.admin_key), "the script holds the admin key");
    assert!(!w.contains("admin"), "nothing about admin credentials");
    assert!(w.contains("worker"));
    let k = &s.controller_script;
    assert!(k.contains("controller") && k.contains(&s.controller_token));
    assert!(!k.contains(&s.worker_token) && !w.contains(&s.controller_token));
    assert_eq!(s.worker_json["bootstrap"], json!(s.worker_script));
    // The token is in no other answer or event.
    let mut needles = secret_parts(&s.worker_token);
    needles.extend(secret_parts(&s.controller_token));
    let leaks = scan(&s.readable, &needles);
    assert!(leaks.is_empty(), "token found in: {leaks:?}");
    // Negative control for the scanner.
    let planted = vec![("planted".to_string(), format!("x {} y", s.worker_token))];
    assert_eq!(scan(&planted, &needles), vec!["planted".to_string()]);
}

/// A host without `nca`: the script downloads `nca-linux-<arch>` and `SHA256SUMS` from
/// `NCA_INSTALL_URL` (a local file server; `uname` and `install` are stubs, `PATH` is a sandbox,
/// nothing is written outside it), verifies the checksum, installs, runs `nca install`, and joins
/// with `nca join --peer <this cluster> --token-stdin` with the token on standard input only
/// (not in any argument, not in the output). `x86_64` downloads the amd64 file and `aarch64` the
/// arm64 one (so a build that always downloads amd64 fails the second half).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn bootstrap_downloads_verifies_installs_and_joins_for_each_architecture() {
    let s = scripts().await;
    let host_nca = std::path::Path::new("/usr/local/bin/nca");
    let host_before = host_nca.exists();
    let amd = stub_nca("amd64");
    let arm = stub_nca("arm64");
    for (uname, want, other) in [("x86_64", "amd64", "arm64"), ("aarch64", "arm64", "amd64")] {
        let srv = FileServer::start().await;
        srv.put("/nca-linux-amd64", amd.clone());
        srv.put("/nca-linux-arm64", arm.clone());
        srv.put(
            "/SHA256SUMS",
            sums(&[("nca-linux-amd64", &amd), ("nca-linux-arm64", &arm)]),
        );
        let sb = Sandbox::new(false, Some(uname));
        assert!(!sb.has_nca());
        let run = sb.run(&s.worker_script, Some(&srv.url()));
        assert_eq!(run.code, Some(0), "{uname}: {run:?}\nlog: {}", sb.log());
        let hits = srv.hits();
        assert!(
            hits.iter()
                .any(|h| h.starts_with(&format!("GET /nca-linux-{want} "))),
            "{hits:?}"
        );
        assert!(
            hits.iter().any(|h| h.starts_with("GET /SHA256SUMS ")),
            "{hits:?}"
        );
        assert!(
            !hits
                .iter()
                .any(|h| h.contains(&format!("nca-linux-{other}"))),
            "{hits:?}"
        );
        let log = sb.log();
        let lines: Vec<&str> = log.lines().collect();
        assert_eq!(lines.len(), 3, "install, nca install, nca join: {log}");
        assert!(
            lines[0].starts_with("install ") && lines[0].contains("/usr/local/bin/nca"),
            "{log}"
        );
        assert_eq!(lines[1], "nca install", "{log}");
        assert_eq!(
            lines[2],
            format!("nca join --peer {} --token-stdin", s.peer),
            "{log}"
        );
        assert_eq!(
            sb.joined_stdin().as_deref(),
            Some(format!("{}\n", s.worker_token).as_str())
        );
        assert!(
            !log.contains(&s.worker_token)
                && !run.stdout.contains(&s.worker_token)
                && !run.stderr.contains(&s.worker_token),
            "the token leaked outside standard input"
        );
        assert!(
            std::fs::read_to_string(sb.bin.join("nca"))
                .unwrap()
                .contains(want),
            "the {want} file was installed"
        );
    }
    assert_eq!(
        host_nca.exists(),
        host_before,
        "the host's /usr/local/bin/nca changed"
    );
}

/// The script refuses to install on a missing or wrong checksum (fail closed): `SHA256SUMS` with
/// another hash, with no line for the file, absent (404), and a file changed after the sums were
/// made: exit non-zero, nothing installed, `nca join` never runs, the token is not printed. Control:
/// the same flow with the right sums (and the `*name` binary-mode form) installs and joins, so the
/// refusals are the checksum's doing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn bootstrap_refuses_to_install_on_a_missing_or_wrong_checksum() {
    let s = scripts().await;
    let good = stub_nca("amd64");
    let mut tampered = good.clone();
    tampered.extend_from_slice(b"# tampered\n");
    let wrong = format!("{}  nca-linux-amd64\n", "f".repeat(64)).into_bytes();
    let other_entry = format!("{}  nca-linux-arm64\n", sha256_hex(&good)).into_bytes();
    let binary_mode = format!("{} *nca-linux-amd64\n", sha256_hex(&good)).into_bytes();
    let right = sums(&[("nca-linux-amd64", &good)]);
    // (name, served binary, SHA256SUMS or None for 404, installs?)
    let cases: Vec<(&str, Vec<u8>, Option<Vec<u8>>, bool)> = vec![
        ("wrong hash", good.clone(), Some(wrong), false),
        (
            "no line for the file",
            good.clone(),
            Some(other_entry),
            false,
        ),
        ("no SHA256SUMS", good.clone(), None, false),
        (
            "file changed after the sums",
            tampered,
            Some(right.clone()),
            false,
        ),
        ("control: right sums", good.clone(), Some(right), true),
        (
            "control: binary-mode sums",
            good.clone(),
            Some(binary_mode),
            true,
        ),
    ];
    for (name, bin, sum, installs) in cases {
        let srv = FileServer::start().await;
        srv.put("/nca-linux-amd64", bin);
        if let Some(sum) = sum {
            srv.put("/SHA256SUMS", sum);
        }
        let sb = Sandbox::new(false, Some("x86_64"));
        let run = sb.run(&s.worker_script, Some(&srv.url()));
        let log = sb.log();
        assert!(
            !run.stdout.contains(&s.worker_token) && !run.stderr.contains(&s.worker_token),
            "{name}: token printed"
        );
        if installs {
            assert_eq!(run.code, Some(0), "{name}: {run:?}\n{log}");
            assert!(sb.has_nca() && log.contains("nca join"), "{name}: {log}");
        } else {
            assert_ne!(
                run.code,
                Some(0),
                "{name}: the script went on: {run:?}\n{log}"
            );
            assert!(!sb.has_nca(), "{name}: nca was installed");
            assert!(
                !log.contains("install") && !log.contains("nca join"),
                "{name}: {log}"
            );
            assert!(sb.joined_stdin().is_none(), "{name}: the token was used");
        }
    }
}

/// A host that already has `nca` is not downloaded to and not reinstalled: nothing is fetched
/// (`NCA_INSTALL_URL` points at a server that records requests), the present `nca` is run for
/// `install` and `join --peer <cluster> --token-stdin` with the token on standard input.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn bootstrap_uses_an_nca_that_is_already_present() {
    let s = scripts().await;
    let srv = FileServer::start().await;
    let sb = Sandbox::new(true, None);
    let run = sb.run(&s.worker_script, Some(&srv.url()));
    assert_eq!(run.code, Some(0), "{run:?}\n{}", sb.log());
    assert!(
        srv.hits().is_empty(),
        "downloaded although nca is present: {:?}",
        srv.hits()
    );
    let log = sb.log();
    assert_eq!(
        log.lines().collect::<Vec<_>>(),
        vec![
            "nca install".to_string(),
            format!("nca join --peer {} --token-stdin", s.peer)
        ],
        "{log}"
    );
    assert_eq!(
        sb.joined_stdin().as_deref(),
        Some(format!("{}\n", s.worker_token).as_str())
    );
}
