//! External volume provisioning through `/v2` (plan `cluster/app/volumes.md`, v2.md §11.5 answer
//! verbs, §12.2 `volume.*` events, §11.4 drain): the requests the leader sends, the answers a
//! handler or an infrastructure key gives, and what the machines do with them. Test ids
//! 110-117 (DECISIONS 19). The declaration, ephemeral and local volumes are in `v2_volumes.rs`.
//!
//! Rubric records covered (each test names its own): COR-312, COR-313, COR-314, COR-315,
//! COR-316, COR-210, COR-311, COR-016, EDGE-302, EDGE-305 (partly: the fake devices only
//! journal a format), FT-303, CON-301, IDM-302, REC-020 (restart of every controller), RES-018.
//! Launch blockers are marked [B].
//!
//! The handler is the test: either by hand (`Log` reads the `volume.*` events, answers go through
//! an `infrastructure` key, as a handler run's key would) or the `Cloud` helper, which plays
//! the AWS handler of the plan against a fake cloud and records every rule it sees broken
//! (a disk attached to two instances, a create without an instance id, a delete while
//! attached). A disk is the directory `<fake>/<external_id>/`; two machines mounting one disk are
//! two `_mounts` markers for one volume id. Machine sizes, zones and instance ids are injected.

#![cfg(feature = "integration-faults")]

#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_volumes.rs"]
mod vol;

use mach::*;
use serde_json::{Value, json};
use std::time::Duration;
use support::cluster::{LONG, SHORT};
use support::v2::*;
use support::wait_until;
use vol::*;

const TT: &str = "/data";

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// An app with `n` slots, each with an external disk of `gib` GiB (a volume handler exists).
fn ext_app(id: &str, gib: u64, n: u32) -> AppJson {
    vapp(id)
        .scale(n)
        .vol(TT, "data", "persistent", Some(gib * GIB))
}

/// The infrastructure client of any controller that is up.
fn infra_up(v: &V) -> V2 {
    for i in 0..v.controllers {
        if v.f.c.nodes[i].up() {
            return v.infra_client(i);
        }
    }
    panic!("no controller is up");
}

/// The volume id of slot `slot` of `app/data`.
async fn vid_of(api: &V2, app: &str, slot: u32) -> String {
    slot_status(api, app, "data", Some(slot))
        .await
        .unwrap_or_else(|| panic!("{app} has no status entry for slot {slot}"))["volume_id"]
        .as_str()
        .expect("volume_id")
        .to_string()
}

/// The `volume.*` events of `ty` for `app`/`slot`.
fn of_slot(log: &Log, ty: &str, app: &str, slot: u32) -> Vec<Value> {
    log.of(ty, app)
        .into_iter()
        .filter(|e| e["data"]["slot"] == json!(slot))
        .collect()
}

/// The message of the first pod of `app`.
async fn pod_message(api: &V2, app: &str) -> String {
    api.pods(app)
        .await
        .first()
        .and_then(|p| p["message"].as_str().map(str::to_string))
        .unwrap_or_default()
}

/// Waits until the first pod of `app` says `needle`.
async fn wait_pod_says(api: &V2, app: &str, needle: &str) -> String {
    wait_until(LONG, &format!("{app}'s pod says {needle:?}"), || {
        let (api, app, needle) = (api.clone(), app.to_string(), needle.to_string());
        async move {
            let m = pod_message(&api, &app).await;
            m.contains(&needle).then_some(m)
        }
    })
    .await
}

// ═════════════════════════════════ create ═════════════════════════════════

/// COR-313 [B], EDGE-305 (partly), v2.md §12.2: a persistent slot with a volume handler sends one
/// `volume.create` with exactly the documented `data` (size as a size string, the zone, machine
/// id and cloud instance id of the machine its pod was placed on, the app's labels); the
/// pod does not start and says why until `volumes.ready`; it then runs with the disk mounted at
/// its path, the disk is formatted once, and the state is `available` with the external id.
/// Controls: no second request while unanswered; a disk that already has a filesystem is
/// mounted and its files kept, the fake format journal shows no `format` for it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor313_create_request_has_the_documented_data_and_the_pod_waits_for_ready() {
    let v = vfleet(0, 1, vec![w("z-a", "i-a0")], Tune::quiet()).await;
    v.with_handler().await;
    let api = v.api();
    let infra = v.infra_client(0);
    let mut log = Log::new(api.clone());
    let (wnode, wid) = (v.workers[0], v.f.id(v.workers[0]));

    api.deploy(ext_app("db", 10, 1).set("labels", json!({"team": "core"})))
        .await
        .ok();
    let ev = log.wait("volume.create", "db", 1, 30).await;
    let d = &ev[0]["data"];
    assert_eq!(keys_of(d), data_keys("volume.create"), "data keys: {d}");
    let vid = d["volume_id"].as_str().unwrap().to_string();
    assert!(is_volume_id(&vid), "{vid}");
    assert_eq!(d["app_id"], json!("db"));
    assert_eq!(d["name"], json!("data"));
    assert_eq!(d["slot"], json!(0));
    assert_eq!(d["type"], json!("persistent"));
    assert_eq!(d["labels"], json!({"team": "core"}));
    assert_eq!(d["size"], json!("10Gi"), "sizes are size strings");
    assert_eq!(d["zone"], json!("z-a"));
    assert_eq!(d["machine_id"], json!(wid));
    assert_eq!(d["instance_id"], json!("i-a0"));

    // The pod waits and says why; the state says creating.
    let m = wait_pod_says(&api, "db", "volume.create sent, no answer yet").await;
    assert!(m.contains("data"), "{m}");
    assert!(running(&v.f, "db").is_empty());
    let st = slot_status(&api, "db", "data", Some(0)).await.unwrap();
    assert_eq!(st["state"], json!("creating"));
    assert_eq!(st["backing"], json!("external"));
    assert_eq!(st["zone"], json!("z-a"));
    assert_eq!(st["machine_id"], json!(wid));
    assert!(st["external_id"].is_null(), "{st}");
    assert!(
        st["size_bytes"].is_null(),
        "size_bytes is measured usage: {st}"
    );
    // Control: nothing else is sent while it waits.
    log.stays("volume.create", "db", 1, secs(2)).await;
    assert!(
        running(&v.f, "db").is_empty(),
        "the pod started without a disk"
    );

    // The answer.
    assert!(ready(&infra, &vid, "vol-1").await);
    let c = wait_slot_running(&v.f, "db", 0, 30).await;
    assert_eq!(
        bind_of(&c, TT),
        v.disk_dir("vol-1"),
        "the disk is mounted at the path"
    );
    wait_state(&api, "db", "data", Some(0), "available", 10).await;
    let st = slot_status(&api, "db", "data", Some(0)).await.unwrap();
    assert_eq!(st["external_id"], json!("vol-1"));
    assert!(st["message"].is_null());
    assert_eq!(v.mounted_on(&vid), vec![wnode]);
    let j = v.journal();
    assert_eq!(
        j.iter().filter(|l| *l == "format vol-1").count(),
        1,
        "{j:?}"
    );
    assert!(j.contains(&format!("mount {vid} vol-1")), "{j:?}");
    log.stays("volume.create", "db", 1, secs(1)).await;

    // EDGE-305: a disk that already holds a filesystem and files is mounted, not formatted.
    api.deploy(ext_app("old", 5, 1)).await.ok();
    let old = log.wait("volume.create", "old", 1, 30).await;
    let ovid = old[0]["data"]["volume_id"].as_str().unwrap().to_string();
    let dir = v.disk_dir("vol-old");
    put_file(&dir, ".nca-filesystem", b"ext4\n");
    put_file(&dir, "keep", b"precious");
    assert!(ready(&infra, &ovid, "vol-old").await);
    let c = wait_slot_running(&v.f, "old", 0, 30).await;
    assert_eq!(
        read_file(&bind_of(&c, TT), "keep"),
        Some(b"precious".to_vec())
    );
    let j = v.journal();
    assert!(
        !j.iter().any(|l| l == "format vol-old"),
        "a disk with a filesystem was formatted: {j:?}"
    );
    assert!(j.contains(&format!("mount {ovid} vol-old")), "{j:?}");
    v.shutdown().await;
}

/// IDM-302 [B], v2.md §11.5: every answer verb is idempotent and checked against the request in
/// flight. A verb that does not match the pending request is `applied: false` and changes
/// nothing; the first matching answer is `applied: true` and a repeat is `applied: false`; a
/// `ready` that names a different disk afterwards changes nothing; `ready` without an
/// `external_id` is `invalid`; `404` for an id that never existed; and when eight identical
/// answers arrive at once exactly one is applied. An infrastructure key may answer.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm302_answers_are_idempotent_and_checked_against_the_pending_request() {
    let v = vfleet(
        1,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let infra = v.infra_client(0);
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let vid = log.wait("volume.create", "db", 1, 30).await[0]["data"]["volume_id"]
        .as_str()
        .unwrap()
        .to_string();

    // Wrong state: creating accepts ready and failed only.
    for verb_name in ["detached", "resized", "deleted"] {
        assert!(
            !verb(&infra, &vid, verb_name).await,
            "{verb_name} on a creating volume was applied"
        );
    }
    let st = slot_status(&api, "db", "data", Some(0)).await.unwrap();
    assert_eq!(
        st["state"],
        json!("creating"),
        "wrong-state answers change nothing"
    );
    // Malformed answers.
    let e = answer(&infra, &vid, "ready", json!({}))
        .await
        .expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("external_id"));
    answer(&infra, &vid, "ready", json!({"external_id": ""}))
        .await
        .expect_error(400, "invalid");
    let e = answer(
        &infra,
        &vid,
        "ready",
        json!({"external_id": "x", "nfs": "h:/p"}),
    )
    .await
    .expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("nfs"));
    assert_eq!(
        slot_status(&api, "db", "data", Some(0)).await.unwrap()["state"],
        json!("creating")
    );
    // Unknown id.
    answer(
        &infra,
        "v-00000000000000aa",
        "ready",
        json!({"external_id": "x"}),
    )
    .await
    .expect_error(404, "not_found");

    // The answer: applied once.
    assert!(ready(&infra, &vid, "vol-1").await);
    assert!(
        !ready(&infra, &vid, "vol-1").await,
        "a repeat of ready is applied twice"
    );
    assert!(
        !ready(&infra, &vid, "vol-other").await,
        "a ready for another disk was applied"
    );
    let st = slot_status(&api, "db", "data", Some(0)).await.unwrap();
    assert_eq!(st["external_id"], json!("vol-1"));
    assert_eq!(st["state"], json!("available"));
    for verb_name in ["detached", "resized", "deleted"] {
        assert!(
            !verb(&infra, &vid, verb_name).await,
            "{verb_name} on an available volume"
        );
    }
    assert!(
        !answer(&infra, &vid, "failed", json!({"message": "late"}))
            .await
            .ok()["applied"]
            .as_bool()
            .unwrap(),
        "a failure with nothing in flight was applied"
    );
    assert_eq!(
        slot_status(&api, "db", "data", Some(0)).await.unwrap()["state"],
        json!("available")
    );
    wait_slot_running(&v.f, "db", 0, 30).await;

    // Eight identical answers at once: one applied.
    api.deploy(ext_app("db2", 5, 1)).await.ok();
    let vid2 = log.wait("volume.create", "db2", 1, 30).await[0]["data"]["volume_id"]
        .as_str()
        .unwrap()
        .to_string();
    let handles: Vec<_> = (0..8)
        .map(|_| {
            let (c, id) = (infra.clone(), vid2.clone());
            tokio::spawn(async move { ready(&c, &id, "vol-race").await })
        })
        .collect();
    let mut applied = 0;
    for h in handles {
        if h.await.expect("answer task") {
            applied += 1;
        }
    }
    assert_eq!(applied, 1, "eight concurrent identical answers");
    assert_eq!(
        slot_status(&api, "db2", "data", Some(0)).await.unwrap()["external_id"],
        json!("vol-race")
    );
    wait_slot_running(&v.f, "db2", 0, 30).await;
    v.shutdown().await;
}

