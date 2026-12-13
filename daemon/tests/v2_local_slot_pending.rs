//! A slot with a local persistent volume on a machine that is committed `unreachable`
//! (decision 87; v2.md §9 `Pod`, rows `pending` and `unknown`; rubric record FT-304).
//!
//! While the slot is still wanted (its app is not stopped and the slot is within the desired
//! scale) its pod reads `pending`, `ready: false`, message `machine <id> is unreachable`, with the
//! pod id and the `machine_id` it had, also while `apps.restart` or a redeploy retires the pod, in
//! `apps.pods` and in `machines.pods` alike; the slot is exactly one entry and nothing of it
//! starts on another machine. It reads `unknown` only when the slot is no longer wanted (app
//! stopped or scaled below the slot). Every other pod of the machine (here the stateless app
//! `web`) reads `unknown` with the same message. `AppStatus.pending_pods` keeps its meaning
//! (pods with no machine) and does not count the slot.
//!
//! The assertions go through [`judge`], one function over one read of the three listings
//! ([`Snap`]); each test feeds it doctored copies of a real read first (the negative control), so
//! a judge that accepts `unknown` for the slot, or `pending` for the stateless pod, or two
//! listings that disagree, fails the test before the product is asked anything.
//!
//! Test ids 110-117 (the lanes of `support/v2_volumes.rs`).

#![cfg(feature = "integration-faults")]

#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_volumes.rs"]
mod vol;

use mach::{Fleet, GIB, wait_machine};
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::cluster::LONG;
use support::v2::*;
use support::wait_until;
use vol::{Tune, Vol, vapp, vfleet, w_plain, wait_ready_pods, wait_running, wait_slot_running};

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// The stateful app: one pod per slot, each with a 1 GiB local persistent volume.
fn db(slots: u32) -> AppJson {
    vapp("db")
        .scale(slots)
        .vol("/data", "data", "persistent", Some(GIB))
}

/// One read of the listings of the outage: `apps.pods` of both apps and `machines.pods` of the
/// lost machine.
#[derive(Clone, Debug)]
struct Snap {
    db: Vec<Value>,
    web: Vec<Value>,
    on_x: Vec<Value>,
}

/// `id@machine status ready message` of every entry.
fn fmt(pods: &[Value]) -> String {
    if pods.is_empty() {
        return "(none)".into();
    }
    pods.iter()
        .map(|p| {
            format!(
                "{}@{} {} ready={} {}",
                p["id"].as_str().unwrap_or("?"),
                p["machine_id"].as_str().unwrap_or("-"),
                p["status"].as_str().unwrap_or("?"),
                p["ready"],
                p["message"]
            )
        })
        .collect::<Vec<_>>()
        .join(" | ")
}

impl Snap {
    fn show(&self) -> String {
        format!(
            "apps.pods(db): {}\n  apps.pods(web): {}\n  machines.pods: {}",
            fmt(&self.db),
            fmt(&self.web),
            fmt(&self.on_x)
        )
    }
}

async fn snap(f: &Fleet, x: usize) -> Snap {
    let api = f.api();
    Snap {
        db: api.pods("db").await,
        web: api.pods("web").await,
        on_x: f.pods_on(x).await,
    }
}

/// What the slot of `db` has to read.
#[derive(Clone, Copy, Debug)]
enum Slot<'a> {
    /// Still wanted: exactly one entry, `pending`, on the lost machine; with this pod id if given.
    Waiting(Option<&'a str>),
    /// No longer wanted: `unknown` (or no entry at all).
    Unwanted,
}

fn reads(p: &Value, status: &str, message: &Value) -> bool {
    p["status"] == json!(status) && p["ready"] == json!(false) && p["message"] == *message
}

fn differ(a: &Value, b: &Value) -> bool {
    a["status"] != b["status"] || a["ready"] != b["ready"] || a["message"] != b["message"]
}

