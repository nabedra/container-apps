//! The read side of pods that are wanted and not placed, and of a stopped app's pods
//! (decision 31; v2.md §9 `Pod`, `AppStatus`, §11.2, §13.2; plan `cluster/app.md` `Pod`,
//! `PodState`, `AppStatus`): `apps.pods` lists every pod the app should run that has no machine
//! (`machine_id: null`, status `pending`, the reason in `message`, an id that is stable while it
//! waits and is never the id of a placed pod), `AppStatus.message` carries the reason of the
//! first one, `machines.pods` lists placed pods only, a log request for a pending pod is `404`,
//! the list pages with its pending entries, and a pod that is released because its app was
//! stopped reads `stopped` (never `draining`) in `apps.pods` and in `machines.pods`.
//!
//! Rubric records: COR-306 (`Pod.message` and `AppStatus.message` carry the reason a pod is
//! pending: cpu, memory, disk or architecture), EDGE-020 (a pending pod is placed when room
//! appears), COR-314 (the zone of an external disk), FT-304 (the machine of a local volume is
//! unreachable or gone), EDGE-304 (pods pending for reasons a new machine cannot fix), COR-035
//! (every pod of a stopped app reports `stopped`), COR-062 (logs of a pod).
//! Test ids 110-117 (the lanes of `support/v2_volumes.rs`, which the volume cases need); every
//! test of this file takes its fleet through [`fleet`] so the address ranges never collide.
//!
//! A pod pending for lack of room is a negative control for the placed ones in the same list: a
//! build that lists nothing for it fails the first assertions, one that lists a pending entry
//! for every replica of a rollout fails the count of one surge pod.

#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_volumes.rs"]
mod vol;

use mach::*;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::{Duration, Instant};
use support::cluster::LONG;
use support::v2::*;
use support::wait_until;
use vol::*;

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// How long after the answer of `apps.stop` a pod may still read its old status (the controller's
/// reaction before it begins the release). v2.md §9 puts `stopped` at "from the stop", so the lag
/// is measured and reported; a pod that is not `stopped` after this window fails.
const STOP_LAG: Duration = Duration::from_millis(1500);

/// Three controllers (the given specs, all of them take pods) plus workers, lane `lane_no`.
async fn fleet(lane_no: usize, specs: Vec<Spec>) -> Fleet {
    mach::set_first_id(vol::FIRST_ID);
    Fleet::exact(lane_no, specs, 3).await
}

/// (placed, pending) entries of a pod list.
fn split(pods: &[Value]) -> (Vec<Value>, Vec<Value>) {
    pods.iter()
        .cloned()
        .partition(|p| !p["machine_id"].is_null())
}

/// `id@machine/generation/status` of every entry, in listing order.
fn brief(pods: &[Value]) -> String {
    pods.iter()
        .map(|p| {
            format!(
                "{}@{}/g{}/{}",
                p["id"].as_str().unwrap_or("?"),
                p["machine_id"].as_str().unwrap_or("-"),
                p["generation"],
                p["status"].as_str().unwrap_or("?")
            )
        })
        .collect::<Vec<_>>()
        .join(" ")
}

fn ids_of(pods: &[Value]) -> Vec<String> {
    pods.iter()
        .map(|p| p["id"].as_str().expect("pod id").to_string())
        .collect()
}

