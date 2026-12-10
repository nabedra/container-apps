//! Deployment status entries and pod fields (docs/api/v2.md §9 `Pod`, §10.2 `DeploymentStatus`,
//! DECISIONS 31 and 38) on in-process clusters with the fake runtime. Fixes of the last rounds
//! that had no test of their own:
//!
//! - a `pending` app inside a deployment carries the pending reason in its entry's `message`,
//!   the same text `apps.status` gives (COR-211, COR-306 [B]);
//! - a superseded deployment reads `superseded`, its app entries keep their own generation and
//!   take the state, message and counts `apps.status` gives now (never `superseded` themselves),
//!   also when the newer generation is stopped; the entry of an app that was removed reads
//!   `ready` with `"app was removed"`, and follows the app when the id is deployed again (COR-211
//!   [B]);
//! - `machines.pods` lists a cron run's attempt with `kind: "cron"` (`apps.pods` does not) and a
//!   handler run with `kind: "handler"`; `Pod.created_at` is the placement time, a plausible
//!   timestamp and never 0, for an app pod, a cron attempt, a handler run and a pending pod
//!   (COR-012, COR-318 [B], DECISIONS 38).
//!
//! Every test names its negative control. The probe timings are the production ones, so a
//! rollout of one pod takes 10 s or more.
//!
//! Test ids 74-77 (the lanes of `support/v2_runtime.rs`).
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test v2_deploy_status`.

#[path = "support/v2_runtime.rs"]
mod rt;
mod support;

use nabedra_container_apps::types::now_ms;
use rt::*;
use serde_json::{Value, json};
use std::time::Duration;
use support::cluster::LONG;
use support::v2::*;
use support::{wait_for, wait_until};

const GIB: u64 = 1 << 30;

/// The entry of `app` in a deployment status.
fn entry(status: &Value, app: &str) -> Value {
    status["apps"]
        .as_array()
        .unwrap_or_else(|| panic!("no apps in {status}"))
        .iter()
        .find(|a| a["app_id"] == json!(app))
        .unwrap_or_else(|| panic!("no entry of {app} in {status}"))
        .clone()
}

/// What an entry shares with `apps.status` besides the generation: state, message and counts.
fn counts_of(s: &Value) -> Value {
    json!({
        "state": s["state"], "message": s["message"], "desired_pods": s["desired_pods"],
        "ready_pods": s["ready_pods"], "running_pods": s["running_pods"],
        "pending_pods": s["pending_pods"], "stopped": s["stopped"],
    })
}

/// `app` as an app that runs one 50 millicore pod (`svc`) with a handler of `event`.
fn with_handler(app: AppJson, event: &str, image: &str) -> AppJson {
    app.set(
        "handlers",
        json!([{"event": event, "pod_spec": {"image": image, "cpu": 0.05, "memory": 16 * MIB}}]),
    )
}

// ═════════════════════════════ the entries of a deployment ═════════════════════════════

/// COR-211 [B], COR-306 [B], v2.md §10.2 "A `pending` entry's `message` is the reason of its
/// first pod with no machine, as in `apps.status`": on a machine of 2 CPU, a batch of a small app
/// and one that needs 8 CPU, and a single app that needs 9: the entry of each app that has no
/// room is `pending` with `pending_pods` 1 and a `message` that names the room it needs
/// (`no machine has room: needs 8 CPU ...`) and equals what `apps.status` says; the entry of the
/// small app is `ready` with no message (negative control: a build that fills every entry with
/// the same text, or none, fails it); the batch reads `rolling_out` (one app ready, one not) and
/// the single app `pending`. After a machine with room joins, the entry is `ready` and its
/// message is gone.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_pending_app_inside_a_deployment_carries_the_pending_reason() {
    let f = Rt::start(0, 1, 0).await;
    f.set_size(0, 2000, 2 * GIB, 20 * GIB).await;
    let batch = f
        .api()
        .deploy_batch(vec![
            svc("fits", "fixture/fits:1", 1).build(),
            svc("huge", "fixture/huge:1", 1).cpu(8.0).build(),
        ])
        .await
        .ok();
    f.wait_ready_pods("fits", 1, 90).await;
    let st = f.dep(&batch).await;
    assert_eq!(st["state"], json!("rolling_out"), "{st}");
    let (fits, huge) = (entry(&st, "fits"), entry(&st, "huge"));
    assert_eq!(huge["state"], json!("pending"), "{st}");
    assert_eq!(huge["pending_pods"], json!(1), "{st}");
    let message = huge["message"]
        .as_str()
        .unwrap_or_else(|| panic!("the pending entry has no message: {st}"))
        .to_string();
    assert!(
        message.contains("no machine has room") && message.contains("needs 8 CPU"),
        "the reason does not say what is missing: {message:?}"
    );
    let status = f.status("huge").await;
    assert_eq!(status["state"], json!("pending"), "{status}");
    assert_eq!(
        huge["message"], status["message"],
        "the entry and apps.status give different reasons"
    );
    assert_eq!(fits["state"], json!("ready"), "{st}");
    assert!(
        fits["message"].is_null(),
        "control: an entry that has its pod has no pending reason: {st}"
    );
    assert_eq!(fits["pending_pods"], json!(0), "{st}");

    // A single app that fits nowhere: the deployment is `pending`, its entry says why.
    let single = f.deploy(svc("huger", "fixture/huger:1", 1).cpu(9.0)).await;
    let st = f.dep(&single).await;
    assert_eq!(st["state"], json!("pending"), "{st}");
    let e = entry(&st, "huger");
    assert_eq!(e["state"], json!("pending"), "{st}");
    assert!(
        e["message"]
            .as_str()
            .is_some_and(|m| m.contains("needs 9 CPU")),
        "{st}"
    );
    assert_eq!(
        e["message"],
        f.status("huger").await["message"],
        "the single app's entry and apps.status differ"
    );
    assert_ne!(
        e["message"], huge["message"],
        "control: each entry names its own pod and its own need"
    );

    // Room appears: a machine joins, the pod of `huge` is placed, its entry stops being pending
    // and no longer says there is no room.
    f.api().remove_app("huger").await.ok();
    let mut f = f;
    f.add_worker().await;
    let r = &f;
    let st = wait_until(LONG, "the pod of huge is placed", || {
        let batch = batch.clone();
        async move {
            let s = r.dep(&batch).await;
            (entry(&s, "huge")["state"] != json!("pending")).then_some(s)
        }
    })
    .await;
    let e = entry(&st, "huge");
    assert!(
        !e["message"]
            .as_str()
            .unwrap_or("")
            .contains("no machine has room"),
        "the entry still says there is no room: {st}"
    );
    assert_eq!(e["pending_pods"], json!(0), "{st}");
}

/// v2.md §10.2 "A `pending` deployment's own `message` is its first `pending` entry's (decision):
/// the reason alone for `kind: "app"`": on a machine of 2 CPU a single app that needs 8 CPU makes
/// a `pending` deployment whose `message` is the reason of the pending pod, word for word what
/// `apps.status` and the entry say, with no app id in front. Negative controls: a deployment
/// that is ready has no message at all; the reason is not empty and not a fixed text of another
/// need (it names 8 CPU). When a machine with room joins, the deployment reads `ready` and the
/// message is gone (null).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_pending_single_deployment_says_the_reason_alone_and_the_message_clears() {
    let mut f = Rt::start(4, 1, 0).await;
    f.set_size(0, 2000, 2 * GIB, 20 * GIB).await;

    // Control: a deployment that is ready carries no message.
    let ok = f.deploy(svc("calm", "fixture/calm:1", 1)).await;
    let st = f.wait_ready(&ok, 90).await;
    assert_eq!(st["state"], json!("ready"), "{st}");
    assert!(
        st["message"].is_null(),
        "a ready deployment has no message: {st}"
    );

    let d = f
        .deploy(svc("lonely", "fixture/lonely:1", 1).cpu(8.0))
        .await;
    let st = f.dep(&d).await;
    assert_eq!(st["state"], json!("pending"), "{st}");
    let message = st["message"]
        .as_str()
        .unwrap_or_else(|| panic!("a pending deployment has no message: {st}"))
        .to_string();
    assert!(
        message.contains("needs 8 CPU"),
        "the message is not the reason of the pod: {message:?}"
    );
    assert!(
        !message.starts_with("lonely"),
        "a single app's deployment gives the reason alone, without the app id: {message:?}"
    );
    let status = f.status("lonely").await;
    assert_eq!(status["state"], json!("pending"), "{status}");
    assert_eq!(st["message"], status["message"], "{st} / {status}");
    assert_eq!(st["message"], entry(&st, "lonely")["message"], "{st}");
    // The same read twice gives the same text.
    assert_eq!(f.dep(&d).await["message"], st["message"]);

    // Room appears: the pod is placed and the deployment goes on.
    let w = f.add_worker().await;
    f.set_size(w, 8000, 4 * GIB, 20 * GIB).await;
    let st = f.wait_ready(&d, 150).await;
    assert_eq!(st["state"], json!("ready"), "{st}");
    assert!(
        st["message"].is_null(),
        "the message outlived the pending state: {st}"
    );
    assert!(entry(&st, "lonely")["message"].is_null(), "{st}");
}

/// v2.md §10.2 "`"<app_id>: <reason>"` for a batch": a batch of two apps that have no room is
/// `pending`; its `message` is `"zeta: "` and the reason of the entry of `zeta`, the first entry
/// in request order (`zeta` sorts after `alpha`, so an alphabetical or map order fails it), and
/// the entry's own message stays the reason alone. Deployed again in the other order (new
/// images), the first entry is `alpha` and so is the prefix. Negative controls: the message does
/// not carry the id or the reason of the second entry; a message of the other deployment is not
/// the same text. When two machines with room join, the deployment reads `ready` with no
/// message.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_pending_batch_names_its_first_pending_entry_in_request_order_and_the_message_clears() {
    let mut f = Rt::start(5, 1, 0).await;
    f.set_size(0, 2000, 2 * GIB, 20 * GIB).await;
    let batch = |tag: u8, first: &str, second: &str| {
        let cpu = |id: &str| if id == "zeta" { 8.0 } else { 7.0 };
        vec![
            svc(first, &format!("fixture/{first}:{tag}"), 1)
                .cpu(cpu(first))
                .build(),
            svc(second, &format!("fixture/{second}:{tag}"), 1)
                .cpu(cpu(second))
                .build(),
        ]
    };

    let d1 = f.api().deploy_batch(batch(1, "zeta", "alpha")).await.ok();
    let st = f.dep(&d1).await;
    assert_eq!(st["state"], json!("pending"), "{st}");
    let (zeta, alpha) = (entry(&st, "zeta"), entry(&st, "alpha"));
    let (rz, ra) = (
        zeta["message"].as_str().unwrap_or_default().to_string(),
        alpha["message"].as_str().unwrap_or_default().to_string(),
    );
    assert!(rz.contains("needs 8 CPU"), "{st}");
    assert!(ra.contains("needs 7 CPU"), "{st}");
    assert_eq!(
        st["message"],
        json!(format!("zeta: {rz}")),
        "the batch message is the first pending entry's id and reason: {st}"
    );
    assert!(
        !st["message"].as_str().unwrap_or("").contains(&ra),
        "control: the message does not carry the reason of the second entry: {st}"
    );
    assert_eq!(rz, f.status("zeta").await["message"].as_str().unwrap_or(""));
    assert_eq!(
        st["message"],
        f.dep(&d1).await["message"],
        "the same read twice"
    );

    // The other order: the first entry is now `alpha`.
    let d2 = f.api().deploy_batch(batch(2, "alpha", "zeta")).await.ok();
    let st2 = f.dep(&d2).await;
    assert_eq!(st2["state"], json!("pending"), "{st2}");
    let ra2 = entry(&st2, "alpha")["message"]
        .as_str()
        .unwrap_or_default()
        .to_string();
    assert!(ra2.contains("needs 7 CPU"), "{st2}");
    assert_eq!(
        st2["message"],
        json!(format!("alpha: {ra2}")),
        "the first entry in request order gives the message: {st2}"
    );
    assert_ne!(
        st2["message"], st["message"],
        "control: the order was swapped"
    );

    // Room appears for both: the deployment goes on and its message is gone.
    for _ in 0..2 {
        let w = f.add_worker().await;
        f.set_size(w, 8000, 4 * GIB, 20 * GIB).await;
    }
    let st = f.wait_ready(&d2, 180).await;
    assert_eq!(st["state"], json!("ready"), "{st}");
    assert!(
        st["message"].is_null(),
        "the message outlived the pending state: {st}"
    );
    for id in ["alpha", "zeta"] {
        assert!(entry(&st, id)["message"].is_null(), "{st}");
    }
}

/// COR-211 [B], v2.md §10.2: a deployment replaced by a newer one reads `superseded`; its app
/// entry keeps the deployment's own generation and takes the state, message and counts
/// `apps.status` gives now, never `superseded`. Checked during the rollout of the newer
/// generation (`rolling_out`, two pods running), when it has converged (`ready`, one pod), and
/// after the app was stopped (`stopped`, message `"app is stopped"`). Negative controls: the
/// newest deployment's entry is the app's current generation, and the entry of the old one is a
/// different number; the old deployment's entry is not equal to the new one's while the rollout
/// runs (it keeps its own generation).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_superseded_deployment_keeps_its_generation_and_reads_the_apps_state_now() {
    let f = Rt::start(1, 1, 0).await;
    let d1 = f.deploy(svc("sup", "fixture/sup:1", 1)).await;
    f.wait_ready(&d1, 90).await;
    let g1 = entry(&f.dep(&d1).await, "sup")["generation"].clone();
    assert!(g1.as_u64().is_some(), "{g1}");

    let d2 = f.deploy(svc("sup", "fixture/sup:2", 1)).await;
    let g2 = f.status("sup").await["generation"].clone();
    assert_ne!(g1, g2, "an update commits another generation");

    // During the rollout: a pair of reads of `apps.status` around the deployment read that agree
    // (nothing moved in between) says what the entry must hold.
    let mut seen = None;
    for _ in 0..30 {
        let before = f.status("sup").await;
        let old = f.dep(&d1).await;
        let after = f.status("sup").await;
        if before == after && before["state"] == json!("rolling_out") {
            seen = Some((before, old));
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let (status, old) = seen.unwrap_or_else(|| panic!("the rollout of sup never read stable"));
    assert_eq!(old["state"], json!("superseded"), "{old}");
    let e = entry(&old, "sup");
    assert_eq!(
        e["generation"], g1,
        "the entry keeps its own generation: {old}"
    );
    assert_ne!(e["generation"], status["generation"], "{old}");
    assert_ne!(
        e["state"],
        json!("superseded"),
        "an entry is never superseded: {old}"
    );
    assert_eq!(
        counts_of(&e),
        counts_of(&status),
        "the entry of the superseded deployment is not what apps.status says now"
    );
    assert_eq!(
        status["running_pods"],
        json!(2),
        "the surge pod and the old pod run during the rollout: {status}"
    );
    let new = f.dep(&d2).await;
    assert_eq!(entry(&new, "sup")["generation"], status["generation"]);

    // Converged.
    f.wait_ready(&d2, 150).await;
    let status = f.status("sup").await;
    let old = f.dep(&d1).await;
    assert_eq!(old["state"], json!("superseded"), "{old}");
    let e = entry(&old, "sup");
    assert_eq!(e["generation"], g1, "{old}");
    assert_eq!(e["state"], json!("ready"), "{old}");
    assert!(e["message"].is_null(), "{old}");
    assert_eq!(counts_of(&e), counts_of(&status), "{old} / {status}");
    assert_eq!(e["ready_pods"], json!(1), "{old}");
    assert_eq!(e["running_pods"], json!(1), "{old}");
    assert_eq!(e["desired_pods"], json!(1), "{old}");

    // Stopped: the same entry reads what the app reads.
    f.api().app_action("sup", "stop").await.ok();
    let r = &f;
    let (old, status) = wait_until(LONG, "the app reads stopped", || {
        let d1 = d1.clone();
        async move {
            let status = r.status("sup").await;
            (status["state"] == json!("stopped")).then_some(())?;
            Some((r.dep(&d1).await, status))
        }
    })
    .await;
    assert_eq!(old["state"], json!("superseded"), "{old}");
    let e = entry(&old, "sup");
    assert_eq!(e["state"], json!("stopped"), "{old}");
    assert_eq!(e["message"], json!("app is stopped"), "{old}");
    assert_eq!(e["generation"], g1, "{old}");
    assert_eq!(counts_of(&e)["stopped"], json!(true));
    assert_eq!(e["message"], status["message"], "{old} / {status}");
    // The deployment of the current generation reads `stopped`, itself not superseded.
    assert_eq!(f.dep(&d2).await["state"], json!("stopped"));
}

/// COR-211 [B], v2.md §10.2: the deployment of an app that was removed reads `superseded` with
/// the message `"app was removed"`; its entry reads `ready` (the app wants no pod) with the
/// message `"app was removed"`, its own generation and no pod counted; when the id is deployed
/// again (a new incarnation) the old deployment stays `superseded` and its entry now reads what
/// the new app reads. Negative control: the entry of an app that still exists reads no such
/// message.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_entry_of_a_removed_app_reads_as_the_document_says() {
    let f = Rt::start(2, 1, 0).await;
    let d_gone = f.deploy(svc("gone", "fixture/gone:1", 1)).await;
    let d_stay = f.deploy(svc("stay", "fixture/stay:1", 1)).await;
    f.wait_ready(&d_gone, 90).await;
    f.wait_ready(&d_stay, 90).await;
    let g = entry(&f.dep(&d_gone).await, "gone")["generation"].clone();

    f.api().remove_app("gone").await.ok();
    let r = &f;
    let st = wait_until(LONG, "no pod of the removed app is counted", || {
        let d = d_gone.clone();
        async move {
            let s = r.dep(&d).await;
            (entry(&s, "gone")["running_pods"] == json!(0)).then_some(s)
        }
    })
    .await;
    assert_eq!(st["state"], json!("superseded"), "{st}");
    assert!(
        st["message"]
            .as_str()
            .is_some_and(|m| m.contains("app was removed")),
        "{st}"
    );
    let e = entry(&st, "gone");
    assert_eq!(e["state"], json!("ready"), "{st}");
    assert_eq!(e["message"], json!("app was removed"), "{st}");
    assert_eq!(e["generation"], g, "{st}");
    assert_eq!(e["desired_pods"], json!(0), "{st}");
    assert_eq!(e["ready_pods"], json!(0), "{st}");
    assert_eq!(e["pending_pods"], json!(0), "{st}");
    let live = f.dep(&d_stay).await;
    assert!(
        entry(&live, "stay")["message"].is_null(),
        "control: the app that still exists carries no such message: {live}"
    );
    assert_eq!(live["state"], json!("ready"), "{live}");

    // The same id again: a new incarnation. The old deployment follows it.
    let d_new = f.deploy(svc("gone", "fixture/gone:1", 1)).await;
    f.wait_ready(&d_new, 90).await;
    let old = f.dep(&d_gone).await;
    assert_eq!(old["state"], json!("superseded"), "{old}");
    let e = entry(&old, "gone");
    let now = f.status("gone").await;
    assert_eq!(e["state"], json!("ready"), "{old}");
    assert!(
        e["message"].is_null(),
        "the entry still says the app was removed: {old}"
    );
    assert_eq!(counts_of(&e), counts_of(&now), "{old} / {now}");
    assert_eq!(f.dep(&d_new).await["state"], json!("ready"));
}

// ═════════════════════════════ pod fields ═════════════════════════════

/// A plausible placement time: after the test began, not after now.
#[track_caller]
fn plausible(p: &Value, since: i64) {
    let t = p["created_at"]
        .as_i64()
        .unwrap_or_else(|| panic!("created_at is not an integer: {p}"));
    assert!(t != 0, "created_at is 0: {p}");
    assert!(
        t >= since - 2_000 && t <= now_ms() + 2_000,
        "created_at {t} is not a time between the start of the test ({since}) and now: {p}"
    );
}

/// COR-012, COR-318 [B], DECISIONS 38, v2.md §9: `machines.pods` lists the pod of an app as
/// `kind: "app"`, a cron run's attempt as `kind: "cron"` and a handler run as `kind: "handler"`,
/// each with the machine, a plausible `created_at` that does not change between two reads (the
/// placement time), and a pending pod (`apps.pods`, no machine) a plausible `created_at` of its
/// own; `apps.pods` of the cron's app does not list the cron attempt (a handler run is listed
/// there with `kind: "handler"`). Negative control: the app's own pods stay `app` and are the
/// same set with and without the runs.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn machine_pods_list_cron_and_handler_runs_with_their_kind_and_a_created_at() {
    let f = Rt::start(3, 1, 0).await;
    f.set_size(0, 2000, 2 * GIB, 20 * GIB).await;
    let t0 = now_ms();
    let api = f.api();
    let machine = f.id(0);
    let mach_pods = format!("/v2/machines/{machine}/pods");
    let web = with_handler(
        svc("web", "fixture/web:1", 2),
        "app.updated",
        "fixture/webhandler:1",
    );
    let d = f.deploy(web.clone()).await;
    f.wait_ready(&d, 90).await;
    api.deploy(svc("huge", "fixture/huge:1", 1).cpu(8.0))
        .await
        .ok();

    // A cron run of the app, running.
    api.put(
        "/v2/crons/once",
        json!({"cron_id": "once", "app_id": "web", "schedule": null,
               "pod_spec": {"image": "fixture/once:1", "cpu": 0.05, "memory": 16 * MIB}}),
    )
    .await
    .ok();
    let run = api.post("/v2/crons/once/runs", json!({})).await;
    assert_eq!(run.status, 201, "{}", run.summary());
    let run_id = run.json["id"].as_str().expect("run id").to_string();
    let api2 = api.clone();
    wait_until(LONG, "the cron attempt runs", || {
        let (api, run_id) = (api2.clone(), run_id.clone());
        async move {
            let r = api.get(&format!("/v2/runs/{run_id}")).await;
            (r.json["state"] == json!("running")).then_some(())
        }
    })
    .await;

    // A handler run: the app's own update raises `app.updated`.
    let d2 = f
        .deploy(with_handler(
            svc("web", "fixture/web:1", 2).env("V", "2"),
            "app.updated",
            "fixture/webhandler:1",
        ))
        .await;
    let api3 = api.clone();
    let path = mach_pods.clone();
    let listed = wait_until(LONG, "the machine lists a cron and a handler run", || {
        let (api, path) = (api3.clone(), path.clone());
        async move {
            let items = api.get(&path).await.items();
            let kinds = |k: &str| items.iter().filter(|p| p["kind"] == json!(k)).count();
            (kinds("cron") == 1 && kinds("handler") >= 1).then_some(items)
        }
    })
    .await;
    let cron = listed
        .iter()
        .find(|p| p["kind"] == json!("cron"))
        .expect("a cron pod")
        .clone();
    let handler = listed
        .iter()
        .find(|p| p["kind"] == json!("handler"))
        .expect("a handler pod")
        .clone();
    assert_eq!(cron["machine_id"], json!(machine), "{cron}");
    assert_eq!(handler["machine_id"], json!(machine), "{handler}");
    assert_eq!(handler["app_id"], json!("web"), "{handler}");
    assert!(
        cron["image"]
            .as_str()
            .is_some_and(|i| i.contains("fixture/once")),
        "{cron}"
    );
    assert!(
        handler["image"]
            .as_str()
            .is_some_and(|i| i.contains("fixture/webhandler")),
        "{handler}"
    );
    for p in &listed {
        plausible(p, t0);
        assert!(
            matches!(p["kind"].as_str(), Some("app" | "cron" | "handler")),
            "{p}"
        );
    }
    let app_pods: Vec<&Value> = listed
        .iter()
        .filter(|p| p["kind"] == json!("app"))
        .collect();
    assert!(
        app_pods.len() >= 2,
        "the app's own pods are listed as kind app: {listed:?}"
    );
    assert!(
        app_pods.iter().all(|p| p["app_id"] == json!("web")),
        "{listed:?}"
    );
    // The app's pod list: handler runs yes, cron attempts no.
    let of_app = api.pods("web").await;
    assert!(
        of_app.iter().all(|p| p["kind"] != json!("cron")),
        "apps.pods lists a cron attempt: {of_app:?}"
    );
    assert!(
        of_app
            .iter()
            .any(|p| p["id"] == handler["id"] && p["kind"] == json!("handler")),
        "apps.pods does not list the handler run: {of_app:?}"
    );
    assert!(
        listed.iter().all(|p| p["id"] != json!("")),
        "every pod has an id"
    );
    let ids: std::collections::BTreeSet<&str> = listed
        .iter()
        .map(|p| p["id"].as_str().expect("pod id"))
        .collect();
    assert_eq!(ids.len(), listed.len(), "pod ids repeat: {listed:?}");

    // The placement time does not move between reads.
    tokio::time::sleep(Duration::from_millis(1_500)).await;
    let later = api.get(&mach_pods).await.items();
    for p in [&cron, &handler] {
        let again = later
            .iter()
            .find(|q| q["id"] == p["id"])
            .unwrap_or_else(|| panic!("{} left the list: {later:?}", p["id"]));
        assert_eq!(again["created_at"], p["created_at"], "{p} / {again}");
    }

    // The pending pod: a time of its own, never 0.
    let pending: Vec<Value> = api
        .pods("huge")
        .await
        .into_iter()
        .filter(|p| p["machine_id"].is_null())
        .collect();
    assert_eq!(pending.len(), 1, "{pending:?}");
    plausible(&pending[0], t0);
    assert_eq!(pending[0]["status"], json!("pending"));
    // `machines.pods` lists placed pods only (control: it does not list the pending one).
    assert!(
        later.iter().all(|p| p["app_id"] != json!("huge")),
        "machines.pods lists a pod that has no machine: {later:?}"
    );

    // Clean up: the cron attempt is cancelled and ends, the list loses it.
    api.post(&format!("/v2/runs/{run_id}:cancel"), json!({}))
        .await
        .ok();
    let api4 = api.clone();
    wait_for(
        LONG,
        "the cancelled attempt leaves the machine's list",
        || {
            let (api, path) = (api4.clone(), mach_pods.clone());
            async move {
                api.get(&path)
                    .await
                    .items()
                    .iter()
                    .all(|p| p["kind"] != json!("cron"))
            }
        },
    )
    .await;
    let _ = d2;
}

/// v2.md §10.2 and §9 (`AppStatus.message` for `rolling_out`), COR-211: a single-app deployment
/// that is `rolling_out` says the reported reason of its new pod that is not ready, alone (no
/// app id in front), and that is word for word what `apps.status` and the deployment's entry
/// say; the pod names itself ("pod <id>: ...") and why it did not start (here its container never starts). When the deployment is
/// `ready` the message is null. Negative controls: a `ready` deployment of another app carries
/// no message; the message does not start with the app id.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_rolling_out_single_deployment_says_the_reason_of_its_new_pod_alone() {
    let f = Rt::start(6, 1, 0).await;
    f.c.world.fail_starts("fixture/crashy", u32::MAX);

    let ok = f.deploy(svc("calm", "fixture/calm:1", 1)).await;
    let st = f.wait_ready(&ok, 90).await;
    assert_eq!(st["state"], json!("ready"), "{st}");
    assert!(
        st["message"].is_null(),
        "control: ready has no message: {st}"
    );

    let d = f.deploy(svc("crashy", "fixture/crashy:1", 1)).await;
    let (r, dd) = (&f, &d);
    wait_for(
        Duration::from_secs(90),
        "the new pod's exit is the deployment's message",
        || async move {
            let s = r.dep(dd).await;
            s["state"] == json!("rolling_out") && s["message"].is_string()
        },
    )
    .await;
    let st = f.dep(&d).await;
    assert_eq!(st["state"], json!("rolling_out"), "{st}");
    let message = st["message"].as_str().unwrap().to_string();
    assert!(
        message.starts_with("pod "),
        "the reason does not name the pod: {message:?}"
    );
    assert!(
        message.len() > "pod x:0:1: ".len(),
        "the reason is only the pod's name: {message:?}"
    );
    assert!(
        !message.starts_with("crashy"),
        "a single app's deployment gives the reason alone, without the app id: {message:?}"
    );
    // The entry and apps.status say the same (they are read at slightly different moments, so
    // both are compared by prefix up to the exit count).
    let e = entry(&st, "crashy");
    assert_eq!(e["state"], json!("rolling_out"), "{st}");
    let now = f.status("crashy").await;
    assert_eq!(now["state"], json!("rolling_out"), "{now}");
    for m in [e["message"].as_str(), now["message"].as_str()] {
        let m = m.unwrap_or_else(|| panic!("no message: {st} / {now}"));
        assert!(
            m.starts_with("pod ") && m == message,
            "the entry or apps.status disagrees with the deployment: {m:?} / {message:?}"
        );
    }
}

/// v2.md §10.2 (batch): a `rolling_out` batch whose entries are `ready` and `pending` only names
/// its first entry that is not `ready`, as `"<app_id>: <reason>"` (here `huge`, with the reason
/// `apps.status` gives: it needs 8 CPU), though `huge` is the second entry; a `rolling_out` batch
/// of a `ready` and a `rolling_out` entry names the `rolling_out` one with the reported reason of
/// its pod. Negative controls: the ready entry's id is not in the message; the same batch with
/// every entry ready has no message.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_rolling_out_batch_names_its_first_entry_that_is_not_ready() {
    let f = Rt::start(7, 1, 0).await;
    f.set_size(0, 2000, 2 * GIB, 20 * GIB).await;
    f.c.world.fail_starts("fixture/crashy", u32::MAX);
    let calm = |id: &str| svc(id, &format!("fixture/{id}:1"), 1).build();

    // Control: all entries ready, no message.
    let d0 = f.api().deploy_batch(vec![calm("calm0")]).await.ok();
    let st = f.wait_ready(&d0, 90).await;
    assert!(st["message"].is_null(), "{st}");

    // ready + pending.
    let d1 = f
        .api()
        .deploy_batch(vec![
            calm("calm1"),
            svc("huge", "fixture/huge:1", 1).cpu(8.0).build(),
        ])
        .await
        .ok();
    let (r, dd) = (&f, &d1);
    wait_for(
        Duration::from_secs(90),
        "the calm entry is ready and the batch rolls out",
        || async move {
            let s = r.dep(dd).await;
            s["state"] == json!("rolling_out") && entry(&s, "calm1")["state"] == json!("ready")
        },
    )
    .await;
    let st = f.dep(&d1).await;
    let reason = entry(&st, "huge")["message"]
        .as_str()
        .unwrap_or_else(|| panic!("the pending entry has no reason: {st}"))
        .to_string();
    assert!(reason.contains("needs 8 CPU"), "{st}");
    assert_eq!(entry(&st, "calm1")["state"], json!("ready"), "{st}");
    assert_eq!(
        st["message"],
        json!(format!("huge: {reason}")),
        "a rolling_out batch names its first entry that is not ready: {st}"
    );
    assert!(
        !st["message"].as_str().unwrap_or("").contains("calm1"),
        "control: the ready entry is not named: {st}"
    );

    // ready + rolling_out.
    let d2 = f
        .api()
        .deploy_batch(vec![
            calm("calm2"),
            svc("crashy", "fixture/crashy:1", 1).build(),
        ])
        .await
        .ok();
    let (r, dd) = (&f, &d2);
    wait_for(
        Duration::from_secs(90),
        "the crashing entry reports its exit",
        || async move {
            let s = r.dep(dd).await;
            let crashy = entry(&s, "crashy");
            entry(&s, "calm2")["state"] == json!("ready")
                && crashy["state"] == json!("rolling_out")
                && crashy["message"].is_string()
        },
    )
    .await;
    let st = f.dep(&d2).await;
    assert_eq!(st["state"], json!("rolling_out"), "{st}");
    let m = st["message"].as_str().unwrap_or("");
    assert!(
        m.starts_with("crashy: pod ") && m.len() > "crashy: pod x:0:1: ".len(),
        "the batch does not name the entry that rolls out with its pod's reason: {st}"
    );
}