/// Everything wrong with one read, `Err` with every failure named (the pod in the sentence).
fn judge(s: &Snap, xid: &str, slot: Slot<'_>) -> Result<(), String> {
    let msg = json!(format!("machine {xid} is unreachable"));
    let mut bad: Vec<String> = Vec::new();
    match slot {
        Slot::Waiting(id) => {
            if s.db.len() != 1 {
                bad.push(format!(
                    "db lists {} entries, the slot is exactly one",
                    s.db.len()
                ));
            }
            for p in &s.db {
                if let Some(id) = id
                    && p["id"] != json!(id)
                {
                    bad.push(format!("the slot's pod id is not {id}: {p}"));
                }
                if p["machine_id"] != json!(xid) {
                    bad.push(format!("db's entry is not on the lost machine {xid}: {p}"));
                }
                if !reads(p, "pending", &msg) {
                    bad.push(format!(
                        "db's entry does not read pending, not ready, with {msg}: {p}"
                    ));
                }
            }
        }
        Slot::Unwanted => {
            if s.db.len() > 1 {
                bad.push(format!(
                    "db lists {} entries for an unwanted slot",
                    s.db.len()
                ));
            }
            for p in &s.db {
                if !reads(p, "unknown", &msg) {
                    bad.push(format!(
                        "db's unwanted entry does not read unknown, not ready, with {msg}: {p}"
                    ));
                }
            }
        }
    }
    for p in s.web.iter().filter(|p| p["machine_id"] == json!(xid)) {
        if !reads(p, "unknown", &msg) {
            bad.push(format!(
                "web's pod on the lost machine (apps.pods) does not read unknown with {msg}: {p}"
            ));
        }
    }
    for q in &s.on_x {
        match q["app_id"].as_str().unwrap_or("?") {
            "db" => match s.db.iter().find(|p| p["id"] == q["id"]) {
                Some(p) if differ(p, q) => bad.push(format!(
                    "machines.pods and apps.pods read db's pod differently: {q} / {p}"
                )),
                Some(_) => {}
                None => bad.push(format!(
                    "machines.pods lists a db pod that apps.pods does not: {q}"
                )),
            },
            "web" => {
                if !reads(q, "unknown", &msg) {
                    bad.push(format!(
                        "web's pod on the lost machine (machines.pods) does not read unknown with {msg}: {q}"
                    ));
                }
                // The pod may have been replaced between the two reads: only a pod in both lists
                // has to read the same in both.
                if let Some(p) = s.web.iter().find(|p| p["id"] == q["id"])
                    && differ(p, q)
                {
                    bad.push(format!(
                        "machines.pods and apps.pods read web's pod differently: {q} / {p}"
                    ));
                }
            }
            other => bad.push(format!("a pod of app {other} on the machine: {q}")),
        }
    }
    for p in s.db.iter().filter(|p| p["machine_id"] == json!(xid)) {
        if !s.on_x.iter().any(|q| q["id"] == p["id"]) {
            bad.push(format!(
                "apps.pods lists a db pod on the lost machine that machines.pods does not: {p}"
            ));
        }
    }
    if bad.is_empty() {
        Ok(())
    } else {
        Err(bad.join("; "))
    }
}

/// Containers of `db` that exist (or ever existed) on a machine other than `x`.
fn db_elsewhere(f: &Fleet, x: usize) -> Vec<String> {
    f.c.world
        .containers()
        .into_iter()
        .filter(|c| c.alloc().is_some_and(|a| a.starts_with("db/")) && c.machine != x)
        .map(|c| format!("{} on machine {}", c.id, c.machine))
        .collect()
}