/// Waits until `app` lists `placed` placed and `pending` pending pods; returns the list.
async fn wait_listing(f: &Fleet, app: &str, placed: usize, pending: usize) -> Vec<Value> {
    let start = Instant::now();
    loop {
        let pods = f.api().pods(app).await;
        let (p, q) = split(&pods);
        if p.len() == placed && q.len() == pending {
            return pods;
        }
        if start.elapsed() > LONG {
            panic!(
                "{app}: wanted {placed} placed and {pending} pending pods, the list is {pods:?}; \
                 placements {:?}",
                f.placements().await
            );
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

/// Every field of a pending pod (v2.md §9 "Pending pods").
fn assert_pending_pod(p: &Value, app: &str, slot: u32, generation: &Value, t0: i64) {
    assert_eq!(p["id"], json!(format!("{app}:{slot}:pending")), "{p}");
    assert_eq!(p["app_id"], json!(app), "{p}");
    assert_eq!(p["kind"], json!("app"), "{p}");
    assert!(p["machine_id"].is_null(), "{p}");
    assert_eq!(p["status"], json!("pending"), "{p}");
    assert_eq!(p["ready"], json!(false), "{p}");
    assert_eq!(p["addresses"], json!([]), "{p}");
    assert!(
        p["cpu_usage"].is_null() && p["memory_usage"].is_null(),
        "{p}"
    );
    assert_eq!(
        &p["generation"], generation,
        "the app's current generation: {p}"
    );
    let image = p["image"].as_str().unwrap_or("");
    assert!(
        image.contains("fixture/") && image.contains("@sha256:"),
        "the pinned reference it will run: {p}"
    );
    let created = p["created_at"].as_i64().expect("created_at");
    assert!(
        created >= t0 - 1_000 && created <= now_ms() + 5_000,
        "created_at is the time of the answer, not 0: {p}"
    );
    assert!(p["message"].as_str().is_some_and(|m| !m.is_empty()), "{p}");
}

/// `GET /v2/apps/{app}/logs?pod_id=<pod_id>` through the first controller (the answer of a
/// pod that has no log is an error envelope).
async fn log_request(f: &Fleet, app: &str, pod_id: &str) -> Resp {
    f.api()
        .get(&format!("/v2/apps/{app}/logs?pod_id={}", enc(pod_id)))
        .await
}

/// The log stream of a placed pod: the first line (or the end of the stream).
async fn log_stream(f: &Fleet, app: &str, pod_id: &str) -> Resp {
    f.api()
        .raw_stream(
            &format!("/v2/apps/{app}/logs"),
            &[("pod_id", pod_id)],
            1,
            secs(10),
        )
        .await
}

// ═════════════════════════════════ room ═════════════════════════════════

/// COR-306 [B], EDGE-020, decision 31 (v2.md §9 "Pending pods"): a pod that fits nowhere is
/// listed by `apps.pods` with `machine_id: null`, `pending`, `ready: false`, no address, no
/// usage, the app's generation, the pinned image, a `created_at` that is the time of the answer,
/// the id `<app>:<slot>:pending`, and `message` `no machine has room: needs 4 CPU, 512Mi memory,
/// 0 disk`; `AppStatus` is `pending` with `pending_pods` 1 and the same reason after
/// `pod <id>:`; a three-machine app with one pod too many lists its placed pods and the pending
/// one with distinct ids, the pending id does not change while it waits (also while another app
/// is placed); `machines.pods` lists the placed pods only; a log request for a pending id is
/// `404` (a placed id is `200`); when a machine with room joins, the entry disappears and the
/// slot is a placed pod with an id of its own. Negative control: the placed pods and the
/// placed app of the same cluster are listed unchanged, so a build that lists nothing, or lists
/// a pending pod for a placed one, fails the counts.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_a_pod_that_fits_nowhere_is_listed_pending_with_its_reason_and_fields() {
    let mut f = fleet(0, vec![Spec::exact(2.0, 2048, 20); 3]).await;
    let t0 = now_ms();
    f.deploy_batch(vec![
        svc("huge", 4.0, 512).build(),
        svc("mix", 1.5, 256).scale(4).build(),
        svc("small", 0.1, 64).scale(3).build(),
    ])
    .await;
    let huge = wait_listing(&f, "huge", 0, 1).await;
    let mix = wait_listing(&f, "mix", 3, 1).await;
    wait_listing(&f, "small", 3, 0).await;
    let api = f.api();

    // The fields of the pending pod, and the status that carries its reason.
    let st = api.app_status("huge").await.ok();
    assert_pending_pod(&huge[0], "huge", 0, &st["generation"], t0);
    let reason = huge[0]["message"].as_str().unwrap().to_string();
    assert!(
        reason.starts_with("no machine has room: needs 4 CPU, 512Mi memory, 0 disk"),
        "{reason}"
    );
    assert_eq!(st["state"], json!("pending"), "{st}");
    assert_eq!(st["pending_pods"], json!(1), "{st}");
    assert_eq!(st["running_pods"], json!(0), "{st}");
    assert_eq!(st["desired_pods"], json!(1), "{st}");
    assert_eq!(
        st["message"],
        json!(format!("pod huge:0:pending: {reason}")),
        "AppStatus.message is the reason of the first pod with no machine: {st}"
    );

    // Placed and pending pods of one app: distinct ids, the pending one is slot 3.
    let (placed, pending) = split(&mix);
    assert_eq!(pending.len(), 1);
    let mix_gen = api.app_status("mix").await.ok()["generation"].clone();
    assert_pending_pod(&pending[0], "mix", 3, &mix_gen, t0);
    assert!(
        pending[0]["message"]
            .as_str()
            .unwrap()
            .starts_with("no machine has room: needs 1.5 CPU, 256Mi memory, 0 disk"),
        "{}",
        pending[0]
    );
    let all: BTreeSet<String> = ids_of(&mix).into_iter().collect();
    assert_eq!(all.len(), 4, "every id is distinct: {all:?}");
    for p in &placed {
        let id = p["id"].as_str().unwrap();
        assert!(
            !id.ends_with(":pending"),
            "a placed pod with a pending id: {p}"
        );
        assert!(p["machine_id"].is_string(), "{p}");
    }
    let mst = api.app_status("mix").await.ok();
    assert_eq!(mst["pending_pods"], json!(1), "{mst}");
    assert_eq!(mst["running_pods"], json!(3), "{mst}");
    assert_eq!(mst["desired_pods"], json!(4), "{mst}");

    // The id is stable while the pod waits (and while the other pods stay where they are).
    let before = ids_of(&mix);
    for _ in 0..12 {
        tokio::time::sleep(Duration::from_millis(250)).await;
        let now = api.pods("mix").await;
        assert_eq!(
            ids_of(&now),
            before,
            "the listed ids changed while a pod waits"
        );
        let (_, q) = split(&now);
        assert_eq!(q[0]["id"], json!("mix:3:pending"));
        assert_eq!(q[0]["message"], pending[0]["message"]);
    }

    // `machines.pods` lists placed pods only.
    let mut on_machines = 0;
    for i in f.enrolled() {
        for p in f.pods_on(i).await {
            assert!(
                p["machine_id"] == json!(f.id(i)),
                "machines.pods lists a pod that is not on this machine: {p}"
            );
            assert!(
                !p["id"].as_str().unwrap().ends_with(":pending"),
                "machines.pods lists a pending pod: {p}"
            );
            if p["app_id"] == json!("mix") {
                on_machines += 1;
            }
            assert_ne!(p["app_id"], json!("huge"), "{p}");
        }
    }
    assert_eq!(
        on_machines, 3,
        "the placed pods of mix, not the pending one"
    );

    // Logs: a pending pod has none (404), a placed one has (200).
    for id in ["huge:0:pending", "mix:3:pending"] {
        let app = id.split(':').next().unwrap();
        log_request(&f, app, id)
            .await
            .expect_error(404, "not_found");
    }
    let placed_id = placed[0]["id"].as_str().unwrap();
    let r = log_stream(&f, "mix", placed_id).await;
    assert_eq!(r.status, 200, "{}", r.summary());

    // Room appears: the entry goes, the slot is a new pod with an id of its own.
    let w = f.add_worker(Spec::exact(2.0, 2048, 20)).await;
    let after = wait_listing(&f, "mix", 4, 0).await;
    let slot3 = after
        .iter()
        .find(|p| p["id"].as_str().unwrap().starts_with("mix:3:"))
        .expect("slot 3 is listed");
    assert_ne!(slot3["id"], json!("mix:3:pending"));
    assert_eq!(
        slot3["machine_id"],
        json!(f.id(w)),
        "placed where the room is"
    );
    assert!(
        !ids_of(&after).iter().any(|i| i.ends_with(":pending")),
        "{after:?}"
    );
    assert_eq!(api.app_status("mix").await.ok()["pending_pods"], json!(0));
    // The pod that still fits nowhere keeps its entry and its id.
    let huge_now = api.pods("huge").await;
    assert_eq!(ids_of(&huge_now), vec!["huge:0:pending".to_string()]);
    assert_eq!(api.app_status("huge").await.ok()["pending_pods"], json!(1));
    f.shutdown().await;
}

/// EDGE-020, decision 31, v2.md §1 (pagination): `apps.pods` pages by id with its pending entries. Three machines of
/// 1.5 cores take three pods of an app of six; the other three are pending. Pages of 2 and of 4
/// hold every entry exactly once in id order (pending ones included, also across a page
/// boundary), `next_page_token` is set on every page but the last, and the pages together are
/// the unpaged list. Negative control: the unpaged list has six entries of which three are
/// pending, so a pager that drops the pending tail, or lists it twice, fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge020_the_pod_list_pages_with_its_pending_entries() {
    let f = fleet(1, vec![Spec::exact(2.0, 2048, 20); 3]).await;
    f.deploy(svc("pg", 1.5, 256).scale(6)).await;
    let all = wait_listing(&f, "pg", 3, 3).await;
    let full = ids_of(&all);
    let mut sorted = full.clone();
    sorted.sort();
    assert_eq!(full, sorted, "the list is in id order");
    assert_eq!(
        full.iter().filter(|i| i.ends_with(":pending")).count(),
        3,
        "{full:?}"
    );
    let api = f.api();
    for limit in [2usize, 4, 1] {
        let mut got: Vec<String> = Vec::new();
        let mut token: Option<String> = None;
        let mut pages = 0;
        loop {
            let lim = limit.to_string();
            let mut q = vec![("limit", lim.as_str())];
            if let Some(t) = &token {
                q.push(("page_token", t.as_str()));
            }
            let page = api
                .call("GET", "/v2/apps/pg/pods")
                .queries(&q)
                .send()
                .await
                .ok();
            let items = page["items"].as_array().unwrap();
            assert!(
                items.len() <= limit,
                "limit={limit} gave {} items",
                items.len()
            );
            got.extend(ids_of(items));
            pages += 1;
            match page["next_page_token"].as_str() {
                Some(t) if !t.is_empty() => token = Some(t.to_string()),
                _ => break,
            }
            assert!(pages < 20, "paging does not end");
        }
        assert_eq!(pages, 6usize.div_ceil(limit), "limit {limit}: {got:?}");
        assert_eq!(
            got, full,
            "limit {limit}: the pages hold every entry once, in order"
        );
    }
    f.shutdown().await;
}

/// COR-306 [B], v2.md §9 (reasons): a pod of an image that exists only for arm64 on a
/// cluster of amd64 machines says `no machine has an architecture its image supports (arm64)`;
/// with an arm64 machine that is too small the reason is the room one, naming the
/// architecture (`... on arm64`); with a machine that fits it is placed and the entry goes.
/// Negative control: an amd64 app of the same cluster is placed at once and lists no pending
/// pod.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_the_reason_names_the_architecture_then_the_room() {
    let mut f = fleet(2, vec![Spec::roomy(); 3]).await;
    f.c.world
        .set_platforms("docker.io/fixture/arm-only:1", &["arm64"]);
    f.c.world
        .set_platforms("docker.io/fixture/amd-only:1", &["amd64"]);
    f.deploy_batch(vec![
        svc("arm", 1.0, 64).image("fixture/arm-only:1").build(),
        svc("amd", 0.2, 64).image("fixture/amd-only:1").build(),
    ])
    .await;
    wait_listing(&f, "amd", 1, 0).await;
    let pods = wait_listing(&f, "arm", 0, 1).await;
    assert_eq!(pods[0]["id"], json!("arm:0:pending"));
    assert_eq!(
        pods[0]["message"],
        json!("no machine has an architecture its image supports (arm64)"),
        "{}",
        pods[0]
    );
    let st = f.api().app_status("arm").await.ok();
    assert_eq!(
        st["message"],
        json!("pod arm:0:pending: no machine has an architecture its image supports (arm64)"),
        "{st}"
    );

    // An arm64 machine that is too small: now it is a matter of room.
    f.add_worker(Spec::exact(0.5, 1024, 10).arch("arm64")).await;
    let msg = wait_until(LONG, "the reason is about room on arm64", || {
        let f = &f;
        async move {
            let p = f.api().pods("arm").await;
            let m = p.first()?["message"].as_str()?.to_string();
            m.starts_with("no machine has room: needs 1 CPU, 64Mi memory, 0 disk")
                .then_some(m)
        }
    })
    .await;
    assert!(msg.ends_with(" on arm64"), "{msg}");
    assert_eq!(f.api().pods("arm").await.len(), 1);

    // A machine that fits: placed there, no entry left.
    let big = f.add_worker(Spec::exact(4.0, 4096, 20).arch("arm64")).await;
    let pods = wait_listing(&f, "arm", 1, 0).await;
    assert_eq!(pods[0]["machine_id"], json!(f.id(big)));
    assert!(!pods[0]["id"].as_str().unwrap().ends_with(":pending"));
    f.shutdown().await;
}