/// IDM-302 [B], v2.md §11.5: `volumes.failed` puts the volume in `failed` with the message,
/// the app's pod says `volume data failed: <message>` and does not start; nothing retries on its
/// own; another `failed` and a late `ready` are `applied: false`; a redeploy of the app retries
/// with a new `volume.create` (a new volume id; an answer for the old id is `applied: false`)
/// and the pod then runs.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm302_failed_surfaces_on_the_pod_and_a_redeploy_retries() {
    let v = vfleet(2, 1, vec![w("z-a", "i-a0")], Tune::quiet()).await;
    v.with_handler().await;
    let api = v.api();
    let infra = v.infra_client(0);
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let vid1 = log.wait("volume.create", "db", 1, 30).await[0]["data"]["volume_id"]
        .as_str()
        .unwrap()
        .to_string();

    let r = answer(
        &infra,
        &vid1,
        "failed",
        json!({"message": "quota exceeded"}),
    )
    .await
    .ok();
    assert_eq!(r["applied"], json!(true));
    let st = wait_state(&api, "db", "data", Some(0), "failed", 10).await;
    assert_eq!(st["message"], json!("quota exceeded"));
    let m = wait_pod_says(&api, "db", "failed: quota exceeded").await;
    assert!(m.contains("volume"), "{m}");
    assert!(running(&v.f, "db").is_empty());
    assert!(
        !answer(&infra, &vid1, "failed", json!({"message": "again"}))
            .await
            .ok()["applied"]
            .as_bool()
            .unwrap(),
        "a second failed was applied"
    );
    assert!(
        !ready(&infra, &vid1, "vol-late").await,
        "a failed volume took a ready"
    );
    assert_eq!(
        slot_status(&api, "db", "data", Some(0)).await.unwrap()["state"],
        json!("failed")
    );
    // Nothing retries by itself.
    log.stays("volume.create", "db", 1, secs(3)).await;

    // A redeploy retries.
    api.deploy(ext_app("db", 5, 1).env("V", "2")).await.ok();
    let ev = log.wait("volume.create", "db", 2, 30).await;
    let vid2 = ev[1]["data"]["volume_id"].as_str().unwrap().to_string();
    assert_ne!(vid1, vid2, "a failed create starts over with a new volume");
    assert!(
        !ready(&infra, &vid1, "vol-old").await,
        "the old request answered after the retry"
    );
    assert!(ready(&infra, &vid2, "vol-2").await);
    let c = wait_slot_running(&v.f, "db", 0, 30).await;
    assert_eq!(bind_of(&c, TT), v.disk_dir("vol-2"));
    let st = slot_status(&api, "db", "data", Some(0)).await.unwrap();
    assert_eq!(st["state"], json!("available"));
    assert!(st["message"].is_null(), "{st}");
    v.shutdown().await;
}

/// COR-313 [B]: an unanswered request is sent again on the repeat schedule (here every 3 s;
/// the plan's default is 10 minutes), the same request each time (same volume id and
/// data), for a create and for a detach, and no more once it is answered. Control: the first
/// repeat does not come at once.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor313_unanswered_requests_are_sent_again_on_the_repeat_schedule() {
    let v = vfleet(
        3,
        1,
        vec![w("z-a", "i-a0")],
        Tune::quiet().repeat(3).idle(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let infra = v.infra_client(0);
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let ev = log.wait("volume.create", "db", 3, 40).await;
    let vid = ev[0]["data"]["volume_id"].as_str().unwrap().to_string();
    for e in &ev {
        assert_eq!(e["data"], ev[0]["data"], "a repeat is the same request");
    }
    for pair in ev.windows(2) {
        let gap = ts(&pair[1]) - ts(&pair[0]);
        assert!(
            (2_500..=9_000).contains(&gap),
            "repeats are 3 s apart, not {gap} ms: {:?}",
            ev.iter().map(brief).collect::<Vec<_>>()
        );
    }
    assert!(ready(&infra, &vid, "vol-1").await);
    wait_slot_running(&v.f, "db", 0, 30).await;
    let n = log.count("volume.create", "db").await;
    log.stays("volume.create", "db", n, secs(4)).await;

    // A detach nobody answers is sent again, too.
    api.app_action("db", "stop").await.ok();
    let ev = log.wait("volume.detach", "db", 2, 40).await;
    assert_eq!(ev[0]["data"], ev[1]["data"]);
    assert_eq!(ev[0]["data"]["force"], json!(false));
    assert!(
        ts(&ev[1]) - ts(&ev[0]) >= 2_500,
        "{:?}",
        ev.iter().map(brief).collect::<Vec<_>>()
    );
    assert!(verb(&infra, &vid, "detached").await);
    wait_state(&api, "db", "data", Some(0), "detached", 10).await;
    let n = log.count("volume.detach", "db").await;
    log.stays("volume.detach", "db", n, secs(4)).await;
    v.shutdown().await;
}

// ═════════════════════════════ per-slot disks ═════════════════════════════

/// COR-313, COR-311 (external), v2.md §11.5: each slot has a disk of its own, created once and in
/// the zone of the machine its pod was placed on; scaling down detaches the highest slot's
/// disk after the idle time (and only that one), keeps it, and scaling up attaches it again
/// instead of creating a new one; the data of each slot survives, the cloud's own rules
/// (one instance per disk, zone, no duplicate create) are never broken. Status entries are
/// per slot through the whole cycle.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor313_each_slot_has_its_own_disk_and_scaling_detaches_and_attaches_it() {
    let v = vfleet(
        4,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet().idle(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 2)).await.ok();
    let c0 = wait_slot_running(&v.f, "db", 0, 60).await;
    let c1 = wait_slot_running(&v.f, "db", 1, 60).await;
    let creates = cloud.wait("volume.create", "db", 2, 30).await;
    let mut slots: Vec<u64> = creates
        .iter()
        .map(|e| e["data"]["slot"].as_u64().unwrap())
        .collect();
    slots.sort();
    assert_eq!(slots, vec![0, 1], "one create per slot");
    assert_ne!(
        creates[0]["data"]["volume_id"],
        creates[1]["data"]["volume_id"]
    );
    assert_ne!(bind_of(&c0, TT), bind_of(&c1, TT), "a disk per slot");
    let (vid0, vid1) = (vid_of(&api, "db", 0).await, vid_of(&api, "db", 1).await);
    put_file(&bind_of(&c0, TT), "bytes", &blob(100, 4096));
    put_file(&bind_of(&c1, TT), "bytes", &blob(101, 4096));
    let inst = |node: usize| if node == v.workers[0] { "i-a0" } else { "i-a1" }.to_string();
    for (vid, c) in [(&vid0, &c0), (&vid1, &c1)] {
        let d = cloud.disk_of(vid).expect("a disk");
        assert_eq!(
            d.instance,
            Some(inst(c.machine)),
            "attached where its pod runs"
        );
        assert_eq!(d.zone.as_deref(), Some("z-a"));
        assert_eq!(d.size.as_deref(), Some("5Gi"));
    }

    // Scale down: slot 1's disk is detached after the idle time, slot 0's is not touched.
    api.deploy(ext_app("db", 5, 1)).await.ok();
    wait_running(&v.f, "db", 1, 30).await;
    let det = cloud.wait("volume.detach", "db", 1, 30).await;
    assert_eq!(det[0]["data"]["slot"], json!(1));
    assert_eq!(det[0]["data"]["force"], json!(false));
    assert_eq!(det[0]["data"]["volume_id"], json!(vid1));
    let st1 = wait_state(&api, "db", "data", Some(1), "detached", 20).await;
    assert!(
        st1["machine_id"].is_null(),
        "a detached disk has no machine: {st1}"
    );
    assert_eq!(st1["external_id"], creates_ext(&cloud, &vid1));
    assert_eq!(
        slot_status(&api, "db", "data", Some(0)).await.unwrap()["state"],
        json!("available")
    );
    assert_eq!(
        slot_container(&v.f, "db", 0).map(|c| c.id),
        Some(c0.id.clone())
    );
    assert!(
        v.mounted_on(&vid1).is_empty(),
        "a detached disk is unmounted"
    );
    assert_eq!(cloud.disk_of(&vid1).unwrap().instance, None);
    log.refresh().await;
    assert!(
        of_slot(&log, "volume.detach", "db", 0).is_empty(),
        "slot 0 was detached"
    );

    // Scale up: an attach, not a create.
    api.deploy(ext_app("db", 5, 2)).await.ok();
    let c1b = wait_slot_running(&v.f, "db", 1, 60).await;
    let att = cloud.wait("volume.attach", "db", 1, 30).await;
    assert_eq!(att[0]["data"]["slot"], json!(1));
    assert_eq!(att[0]["data"]["volume_id"], json!(vid1));
    assert_eq!(att[0]["data"]["zone"], json!("z-a"));
    assert_eq!(att[0]["data"]["machine_id"], json!(v.f.id(c1b.machine)));
    assert_eq!(att[0]["data"]["instance_id"], json!(inst(c1b.machine)));
    assert_eq!(keys_of(&att[0]["data"]), data_keys("volume.attach"));
    assert_eq!(
        cloud.events("volume.create", "db").len(),
        2,
        "no new create"
    );
    assert_eq!(
        read_file(&bind_of(&c1b, TT), "bytes"),
        Some(blob(101, 4096)),
        "slot 1's data"
    );
    assert_eq!(
        read_file(&bind_of(&c0, TT), "bytes"),
        Some(blob(100, 4096)),
        "slot 0's data"
    );
    assert!(cloud.disks().iter().all(|d| d.creates == 1));
    let st = status(&api, "db", "data").await;
    assert_eq!(st.len(), 2);
    assert!(
        st.iter()
            .all(|s| s["state"] == json!("available") && s["backing"] == json!("external"))
    );
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

/// The external id the fake cloud gave `volume_id`.
fn creates_ext(cloud: &Cloud, volume_id: &str) -> Value {
    json!(cloud.disk_of(volume_id).expect("disk").ext)
}

/// v2.md §9 `VolumeStatus` through a whole life cycle: `creating` (message null), `available`
/// with `external_id`, `detaching`, `detached` (no machine), `attaching`, `available`, `resizing`
/// with the old size until `resized`, then the app is removed: `retained`. Each state is held by
/// withholding the answer, so a test reads it before it passes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn volume_status_follows_the_whole_life_cycle() {
    let v = vfleet(5, 1, vec![w("z-a", "i-a0")], Tune::quiet().idle(1)).await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    cloud.hold("create");
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let st = wait_state(&api, "db", "data", Some(0), "creating", 30).await;
    assert!(
        st["external_id"].is_null() && st["message"].is_null(),
        "{st}"
    );
    let vid = st["volume_id"].as_str().unwrap().to_string();
    cloud.release("create");
    let st = wait_state(&api, "db", "data", Some(0), "available", 30).await;
    let ext = st["external_id"].as_str().expect("external id").to_string();
    wait_slot_running(&v.f, "db", 0, 30).await;

    cloud.hold("detach");
    api.app_action("db", "stop").await.ok();
    let st = wait_state(&api, "db", "data", Some(0), "detaching", 30).await;
    assert_eq!(st["external_id"], json!(ext), "{st}");
    cloud.release("detach");
    let st = wait_state(&api, "db", "data", Some(0), "detached", 30).await;
    assert!(st["machine_id"].is_null(), "{st}");
    assert_eq!(st["external_id"], json!(ext));

    cloud.hold("attach");
    api.app_action("db", "start").await.ok();
    wait_state(&api, "db", "data", Some(0), "attaching", 30).await;
    cloud.release("attach");
    wait_state(&api, "db", "data", Some(0), "available", 30).await;
    wait_slot_running(&v.f, "db", 0, 30).await;

    cloud.hold("resize");
    api.deploy(ext_app("db", 8, 1)).await.ok();
    wait_state(&api, "db", "data", Some(0), "resizing", 30).await;
    assert_eq!(cloud.disk_of(&vid).unwrap().size.as_deref(), Some("5Gi"));
    cloud.release("resize");
    wait_state(&api, "db", "data", Some(0), "available", 30).await;
    wait_until(LONG, "the disk is grown", || {
        let d = cloud
            .disk_of(&vid)
            .filter(|d| d.size.as_deref() == Some("8Gi"));
        async move { d.map(|_| ()) }
    })
    .await;

    api.remove_app("db").await.ok();
    let st = wait_state(&api, "db", "data", Some(0), "retained", 40).await;
    assert_eq!(st["volume_id"], json!(vid));
    assert_eq!(st["external_id"], json!(ext));
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ resize ═════════════════════════════════

/// COR-315 [B], v2.md §12.2 `volume.resize`: growing the declared size of an external volume sends
/// one `volume.resize` with the external id and the new size as a size string; the state is
/// `resizing` with the old size until `volumes.resized`, then `available` with the new size
/// and the machine grows the filesystem (journal `grow`); the pod keeps running; `resized`
/// repeats are `applied: false`; a redeploy at the same size sends nothing; a shrink is
/// refused.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor315_growing_an_external_volume_sends_resize_and_grows_the_filesystem() {
    let v = vfleet(6, 1, vec![w("z-a", "i-a0")], Tune::quiet()).await;
    v.with_handler().await;
    let api = v.api();
    let infra = v.infra_client(0);
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 10, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    put_file(&bind_of(&c, TT), "bytes", &blob(5, 8192));
    let vid = vid_of(&api, "db", 0).await;
    let ext = creates_ext(&cloud, &vid);

    // Same size: nothing sent.
    api.deploy(ext_app("db", 10, 1)).await.ok();
    api.deploy(ext_app("db", 5, 1))
        .await
        .expect_error(400, "invalid");

    cloud.hold("resize");
    api.deploy(ext_app("db", 20, 1)).await.ok();
    let ev = log.wait("volume.resize", "db", 1, 30).await;
    assert_eq!(
        keys_of(&ev[0]["data"]),
        data_keys("volume.resize"),
        "{}",
        ev[0]["data"]
    );
    assert_eq!(ev[0]["data"]["size"], json!("20Gi"));
    assert_eq!(ev[0]["data"]["external_id"], ext);
    assert_eq!(ev[0]["data"]["volume_id"], json!(vid));
    wait_state(&api, "db", "data", Some(0), "resizing", 20).await;
    assert_eq!(
        cloud.disk_of(&vid).unwrap().size.as_deref(),
        Some("10Gi"),
        "the disk keeps its size until the resize is answered"
    );
    assert!(
        !verb(&infra, &vid, "detached").await,
        "detached while resizing"
    );
    cloud.release("resize");
    wait_state(&api, "db", "data", Some(0), "available", 30).await;
    assert!(
        !verb(&infra, &vid, "resized").await,
        "a repeat of resized was applied"
    );
    wait_until(LONG, "the filesystem is grown", || {
        let j = v.journal();
        let want = format!("grow {vid} ");
        async move { j.iter().any(|l| l.starts_with(&want)).then_some(()) }
    })
    .await;
    let grow: Vec<String> = v
        .journal()
        .into_iter()
        .filter(|l| l.starts_with(&format!("grow {vid} ")))
        .collect();
    assert_eq!(grow, vec![format!("grow {vid} {}", 20 * GIB)]);
    assert_eq!(
        slot_container(&v.f, "db", 0).map(|x| x.id),
        Some(c.id.clone()),
        "the pod was not restarted"
    );
    assert_eq!(read_file(&bind_of(&c, TT), "bytes"), Some(blob(5, 8192)));
    log.refresh().await;
    assert_eq!(log.of("volume.resize", "db").len(), 1, "one resize request");
    assert_eq!(cloud.disk_of(&vid).unwrap().size.as_deref(), Some("20Gi"));
    v.shutdown().await;
}