/// Reads and judges every 100 ms for `d` (at least once, right away); returns the last read.
async fn hold(f: &Fleet, x: usize, xid: &str, slot: Slot<'_>, d: Duration, step: &str) -> Snap {
    let t = Instant::now();
    let mut n = 0;
    loop {
        let s = snap(f, x).await;
        n += 1;
        if let Err(e) = judge(&s, xid, slot) {
            panic!(
                "{step}: sample {n}, {:?} in: {e}\n  {}",
                t.elapsed(),
                s.show()
            );
        }
        if t.elapsed() >= d {
            return s;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// Reads until the read is as `slot` says (the slot became wanted or unwanted a moment ago);
/// returns the read and how long it took.
async fn converge(
    f: &Fleet,
    x: usize,
    xid: &str,
    slot: Slot<'_>,
    within: Duration,
    step: &str,
) -> (Snap, Duration) {
    let t = Instant::now();
    loop {
        let s = snap(f, x).await;
        match judge(&s, xid, slot) {
            Ok(()) => return (s, t.elapsed()),
            Err(e) if t.elapsed() > within => {
                panic!("{step}: still wrong after {within:?}: {e}\n  {}", s.show())
            }
            Err(_) => tokio::time::sleep(Duration::from_millis(50)).await,
        }
    }
}

/// `apps.status(db)` after a step: `pending_pods` and `ready_pods` are 0 (asserted), the rest is
/// printed; no container of `db` exists on another machine (asserted).
async fn observe(f: &Fleet, x: usize, step: &str, s: &Snap) {
    let st = f.api().app_status("db").await.ok();
    eprintln!(
        "T7 {step}: pod [{}] | apps.status state={} message={} pending_pods={} ready_pods={} \
         running_pods={} desired_pods={}",
        fmt(&s.db),
        st["state"],
        st["message"],
        st["pending_pods"],
        st["ready_pods"],
        st["running_pods"],
        st["desired_pods"]
    );
    assert_eq!(
        st["pending_pods"],
        json!(0),
        "{step}: the slot has a machine, it is not a pod with none: {st}"
    );
    assert_eq!(st["ready_pods"], json!(0), "{step}: {st}");
    let el = db_elsewhere(f, x);
    assert!(
        el.is_empty(),
        "{step}: a container of db exists on another machine: {el:?}"
    );
}

/// The negative control: `real` (a read in which `web` still has a pod on the lost machine) is
/// judged as it is, then three doctored copies are each refused with the sentence of their own
/// failure.
fn negative_control(real: &Snap, xid: &str, id: &str) {
    judge(real, xid, Slot::Waiting(Some(id))).expect("the real read is accepted");
    assert!(
        real.web.iter().any(|p| p["machine_id"] == json!(xid)),
        "the control needs a pod of web on the lost machine: {}",
        real.show()
    );
    // (a) db's entry reads unknown (the build before decision 87), in both listings.
    let mut d = real.clone();
    for list in [&mut d.db, &mut d.on_x] {
        for p in list.iter_mut().filter(|p| p["app_id"] == json!("db")) {
            p["status"] = json!("unknown");
        }
    }
    let e = judge(&d, xid, Slot::Waiting(Some(id))).expect_err("unknown for the slot is refused");
    assert!(e.contains("db's entry does not read pending"), "{e}");
    // (b) web's pod on the machine reads pending (a build that gives every pod the new read).
    let mut d = real.clone();
    for list in [&mut d.web, &mut d.on_x] {
        for p in list.iter_mut().filter(|p| p["app_id"] == json!("web")) {
            p["status"] = json!("pending");
        }
    }
    let e = judge(&d, xid, Slot::Waiting(Some(id))).expect_err("pending for web is refused");
    assert!(e.contains("web's pod on the lost machine"), "{e}");
    // (c) the two listings read db's pod differently.
    let mut d = real.clone();
    for p in d.on_x.iter_mut().filter(|p| p["app_id"] == json!("db")) {
        p["status"] = json!("ready");
        p["ready"] = json!(true);
    }
    let e = judge(&d, xid, Slot::Waiting(Some(id))).expect_err("a disagreement is refused");
    assert!(e.contains("read db's pod differently"), "{e}");
    // (d) the slot is no longer wanted: a pending entry is refused for it.
    let e = judge(real, xid, Slot::Unwanted).expect_err("pending for an unwanted slot is refused");
    assert!(e.contains("does not read unknown"), "{e}");
}

/// The pods of `app` that read `ready`, as a count.
fn ready_of(pods: &[Value]) -> usize {
    pods.iter()
        .filter(|p| p["status"] == json!("ready"))
        .count()
}

/// Fills the other worker (4 cores: one pod of `web` and `hog` with the rest), so the pod of `web`
/// that is lost with machine `x` has nowhere to be placed again and stays listed on the lost
/// machine as `unknown` for as long as the test looks (without it the controller replaces it at
/// the commit and there is nothing left to read).
async fn fill_the_other_worker(v: &vol::V, x: usize) {
    let y = v.workers.iter().copied().find(|w| *w != x).unwrap();
    let api = v.api();
    api.deploy(mach::svc("hog", 3.5, 512).image("fixture/hog:1"))
        .await
        .ok();
    wait_ready_pods(&api, "hog", 1, 90).await;
    let on_y = v.f.pods_on(y).await;
    assert!(
        on_y.iter().any(|p| p["app_id"] == json!("hog")),
        "hog is not on the other worker: {}",
        fmt(&on_y)
    );
}

/// FT-304 [B], decision 87, v2.md §9: `db` (one slot, a local persistent volume) and `web` (two
/// stateless pods, one on each worker) are ready; the machine of the slot is killed and committed
/// `unreachable`. From then on, at every step and in every sample of 100 ms: the slot is exactly
/// one entry in `apps.pods`, `pending`, not ready, message `machine <id> is unreachable`, with
/// the id and the `machine_id` it had; `web`'s pod on the machine reads `unknown` with the same
/// message until it is replaced; `machines.pods` of the machine reads every pod it shares with
/// `apps.pods` the same; `AppStatus` has `pending_pods` 0 and `ready_pods` 0; no container of `db`
/// ever exists on the other worker. The steps: the commit, `apps.restart`, an identical redeploy,
/// a redeploy with another env value, a restart of the other worker's daemon, scale 0 (the entry
/// reads `unknown` or is gone), scale 1 (`pending` again, the same message). A leader kill is not
/// repeated here (one controller; `gap_faults.rs` covers it). Then the machine returns: the pod
/// reads its real status and is ready there, with the slot still one entry. Negative control: the
/// judge refuses doctored copies of the first real read (see [`negative_control`]).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_a_local_slot_reads_pending_through_the_whole_outage_and_web_reads_unknown() {
    let mut v = vfleet(0, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(db(1)).await.ok();
    api.deploy(vapp("web").scale(2)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    wait_running(&v.f, "web", 2, 60).await;
    wait_ready_pods(&api, "db", 1, 90).await;
    wait_ready_pods(&api, "web", 2, 90).await;
    fill_the_other_worker(&v, c.machine).await;
    let x = c.machine;
    let y = v.workers.iter().copied().find(|w| *w != x).unwrap();
    let xid = v.f.id(x);

    // Before the kill: one ready pod for the slot on x, and a ready pod of web on x as well.
    let before = snap(&v.f, x).await;
    assert_eq!(before.db.len(), 1, "{}", before.show());
    assert!(
        reads_ready(&before.db[0]) && before.db[0]["machine_id"] == json!(xid),
        "{}",
        before.show()
    );
    assert!(
        before
            .web
            .iter()
            .any(|p| p["machine_id"] == json!(xid) && reads_ready(p)),
        "web has no ready pod on the machine of the slot: {}",
        before.show()
    );
    let slot_id = before.db[0]["id"].as_str().unwrap().to_string();
    let slot = Slot::Waiting(Some(slot_id.as_str()));
    assert_eq!(ready_of(&before.web), 2, "{}", before.show());

    v.f.c.kill(x).await;
    wait_machine(&api, &xid, "the machine is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;

    // The commit: read until web's pod on the machine has been seen; every read is judged.
    let started = Instant::now();
    let first = loop {
        let s = snap(&v.f, x).await;
        if let Err(e) = judge(&s, &xid, slot) {
            panic!("right after the commit: {e}\n  {}", s.show());
        }
        if s.web.iter().any(|p| p["machine_id"] == json!(xid)) && !s.on_x.is_empty() {
            break s;
        }
        assert!(
            started.elapsed() < secs(30),
            "web's pod on the lost machine was never seen: {}",
            s.show()
        );
    };
    negative_control(&first, &xid, &slot_id);
    observe(&v.f, x, "commit", &first).await;

    let s = hold(&v.f, x, &xid, slot, secs(4), "settled").await;
    observe(&v.f, x, "settled (web replaced?)", &s).await;

    api.app_action("db", "restart").await.ok();
    let s = hold(&v.f, x, &xid, slot, secs(4), "apps.restart").await;
    observe(&v.f, x, "after apps.restart", &s).await;

    api.deploy(db(1)).await.ok();
    let s = hold(&v.f, x, &xid, slot, secs(3), "identical redeploy").await;
    observe(&v.f, x, "after an identical redeploy", &s).await;

    api.deploy(db(1).env("V", "2")).await.ok();
    let s = hold(&v.f, x, &xid, slot, secs(4), "redeploy with a changed env").await;
    observe(&v.f, x, "after a redeploy with a changed env", &s).await;

    // The daemon of the other worker restarts.
    v.f.bounce(y).await;
    let s = hold(&v.f, x, &xid, slot, secs(3), "the other daemon restarted").await;
    observe(&v.f, x, "after a restart of the other worker's daemon", &s).await;

    // Scale 0: the slot is no longer wanted.
    api.deploy(db(0).env("V", "2")).await.ok();
    let (_, took) = converge(&v.f, x, &xid, Slot::Unwanted, secs(15), "scale 0").await;
    eprintln!("T7 scale 0 read as unwanted after {took:?}");
    let s = hold(&v.f, x, &xid, Slot::Unwanted, secs(3), "scale 0, held").await;
    observe(&v.f, x, "after scale 0", &s).await;

    // Scale back to 1: pending again, the same message, the same id.
    api.deploy(db(1).env("V", "2")).await.ok();
    let (_, took) = converge(&v.f, x, &xid, slot, secs(15), "scale 1").await;
    eprintln!("T7 scale 1 read as waiting after {took:?}");
    let s = hold(&v.f, x, &xid, slot, secs(3), "scale 1, held").await;
    observe(&v.f, x, "after scale 0 then 1", &s).await;

    // The machine comes back: the pod reads its real status and is ready on the same machine.
    v.f.c.start(x).await;
    v.f.wait_local(x).await;
    let back = wait_until(LONG, "the pod of db is ready on its machine again", || {
        let (api, xid) = (api.clone(), xid.clone());
        async move {
            let pods = api.pods("db").await;
            (pods.len() == 1 && reads_ready(&pods[0]) && pods[0]["machine_id"] == json!(xid))
                .then(|| pods[0].clone())
        }
    })
    .await;
    eprintln!("T7 machine back: pod {}", fmt(&[back.clone()]));
    assert!(back["message"].is_null(), "{back}");
    wait_ready_pods(&api, "db", 1, 60).await;
    let st = api.app_status("db").await.ok();
    eprintln!(
        "T7 machine back: apps.status state={} message={} pending_pods={} ready_pods={}",
        st["state"], st["message"], st["pending_pods"], st["ready_pods"]
    );
    assert_eq!(st["pending_pods"], json!(0), "{st}");
    assert!(
        db_elsewhere(&v.f, x).is_empty(),
        "a container of db exists on another machine: {:?}",
        db_elsewhere(&v.f, x)
    );
    let on_x = wait_until(LONG, "a container of db runs on its machine", || {
        let c = vol::slot_container(&v.f, "db", 0).filter(|c| c.machine == x);
        async move { c }
    })
    .await;
    assert_eq!(on_x.machine, x);
    v.shutdown().await;
}

fn reads_ready(p: &Value) -> bool {
    p["status"] == json!("ready") && p["ready"] == json!(true)
}

/// FT-304 [B], decision 87, v2.md §9: a second outage, this time the app is stopped during it. The
/// slot is waiting (`pending`) until `apps.stop(db)`; once the stop is committed the slot is no
/// longer wanted and the entry reads `unknown` with the machine's message (or is gone) in both
/// listings, `pending_pods` and `ready_pods` stay 0 and nothing of `db` starts on the other
/// worker; `apps.start(db)` makes the slot wanted again and it reads `pending`. Negative
/// control: the judge refuses the waiting read for an unwanted slot (and the other doctored reads
/// of the first test), on a real read of this run.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_stopping_the_app_during_the_outage_makes_the_slot_unknown() {
    let mut v = vfleet(1, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(db(1)).await.ok();
    api.deploy(vapp("web").scale(2)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    wait_running(&v.f, "web", 2, 60).await;
    wait_ready_pods(&api, "db", 1, 90).await;
    wait_ready_pods(&api, "web", 2, 90).await;
    fill_the_other_worker(&v, c.machine).await;
    let x = c.machine;
    let xid = v.f.id(x);
    let slot_id = api.pods("db").await[0]["id"].as_str().unwrap().to_string();
    let slot = Slot::Waiting(Some(slot_id.as_str()));

    v.f.c.kill(x).await;
    wait_machine(&api, &xid, "the machine is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    let started = Instant::now();
    let first = loop {
        let s = snap(&v.f, x).await;
        if let Err(e) = judge(&s, &xid, slot) {
            panic!("right after the commit: {e}\n  {}", s.show());
        }
        if s.web.iter().any(|p| p["machine_id"] == json!(xid)) && !s.on_x.is_empty() {
            break s;
        }
        assert!(
            started.elapsed() < secs(30),
            "web's pod on the lost machine was never seen: {}",
            s.show()
        );
    };
    negative_control(&first, &xid, &slot_id);
    let s = hold(&v.f, x, &xid, slot, secs(2), "before the stop").await;
    observe(&v.f, x, "before the stop", &s).await;

    api.app_action("db", "stop").await.ok();
    let (_, took) = converge(&v.f, x, &xid, Slot::Unwanted, secs(15), "apps.stop").await;
    eprintln!("T7 apps.stop read as unwanted after {took:?}");
    let s = hold(&v.f, x, &xid, Slot::Unwanted, secs(3), "apps.stop, held").await;
    observe(&v.f, x, "after apps.stop", &s).await;

    api.app_action("db", "start").await.ok();
    let (_, took) = converge(&v.f, x, &xid, slot, secs(15), "apps.start").await;
    eprintln!("T7 apps.start read as waiting after {took:?}");
    let s = hold(&v.f, x, &xid, slot, secs(3), "apps.start, held").await;
    observe(&v.f, x, "after apps.start", &s).await;
    v.shutdown().await;
}