/// COR-306 [B], decision 31, plan `cluster/app.md` rule 3 ("No room for a surge pod"): during a
/// rollout that has no room for its surge pod, `apps.pods` lists exactly one pending pod (the
/// surge of the lowest slot still on the old generation, of the NEW generation), not one per
/// replica; the three old pods stay listed and placed; `AppStatus.pending_pods` is 1 and
/// `running_pods` stays 3; the entry has the room reason and the same id for as long as it waits;
/// when a machine with room joins the surge pod is placed and no pending entry is left.
/// Negative control: before the redeploy the list has no pending entry at all, and the three old
/// pods have the old generation.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_a_rollout_without_room_lists_exactly_one_pending_surge_pod() {
    let mut f = fleet(3, vec![Spec::exact(2.0, 2048, 20); 3]).await;
    let api = f.api();
    f.deploy(svc("roll", 1.5, 256).scale(3)).await;
    let old = wait_listing(&f, "roll", 3, 0).await;
    let g0 = api.app_status("roll").await.ok()["generation"]
        .as_u64()
        .unwrap();
    assert!(old.iter().all(|p| p["generation"] == json!(g0)));
    // Every old pod must be ready first: an old pod that serves nothing is retired at once, by
    // design (the same wait as `v2_capacity.rs::cor308_surge_pod_without_room...`).
    wait_until(LONG, "the three old pods are ready", || {
        let api = api.clone();
        async move {
            let pods = api.pods("roll").await;
            (pods.len() == 3 && pods.iter().all(|p| p["ready"] == json!(true))).then_some(())
        }
    })
    .await;
    let old_ids = ids_of(&api.pods("roll").await);

    // A new revision: every pod must be replaced, and there is no room for a surge pod.
    f.deploy(svc("roll", 1.5, 256).scale(3).env("V", "2")).await;
    let pods = wait_listing(&f, "roll", 3, 1).await;
    let (placed, pending) = split(&pods);
    assert_eq!(ids_of(&placed).len(), 3);
    assert!(
        placed.iter().all(|p| p["generation"] == json!(g0)),
        "the old pods stay: {placed:?}"
    );
    let st = api.app_status("roll").await.ok();
    let g1 = st["generation"].as_u64().unwrap();
    assert!(g1 > g0, "{st}");
    assert_eq!(
        pending[0]["generation"],
        json!(g1),
        "the surge pod is of the new generation"
    );
    assert_eq!(pending[0]["id"], json!("roll:0:pending"), "{}", pending[0]);
    assert!(
        pending[0]["message"]
            .as_str()
            .unwrap()
            .starts_with("no machine has room: needs 1.5 CPU, 256Mi memory, 0 disk"),
        "{}",
        pending[0]
    );
    assert_eq!(
        st["pending_pods"],
        json!(1),
        "one surge pod, not one per replica: {st}"
    );
    assert_eq!(st["running_pods"], json!(3), "{st}");
    let started = Instant::now();
    let mut timeline: Vec<String> = Vec::new();
    for _ in 0..12 {
        tokio::time::sleep(Duration::from_millis(250)).await;
        let now = api.pods("roll").await;
        let line = brief(&now);
        if timeline.last().map(|l| l.split_once(' ').unwrap().1) != Some(line.as_str()) {
            timeline.push(format!("{:.2}s {line}", started.elapsed().as_secs_f64()));
        }
        let (p, q) = split(&now);
        assert_eq!(
            q.len(),
            1,
            "exactly one pending pod during the rollout: {}",
            timeline.join("\n  ")
        );
        assert_eq!(
            q[0]["id"],
            json!("roll:0:pending"),
            "the id of the pending surge pod changed while it waited:\n  {}",
            timeline.join("\n  ")
        );
        assert_eq!(ids_of(&p).len(), 3);
        for id in ids_of(&p) {
            assert!(
                old_ids.contains(&id),
                "an old pod was replaced without room: {id}"
            );
        }
    }

    // Room: the surge pod is placed, nothing is left pending.
    let w = f.add_worker(Spec::exact(2.0, 2048, 20)).await;
    let pods = wait_until(LONG, "the surge pod is placed on the new machine", || {
        let api = api.clone();
        async move {
            let pods = api.pods("roll").await;
            let (_, q) = split(&pods);
            pods.iter()
                .any(|p| p["generation"] == json!(g1) && !p["machine_id"].is_null())
                .then_some((pods, q.len()))
        }
    })
    .await;
    assert_eq!(
        pods.1, 0,
        "a pending entry is left next to the placed surge pod"
    );
    let surge = pods
        .0
        .iter()
        .find(|p| p["generation"] == json!(g1))
        .unwrap();
    assert_eq!(surge["machine_id"], json!(f.id(w)));
    assert_eq!(api.app_status("roll").await.ok()["pending_pods"], json!(0));
    f.shutdown().await;
}