// ═════════════════════════════════ removal ═════════════════════════════════

/// COR-316 [B], RES-018: removing an app. With `retain=false` the disk is detached (`volume.detach`
/// answered) and only then deleted (`volume.delete` with the external id, never while attached);
/// `deleted` makes the volume vanish from the lists and status, and a repeat is `applied:
/// false`. With `retain=true` the disk is detached and kept: `retained` in the status, never a
/// delete; deploying the app again with the same id attaches the same volume (`volume.attach`,
/// no create) and the data is there.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor316_removal_deletes_unretained_disks_and_keeps_retained_ones() {
    let v = vfleet(
        7,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet().idle(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let infra = v.infra_client(0);
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    let keep = || vapp("keep").vol_retain(TT, "data", "persistent", Some(5 * GIB), true);
    let gone = || vapp("gone").vol_retain(TT, "data", "persistent", Some(5 * GIB), false);
    api.deploy(keep()).await.ok();
    api.deploy(gone()).await.ok();
    let ck = wait_slot_running(&v.f, "keep", 0, 60).await;
    let cg = wait_slot_running(&v.f, "gone", 0, 60).await;
    put_file(&bind_of(&ck, TT), "bytes", &blob(1, 2048));
    let (vk, vg) = (vid_of(&api, "keep", 0).await, vid_of(&api, "gone", 0).await);
    let (ek, eg) = (creates_ext(&cloud, &vk), creates_ext(&cloud, &vg));
    assert_ne!(cg.id, ck.id);

    // The disk of `gone` is deleted only after its detach is answered.
    cloud.hold("detach");
    api.remove_app("gone").await.ok();
    api.remove_app("keep").await.ok();
    log.wait("volume.detach", "gone", 1, 40).await;
    log.wait("volume.detach", "keep", 1, 40).await;
    log.stays("volume.delete", "gone", 0, secs(2)).await;
    cloud.release("detach");
    let del = log.wait("volume.delete", "gone", 1, 40).await;
    assert_eq!(keys_of(&del[0]["data"]), data_keys("volume.delete"));
    assert_eq!(del[0]["data"]["external_id"], eg);
    assert_eq!(del[0]["data"]["volume_id"], json!(vg));
    wait_until(
        LONG,
        "the cloud deleted the disk and the answer was applied",
        || {
            let ok = cloud
                .answers()
                .iter()
                .any(|(verb, id, applied)| verb == "deleted" && *id == vg && *applied);
            async move { ok.then_some(()) }
        },
    )
    .await;
    api.get("/v2/apps/gone/volumes/data/status")
        .await
        .expect_error(404, "not_found");
    assert!(
        api.list_all("/v2/volumes", &[("app_id", "gone")])
            .await
            .is_empty()
    );
    assert!(
        cloud.disk_of(&vg).unwrap().deleted,
        "the cloud deleted the disk"
    );
    assert!(
        !verb(&infra, &vg, "deleted").await,
        "a repeat of deleted was applied"
    );
    assert!(
        !ready(&infra, &vg, "vol-x").await,
        "an answer for a deleted volume was applied"
    );

    // The retained one is kept.
    let st = wait_state(&api, "keep", "data", Some(0), "retained", 40).await;
    assert_eq!(st["external_id"], ek);
    assert_eq!(st["volume_id"], json!(vk));
    assert!(!cloud.disk_of(&vk).unwrap().deleted);
    assert_eq!(cloud.disk_of(&vk).unwrap().instance, None, "kept, detached");
    log.stays("volume.delete", "keep", 0, secs(2)).await;
    assert_eq!(
        api.list_all("/v2/volumes", &[("app_id", "keep")])
            .await
            .len(),
        1
    );

    // Deploying it again finds it again.
    api.deploy(keep()).await.ok();
    let c = wait_slot_running(&v.f, "keep", 0, 60).await;
    assert_eq!(vid_of(&api, "keep", 0).await, vk, "the same volume");
    assert_eq!(
        read_file(&bind_of(&c, TT), "bytes"),
        Some(blob(1, 2048)),
        "its data"
    );
    log.refresh().await;
    assert_eq!(log.of("volume.create", "keep").len(), 1, "no second create");
    assert_eq!(log.of("volume.attach", "keep").len(), 1, "one attach");
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

/// COR-316 [B], IDM-302: an app removed (`retain=false`) while its `volume.create` is still
/// unanswered must not leak the disk: the create is answered afterwards, the disk is detached
/// and deleted and the volume disappears. And a create that FAILS after the app was removed also
/// leaves nothing behind (no row stuck in `failed`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor316_removal_while_a_create_is_in_flight_leaks_nothing() {
    let v = vfleet(0, 1, vec![w("z-a", "i-a0")], Tune::quiet()).await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    let app = |id: &str| vapp(id).vol_retain(TT, "data", "persistent", Some(5 * GIB), false);

    // 1. The create is answered after the removal.
    cloud.hold("create");
    api.deploy(app("late")).await.ok();
    let vid = log.wait("volume.create", "late", 1, 30).await[0]["data"]["volume_id"]
        .as_str()
        .unwrap()
        .to_string();
    api.remove_app("late").await.ok();
    nap(1500).await;
    cloud.release("create");
    let d = wait_until(LONG, "the cloud made the disk", || {
        let d = cloud.disk_of(&vid);
        async move { d }
    })
    .await;
    wait_until(LONG, "the disk is deleted again", || {
        let d = cloud.disk_of(&vid).filter(|d| d.deleted);
        async move { d.map(|_| ()) }
    })
    .await;
    assert_eq!(d.creates, 1);
    // 2. The create fails after the removal: the answer is taken and nothing is left that a
    // new deploy of the same app trips over (the status of a removed app is 404 either way).
    cloud.hold("create");
    api.deploy(app("fail")).await.ok();
    let ev = log.wait("volume.create", "fail", 1, 30).await;
    let fvid = ev[0]["data"]["volume_id"].as_str().unwrap().to_string();
    api.remove_app("fail").await.ok();
    nap(1500).await;
    cloud.fail_next("create", "no capacity");
    cloud.release("create");
    wait_until(LONG, "the failure of the create was taken", || {
        let ok = cloud
            .answers()
            .iter()
            .any(|(verb, id, applied)| verb == "failed" && *id == fvid && *applied);
        async move { ok.then_some(()) }
    })
    .await;
    assert!(
        cloud.disk_of(&fvid).is_none_or(|d| d.deleted),
        "a failed create left a disk"
    );
    nap(1500).await;
    api.deploy(app("fail")).await.ok();
    let ev = log.wait("volume.create", "fail", 2, 30).await;
    assert_ne!(ev[1]["data"]["volume_id"], json!(fvid), "a new volume");
    wait_slot_running(&v.f, "fail", 0, 60).await;
    assert_eq!(
        cloud
            .disks()
            .iter()
            .filter(|d| !d.deleted && d.volume_id != fvid)
            .count(),
        1,
        "exactly the new disk of `fail` is left: {:?}",
        cloud.disks()
    );
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════ zones and capacity ═════════════════════════════

/// COR-314 [B], COR-306/308 (the zone part): a pod whose disk exists runs only in the disk's zone
/// and never elsewhere, even when that zone has no room; the pending pod raises
/// `capacity.needed` with `required_zone` set to the disk's zone (a pod without a disk in
/// the same cluster shortage has `required_zone: null`); when room appears in the zone the pod
/// runs there.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor314_pod_runs_in_its_disks_zone_and_capacity_needed_names_the_zone() {
    let v = vfleet(
        1,
        1,
        vec![w("z-a", "i-a0"), w("z-b", "i-b0")],
        Tune::quiet().grace(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let vid = vid_of(&api, "db", 0).await;
    let zone = if c.machine == v.workers[0] {
        "z-a"
    } else {
        "z-b"
    };
    assert_eq!(
        cloud.disk_of(&vid).unwrap().zone.as_deref(),
        Some(zone),
        "the disk is in the pod's zone"
    );
    let st = slot_status(&api, "db", "data", Some(0)).await.unwrap();
    assert_eq!(st["zone"], json!(zone));

    api.app_action("db", "stop").await.ok();
    wait_running(&v.f, "db", 0, 30).await;
    // Fill both machines, so only a new machine in `zone` helps.
    api.deploy(mach::svc("hog", 3.8, 512).scale(2)).await.ok();
    wait_running(&v.f, "hog", 2, 60).await;
    api.deploy(mach::svc("free", 0.5, 256)).await.ok();
    api.app_action("db", "start").await.ok();

    let needed = wait_until(LONG, "capacity.needed for the pod with a disk", || {
        let api = api.clone();
        async move {
            let ev = api.events_after(0, &["capacity.needed"]).await;
            ev.into_iter()
                .find(|e| e["data"]["required_zone"] == json!(zone))
        }
    })
    .await;
    assert!(needed["data"]["pending_pods"].as_u64().unwrap() >= 1);
    // The pod without a disk raises its own, with no zone.
    wait_until(LONG, "capacity.needed for the pod without a disk", || {
        let api = api.clone();
        async move {
            let ev = api.events_after(0, &["capacity.needed"]).await;
            ev.into_iter()
                .find(|e| e["data"]["required_zone"].is_null())
        }
    })
    .await;
    nap(2000).await;
    assert!(
        running(&v.f, "db").is_empty(),
        "the pod ran without room in its disk's zone"
    );
    assert!(running(&v.f, "free").is_empty());

    // Room appears: the pod runs in its zone.
    api.remove_app("hog").await.ok();
    let c2 = wait_slot_running(&v.f, "db", 0, 60).await;
    assert_eq!(c2.machine, c.machine, "back in its zone");
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ drain ═════════════════════════════════

/// EDGE-302 [B], COR-314 [B], COR-016 [B]: draining a machine with an attached external disk
/// detaches it (`volume.detach`, not forced) and the drain does NOT complete while the disk is
/// attached; the pod waits on the other machine until the detach is answered; then a
/// `volume.attach` for the other machine, the pod runs there with its data, and the drain
/// completes. The disk is never mounted by two machines; the cloud never sees it attached
/// twice.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_drain_detaches_the_disk_waits_for_the_answer_and_attaches_it_elsewhere() {
    let v = vfleet(
        2,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    put_file(&bind_of(&c, TT), "bytes", &blob(9, 4096));
    let vid = vid_of(&api, "db", 0).await;
    let (x, y) = (
        c.machine,
        v.workers.iter().copied().find(|w| *w != c.machine).unwrap(),
    );
    let (xid, yid) = (v.f.id(x), v.f.id(y));
    let inst = |n: usize| if n == v.workers[0] { "i-a0" } else { "i-a1" };
    let sampler = v.sampler(SampleOpts::default());

    cloud.hold("detach");
    let r = api.drain(&xid, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let det = log.wait("volume.detach", "db", 1, 40).await;
    let d = &det[0]["data"];
    assert_eq!(keys_of(d), data_keys("volume.detach"));
    assert_eq!(d["force"], json!(false));
    assert_eq!(d["machine_id"], json!(xid));
    assert_eq!(d["instance_id"], json!(inst(x)));
    assert_eq!(d["volume_id"], json!(vid));
    // Unanswered: the drain is not over, the pod waits, nothing is attached to the other machine.
    nap(3000).await;
    assert_eq!(
        api.drain_status(&xid).await["state"],
        json!("running"),
        "the drain completed with a disk attached"
    );
    assert!(
        running(&v.f, "db").is_empty(),
        "the pod runs while its disk is detaching"
    );
    log.refresh().await;
    assert!(
        log.of("volume.attach", "db").is_empty(),
        "an attach before the detach was answered"
    );
    let m = pod_message(&api, "db").await;
    assert!(m.contains("detached"), "the pod says why: {m:?}");
    assert_eq!(
        cloud.disk_of(&vid).unwrap().instance,
        Some(inst(x).to_string())
    );

    cloud.release("detach");
    let att = log.wait("volume.attach", "db", 1, 40).await;
    assert_eq!(att[0]["data"]["machine_id"], json!(yid));
    assert_eq!(att[0]["data"]["instance_id"], json!(inst(y)));
    let c2 = wait_slot_running(&v.f, "db", 0, 60).await;
    assert_eq!(c2.machine, y);
    assert_eq!(
        read_file(&bind_of(&c2, TT), "bytes"),
        Some(blob(9, 4096)),
        "its data"
    );
    let done = wait_drain_over(&api, &xid, 60).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert_eq!(v.mounted_on(&vid), vec![y]);
    assert_eq!(
        cloud.attachments(),
        vec![
            (vid.clone(), inst(x).to_string()),
            (vid.clone(), inst(y).to_string())
        ]
    );
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    let (bad, n) = sampler.finish().await;
    assert!(bad.is_empty(), "{bad:?} ({n} samples)");
    cloud.stop().await;
    v.shutdown().await;
}

/// COR-016 [B], EDGE-302 [B], COR-314 [B], decision 24: one drain, two slots on the machine. The
/// slot with an ephemeral volume moves surge-then-retire: the move copy runs next to the draining
/// copy (two containers and two pods listed at once), the app never has fewer than one container,
/// and its runtime log shows a start before the old container stopped. The slot with an external
/// disk is stop-then-start: it is down for a while (the disk is detached from one machine and
/// attached to the other in between), at no time are there two containers of the slot or the disk
/// on two machines, no container is created before the old one stopped, the cloud never sees the
/// disk attached twice, and the data is there afterwards. Negative control: the same sampler and
/// the same runtime-log check find the surge in the ephemeral slot (so they would find a
/// two-container disk slot).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_a_drain_moves_an_ephemeral_slot_by_surge_and_a_disk_slot_by_stop_then_start() {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, Ordering};
    let v = vfleet(
        5,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    put_file(&bind_of(&c, TT), "bytes", &blob(5, 4096));
    let vid = vid_of(&api, "db", 0).await;
    let (x, y) = (
        c.machine,
        v.workers.iter().copied().find(|w| *w != c.machine).unwrap(),
    );
    let xid = v.f.id(x);
    api.deploy(vapp("eph").vol("/scratch", "scratch", "ephemeral", Some(GIB)))
        .await
        .ok();
    let e = wait_slot_running(&v.f, "eph", 0, 60).await;
    assert_eq!(e.machine, x, "premise: both slots run on the same machine");

    let sampler = v.sampler(SampleOpts {
        surge_ok: ["eph".to_string()].into_iter().collect(),
        min_running: vec![("eph".to_string(), 1)],
        ..Default::default()
    });
    let world = v.f.c.world.clone();
    let stop = Arc::new(AtomicBool::new(false));
    let flag = stop.clone();
    let counter = tokio::spawn(async move {
        let (mut max_eph, mut min_db, mut max_db) = (0usize, usize::MAX, 0usize);
        while !flag.load(Ordering::Relaxed) {
            let (mut eph, mut db) = (0usize, 0usize);
            for c in world.running() {
                match c.alloc() {
                    Some(a) if a.starts_with("eph/") => eph += 1,
                    Some(a) if a.starts_with("db/") => db += 1,
                    _ => {}
                }
            }
            (max_eph, min_db, max_db) = (max_eph.max(eph), min_db.min(db), max_db.max(db));
            tokio::time::sleep(Duration::from_millis(15)).await;
        }
        (max_eph, min_db, max_db)
    });

    let r = api.drain(&xid, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let mut listed = 0usize;
    let mut ids = std::collections::BTreeSet::new();
    let started = std::time::Instant::now();
    loop {
        let pods = api.pods("eph").await;
        listed = listed.max(pods.len());
        ids.extend(
            pods.iter()
                .filter_map(|p| p["id"].as_str().map(str::to_string)),
        );
        if api.drain_status(&xid).await["state"] != json!("running") {
            break;
        }
        assert!(started.elapsed() < secs(120), "the drain does not finish");
        nap(100).await;
    }
    assert_eq!(api.drain_status(&xid).await["state"], json!("completed"));
    let c2 = wait_slot_running(&v.f, "db", 0, 60).await;
    assert_eq!(c2.machine, y, "the disk slot started on the other machine");
    assert_eq!(
        read_file(&bind_of(&c2, TT), "bytes"),
        Some(blob(5, 4096)),
        "its data"
    );
    let e2 = wait_slot_running(&v.f, "eph", 0, 60).await;
    assert_eq!(e2.machine, y, "the ephemeral slot moved too");
    stop.store(true, Ordering::Relaxed);
    let (max_eph, min_db, max_db) = counter.await.unwrap();
    assert_eq!(max_eph, 2, "the move copy ran next to the draining copy");
    assert_eq!(min_db, 0, "the disk slot was down between stop and start");
    assert_eq!(max_db, 1, "never two containers of the disk slot");
    assert_eq!(listed, 2, "apps.pods lists both copies during the move");
    assert_eq!(ids.len(), 2, "each copy has its own pod id: {ids:?}");
    assert_eq!(running(&v.f, "eph").len(), 1);
    let (bad, n) = sampler.finish().await;
    assert!(bad.is_empty(), "{bad:?} ({n} samples)");
    // The runtime log, by slot (the two copies of a slot have the same container name on
    // different machines, so `start_before_stop` cannot tell them apart): a Start while an
    // earlier Start of the slot has no Stop yet is a surge.
    let surges = |app: &str| {
        use support::fakes::Op;
        let prefix = format!("{app}/main/");
        let (mut open, mut surges) = (0usize, 0usize);
        for c in v.f.c.world.calls() {
            if !c.alloc.as_deref().is_some_and(|a| a.starts_with(&prefix)) {
                continue;
            }
            match c.op {
                Op::Start => {
                    surges += usize::from(open > 0);
                    open += 1;
                }
                Op::Stop => open = open.saturating_sub(1),
                _ => {}
            }
        }
        surges
    };
    assert_eq!(
        surges("db"),
        0,
        "a container of the disk slot was started before the old one stopped"
    );
    assert!(
        surges("eph") > 0,
        "control: the ephemeral slot did start its copy before the old one stopped"
    );
    assert_eq!(v.mounted_on(&vid), vec![y]);
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

/// COR-016, EDGE-302: a machine that stores a local persistent volume cannot be drained
/// (`conflict`, the machine stays active and keeps its pod), whether the pod runs or its app
/// was removed with the volume retained; a machine with no such volume drains. Control: the
/// other machine drains.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_a_machine_with_a_local_persistent_volume_cannot_be_drained() {
    let v = vfleet(3, 1, vec![w_plain(50), w_plain(50)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(vapp("db").vol(TT, "data", "persistent", Some(GIB)))
        .await
        .ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let (x, y) = (
        c.machine,
        v.workers.iter().copied().find(|w| *w != c.machine).unwrap(),
    );
    let xid = v.f.id(x);
    let e = api
        .drain(&xid, Some(60_000))
        .await
        .expect_error(409, "conflict");
    assert!(
        e.message.contains("local persistent volume"),
        "{}",
        e.message
    );
    nap(1500).await;
    assert_eq!(
        slot_container(&v.f, "db", 0).map(|c| c.id),
        Some(c.id.clone()),
        "the pod was moved"
    );
    let m = api.get(&format!("/v2/machines/{xid}")).await.ok();
    assert_ne!(m["status"], json!("draining"), "{m}");
    assert_eq!(api.drain_status(&xid).await["state"], json!("none"));

    // A retained volume of a removed app holds the machine too.
    api.remove_app("db").await.ok();
    wait_running(&v.f, "db", 0, 30).await;
    api.drain(&xid, Some(60_000))
        .await
        .expect_error(409, "conflict");

    // Control: the other machine has none.
    let r = api.drain(&v.f.id(y), Some(60_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    v.shutdown().await;
}

// ═════════════════════════════════ failure ═════════════════════════════════

/// FT-303 [B], CON-301 [B]: the disk of a machine that stays unreachable is detached with `force`
/// (the fence) after the force time; the slot does not start elsewhere until the forced detach is
/// answered; once answered the old machine's allocation is gone and the slot is attached to
/// another machine of the zone and runs there with its data. The cloud sees the instance
/// fenced, one attachment at a time; never two machines mount the disk; when the old machine
/// comes back it unmounts what it no longer owns.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft303_unreachable_machine_has_its_disk_force_detached_and_the_slot_moves() {
    let mut v = vfleet(
        4,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet().force(3),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    put_file(&bind_of(&c, TT), "bytes", &blob(3, 4096));
    let vid = vid_of(&api, "db", 0).await;
    let (x, y) = (
        c.machine,
        v.workers.iter().copied().find(|w| *w != c.machine).unwrap(),
    );
    let (xid, yid) = (v.f.id(x), v.f.id(y));
    let inst = |n: usize| if n == v.workers[0] { "i-a0" } else { "i-a1" };
    let sampler = v.sampler(SampleOpts {
        ignore_mounts_on: [x].into_iter().collect(),
        ..Default::default()
    });

    cloud.hold("detach");
    v.f.c.kill(x).await;
    v.f.c.world.power_off(x);
    let det = log.wait("volume.detach", "db", 1, 60).await;
    let d = &det[0]["data"];
    assert_eq!(
        d["force"],
        json!(true),
        "the detach of an unreachable machine is forced: {d}"
    );
    assert_eq!(d["machine_id"], json!(xid));
    assert_eq!(d["instance_id"], json!(inst(x)));
    assert!(
        log.of("volume.detach", "db")
            .iter()
            .all(|e| e["data"]["force"] == json!(true)),
        "no unforced detach of a lost machine"
    );
    // Unanswered: the slot stays where it is, nothing attaches elsewhere.
    nap(3000).await;
    assert!(
        running(&v.f, "db").is_empty(),
        "the slot started before its disk was fenced"
    );
    log.refresh().await;
    assert!(log.of("volume.attach", "db").is_empty());
    assert_eq!(
        slot_status(&api, "db", "data", Some(0)).await.unwrap()["state"],
        json!("detaching")
    );
    cloud.release("detach");
    let att = log.wait("volume.attach", "db", 1, 60).await;
    assert_eq!(att[0]["data"]["machine_id"], json!(yid));
    assert_eq!(att[0]["data"]["instance_id"], json!(inst(y)));
    let c2 = wait_slot_running(&v.f, "db", 0, 60).await;
    assert_eq!(c2.machine, y);
    assert_eq!(read_file(&bind_of(&c2, TT), "bytes"), Some(blob(3, 4096)));
    assert_eq!(cloud.forced(), vec![(vid.clone(), inst(x).to_string())]);
    assert!(cloud.fenced().contains(inst(x)));
    assert_eq!(
        cloud.attachments(),
        vec![
            (vid.clone(), inst(x).to_string()),
            (vid.clone(), inst(y).to_string())
        ]
    );
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    let (bad, n) = sampler.finish().await;
    assert!(bad.is_empty(), "{bad:?} ({n} samples)");

    // The old machine returns: it gives up what it no longer owns.
    v.f.c.start(x).await;
    v.f.wait_local(x).await;
    wait_until(LONG, "only the new machine mounts the disk", || {
        let on = v.mounted_on(&vid);
        async move { (on == vec![y]).then_some(()) }
    })
    .await;
    assert_eq!(running(&v.f, "db").len(), 1);
    cloud.stop().await;
    v.shutdown().await;
}

/// FT-303: a machine that comes back before the force time is not fenced: no `volume.detach` is
/// ever sent, the disk stays attached to it and its pod keeps running. Control for the test
/// above (the same outage, a longer force time).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft303_a_machine_that_returns_in_time_keeps_its_disk() {
    let mut v = vfleet(
        5,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet().force(40),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let vid = vid_of(&api, "db", 0).await;
    let x = c.machine;
    let xid = v.f.id(x);
    v.f.c.kill(x).await;
    wait_machine(&api, &xid, "unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    v.f.c.start(x).await;
    v.f.wait_local(x).await;
    wait_machine(&api, &xid, "active again", 60, |m| {
        m["status"] == json!("active")
    })
    .await;
    log.stays("volume.detach", "db", 0, secs(4)).await;
    assert_eq!(
        cloud.disk_of(&vid).unwrap().instance,
        Some(if x == v.workers[0] { "i-a0" } else { "i-a1" }.to_string())
    );
    assert!(cloud.forced().is_empty());
    assert_eq!(
        slot_status(&api, "db", "data", Some(0)).await.unwrap()["state"],
        json!("available")
    );
    wait_slot_running(&v.f, "db", 0, 60).await;
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ rollouts ═════════════════════════════════

/// COR-210 [B], CON-301: an image change of a persistent app with external disks replaces its
/// pods one slot at a time, stopping the old container before the new one is created; no slot
/// ever has two containers, no disk is bound by two, at least one pod keeps running, the disks
/// stay attached where they were (no detach, no attach, no create) and each slot's data is
/// there afterwards. Control: a stateless app of the same cluster does run two containers of a
/// slot during its rollout.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor210_external_slots_are_replaced_one_at_a_time_stop_then_start() {
    let v = vfleet(
        6,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 3)).await.ok();
    let mut before = Vec::new();
    for s in 0..3 {
        let c = wait_slot_running(&v.f, "db", s, 60).await;
        put_file(&bind_of(&c, TT), "bytes", &blob(200 + s as u64, 4096));
        before.push(c);
    }
    log.refresh().await;
    let (creates, attaches) = (
        log.of("volume.create", "db").len(),
        log.of("volume.attach", "db").len(),
    );
    assert_eq!(creates, 3);
    let sampler = v.sampler(SampleOpts {
        min_running: vec![("db".into(), 2)],
        ..Default::default()
    });
    api.deploy(ext_app("db", 5, 3).image("fixture/db:2"))
        .await
        .ok();
    for s in 0..3u32 {
        let id = before[s as usize].id.clone();
        wait_until(LONG, &format!("slot {s} runs the new image"), || {
            let c = slot_container(&v.f, "db", s).filter(|c| c.id != id);
            async move { c }
        })
        .await;
    }
    let (bad, n) = sampler.finish().await;
    assert!(bad.is_empty(), "{bad:?} ({n} samples)");
    assert!(n > 40, "{n} samples");
    let order = start_before_stop(&v.f.c.world, "db");
    assert!(
        order.is_empty(),
        "a replacement was created before the old pod stopped: {order:?}"
    );
    for s in 0..3u32 {
        let c = slot_container(&v.f, "db", s).unwrap();
        assert_eq!(
            bind_of(&c, TT),
            bind_of(&before[s as usize], TT),
            "slot {s} keeps its disk"
        );
        assert_eq!(
            read_file(&bind_of(&c, TT), "bytes"),
            Some(blob(200 + s as u64, 4096))
        );
    }
    log.refresh().await;
    assert_eq!(
        log.of("volume.create", "db").len(),
        creates,
        "no create during a rollout"
    );
    assert_eq!(
        log.of("volume.attach", "db").len(),
        attaches,
        "no attach during a rollout"
    );
    assert!(
        log.of("volume.detach", "db").is_empty(),
        "no detach during a rollout"
    );
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());

    // Control: a stateless rollout surges.
    api.deploy(vapp("web")).await.ok();
    wait_slot_running(&v.f, "web", 0, 30).await;
    api.deploy(vapp("web").env("V", "2")).await.ok();
    wait_until(LONG, "web surges", || {
        let n = running(&v.f, "web").len();
        async move { (n >= 2).then_some(()) }
    })
    .await;
    wait_until(LONG, "web settles", || {
        let n = running(&v.f, "web").len();
        async move { (n == 1).then_some(()) }
    })
    .await;
    assert!(
        !start_before_stop(&v.f.c.world, "web").is_empty(),
        "the detector sees a surge"
    );
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ shared ═════════════════════════════════

/// COR-313 (shared), COR-311: a shared volume has one request for the app (`slot`, `zone`,
/// `machine_id`, `instance_id` all null) once the app's pods exist; the pods wait with the
/// reason; `ready` needs the NFS export (`invalid` at `nfs` without one); then every replica mounts
/// the export at its path (the same directory) and runs; removal without `retain` deletes it
/// (`volume.delete`, `deleted`), with `retain` keeps it `retained`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor313_shared_volume_is_one_export_mounted_by_every_replica() {
    let v = vfleet(
        7,
        1,
        vec![w("z-a", "i-a0"), w("z-b", "i-b0")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let infra = v.infra_client(0);
    let mut log = Log::new(api.clone());
    let files = |retain: bool| {
        vapp("files")
            .scale(2)
            .vol_retain("/shared", "files", "shared", None, retain)
    };
    api.deploy(files(false)).await.ok();
    let ev = log.wait("volume.create", "files", 1, 30).await;
    let d = &ev[0]["data"];
    assert_eq!(keys_of(d), data_keys("volume.create"));
    assert_eq!(d["type"], json!("shared"));
    assert!(d["slot"].is_null() && d["zone"].is_null(), "{d}");
    assert!(
        d["machine_id"].is_null() && d["instance_id"].is_null(),
        "{d}"
    );
    let vid = d["volume_id"].as_str().unwrap().to_string();
    wait_pod_says(&api, "files", "volume.create sent, no answer yet").await;
    assert!(running(&v.f, "files").is_empty());
    log.stays("volume.create", "files", 1, secs(2)).await;

    let e = answer(&infra, &vid, "ready", json!({"external_id": "fs-1"}))
        .await
        .expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("nfs"));
    assert!(running(&v.f, "files").is_empty());
    let nfs = "fs-1.efs.example.com:/files/files";
    let r = answer(
        &infra,
        &vid,
        "ready",
        json!({"external_id": "fs-1", "nfs": nfs}),
    )
    .await
    .ok();
    assert_eq!(r["applied"], json!(true));
    wait_running(&v.f, "files", 2, 60).await;
    let cs = running(&v.f, "files");
    let (d0, d1) = (bind_of(&cs[0], "/shared"), bind_of(&cs[1], "/shared"));
    assert_eq!(d0, d1, "every replica mounts the same export");
    assert!(d0.starts_with(v.fake.join("nfs")), "{d0:?}");
    put_file(&d0, "shared.txt", b"hello");
    assert_eq!(read_file(&d1, "shared.txt"), Some(b"hello".to_vec()));
    assert!(
        v.journal()
            .iter()
            .any(|l| l.starts_with(&format!("mount {vid} fs-1"))),
        "{:?}",
        v.journal()
    );
    let st = slot_status(&api, "files", "files", None)
        .await
        .expect("a shared entry");
    assert_eq!(st["state"], json!("available"));
    assert_eq!(st["external_id"], json!("fs-1"));
    assert!(st["slot"].is_null());
    assert_eq!(st["backing"], json!("external"));

    // Removal without retain deletes the export.
    api.remove_app("files").await.ok();
    let del = log.wait("volume.delete", "files", 1, 60).await;
    assert_eq!(del[0]["data"]["external_id"], json!("fs-1"));
    assert!(verb(&infra, &vid, "deleted").await);
    assert!(!verb(&infra, &vid, "deleted").await, "a repeat of deleted");
    wait_until(LONG, "the export is gone", || {
        let api = api.clone();
        async move { (api.get("/v2/apps/files/volumes/files/status").await.status == 404).then_some(()) }
    })
    .await;

    // With retain it is kept.
    api.deploy(files(true).env("V", "2")).await.ok();
    let ev = log.wait("volume.create", "files", 2, 30).await;
    let vid2 = ev[1]["data"]["volume_id"].as_str().unwrap().to_string();
    assert!(ready_nfs(&infra, &vid2, "fs-2", "fs-2.efs.example.com:/files/files").await);
    wait_running(&v.f, "files", 2, 60).await;
    api.remove_app("files").await.ok();
    wait_state(&api, "files", "files", None, "retained", 40).await;
    log.stays("volume.delete", "files", 1, secs(2)).await;
    v.shutdown().await;
}

async fn ready_nfs(api: &V2, vid: &str, ext: &str, nfs: &str) -> bool {
    answer(api, vid, "ready", json!({"external_id": ext, "nfs": nfs}))
        .await
        .ok()["applied"]
        .as_bool()
        .unwrap()
}

// ═════════════════════════════ backing and resilience ═════════════════════════════

/// COR-312 [B]: whether a persistent volume is local or external is decided when it is first
/// declared (a volume handler exists or not) and then kept: a volume declared before the
/// handler stays local on every slot, also slots added later; a volume declared after it is
/// external; removing the handler changes neither. No `volume.*` request is ever sent for a
/// local volume.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor312_each_volume_keeps_the_backing_it_was_declared_with() {
    let v = vfleet(
        0,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    let api = v.api();
    let mut log = Log::new(api.clone());
    let early = |n: u32| {
        vapp("early")
            .scale(n)
            .vol(TT, "data", "persistent", Some(GIB))
    };
    api.deploy(early(1)).await.ok();
    wait_slot_running(&v.f, "early", 0, 30).await;
    v.with_handler().await;
    let cloud = v.cloud();
    // Scaling up after the handler exists: the new slot is local, too.
    api.deploy(early(2)).await.ok();
    wait_slot_running(&v.f, "early", 1, 30).await;
    // A second volume declared now is external.
    api.deploy(early(2).vol("/second", "second", "persistent", Some(GIB)))
        .await
        .ok();
    api.deploy(ext_app("late", 5, 1)).await.ok();
    wait_slot_running(&v.f, "late", 0, 60).await;
    for s in 0..2 {
        let st = slot_status(&api, "early", "data", Some(s)).await.unwrap();
        assert_eq!(st["backing"], json!("local"), "slot {s}: {st}");
    }
    wait_until(LONG, "early's second volume is external", || {
        let api = api.clone();
        async move {
            let s = slot_status(&api, "early", "second", Some(0)).await?;
            (s["backing"] == json!("external")).then_some(())
        }
    })
    .await;
    let st = slot_status(&api, "late", "data", Some(0)).await.unwrap();
    assert_eq!(st["backing"], json!("external"));
    log.refresh().await;
    assert!(
        log.of("volume.create", "early")
            .iter()
            .all(|e| e["data"]["name"] == json!("second")),
        "a request for a local volume: {:?}",
        log.of("volume.create", "early")
            .iter()
            .map(brief)
            .collect::<Vec<_>>()
    );
    // Removing the handler changes neither backing.
    api.remove_app("vh").await.ok();
    api.deploy(
        early(2)
            .vol("/second", "second", "persistent", Some(GIB))
            .env("V", "2"),
    )
    .await
    .ok();
    nap(1500).await;
    let st = slot_status(&api, "early", "data", Some(1)).await.unwrap();
    assert_eq!(st["backing"], json!("local"));
    let st = slot_status(&api, "late", "data", Some(0)).await.unwrap();
    assert_eq!(st["backing"], json!("external"));
    cloud.stop().await;
    v.shutdown().await;
}

/// REC-020 [B], IDM-302, RES-018: requests, answers and attachments survive a change of leader
/// and a restart of every controller: an unanswered request is still there afterwards and can be
/// answered, no `volume.create` is sent twice for a slot, the answered volume stays available,
/// attached and mounted, its pod keeps running (same container), and a new request after the
/// restart works.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec020_requests_answers_and_attachments_survive_leader_change_and_restart() {
    let mut v = vfleet(
        1,
        3,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("one", 5, 1)).await.ok();
    api.deploy(ext_app("two", 5, 1)).await.ok();
    api.deploy(ext_app("three", 5, 1)).await.ok();
    let id_of = |ev: &[Value]| ev[0]["data"]["volume_id"].as_str().unwrap().to_string();
    let v1 = id_of(&log.wait("volume.create", "one", 1, 40).await);
    let v2 = id_of(&log.wait("volume.create", "two", 1, 40).await);
    let v3 = id_of(&log.wait("volume.create", "three", 1, 40).await);
    assert!(ready(&infra_up(&v), &v1, "vol-1").await);
    let c1 = wait_slot_running(&v.f, "one", 0, 60).await;
    put_file(&bind_of(&c1, TT), "bytes", &blob(11, 4096));

    // The leader dies: the unanswered request is still there and can be answered.
    let l = v.f.c.leader().await;
    v.f.c.kill(l).await;
    let applied = wait_until(LONG, "an answer after the leader change", || {
        let c = infra_up(&v);
        let v2 = v2.clone();
        async move {
            let r = answer(&c, &v2, "ready", json!({"external_id": "vol-2"})).await;
            (r.status == 200).then(|| r.json["applied"].as_bool().unwrap())
        }
    })
    .await;
    assert!(applied, "the answer after the leader change");
    wait_slot_running(&v.f, "two", 0, 60).await;
    assert_eq!(
        slot_container(&v.f, "one", 0).map(|c| c.id),
        Some(c1.id.clone())
    );
    v.f.c.start(l).await;
    v.f.wait_local(l).await;

    // Every controller restarts.
    for i in 0..v.controllers {
        v.f.c.kill(i).await;
    }
    for i in 0..v.controllers {
        v.f.c.start(i).await;
    }
    for i in 0..v.controllers {
        v.f.wait_local(i).await;
    }
    let api = up_api(&v.f);
    wait_until(LONG, "the cluster serves reads again", || {
        let api = api.clone();
        async move { (api.get("/v2/volumes").await.status == 200).then_some(()) }
    })
    .await;
    // The unanswered one is still waiting; answer it now.
    wait_state(&api, "three", "data", Some(0), "creating", 30).await;
    assert!(
        ready(&infra_up(&v), &v3, "vol-3").await,
        "the request survived the restart"
    );
    wait_slot_running(&v.f, "three", 0, 60).await;
    for (app, ext) in [("one", "vol-1"), ("two", "vol-2"), ("three", "vol-3")] {
        let st = wait_state(&api, app, "data", Some(0), "available", 30).await;
        assert_eq!(st["external_id"], json!(ext));
    }
    assert_eq!(
        slot_container(&v.f, "one", 0).map(|c| c.id),
        Some(c1.id.clone()),
        "no restart of the pod"
    );
    assert_eq!(read_file(&bind_of(&c1, TT), "bytes"), Some(blob(11, 4096)));
    assert_eq!(v.mounted_on(&v1), vec![c1.machine]);
    // No duplicates in the whole history.
    let mut log = Log::new(api.clone());
    log.refresh().await;
    for app in ["one", "two", "three"] {
        assert_eq!(
            log.of("volume.create", app).len(),
            1,
            "{app}: {:?}",
            log.events.iter().map(brief).collect::<Vec<_>>()
        );
        assert!(log.of("volume.attach", app).is_empty());
        assert!(log.of("volume.detach", app).is_empty());
    }
    // A new request after the restart works.
    api.deploy(ext_app("one", 5, 2)).await.ok();
    let ev = log.wait("volume.create", "one", 2, 40).await;
    assert_eq!(of_slot(&log, "volume.create", "one", 0).len(), 1);
    let v1b = ev
        .iter()
        .find(|e| e["data"]["slot"] == json!(1))
        .expect("slot 1")["data"]["volume_id"]
        .as_str()
        .unwrap()
        .to_string();
    assert!(ready(&infra_up(&v), &v1b, "vol-1b").await);
    wait_slot_running(&v.f, "one", 1, 60).await;
    v.shutdown().await;
}

#[allow(dead_code)]
const _UNUSED: Duration = SHORT;

// ═════════════════════════════ scale-down and removal after a fix ═════════════════════════════

/// A worker that fits one pod of `vapp` (0.5 core, 512 MiB) and no second one.
fn one_pod_worker(instance: &str) -> W {
    W {
        spec: Spec::exact(0.6, 1024, 100).zone("z-a"),
        instance: instance.to_string(),
    }
}

/// COR-311 [B], COR-313, DECISIONS 33, plan `volumes.md` ("Scaling down stops the highest slots
/// but keeps their volumes; scaling back up reuses them"): `scale` 3 on two workers that fit one
/// pod each: slots 0 and 1 run with a disk each, slot 2 has no room and its row (`pending`, no
/// disk) is in the status. Scaling down to 1: the row that never got a disk is gone from the
/// status; slot 1's disk is detached after the idle time and KEPT (not deleted, same volume id and
/// external id); slot 0 is not touched. Scaling up to 2 attaches that same disk (`volume.attach`,
/// no second `volume.create`) and slot 1 runs again. Control: before the scale-down the status
/// names three slots, so the missing row is the fix's and not a status that never listed it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor311_scale_down_forgets_slots_without_a_disk_and_keeps_the_disks_of_the_others() {
    let v = vfleet(
        1,
        1,
        vec![one_pod_worker("i-a0"), one_pod_worker("i-a1")],
        Tune::quiet().idle(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 3)).await.ok();
    let c0 = wait_slot_running(&v.f, "db", 0, 60).await;
    wait_slot_running(&v.f, "db", 1, 60).await;
    cloud.wait("volume.create", "db", 2, 30).await;
    let (vid0, vid1) = (vid_of(&api, "db", 0).await, vid_of(&api, "db", 1).await);
    let ext1 = creates_ext(&cloud, &vid1);
    // Slot 2 has no room: its row is there, with no disk (the control).
    let st2 = wait_state(&api, "db", "data", Some(2), "pending", 30).await;
    assert!(st2["external_id"].is_null(), "{st2}");
    assert_eq!(status(&api, "db", "data").await.len(), 3);

    // Scale down: slot 2's row goes, slot 1's disk is detached and kept.
    api.deploy(ext_app("db", 5, 1)).await.ok();
    wait_running(&v.f, "db", 1, 30).await;
    wait_until(LONG, "the status stops naming slot 2", || {
        let api = api.clone();
        async move {
            slot_status(&api, "db", "data", Some(2))
                .await
                .is_none()
                .then_some(())
        }
    })
    .await;
    let st1 = wait_state(&api, "db", "data", Some(1), "detached", 30).await;
    assert_eq!(st1["volume_id"], json!(vid1), "{st1}");
    assert_eq!(st1["external_id"], ext1, "{st1}");
    assert!(st1["machine_id"].is_null(), "{st1}");
    let rest: Vec<u64> = status(&api, "db", "data")
        .await
        .iter()
        .map(|s| s["slot"].as_u64().unwrap())
        .collect();
    assert_eq!(rest, vec![0, 1], "the slots the status names now");
    let d1 = cloud.disk_of(&vid1).expect("slot 1's disk");
    assert!(!d1.deleted, "the disk of a removed slot was deleted");
    assert_eq!(d1.instance, None, "and it is detached");
    log.refresh().await;
    assert!(
        log.of("volume.delete", "db").is_empty(),
        "a delete for a kept disk"
    );
    assert!(
        of_slot(&log, "volume.detach", "db", 0).is_empty(),
        "slot 0 was detached"
    );
    assert_eq!(
        slot_container(&v.f, "db", 0).map(|c| c.id),
        Some(c0.id.clone()),
        "slot 0's pod was replaced"
    );
    assert_eq!(
        slot_status(&api, "db", "data", Some(0)).await.unwrap()["volume_id"],
        json!(vid0)
    );

    // Scale up: the kept disk is attached again, not created again.
    api.deploy(ext_app("db", 5, 2)).await.ok();
    wait_slot_running(&v.f, "db", 1, 60).await;
    let att = cloud.wait("volume.attach", "db", 1, 30).await;
    assert_eq!(att[0]["data"]["volume_id"], json!(vid1));
    assert_eq!(att[0]["data"]["slot"], json!(1));
    assert_eq!(cloud.events("volume.create", "db").len(), 2, "a new create");
    let st1 = wait_state(&api, "db", "data", Some(1), "available", 30).await;
    assert_eq!(st1["volume_id"], json!(vid1), "{st1}");
    assert_eq!(st1["external_id"], ext1, "{st1}");
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

/// The status of `app/name` when it answers, else `None` (a removed volume's rows are shown only
/// while they exist).
async fn status_if_any(api: &V2, app: &str, name: &str) -> Option<Vec<Value>> {
    let r = api
        .get(&format!("/v2/apps/{app}/volumes/{name}/status"))
        .await;
    (r.status == 200).then(|| r.json["items"].as_array().cloned().unwrap_or_default())
}

/// The `volume.*` events of `app` read so far.
fn events_of(log: &Log, app: &str) -> usize {
    log.events
        .iter()
        .filter(|e| e["data"]["app_id"] == json!(app))
        .count()
}

/// COR-316 [B], IDM-302, DECISIONS 33 (v2.md section 11.5 `volumes.failed`, section 9
/// `VolumeStatus`): requests that FAIL after their app was removed (`retain=false`).
/// (1) A `detach` the handler answers `failed`: the row stays `failed` with the handler's
/// message, shown by the status of the removed app (not `404`), the leader asks nothing more
/// (no event for it in several repeat periods), the disk is neither deleted nor lost; a redeploy
/// that declares the volume again takes it back (the same volume runs, no second create).
/// (2) A `delete` answered `failed`: the removal shows the failure the same way, the disk is
/// detached and kept, and nothing is sent again. Control: an app removed with answers that
/// succeed is detached, deleted and gone (`404`), so the two failures are the answers' own.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor316_a_request_that_fails_after_the_removal_ends_failed_and_is_shown() {
    let v = vfleet(3, 1, vec![w("z-a", "i-a0")], Tune::quiet().repeat(2)).await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    let app = |id: &str| vapp(id).vol_retain(TT, "data", "persistent", Some(5 * GIB), false);

    // The control: answers that succeed.
    api.deploy(app("ok")).await.ok();
    wait_slot_running(&v.f, "ok", 0, 60).await;
    let vok = vid_of(&api, "ok", 0).await;
    api.remove_app("ok").await.ok();
    wait_until(LONG, "the removed app's volume is gone", || {
        let api = api.clone();
        async move {
            status_if_any(&api, "ok", "data")
                .await
                .is_none()
                .then_some(())
        }
    })
    .await;
    assert!(cloud.disk_of(&vok).unwrap().deleted, "the control's disk");

    // (1) A failed detach after the removal.
    api.deploy(app("fx")).await.ok();
    wait_slot_running(&v.f, "fx", 0, 60).await;
    let vfx = vid_of(&api, "fx", 0).await;
    cloud.fail_next("detach", "detach refused");
    api.remove_app("fx").await.ok();
    let rows = wait_until(LONG, "the removed volume's failed detach is shown", || {
        let api = api.clone();
        async move {
            let rows = status_if_any(&api, "fx", "data").await?;
            (rows.len() == 1 && rows[0]["state"] == json!("failed")).then_some(rows)
        }
    })
    .await;
    assert_eq!(rows[0]["volume_id"], json!(vfx), "{rows:?}");
    assert!(
        rows[0]["message"]
            .as_str()
            .unwrap_or("")
            .contains("detach refused"),
        "the handler's message is not shown: {rows:?}"
    );
    assert!(rows[0]["external_id"].is_string(), "{rows:?}");
    log.refresh().await;
    let sent = events_of(&log, "fx");
    nap(7000).await; // several repeat periods
    log.refresh().await;
    assert_eq!(
        events_of(&log, "fx"),
        sent,
        "the leader asked again after the failure"
    );
    let after = status_if_any(&api, "fx", "data")
        .await
        .expect("still shown");
    assert_eq!(after[0]["state"], json!("failed"), "{after:?}");
    let d = cloud.disk_of(&vfx).expect("the disk");
    assert!(!d.deleted, "a disk whose detach failed was deleted");
    // A redeploy that declares the volume again takes it back.
    api.deploy(app("fx")).await.ok();
    wait_slot_running(&v.f, "fx", 0, 60).await;
    assert_eq!(vid_of(&api, "fx", 0).await, vfx, "the same volume");
    wait_state(&api, "fx", "data", Some(0), "available", 30).await;
    log.refresh().await;
    assert_eq!(log.of("volume.create", "fx").len(), 1, "a second create");

    // (2) A failed delete after the removal.
    api.deploy(app("fd")).await.ok();
    wait_slot_running(&v.f, "fd", 0, 60).await;
    let vfd = vid_of(&api, "fd", 0).await;
    cloud.fail_next("delete", "cannot delete");
    api.remove_app("fd").await.ok();
    let rows = wait_until(LONG, "the failed delete is shown", || {
        let api = api.clone();
        async move {
            let rows = status_if_any(&api, "fd", "data").await?;
            (rows.len() == 1 && rows[0]["state"] == json!("failed")).then_some(rows)
        }
    })
    .await;
    assert!(
        rows[0]["message"]
            .as_str()
            .unwrap_or("")
            .contains("cannot delete"),
        "{rows:?}"
    );
    log.refresh().await;
    assert_eq!(log.of("volume.delete", "fd").len(), 1, "one delete request");
    let sent = events_of(&log, "fd");
    nap(7000).await;
    log.refresh().await;
    assert_eq!(
        events_of(&log, "fd"),
        sent,
        "the leader asked again after the failure"
    );
    let d = cloud.disk_of(&vfd).expect("the disk");
    assert!(!d.deleted, "the delete was answered failed");
    assert_eq!(d.instance, None, "the disk was detached before the delete");
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════ the volumes round of 1.1.0 (v2.md §11.5) ═════════════════════════

/// `chmod` of a directory.
fn set_mode(p: &std::path::Path, mode: u32) {
    use std::os::unix::fs::PermissionsExt;
    std::fs::set_permissions(p, std::fs::Permissions::from_mode(mode))
        .unwrap_or_else(|e| panic!("chmod {mode:o} {p:?}: {e}"));
}

/// Waits until the status of slot 0 of `app/data` carries a message with `needle`.
async fn wait_message(api: &V2, app: &str, needle: &str) -> Value {
    wait_until(
        LONG,
        &format!("the status of {app}/data says {needle:?}"),
        || {
            let (api, app, needle) = (api.clone(), app.to_string(), needle.to_string());
            async move {
                let s = slot_status(&api, &app, "data", Some(0)).await?;
                s["message"]
                    .as_str()
                    .is_some_and(|m| m.contains(&needle))
                    .then_some(s)
            }
        },
    )
    .await
}

/// COR-316 [B], FT-303 [B], EDGE-302, v2.md §11.5 "A machine that cannot unmount an external
/// disk...": the unmount of the node's `_mounts` marker is made to fail (the directory is made
/// read-only: the fake block devices have no other fault switch). The app is stopped. While the
/// unmount fails the pod's removal is not confirmed (the machine still holds the pod's
/// reservation), no `volume.detach` is sent in several idle periods, the disk stays mounted and
/// `available`, and the volume's status message gives the reason. When the unmount can succeed
/// the removal is confirmed (the reservation is released), the detach follows (not forced), the
/// volume is `detached` and the message is gone. Then the fence is unchanged: with the unmount
/// stuck again and the machine lost, the leader sends the FORCED detach after the force time.
/// Negative control: the same stop with a working unmount detaches within the idle time.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor316_a_disk_that_cannot_be_unmounted_holds_the_removal_and_the_detach() {
    let mut v = vfleet(4, 1, vec![w("z-a", "i-a0")], Tune::quiet().idle(2).force(3)).await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    let wnode = v.workers[0];
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    put_file(&bind_of(&c, TT), "bytes", &blob(8, 4096));
    let vid = vid_of(&api, "db", 0).await;
    let mounts = v.f.c.nodes[wnode].cfg.volumes_dir().join("_mounts");
    assert_eq!(
        v.mounted_on(&vid),
        vec![wnode],
        "premise: the disk is mounted"
    );
    assert_eq!(
        v.f.res(wnode).await[2].0,
        500,
        "premise: the pod's reservation"
    );

    // The marker cannot be removed: the unmount fails.
    set_mode(&mounts, 0o555);
    api.app_action("db", "stop").await.ok();
    wait_running(&v.f, "db", 0, 30).await;
    let st = wait_message(&api, "db", "could not be unmounted").await;
    assert_eq!(st["state"], json!("available"), "{st}");
    assert!(
        st["message"].as_str().unwrap().contains(&v.f.id(wnode)),
        "the message names the machine: {st}"
    );
    // Three idle periods (2 s) pass: no detach, the disk is still mounted, the pod's removal is
    // not confirmed.
    log.stays("volume.detach", "db", 0, secs(6)).await;
    assert_eq!(v.mounted_on(&vid), vec![wnode], "still mounted");
    assert_eq!(
        v.f.res(wnode).await[2].0,
        500,
        "the removal of the pod was confirmed while its disk is mounted"
    );
    assert_eq!(
        cloud.disk_of(&vid).and_then(|d| d.instance).as_deref(),
        Some("i-a0"),
        "the disk is still attached to its machine"
    );
    assert_eq!(
        slot_status(&api, "db", "data", Some(0)).await.unwrap()["state"],
        json!("available")
    );

    // The unmount can succeed: the removal is confirmed and the detach follows.
    set_mode(&mounts, 0o755);
    let det = log.wait("volume.detach", "db", 1, 60).await;
    assert_eq!(det[0]["data"]["force"], json!(false), "{}", det[0]["data"]);
    let st = wait_state(&api, "db", "data", Some(0), "detached", 30).await;
    assert!(st["message"].is_null(), "the reason is gone: {st}");
    assert_eq!(v.mounted_on(&vid), Vec::<usize>::new());
    assert_eq!(v.f.res(wnode).await[2].0, 0, "the reservation is released");
    assert!(
        v.journal().contains(&format!("unmount {vid}")),
        "{:?}",
        v.journal()
    );
    assert_eq!(cloud.disk_of(&vid).unwrap().instance, None);

    // The slot comes back with its bytes (the control: a working unmount lost nothing).
    api.app_action("db", "start").await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    assert_eq!(read_file(&bind_of(&c, TT), "bytes"), Some(blob(8, 4096)));

    // The fence is unchanged: unmount stuck again, machine lost: the detach is forced.
    set_mode(&mounts, 0o555);
    api.app_action("db", "stop").await.ok();
    wait_running(&v.f, "db", 0, 30).await;
    wait_message(&api, "db", "could not be unmounted").await;
    v.f.c.kill(wnode).await;
    v.f.c.world.power_off(wnode);
    let det = log.wait("volume.detach", "db", 2, 60).await;
    assert_eq!(
        det[1]["data"]["force"],
        json!(true),
        "the detach of a lost machine is forced: {}",
        det[1]["data"]
    );
    wait_state(&api, "db", "data", Some(0), "detached", 40).await;
    assert_eq!(cloud.forced().len(), 1, "{:?}", cloud.forced());
    set_mode(&mounts, 0o755);
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

/// EDGE-302 [B], v2.md §11.5 "A drain waits for the machine's external disks to be detached. A
/// disk whose `volume.create` ... ended `failed` is not attached there and does not hold the
/// drain": the create of `c`'s disk is answered `failed`; the machine its slot was placed on is
/// drained and the drain completes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_a_disk_whose_create_failed_does_not_hold_a_drain() {
    let v = vfleet(
        5,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    cloud.fail_next("create", "quota exceeded");
    api.deploy(ext_app("c", 5, 1)).await.ok();
    let st = wait_state(&api, "c", "data", Some(0), "failed", 40).await;
    assert!(
        st["message"]
            .as_str()
            .unwrap_or("")
            .contains("quota exceeded"),
        "{st}"
    );
    let ev = log.wait("volume.create", "c", 1, 10).await;
    let mid = ev[0]["data"]["machine_id"].as_str().unwrap().to_string();
    let r = api.drain(&mid, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let done = wait_drain_over(&api, &mid, 60).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    cloud.stop().await;
    v.shutdown().await;
}

/// EDGE-302 [B], v2.md §11.5: a disk whose `volume.attach` ended `failed` is not attached there
/// and does not hold the drain. `a` runs, is stopped (its disk is detached), is started again and
/// the attach is answered `failed`; the machine of that attach is drained and the drain completes.
/// (The control is the next test: a failed detach holds it.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_a_disk_whose_attach_failed_does_not_hold_a_drain() {
    let v = vfleet(
        6,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet().idle(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("a", 5, 1)).await.ok();
    wait_slot_running(&v.f, "a", 0, 60).await;
    api.app_action("a", "stop").await.ok();
    wait_state(&api, "a", "data", Some(0), "detached", 40).await;
    cloud.fail_next("attach", "no free attachment slot");
    api.app_action("a", "start").await.ok();
    let att = log.wait("volume.attach", "a", 1, 60).await;
    let mid = att[0]["data"]["machine_id"].as_str().unwrap().to_string();
    let st = wait_state(&api, "a", "data", Some(0), "failed", 40).await;
    assert!(
        st["message"]
            .as_str()
            .unwrap_or("")
            .contains("no free attachment slot"),
        "{st}"
    );
    assert!(st["external_id"].is_string(), "the disk exists: {st}");
    let r = api.drain(&mid, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let done = wait_drain_over(&api, &mid, 60).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    cloud.stop().await;
    v.shutdown().await;
}

/// EDGE-302 [B], v2.md §11.5: a disk whose `volume.detach` ended `failed` still holds the drain
/// (the disk did not move). `d` runs on machine X, the first detach is answered `failed` and X is
/// drained: the drain is still running seconds later, the cloud still has the disk attached to X,
/// and nothing completes it. Negative control for the two tests above.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_a_disk_whose_detach_failed_still_holds_a_drain() {
    let v = vfleet(
        7,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("d", 5, 1)).await.ok();
    let c = wait_slot_running(&v.f, "d", 0, 60).await;
    let vid = vid_of(&api, "d", 0).await;
    let xid = v.f.id(c.machine);
    cloud.fail_next("detach", "detach refused");
    let r = api.drain(&xid, Some(300_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    log.wait("volume.detach", "d", 1, 40).await;
    let st = wait_state(&api, "d", "data", Some(0), "failed", 40).await;
    assert!(
        st["message"]
            .as_str()
            .unwrap_or("")
            .contains("detach refused"),
        "{st}"
    );
    nap(6000).await;
    assert_eq!(
        api.drain_status(&xid).await["state"],
        json!("running"),
        "the drain completed although the disk is still attached"
    );
    assert!(
        cloud.disk_of(&vid).unwrap().instance.is_some(),
        "the cloud still has the disk attached"
    );
    cloud.stop().await;
    v.shutdown().await;
}

/// COR-316 [B], v2.md §11.5 "A volume removed with `retain=false` is deleted, never taken back":
/// after the app is removed, declaring it again while the disk is still being detached, and again
/// while it is being deleted, is `409 conflict` at `volumes["/data"]`, and commits nothing (no
/// revision, no app). Once the deletion is answered, declaring it again is accepted and the slot
/// starts on a NEW empty disk (a second `volume.create`, a new external id, none of the old
/// bytes; the old disk stays deleted).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor316_declaring_a_volume_again_while_it_is_being_deleted_is_a_conflict() {
    let v = vfleet(0, 1, vec![w("z-a", "i-a0")], Tune::quiet()).await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    let app = || vapp("gone").vol_retain(TT, "data", "persistent", Some(5 * GIB), false);
    api.deploy(app()).await.ok();
    let c = wait_slot_running(&v.f, "gone", 0, 60).await;
    put_file(&bind_of(&c, TT), "bytes", &blob(4, 2048));
    let vid1 = vid_of(&api, "gone", 0).await;
    let ext1 = cloud.disk_of(&vid1).expect("disk").ext;

    cloud.hold("detach");
    api.remove_app("gone").await.ok();
    log.wait("volume.detach", "gone", 1, 40).await;
    let rev = api.revision().await;
    let e = api.deploy(app()).await.expect_error(409, "conflict");
    assert_eq!(e.path.as_deref(), Some("volumes[\"/data\"]"), "{e:?}");
    assert!(e.message.contains("deleted"), "{}", e.message);
    assert_eq!(
        api.revision().await,
        rev,
        "a refused deploy commits nothing"
    );
    assert_eq!(api.get_app("gone").await.status, 404, "no app was created");

    // Detach answered, delete requested but not answered: still refused.
    cloud.hold("delete");
    cloud.release("detach");
    log.wait("volume.delete", "gone", 1, 40).await;
    api.deploy(app()).await.expect_error(409, "conflict");
    assert_eq!(api.get_app("gone").await.status, 404);
    assert!(
        !cloud.disk_of(&vid1).unwrap().deleted,
        "premise: the disk is not deleted yet"
    );

    // Deleted: declaring it again is fine and starts empty.
    cloud.release("delete");
    wait_until(LONG, "the deletion is done", || {
        let api = api.clone();
        async move {
            status_if_any(&api, "gone", "data")
                .await
                .is_none()
                .then_some(())
        }
    })
    .await;
    assert!(cloud.disk_of(&vid1).unwrap().deleted);
    api.deploy(app()).await.ok();
    let c2 = wait_slot_running(&v.f, "gone", 0, 60).await;
    let creates = log.wait("volume.create", "gone", 2, 30).await;
    let vid2 = vid_of(&api, "gone", 0).await;
    assert_eq!(creates.len(), 2, "a second create");
    assert_ne!(vid2, vid1, "a new volume");
    let ext2 = cloud.disk_of(&vid2).expect("the new disk").ext;
    assert_ne!(ext2, ext1, "a new disk");
    assert!(
        read_file(&bind_of(&c2, TT), "bytes").is_none(),
        "the new volume is empty"
    );
    assert!(
        cloud.disk_of(&vid1).unwrap().deleted,
        "the old disk stays deleted"
    );
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

/// COR-316 [B], v2.md §11.5 "A deletion that ended `failed` is final; declaring the volume again
/// takes that disk back": the delete of a removed `retain=false` volume is answered `failed`;
/// the disk is kept and the status shows `failed`; declaring the app again is accepted (no
/// conflict) and the SAME volume and disk run it again with the old bytes: one create, one
/// attach, no second create.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor316_a_deletion_that_failed_is_final_and_declaring_again_takes_the_disk_back() {
    let v = vfleet(1, 1, vec![w("z-a", "i-a0")], Tune::quiet()).await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    let app = || vapp("fd").vol_retain(TT, "data", "persistent", Some(5 * GIB), false);
    api.deploy(app()).await.ok();
    let c = wait_slot_running(&v.f, "fd", 0, 60).await;
    put_file(&bind_of(&c, TT), "bytes", &blob(6, 4096));
    let vid = vid_of(&api, "fd", 0).await;
    cloud.fail_next("delete", "cannot delete");
    api.remove_app("fd").await.ok();
    wait_until(LONG, "the failed deletion is shown", || {
        let api = api.clone();
        async move {
            let rows = status_if_any(&api, "fd", "data").await?;
            (rows.len() == 1 && rows[0]["state"] == json!("failed")).then_some(())
        }
    })
    .await;
    assert!(!cloud.disk_of(&vid).unwrap().deleted);

    // Not a conflict: the deletion is over (it failed).
    api.deploy(app()).await.ok();
    let c2 = wait_slot_running(&v.f, "fd", 0, 60).await;
    assert_eq!(vid_of(&api, "fd", 0).await, vid, "the same volume");
    assert_eq!(
        read_file(&bind_of(&c2, TT), "bytes"),
        Some(blob(6, 4096)),
        "its data"
    );
    wait_state(&api, "fd", "data", Some(0), "available", 30).await;
    log.refresh().await;
    assert_eq!(log.of("volume.create", "fd").len(), 1, "no second create");
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}