// ═════════════════════════════════ volumes ═════════════════════════════════

/// A pod too big for a controller (0.5 cores) with one persistent volume of `gib` GiB.
fn db(id: &str, gib: u64) -> AppJson {
    vapp(id).vol("/data", "data", "persistent", Some(gib * GIB))
}

/// FT-304 [B], COR-306, decision 31, decision 40: the machine holding a slot's local volume is
/// gone (killed, then removed with `force`): the slot stays pending (nothing starts on the other
/// machine) and `apps.pods` lists it with a reason that names the machine and its local volume;
/// `AppStatus` is `pending` with `pending_pods` 1 and that reason; `machines.pods` of the other
/// machine lists nothing of the app. Negative control: before the machine is lost the slot is a
/// placed pod, and a stateless app of the same cluster is placed on the other machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_the_pending_reason_names_the_machine_of_a_local_volume_that_is_gone() {
    let mut v = vfleet(4, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(db("ldb", 1)).await.ok();
    api.deploy(vapp("web")).await.ok();
    let c = wait_slot_running(&v.f, "ldb", 0, 60).await;
    wait_running(&v.f, "web", 1, 60).await;
    let x = c.machine;
    let xid = v.f.id(x);
    let (placed, pending) = split(&api.pods("ldb").await);
    assert_eq!(
        (placed.len(), pending.len()),
        (1, 0),
        "placed before the loss"
    );
    v.f.c.kill(x).await;
    wait_machine(&api, &xid, "the machine is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    api.remove_machine(&xid, true).await.ok();

    let pod = wait_until(LONG, "ldb is listed pending with a reason", || {
        let api = api.clone();
        async move {
            let pods = api.pods("ldb").await;
            let (_, q) = split(&pods);
            q.into_iter().next()
        }
    })
    .await;
    assert_eq!(pod["id"], json!("ldb:0:pending"), "{pod}");
    assert_eq!(pod["status"], json!("pending"));
    let msg = pod["message"].as_str().unwrap().to_string();
    assert!(
        msg.contains(&xid) && msg.contains("local volume"),
        "the reason names the machine and its local volume: {msg}"
    );
    let st = api.app_status("ldb").await.ok();
    assert_eq!(st["pending_pods"], json!(1), "{st}");
    assert_eq!(st["state"], json!("pending"), "{st}");
    assert_eq!(
        st["message"],
        json!(format!("pod ldb:0:pending: {msg}")),
        "{st}"
    );
    // Nothing of it starts elsewhere, and the other machine lists no pod of it.
    tokio::time::sleep(secs(3)).await;
    let y = v.workers.iter().copied().find(|w| *w != x).unwrap();
    // The killed machine's container stays in the fake Docker: only the other machine counts.
    assert!(
        running(&v.f, "ldb").iter().all(|c| c.machine != y),
        "started on the other machine"
    );
    let on_y = v.f.pods_on(y).await;
    assert!(
        on_y.iter().all(|p| p["app_id"] != json!("ldb")),
        "machines.pods lists a pod that is not placed: {on_y:?}"
    );
    assert_eq!(
        api.pods("web").await.len(),
        1,
        "the stateless app is unaffected"
    );
    v.shutdown().await;
}

/// FT-304 [B], COR-306, decision 31: the machine holding a slot's local volume is `unreachable`
/// (killed, not removed). v2.md §9 says a pod whose local volume's machine "is not available" is
/// listed with that as its reason; whether the slot's old pod stays listed (placed on the lost
/// machine) or is listed as pending, there is exactly one entry for the slot, nothing of it starts
/// on the other machine (its data is on the lost one), and a pending entry's message names the
/// machine. What the entry reads while the machine is `unreachable` (`ready`, `unknown`) is
/// printed, not asserted. Negative control: before the kill the slot is one placed, ready-or-running pod, and
/// a stateless app of the same cluster keeps running on the other machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_a_local_volume_on_an_unreachable_machine_is_one_entry_and_starts_nowhere_else() {
    let mut v = vfleet(7, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(db("udb", 1)).await.ok();
    api.deploy(vapp("uweb")).await.ok();
    let c = wait_slot_running(&v.f, "udb", 0, 60).await;
    wait_running(&v.f, "uweb", 1, 60).await;
    let x = c.machine;
    let xid = v.f.id(x);
    let (placed, pending) = split(&api.pods("udb").await);
    assert_eq!(
        (placed.len(), pending.len()),
        (1, 0),
        "placed before the loss"
    );
    assert_eq!(placed[0]["machine_id"], json!(xid));
    v.f.c.kill(x).await;
    wait_machine(&api, &xid, "the machine is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    tokio::time::sleep(secs(5)).await;
    let pods = api.pods("udb").await;
    assert_eq!(pods.len(), 1, "one entry for the slot: {pods:?}");
    let p = &pods[0];
    // Observed, not asserted (v2.md §9 does not say when the pod of an unreachable machine stops
    // reading `ready`; `unknown` is "its machine reported no usable state"): the entry reads
    // status and ready five seconds after the machine became `unreachable`.
    eprintln!(
        "FT-304 pod on an unreachable machine: status {} ready {} message {}",
        p["status"], p["ready"], p["message"]
    );
    if p["machine_id"].is_null() {
        let msg = p["message"].as_str().unwrap_or("");
        assert!(
            msg.contains(&xid),
            "a pending entry names the machine that holds the data: {p}"
        );
    } else {
        assert_eq!(p["machine_id"], json!(xid), "{p}");
    }
    let st = api.app_status("udb").await.ok();
    eprintln!("FT-304 AppStatus on an unreachable machine: {st}");
    let y = v.workers.iter().copied().find(|w| *w != x).unwrap();
    // The killed machine's container stays in the fake Docker: only the other machine counts.
    assert!(
        running(&v.f, "udb").iter().all(|c| c.machine != y),
        "started on the other machine"
    );
    assert!(
        v.f.pods_on(y)
            .await
            .iter()
            .all(|p| p["app_id"] != json!("udb")),
        "machines.pods of the other machine lists the slot"
    );
    assert_eq!(
        api.pods("uweb").await.len(),
        1,
        "the stateless app is unaffected"
    );
    v.shutdown().await;
}

/// COR-314 [B], COR-306, decision 31: a pod whose external disk exists runs only in the disk's
/// zone; while that zone has no room its entry says `no machine has room: ... in zone <z>`;
/// when every machine of the zone is gone it says `waiting for a machine in zone <z>, where the
/// disk of its volume is`. Between the two the pod is placed in its zone as soon as room
/// returns (negative control: the pod does run there, so the reasons are about the zone and not
/// about a broken fixture).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor314_the_pending_reason_names_the_zone_of_the_disk() {
    let mut v = vfleet(
        5,
        1,
        vec![w("z-a", "i-a0"), w("z-b", "i-b0")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    api.deploy(db("edb", 5)).await.ok();
    let c = wait_slot_running(&v.f, "edb", 0, 60).await;
    let (x, zone) = if c.machine == v.workers[0] {
        (v.workers[0], "z-a")
    } else {
        (v.workers[1], "z-b")
    };
    let xid = v.f.id(x);

    // The zone has no room.
    api.app_action("edb", "stop").await.ok();
    wait_running(&v.f, "edb", 0, 30).await;
    api.deploy(mach::svc("hog", 3.8, 512).scale(2)).await.ok();
    wait_running(&v.f, "hog", 2, 60).await;
    api.app_action("edb", "start").await.ok();
    let pod = wait_until(LONG, "edb is listed pending", || {
        let api = api.clone();
        async move { split(&api.pods("edb").await).1.into_iter().next() }
    })
    .await;
    let msg = pod["message"].as_str().unwrap().to_string();
    assert!(
        msg.starts_with("no machine has room: needs 0.5 CPU, 512Mi memory,")
            && msg.ends_with(&format!(" in zone {zone}")),
        "{msg}"
    );
    let st = api.app_status("edb").await.ok();
    assert_eq!(
        st["message"],
        json!(format!("pod {}: {msg}", pod["id"].as_str().unwrap())),
        "{st}"
    );

    // Room returns: placed in its zone.
    api.remove_app("hog").await.ok();
    let c2 = wait_slot_running(&v.f, "edb", 0, 60).await;
    assert_eq!(c2.machine, x, "back in its zone");
    wait_until(LONG, "no pending entry is left", || {
        let api = api.clone();
        async move { split(&api.pods("edb").await).1.is_empty().then_some(()) }
    })
    .await;

    // The only machine of the zone is lost while the app is stopped: nothing in its zone.
    api.app_action("edb", "stop").await.ok();
    wait_running(&v.f, "edb", 0, 30).await;
    v.f.c.kill(x).await;
    wait_machine(&api, &xid, "the zone's machine is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    api.app_action("edb", "start").await.ok();
    let pod = wait_until(LONG, "edb is listed pending again", || {
        let api = api.clone();
        async move { split(&api.pods("edb").await).1.into_iter().next() }
    })
    .await;
    assert_eq!(
        pod["message"],
        json!(format!(
            "waiting for a machine in zone {zone}, where the disk of its volume is"
        )),
        "{pod}"
    );
    tokio::time::sleep(secs(3)).await;
    assert!(
        running(&v.f, "edb").is_empty(),
        "started outside the disk's zone"
    );
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ stopped ═════════════════════════════════

/// Every entry of `pods` that belongs to `app`.
fn of_app(pods: Vec<Value>, app: &str) -> Vec<Value> {
    pods.into_iter()
        .filter(|p| p["app_id"] == json!(app))
        .collect()
}

/// COR-035 [B], decision 31, v2.md §9 (`stopped`): from the stop until its machine confirms the
/// container removed, a pod of a stopped app reads `stopped` in `apps.pods` AND in
/// `machines.pods`, never `draining`, `ready` or `pending`; then the list is empty; `AppStatus`
/// reads `stopped` with no pending pod; after `apps.start` the pods are new placed pods (new
/// ids, none `stopped`). Sampled every 40 ms from the stop's answer. Negative controls: the
/// listing shows `stopped` at least once on each endpoint (an empty list satisfies "never
/// draining" and is not enough), a second app keeps its `ready`/running pods and never reads
/// `stopped`, and the scale-down of a third app reads `draining` (never `stopped`) while its
/// pod is released.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor035_the_pods_of_a_stopped_app_read_stopped_on_both_endpoints() {
    let f = fleet(6, vec![Spec::exact(4.0, 4096, 20); 3]).await;
    let api = f.api();
    f.deploy_batch(vec![
        svc("stp", 0.2, 64).scale(3).build(),
        svc("keep", 0.2, 64).scale(2).build(),
        svc("shrink", 0.2, 64).scale(3).build(),
    ])
    .await;
    wait_listing(&f, "stp", 3, 0).await;
    wait_listing(&f, "keep", 2, 0).await;
    wait_listing(&f, "shrink", 3, 0).await;
    let before = ids_of(&api.pods("stp").await);
    assert_eq!(before.len(), 3);
    let keep_before = ids_of(&api.pods("keep").await);

    api.app_action("stp", "stop").await.ok();
    // The scale-down of another app, at the same time: its released pod is `draining`.
    api.deploy(svc("shrink", 0.2, 64).scale(2)).await;

    let t0 = Instant::now();
    let mut seen_apps: BTreeSet<String> = BTreeSet::new();
    let mut seen_machines: BTreeSet<String> = BTreeSet::new();
    let mut seen_shrink: BTreeSet<String> = BTreeSet::new();
    let mut emptied: Option<Duration> = None;
    let mut lines: Vec<String> = Vec::new();
    let mut lag = Duration::ZERO;
    while t0.elapsed() < secs(30) {
        let on_app = api.pods("stp").await;
        let mut on_machines = Vec::new();
        for i in f.enrolled() {
            on_machines.extend(of_app(f.pods_on(i).await, "stp"));
        }
        for p in on_app.iter().chain(on_machines.iter()) {
            if p["status"] != json!("stopped") && t0.elapsed() < STOP_LAG {
                // Before the controller begins the release; measured and printed below.
                lag = t0.elapsed();
                continue;
            }
            assert_eq!(
                p["status"],
                json!("stopped"),
                "a pod of a stopped app reads {} instead of stopped (after {:?}): {p}",
                p["status"],
                t0.elapsed()
            );
            assert!(
                !p["machine_id"].is_null() && p["ready"] == json!(false),
                "{p}"
            );
        }
        seen_apps.extend(
            on_app
                .iter()
                .map(|p| p["status"].as_str().unwrap().to_string()),
        );
        seen_machines.extend(
            on_machines
                .iter()
                .map(|p| p["status"].as_str().unwrap().to_string()),
        );
        for p in api.pods("shrink").await {
            seen_shrink.insert(p["status"].as_str().unwrap_or("?").to_string());
        }
        for p in api.pods("keep").await {
            assert_ne!(p["status"], json!("stopped"), "{p}");
        }
        lines.push(format!(
            "{:>5.2}s apps.pods {} machines.pods {}",
            t0.elapsed().as_secs_f64(),
            on_app.len(),
            on_machines.len()
        ));
        if on_app.is_empty() && on_machines.is_empty() {
            emptied.get_or_insert(t0.elapsed());
            if t0.elapsed() > emptied.unwrap() + secs(2) {
                break;
            }
        } else {
            assert!(
                emptied.is_none(),
                "the list of the stopped app was empty and listed pods again"
            );
        }
        tokio::time::sleep(Duration::from_millis(40)).await;
    }
    eprintln!("a pod not yet `stopped` for {lag:?} after the stop's answer");
    eprintln!("stop timeline (changes only):");
    let mut last = "";
    for l in &lines {
        let key = l.split_once("apps.pods").unwrap().1;
        if key != last {
            eprintln!("  {l}");
            last = key;
        }
    }
    assert!(
        emptied.is_some(),
        "the pods of the stopped app are still listed after 30 s"
    );
    assert!(
        seen_apps.contains("stopped"),
        "apps.pods never listed a stopped pod (an empty list is not enough): {seen_apps:?}"
    );
    assert!(
        seen_machines.contains("stopped"),
        "machines.pods never listed a stopped pod: {seen_machines:?}"
    );
    assert!(
        !seen_shrink.contains("stopped"),
        "a pod released by a scale-down reads stopped: {seen_shrink:?}"
    );
    let st = api.app_status("stp").await.ok();
    assert_eq!(st["state"], json!("stopped"), "{st}");
    assert_eq!(st["stopped"], json!(true));
    assert_eq!(
        st["pending_pods"],
        json!(0),
        "a stopped app wants no pod: {st}"
    );
    assert_eq!(st["desired_pods"], json!(3), "{st}");
    assert_eq!(
        ids_of(&api.pods("keep").await),
        keep_before,
        "keep was touched"
    );

    // Start: new pods, placed, none stopped.
    api.app_action("stp", "start").await.ok();
    let after = wait_listing(&f, "stp", 3, 0).await;
    for p in &after {
        assert_ne!(p["status"], json!("stopped"), "{p}");
        assert!(
            !before.contains(&p["id"].as_str().unwrap().to_string()),
            "an old id came back: {p}"
        );
    }
    for i in f.enrolled() {
        for p in of_app(f.pods_on(i).await, "stp") {
            assert_ne!(p["status"], json!("stopped"), "{p}");
        }
    }
    let st = api.app_status("stp").await.ok();
    assert_eq!(st["stopped"], json!(false), "{st}");
    f.shutdown().await;
}
