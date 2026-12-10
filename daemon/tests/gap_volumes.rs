//! Gap tests of slice u4: volumes, usage and costs, handlers and machine autoscaling events
//! (rubric records COR-314..COR-326 and EDGE-301..EDGE-308, all launch blockers). Each test shows
//! a pass criterion that no earlier test file shows exactly; the map of what is shown by what is
//! in `notes/coverage/u4-volumes.md`. Test ids 240-247 (lane `n` is `240 + n`).
//!
//! Everything goes through the public `/v2` API of in-process clusters over the fake Docker, the
//! fake block devices and the fake cloud of `support/v2_volumes.rs`; the daemon runs on the real
//! clock with shortened `NodeConfig` timers, so a bound the record states in minutes is shown
//! with the same rule at a scaled timer and the scale is named in the test's comment. A test
//! whose product defect is certain stays here as `#[ignore = "PRODUCT: ..."]` with the assertion
//! intact. What needs a real machine (mkfs, mount, loop devices, cgroups) is not imitated here.

#[path = "support/v2_autoscaling.rs"]
mod auto;
#[path = "support/v2_capacity.rs"]
mod cap;
#[path = "support/v2_connections_webhooks.rs"]
mod cw;
#[path = "support/gap_volumes.rs"]
mod gv;
#[path = "support/v2_handlers.rs"]
mod hh;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_usage.rs"]
mod uh;
#[path = "support/v2_volumes.rs"]
mod vol;

use gv::{GTune, eid, gvfleet, nap, secs, ts, wz};
use mach::{GIB, Spec, svc};
use serde_json::{Value, json};
use std::time::Instant;
use support::cluster::LONG;
use support::v2::*;
use support::wait_until;
use vol::{
    Log, Vol, bind_of, blob, put_file, read_file, running, slot_container, slot_status, vapp,
    wait_running, wait_slot_running, wait_state,
};

const TT: &str = "/data";

/// An app with `n` slots, each with an external persistent disk of `gib` GiB.
fn ext_app(id: &str, gib: u64, n: u32) -> AppJson {
    vapp(id)
        .scale(n)
        .vol(TT, "data", "persistent", Some(gib * GIB))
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

fn cores(v: &Value) -> f64 {
    v.as_f64().unwrap_or_else(|| panic!("not a number: {v}"))
}

// ═════════════════════════════════ COR-321 ═════════════════════════════════

/// COR-321 [B], plan `cluster/usage.md` ("Disk: declared size, or measured bytes if no size is
/// set"): a shared volume declared with no size is charged the bytes it holds. A 6 MiB file is
/// written into the export; over a window of 12 s the volume's row grows by 6 MiB (plus a little
/// for the filesystem marker) per millisecond. Negative control: a shared volume of the same app
/// with a declared size of 1 GiB accrues 1024 MiB per ms in the same window (so a harness that
/// cannot read a shared row would fail here, not only for the sizeless one).
///
/// Found by the first run: the control row accrues, the sizeless volume has no row at all.
#[ignore = "PRODUCT: a shared volume with no size is never charged: meter_volumes (state/usage.rs) skips a volume whose declared and provisioned size are both absent, and nothing measures its bytes"]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor321_a_shared_volume_with_no_size_is_charged_its_measured_bytes() {
    let v = gvfleet(
        0,
        1,
        vec![wz("z-a", "i-a0", 4.0, 8192, 100)],
        GTune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    api.deploy(
        vapp("sh")
            .scale(2)
            .vol_retain("/shared", "files", "shared", None, false)
            .vol_retain("/sized", "sized", "shared", Some(GIB), false),
    )
    .await
    .ok();
    wait_running(&v.f, "sh", 2, 60).await;
    wait_state(&api, "sh", "files", None, "available", 60).await;
    wait_state(&api, "sh", "sized", None, "available", 60).await;
    let c = wait_slot_running(&v.f, "sh", 0, 10).await;
    put_file(&bind_of(&c, "/shared"), "data.bin", &blob(3, 6 << 20));
    // The control has a row first (declared size, one volume for the app).
    wait_until(LONG, "the sized shared volume has a usage row", || {
        let api = api.clone();
        async move {
            let (_, m) = gv::volume_totals(&api).await;
            m.get("sh/sized").is_some_and(|x| *x > 0).then_some(())
        }
    })
    .await;
    nap(3_000).await;
    let w = gv::volume_window(&api, 12_000).await;
    let tol = 2_500.0; // the commit delay of each read, per MiB of rate
    let sized = w.delta("sh/sized") as f64;
    let want = 1024.0 * (w.t1 - w.t0) as f64;
    assert!(
        (sized - want).abs() <= 1024.0 * tol,
        "control: sh/sized accrued {sized} MiB-ms, expected {want}"
    );
    assert!(
        w.m1.get("sh/files").is_some_and(|x| *x > 0),
        "a shared volume with no size has no usage row: {:?}",
        w.m1
    );
    let got = w.delta("sh/files") as f64;
    let want = 6.0 * (w.t1 - w.t0) as f64;
    assert!(
        (got - want).abs() <= 7.0 * tol,
        "sh/files accrued {got} MiB-ms in {} ms; its 6 MiB of bytes give {want}",
        w.t1 - w.t0
    );
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ EDGE-304 ═════════════════════════════════

/// The fixable pod of EDGE-304 (f): one more pod that no machine has room for.
async fn fixable_pod_gives_one_event_counting_only_it(api: &V2, what: &str) {
    api.deploy(svc("fix", 0.5, 256)).await.ok();
    let ev = cap::wait_events(api, "capacity.needed", 1, 30, what).await;
    let e = &ev[0]["data"];
    assert_eq!(e["pending_pods"], json!(1), "{what}: {}", ev[0]);
    assert!(
        (cores(&e["requested"]["cpu"]) - 0.5).abs() < 1e-9,
        "{what}: {}",
        ev[0]
    );
    assert!(e["required_zone"].is_null(), "{what}: {}", ev[0]);
    assert_eq!(ev.len(), 1, "{what}: one event, not one per pending pod");
}

/// EDGE-304 [B] (d), (f): a pod waiting for an unanswered `volume.create` is not counted. The
/// machine is filled up around it (the pod holds its 0.5 cores: it is placed, so nothing waits for
/// room); `capacity.needed` stays at zero for 10 s (five graces of 2 s); then one fixable pod
/// gives one event counting only it (`pending_pods` 1) while the waiting pod is still waiting.
/// Negative control: the same pod count with a fixable pod does give an event.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge304_a_pod_waiting_for_an_unanswered_create_is_not_counted() {
    let v = gvfleet(
        0,
        1,
        vec![wz("z-a", "i-a0", 4.0, 8192, 100)],
        GTune::quiet().grace(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    cloud.hold("create");
    api.deploy(ext_app("dwait", 5, 1)).await.ok();
    log.wait("volume.create", "dwait", 1, 30).await;
    api.deploy(svc("hog", 3.3, 512)).await.ok();
    wait_running(&v.f, "hog", 1, 60).await;
    cap::stays_at(
        &api,
        "capacity.needed",
        0,
        secs(10),
        "(d) a pod waiting for volume.create",
    )
    .await;
    assert!(
        running(&v.f, "dwait").is_empty(),
        "the create is unanswered"
    );
    fixable_pod_gives_one_event_counting_only_it(&api, "(f) with a pod waiting for its volume")
        .await;
    assert!(
        running(&v.f, "dwait").is_empty(),
        "the waiting pod waited all along"
    );
    cloud.release("create");
    wait_slot_running(&v.f, "dwait", 0, 60).await;
    cloud.stop().await;
    v.shutdown().await;
}

/// EDGE-304 [B] (e), (f): a pod whose volume failed (`volumes.failed` for its create) is not
/// counted: zero events for 10 s with the machine full, then one fixable pod gives one event
/// counting only it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge304_a_pod_whose_volume_failed_is_not_counted() {
    let v = gvfleet(
        1,
        1,
        vec![wz("z-a", "i-a0", 4.0, 8192, 100)],
        GTune::quiet().grace(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    cloud.fail_next("create", "no capacity in the zone");
    api.deploy(ext_app("dfail", 5, 1)).await.ok();
    let st = wait_state(&api, "dfail", "data", Some(0), "failed", 40).await;
    assert!(st["message"].is_string(), "the failure says why: {st}");
    api.deploy(svc("hog", 3.3, 512)).await.ok();
    wait_running(&v.f, "hog", 1, 60).await;
    cap::stays_at(
        &api,
        "capacity.needed",
        0,
        secs(10),
        "(e) a pod whose volume failed",
    )
    .await;
    assert!(running(&v.f, "dfail").is_empty());
    fixable_pod_gives_one_event_counting_only_it(&api, "(f) with a pod whose volume failed").await;
    cloud.stop().await;
    v.shutdown().await;
}

/// EDGE-304 [B] (h), COR-314: three pods are pending for room at once. Two have disks in zones
/// a and b (their slots are stopped, their disks detached, then the app starts again), the third
/// has none: three events, each with its own `shortage_id`, `required_zone` the zone of its
/// disk for the first two and null for the third, each counting one pod and its own size.
/// Negative control: the zones differ (a cluster that put both disks in one zone would not be a
/// test of "separate events"), and no further event follows within 4 s.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge304_pods_in_different_disk_zones_and_a_zoneless_pod_get_three_events() {
    let v = gvfleet(
        1,
        1,
        vec![
            wz("z-a", "i-a0", 4.0, 8192, 100),
            wz("z-b", "i-b0", 4.0, 8192, 100),
        ],
        GTune::quiet().grace(2).idle(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    // Two 3-core pods cannot share a 4-core machine: one disk per zone.
    api.deploy(ext_app("da", 5, 1).cpu(3.0)).await.ok();
    api.deploy(ext_app("db", 5, 1).cpu(3.0)).await.ok();
    wait_slot_running(&v.f, "da", 0, 60).await;
    wait_slot_running(&v.f, "db", 0, 60).await;
    let zone_of = |vid: String| {
        cloud
            .disk_of(&vid)
            .and_then(|d| d.zone)
            .expect("the disk has a zone")
    };
    let (za, zb) = (
        zone_of(vid_of(&api, "da", 0).await),
        zone_of(vid_of(&api, "db", 0).await),
    );
    assert_ne!(za, zb, "premise: the disks are in two zones");
    for app in ["da", "db"] {
        api.app_action(app, "stop").await.ok();
    }
    wait_running(&v.f, "da", 0, 30).await;
    wait_running(&v.f, "db", 0, 30).await;
    wait_state(&api, "da", "data", Some(0), "detached", 40).await;
    wait_state(&api, "db", "data", Some(0), "detached", 40).await;
    // Fill both machines: nothing of these pods fits anywhere.
    api.deploy(svc("hog", 3.6, 512).scale(2)).await.ok();
    wait_running(&v.f, "hog", 2, 60).await;
    cap::stays_at(
        &api,
        "capacity.needed",
        0,
        secs(3),
        "nothing is pending yet",
    )
    .await;
    api.deploy(svc("free", 0.5, 256)).await.ok();
    api.app_action("da", "start").await.ok();
    api.app_action("db", "start").await.ok();
    cap::wait_events(&api, "capacity.needed", 3, 40, "three shortages").await;
    cap::stays_at(&api, "capacity.needed", 3, secs(4), "no fourth event").await;
    let ev = api.events_after(0, &["capacity.needed"]).await;
    assert_eq!(ev.len(), 3, "{:?}", cap::brief(&ev));
    let zones: std::collections::BTreeSet<Option<String>> = ev
        .iter()
        .map(|e| e["data"]["required_zone"].as_str().map(str::to_string))
        .collect();
    let want: std::collections::BTreeSet<Option<String>> =
        [Some(za.clone()), Some(zb.clone()), None]
            .into_iter()
            .collect();
    assert_eq!(zones, want, "{:?}", cap::brief(&ev));
    let sids: std::collections::BTreeSet<String> = ev.iter().map(cap::sid).collect();
    assert_eq!(sids.len(), 3, "each has its own shortage_id: {sids:?}");
    for e in &ev {
        let d = &e["data"];
        assert_eq!(d["pending_pods"], json!(1), "{e}");
        let want_cpu = if d["required_zone"].is_null() {
            0.5
        } else {
            3.0
        };
        assert!(
            (cores(&d["requested"]["cpu"]) - want_cpu).abs() < 1e-9,
            "{e}"
        );
    }
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ COR-314 ═════════════════════════════════

/// COR-314 [B] (a), (d): drain of the host of a persistent slot in zone a while zone b is far
/// roomier. Order of events: `pod.stopped` of the slot's pod, then the unmount (the node's marker
/// is gone and the journal says `unmount`), then `volume.detach` with `force` false. With the
/// answer held for 60 s no `volume.attach` is emitted, the pod does not run and the drain is not
/// over; after `detached` the attach is for the other zone a machine (not the 16-core zone b
/// machine), the pod runs with the same bytes, and the cloud never sees two attachments. The
/// 60 s hold of the record is run in full. Negative control: the hold itself (an attach
/// before the answer, or the pod in zone b, fails the sampled checks), and the roomier zone b
/// machine exists and is up while the attach is chosen.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor314_drain_stops_unmounts_then_detaches_and_the_attach_stays_in_the_disks_zone() {
    let mut v = gvfleet(
        2,
        1,
        vec![
            wz("z-a", "i-a0", 4.0, 8192, 100),
            wz("z-a", "i-a1", 4.0, 8192, 100),
        ],
        GTune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let known = blob(14, 64 * 1024);
    put_file(&bind_of(&c, TT), "bytes", &known);
    let vid = vid_of(&api, "db", 0).await;
    let pod0 = uh::lives(&api)
        .await
        .into_iter()
        .find(|l| l.app == "db")
        .expect("the pod of db was placed")
        .pod;
    let (x, y) = (
        c.machine,
        v.workers[..2]
            .iter()
            .copied()
            .find(|w| *w != c.machine)
            .unwrap(),
    );
    let (xid, yid) = (v.f.id(x), v.f.id(y));
    let zb = vol::add_worker(&mut v, wz("z-b", "i-b0", 16.0, 65536, 500)).await;
    let zb_id = v.f.id(zb);

    cloud.hold("detach");
    let r = api.drain(&xid, Some(240_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let det = log.wait("volume.detach", "db", 1, 40).await;
    assert_eq!(det[0]["data"]["force"], json!(false));
    assert_eq!(det[0]["data"]["machine_id"], json!(xid));
    let stopped = gv::pod_event_id(&api, "pod.stopped", &pod0)
        .await
        .expect("pod.stopped of the slot's pod is in the log when the detach is sent");
    assert!(
        stopped < eid(&det[0]),
        "pod.stopped (#{stopped}) after volume.detach (#{})",
        eid(&det[0])
    );
    assert!(
        v.mounted_on(&vid).is_empty(),
        "the disk is still mounted when the detach is sent: {:?}",
        v.mounted_on(&vid)
    );
    assert!(
        v.journal().contains(&format!("unmount {vid}")),
        "no unmount in the journal: {:?}",
        v.journal()
    );
    // 60 s with the answer held: no attach, no pod, the drain goes on.
    let t = Instant::now();
    while t.elapsed() < secs(60) {
        log.refresh().await;
        assert!(
            log.of("volume.attach", "db").is_empty(),
            "an attach after {:?} with the detach unanswered",
            t.elapsed()
        );
        assert!(
            running(&v.f, "db").is_empty(),
            "the pod runs after {:?} with its disk detaching",
            t.elapsed()
        );
        assert_eq!(
            api.app_status("db").await.ok()["ready_pods"],
            json!(0),
            "the app is ready with its only disk detaching"
        );
        assert_eq!(
            api.drain_status(&xid).await["state"],
            json!("running"),
            "the drain ended with a disk attached"
        );
        nap(1_000).await;
    }
    cloud.release("detach");
    let att = log.wait("volume.attach", "db", 1, 40).await;
    let a = &att[0]["data"];
    assert_eq!(
        a["machine_id"],
        json!(yid),
        "the attach is for the zone a machine"
    );
    assert_ne!(a["machine_id"], json!(zb_id), "the attach went to zone b");
    assert_eq!(a["zone"], json!("z-a"));
    let c2 = wait_slot_running(&v.f, "db", 0, 60).await;
    assert_eq!(c2.machine, y);
    assert_eq!(
        read_file(&bind_of(&c2, TT), "bytes"),
        Some(known),
        "the same bytes"
    );
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    assert_eq!(v.mounted_on(&vid), vec![y]);
    cloud.stop().await;
    v.shutdown().await;
}

/// COR-314 [B] (b): only a zone b machine has room for a pod whose disk is in zone a: the pod
/// stays pending (it is not started in zone b), `capacity.needed` comes after the grace of 3 s
/// and at most one second later, with `required_zone` the disk's zone (the event also carries `preferred_zone`, the plan's
/// hint for pods without a zone; a handler uses `required_zone` first, so it is not asserted);
/// when a zone a machine joins the attach goes to it and the pod runs there with its bytes.
/// Negative control: the pod does not run on the roomy zone b machine, and no event comes
/// before the grace (the bound is checked on both sides).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor314_when_only_another_zone_has_room_capacity_needed_names_the_disks_zone() {
    let mut v = gvfleet(
        3,
        1,
        vec![wz("z-a", "i-a0", 4.0, 8192, 100)],
        GTune::quiet().grace(3).idle(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let known = blob(15, 32 * 1024);
    put_file(&bind_of(&c, TT), "bytes", &known);
    let vid = vid_of(&api, "db", 0).await;
    api.app_action("db", "stop").await.ok();
    wait_running(&v.f, "db", 0, 30).await;
    wait_state(&api, "db", "data", Some(0), "detached", 40).await;
    api.deploy(svc("hog", 3.8, 512)).await.ok();
    wait_running(&v.f, "hog", 1, 60).await;
    let zb = vol::add_worker(&mut v, wz("z-b", "i-b0", 16.0, 65536, 500)).await;

    let t_start = vol::now_ms();
    api.app_action("db", "start").await.ok();
    let ev = cap::wait_events(
        &api,
        "capacity.needed",
        1,
        30,
        "capacity.needed for the disk's zone",
    )
    .await;
    let e = &ev[0];
    assert_eq!(e["data"]["required_zone"], json!("z-a"), "{e}");
    assert!(
        ts(e) >= t_start + 3_000 - 100,
        "the event came {} ms after the pod became pending, before the 3 s grace",
        ts(e) - t_start
    );
    assert!(
        ts(e) <= t_start + 3_000 + 1_000 + 600,
        "the event came {} ms after the pod became pending: grace plus 1 s is 4000 ms (600 ms \
         of the bound are the API call and the commit)",
        ts(e) - t_start
    );
    nap(3_000).await;
    assert!(
        running(&v.f, "db").is_empty(),
        "the pod runs although only zone b has room (machine #{zb})"
    );
    log.refresh().await;
    assert!(
        log.of("volume.attach", "db").is_empty(),
        "an attach for a machine without room"
    );

    let za = vol::add_worker(&mut v, wz("z-a", "i-a1", 4.0, 8192, 100)).await;
    let att = log.wait("volume.attach", "db", 1, 40).await;
    assert_eq!(att[0]["data"]["machine_id"], json!(v.f.id(za)));
    let c2 = wait_slot_running(&v.f, "db", 0, 60).await;
    assert_eq!(c2.machine, za);
    assert_eq!(read_file(&bind_of(&c2, TT), "bytes"), Some(known));
    assert_eq!(v.mounted_on(&vid), vec![za]);
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

/// COR-314 [B] (c): a slot with no pod has its disk detached after `volume_idle_detach`, not
/// earlier. The timer is 8 s here (the product default is 5 minutes; the rule is the same and
/// the bound is "not earlier than the timer, at most 3.5 s later" instead of 5 s either way):
/// an app of two slots on two machines is scaled to one, `volume.detach` (force false, slot 1)
/// follows the stop of slot 1's pod by 8 s. The surviving slot gets no detach. The former
/// host, empty now, gets `machine.idle` (idle clock 3 s).
///
/// Counts: the record says 5 minutes plus or minus 5 s. Default: the timer is 8 s. `NCA_FULL=1`:
/// the timer is the record's 300 s in real time, the bound 5 s above it (about 6 minutes).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor314_scale_down_detaches_after_the_idle_time_and_the_host_becomes_idle() {
    let idle_s = gv::count(8, 300) as u64;
    let v = gvfleet(
        3,
        1,
        vec![
            wz("z-a", "i-a0", 4.0, 8192, 100),
            wz("z-a", "i-a1", 4.0, 8192, 100),
        ],
        GTune::quiet().idle(idle_s).idle_after(3),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 5, 2).cpu(3.0)).await.ok();
    wait_running(&v.f, "db", 2, 60).await;
    let host = slot_container(&v.f, "db", 1).expect("slot 1 runs").machine;
    let host_id = v.f.id(host);
    let t_scale = vol::now_ms();
    api.deploy(ext_app("db", 5, 1).cpu(3.0)).await.ok();
    wait_running(&v.f, "db", 1, 60).await;
    let stop_ts = wait_until(LONG, "the pod of slot 1 is stopped", || {
        let api = api.clone();
        async move {
            api.events_after(0, &["pod.stopped"])
                .await
                .into_iter()
                .find(|e| ts(e) >= t_scale)
                .map(|e| ts(&e))
        }
    })
    .await;
    let det = log.wait("volume.detach", "db", 1, 40 + idle_s).await;
    let d = &det[0]["data"];
    assert_eq!(d["slot"], json!(1), "{}", det[0]);
    assert_eq!(d["force"], json!(false));
    let dt = ts(&det[0]) - stop_ts;
    assert!(
        dt >= idle_s as i64 * 1000 - 700,
        "the detach came {dt} ms after the slot's pod stopped: before the {idle_s} s timer"
    );
    assert!(
        dt <= idle_s as i64 * 1000 + if gv::full() { 5_000 } else { 3_500 },
        "the detach came {dt} ms after the slot's pod stopped: late for the {idle_s} s timer"
    );
    log.stays("volume.detach", "db", 1, secs(2)).await;
    let idle = wait_until(secs(30), "the former host is reported idle", || {
        let api = api.clone();
        let host_id = host_id.clone();
        async move {
            cap::idle_of(&api, &host_id)
                .await
                .into_iter()
                .find(|e| ts(e) >= t_scale)
        }
    })
    .await;
    assert!(ts(&idle) >= stop_ts, "idle before the pod stopped: {idle}");
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ COR-315 ═════════════════════════════════

/// COR-315 [B]: an external disk grown twice (10 to 20 to 30 GiB): one `volume.resize` for each
/// growth with its size, the filesystem is grown twice and formatted once (the journal has one
/// `format` and `grow 20 GiB`, `grow 30 GiB` in that order), the container is the same, both
/// files written between the growths are intact, and the generation of the app and of its pod
/// (and the pod id) are what they were before the first growth. A third deploy with the same
/// size sends nothing (control), and a deploy with another environment moves the generation
/// (control for the generation check).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor315_two_growths_of_an_external_disk_keep_both_files_and_never_reformat() {
    let v = gvfleet(
        4,
        1,
        vec![wz("z-a", "i-a0", 4.0, 8192, 200)],
        GTune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("db", 10, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let vid = vid_of(&api, "db", 0).await;
    let (one, two) = (blob(1, 100_000), blob(2, 100_000));
    put_file(&bind_of(&c, TT), "one", &one);
    // COR-315: a growth is not a rollout, so the generation of the app and of its pod do not
    // move (control after the growths: a rollout does move them).
    let gen_of = |api: V2| async move {
        let st = api.app_status("db").await.ok()["generation"].clone();
        let pods = api.pods("db").await;
        (st, pods[0]["generation"].clone(), pods[0]["id"].clone())
    };
    let gen0 = gen_of(api.clone()).await;
    assert!(
        gen0.0.is_number() && gen0.1.is_number(),
        "premise: the status and the pod show a generation: {gen0:?}"
    );
    for (gib, file, bytes) in [(20u64, "two", &two), (30, "three", &blob(3, 50_000))] {
        api.deploy(ext_app("db", gib, 1)).await.ok();
        wait_until(LONG, &format!("the filesystem grew to {gib} GiB"), || {
            let want = format!("grow {vid} {}", gib * GIB);
            let j = v.journal();
            async move { j.contains(&want).then_some(()) }
        })
        .await;
        wait_state(&api, "db", "data", Some(0), "available", 40).await;
        put_file(&bind_of(&c, TT), file, bytes);
    }
    let grows: Vec<String> = v
        .journal()
        .into_iter()
        .filter(|l| l.starts_with("grow "))
        .collect();
    assert_eq!(
        grows,
        vec![
            format!("grow {vid} {}", 20 * GIB),
            format!("grow {vid} {}", 30 * GIB)
        ]
    );
    assert_eq!(
        v.journal()
            .iter()
            .filter(|l| l.starts_with("format "))
            .count(),
        1,
        "a growth formats the disk again: {:?}",
        v.journal()
    );
    let res = log.wait("volume.resize", "db", 2, 30).await;
    assert_eq!(res[0]["data"]["size"], json!("20Gi"));
    assert_eq!(res[1]["data"]["size"], json!("30Gi"));
    assert_eq!(cloud.disk_of(&vid).unwrap().size.as_deref(), Some("30Gi"));
    assert_eq!(
        slot_container(&v.f, "db", 0).map(|x| x.id),
        Some(c.id.clone())
    );
    let dir = bind_of(&c, TT);
    assert_eq!(read_file(&dir, "one"), Some(one));
    assert_eq!(read_file(&dir, "two"), Some(two));
    assert_eq!(
        gen_of(api.clone()).await,
        gen0,
        "a growth changed the generation or replaced the pod"
    );
    // Control: the same size again sends nothing.
    api.deploy(ext_app("db", 30, 1)).await.ok();
    log.stays("volume.resize", "db", 2, secs(3)).await;
    assert_eq!(
        gen_of(api.clone()).await,
        gen0,
        "a redeploy of the same size"
    );
    // Control: a rollout (another environment) does move the generation, so the comparison
    // above could have failed.
    api.deploy(ext_app("db", 30, 1).env("V", "rollout"))
        .await
        .ok();
    wait_until(LONG, "the rollout moved the generation", || {
        let (api, g0) = (api.clone(), gen0.0.clone());
        async move {
            let st = api.app_status("db").await.ok();
            (st["generation"] != g0).then_some(())
        }
    })
    .await;
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ COR-316 ═════════════════════════════════

/// COR-316 [B]: one app with an ephemeral volume and two external ones, `keep` (retain true) and
/// `drop` (retain false), removed: `drop` gets one detach and one `volume.delete` and the fake
/// cloud's disk is deleted; `keep` is detached, never deleted, `retained`, its disk still exists
/// and nothing else is left in the cloud; the ephemeral directory is gone. Redeploying the app
/// finds `keep` with its bytes and gives `drop` a new, empty disk.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor316_one_app_with_keep_drop_and_ephemeral_volumes_is_removed_each_its_own_way() {
    let v = gvfleet(
        4,
        1,
        vec![wz("z-a", "i-a0", 4.0, 8192, 100)],
        GTune::quiet().idle(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    let app = || {
        vapp("mix")
            .vol_retain("/keep", "keep", "persistent", Some(5 * GIB), true)
            .vol_retain("/drop", "drop", "persistent", Some(5 * GIB), false)
            .vol("/scr", "scr", "ephemeral", Some(GIB))
    };
    api.deploy(app()).await.ok();
    let c = wait_slot_running(&v.f, "mix", 0, 60).await;
    let slot_vid = |name: &'static str| {
        let api = api.clone();
        async move {
            slot_status(&api, "mix", name, Some(0))
                .await
                .expect("status")["volume_id"]
                .as_str()
                .expect("volume_id")
                .to_string()
        }
    };
    let (vk, vd) = (slot_vid("keep").await, slot_vid("drop").await);
    let keep_bytes = blob(21, 20_000);
    put_file(&bind_of(&c, "/keep"), "bytes", &keep_bytes);
    put_file(&bind_of(&c, "/drop"), "bytes", &blob(22, 20_000));
    let scratch = bind_of(&c, "/scr");
    put_file(&scratch, "tmp", b"scratch");
    assert!(scratch.exists());

    api.remove_app("mix").await.ok();
    log.wait("volume.detach", "mix", 2, 40).await;
    let del = log.wait("volume.delete", "mix", 1, 40).await;
    assert_eq!(
        del[0]["data"]["volume_id"],
        json!(vd),
        "only drop is deleted"
    );
    wait_until(LONG, "the cloud deleted drop's disk", || {
        let d = cloud.disk_of(&vd).filter(|d| d.deleted);
        async move { d.map(|_| ()) }
    })
    .await;
    wait_state(&api, "mix", "keep", Some(0), "retained", 40).await;
    let kd = cloud.disk_of(&vk).expect("keep's disk");
    assert!(!kd.deleted, "the retained disk was deleted");
    assert_eq!(kd.instance, None, "the retained disk is detached");
    assert_eq!(
        cloud.disks().iter().filter(|d| !d.deleted).count(),
        1,
        "exactly keep's disk is left: {:?}",
        cloud.disks()
    );
    log.stays("volume.delete", "mix", 1, secs(3)).await;
    assert!(!scratch.exists(), "the ephemeral directory is still there");

    // Back again: keep has its bytes, drop is a new, empty volume.
    api.deploy(app()).await.ok();
    let c2 = wait_slot_running(&v.f, "mix", 0, 60).await;
    assert_eq!(read_file(&bind_of(&c2, "/keep"), "bytes"), Some(keep_bytes));
    assert_eq!(
        read_file(&bind_of(&c2, "/drop"), "bytes"),
        None,
        "drop's bytes came back"
    );
    assert_eq!(slot_vid("keep").await, vk);
    assert_ne!(slot_vid("drop").await, vd, "drop is a new volume");
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════════ EDGE-308 ═════════════════════════════════

/// EDGE-308 [B]: with a sheet deployed, every rejected sheet (the 12 of the table, as
/// `PUT /v2/prices` and as inline `prices=`) is `invalid` and leaves the deployed sheet, the
/// cluster revision and the costs it gives exactly as they were. Negative control: a valid
/// different sheet changes the deployed sheet and the revision (so the check can see a change).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge308_a_rejected_sheet_leaves_the_deployed_sheet_the_revision_and_the_costs() {
    let f = gv::ufleet(5, vec![Spec::roomy(); 3], 1, uh::Cfg::default()).await;
    let api = f.api();
    let d = uh::days_ago(2);
    uh::feed(
        &f,
        &[uh::syn(
            &d,
            "app",
            "v",
            uh::fake_machine(90),
            &[],
            &[],
            [1, 2, 3, 4, 5, 6, 7, 8],
        )],
        1,
    )
    .await;
    let good = |m: Value, cpu: &str| json!({"match": m, "cpu_core_hour": cpu, "memory_gib_hour": "0", "disk_gib_month": "0"});
    let deployed = json!({"currency": "USD", "rules": [
        {"match": {}, "cpu_core_hour": "0.04", "memory_gib_hour": "0.005", "disk_gib_month": "0.1"}]});
    assert_eq!(api.put("/v2/prices", deployed.clone()).await.status, 200);
    let body = json!({"start": d, "end": d, "group_by": ["app_id"]});
    let (get0, rev0) = (api.get("/v2/prices").await.ok(), api.revision().await);
    let costs0 = uh::costs_all(&api, body.clone()).await;
    assert!(!costs0.is_empty());
    let bad: Vec<Value> = vec![
        json!({"currency": "USD", "rules": []}),
        json!({"rules": [good(json!({}), "1"), good(json!({"tier": "a"}), "2")]}),
        json!({"rules": [good(json!({"tier": "a"}), "1")]}),
        json!({"rules": [good(json!({}), "abc")]}),
        json!({"rules": [good(json!({}), "-0.01")]}),
        json!({"rules": [good(json!({}), "1e3")]}),
        json!({"rules": [good(json!({}), "")]}),
        json!({"rules": [good(json!({}), "0.1234567890123456789")]}),
        json!({"currency": "US", "rules": [good(json!({}), "1")]}),
        json!({"currency": "usd", "rules": [good(json!({}), "1")]}),
        json!({"currency": "usd1", "rules": [good(json!({}), "1")]}),
        json!({"basis": "peak", "rules": [good(json!({}), "1")]}),
    ];
    for sheet in &bad {
        api.put("/v2/prices", sheet.clone())
            .await
            .expect_error(400, "invalid");
        let mut inline = body.clone();
        inline["prices"] = sheet.clone();
        api.post("/v2/usage:costs", inline)
            .await
            .expect_error(400, "invalid");
        assert_eq!(
            api.get("/v2/prices").await.ok(),
            get0,
            "{sheet}: the deployed sheet changed"
        );
        assert_eq!(
            api.revision().await,
            rev0,
            "{sheet}: a revision was committed"
        );
    }
    assert_eq!(
        uh::costs_all(&api, body.clone()).await,
        costs0,
        "the costs changed"
    );
    // Control: a valid sheet is visible in all three.
    let other = json!({"currency": "USD", "rules": [
        {"match": {}, "cpu_core_hour": "0.08", "memory_gib_hour": "0.005", "disk_gib_month": "0.1"}]});
    assert_eq!(api.put("/v2/prices", other).await.status, 200);
    assert_ne!(api.get("/v2/prices").await.ok(), get0);
    assert_ne!(api.revision().await, rev0);
    f.shutdown().await;
}

// ═════════════════════════════════ EDGE-306 ═════════════════════════════════

/// EDGE-306 [B]: a handler timeout written as text that is not positive (`"0s"`, `"0ms"`,
/// `"-5s"`) and a negative number are refused whole with the path of the timeout, alone and
/// next to a valid app, and nothing is committed (revision and apps list as before). The
/// record's table writes the timeout as "0s"; `v2_handlers.rs` has the integer 0. Control: a
/// timeout of "10s" is accepted and stored as 10 000 ms.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge306_a_text_timeout_that_is_not_positive_is_refused_whole() {
    let f = gv::hfleet(5, hh::big(), vec![], 0, hh::QUIET, None).await;
    let api = f.api();
    let img = hh::image("v");
    let decl = |t: Value| {
        let mut x = hh::h("machine.lost", &img);
        x.0["timeout"] = t;
        hh::handler_app("bad", vec![x])
    };
    let state = |api: &V2| {
        let api = api.clone();
        async move { (api.revision().await, api.list_apps().await.len()) }
    };
    let before = state(&api).await;
    for t in [json!("0s"), json!("0ms"), json!("-5s"), json!(-1)] {
        let r = api.deploy(decl(t.clone())).await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(
            e.path.as_deref(),
            Some("handlers[0].timeout"),
            "{t}: {}",
            r.summary()
        );
        assert_eq!(state(&api).await, before, "{t}: something was committed");
        let r = api
            .deploy_batch(vec![svc("okb", 0.05, 32).build(), decl(t.clone())])
            .await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(
            e.path.as_deref(),
            Some("apps[1].handlers[0].timeout"),
            "{t} (batch): {}",
            r.summary()
        );
        assert_eq!(
            state(&api).await,
            before,
            "{t} (batch): something was committed"
        );
        api.get_app("okb").await.expect_error(404, "not_found");
    }
    let r = api.deploy(decl(json!("10s"))).await;
    assert!(r.is_success(), "{}", r.summary());
    assert_eq!(
        api.get_app("bad").await.ok()["handlers"][0]["timeout"],
        json!(10_000)
    );
    f.shutdown().await;
}

// ═════════════════════════════════ COR-317 ═════════════════════════════════

/// COR-317 [B]: an app `infra` with an exact handler (`app.updated`, image a), a pattern handler
/// (`app.*`, image b) and a third (`capacity.needed`, image c, with port and health set), and a
/// second app `second` with `app.*` (image s). 20 events of type `app.updated` and 20 of
/// `app.created` (plus whatever `app.*` events they bring). Pass: image a runs once for each
/// `app.updated` and for nothing else; image b runs once for every other `app.*` event and never
/// for an `app.updated` (the exact type wins); image s runs once for every `app.*` event; image
/// c never runs; every run is on a controller; `NCA_EVENT` of each run equals, parsed, the body the
/// webhook receiver got for the same event id; each delivery of `infra` is delivered after one
/// attempt; a `machine.joined` event, for which no handler exists, starts nothing. The record
/// names `volume.create` / `volume.*` / `capacity.needed`: those types need 20 disks or 20
/// shortages; `app.updated` / `app.*` are the same exact-versus-pattern rule on types that can be
/// produced 20 times in a minute. Negative control: image b's runs and the `app.updated` ids are
/// disjoint and non-empty, so a pattern that won would put `app.updated` ids into b.
///
/// Counts: the record's 20 events of each type, in the default run and under `NCA_FULL=1` alike
/// (20 `app.updated` and 20 `app.created`). The record's `volume.create` / `volume.*` /
/// `capacity.needed` trio is the same rule on other types; it is not run 20 times here (it
/// would need 20 disks and 20 shortages) and is left to the live run.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor317_exact_beats_pattern_every_event_runs_once_and_nca_event_is_the_webhook_body() {
    let mut f = gv::hfleet(
        6,
        hh::big(),
        vec![hh::worker(2.0)],
        1,
        hh::QUIET,
        Some(cw::hooks),
    )
    .await;
    let api = f.api();
    let (sa, sb, sc, ss) = (
        hh::script(&f, "a"),
        hh::script(&f, "b"),
        hh::script(&f, "c"),
        hh::script(&f, "s"),
    );
    for s in [&sa, &sb, &sc, &ss] {
        s.auto(0);
    }
    hh::ev_setup_ready(&api).await;
    api.deploy(hh::handler_app(
        "infra",
        vec![
            hh::h("app.updated", &hh::image("a")),
            hh::h("app.*", &hh::image("b")),
            hh::h("capacity.needed", &hh::image("c"))
                .port(8080)
                .health("/h"),
        ],
    ))
    .await
    .ok();
    api.deploy(hh::handler_app(
        "second",
        vec![hh::h("app.*", &hh::image("s"))],
    ))
    .await
    .ok();
    let rx = cw::Receiver::start().await;
    api.secret_put("whk", "a-webhook-signing-secret-0123456789")
        .await
        .ok();
    api.wh_put(cw::wh_json("rx", &rx.url, &["app.*"], "whk"))
        .await
        .ok();
    nap(4_000).await;
    let base = gv::last_event_id(&api).await;
    for n in 1..=20 {
        hh::bump(&api, n).await;
    }
    for i in 0..20 {
        api.deploy(hh::handler_app(
            &format!("n{i:02}"),
            vec![hh::h("machine.lost", &hh::image("never"))],
        ))
        .await
        .ok();
    }
    let ids_of = |runs: Vec<hh::Run>| -> Vec<u64> {
        let mut v: Vec<u64> = runs
            .iter()
            .map(|r| r.event_id())
            .filter(|id| *id > base)
            .collect();
        v.sort();
        v
    };
    let classify = |all: &[Value]| {
        let (mut upd, mut oth) = (Vec::new(), Vec::new());
        for e in all {
            if e["type"] == json!("app.updated") {
                upd.push(eid(e));
            } else {
                oth.push(eid(e));
            }
        }
        upd.sort();
        oth.sort();
        let mut every = [upd.clone(), oth.clone()].concat();
        every.sort();
        (upd, oth, every)
    };
    let t = Instant::now();
    let (upd, oth, every) = loop {
        let all = api.events_after(base, &["app.*"]).await;
        let (upd, oth, every) = classify(&all);
        let got = (ids_of(sa.runs()), ids_of(sb.runs()), ids_of(ss.runs()));
        let done = got == (upd.clone(), oth.clone(), every.clone());
        if done || t.elapsed() > secs(240) {
            assert_eq!(
                got.0, upd,
                "runs of the exact handler (image a) vs app.updated events"
            );
            assert_eq!(
                got.1, oth,
                "runs of the pattern handler (image b) vs the other app.* events"
            );
            assert_eq!(
                got.2, every,
                "runs of the second app's pattern handler vs every app.* event"
            );
            break (upd, oth, every);
        }
        nap(500).await;
    };
    assert_eq!(upd.len(), 20, "20 app.updated events");
    assert!(oth.len() >= 20, "at least 20 app.created events: {oth:?}");
    assert!(upd.iter().all(|u| !oth.contains(u)));
    // Nothing more comes, and the third handler never ran.
    nap(3_000).await;
    assert_eq!(ids_of(sa.runs()), upd);
    assert_eq!(ids_of(sb.runs()), oth);
    assert_eq!(ids_of(ss.runs()), every);
    assert_eq!(sc.count(), 0, "capacity.needed never happened");
    for r in sa.runs().iter().chain(&sb.runs()).chain(&ss.runs()) {
        assert!(
            r.node < 3,
            "run {} is on node {}, not a controller",
            r.id,
            r.node
        );
    }
    // NCA_EVENT is the body the webhook got.
    for id in upd.iter().chain(&oth) {
        let reqs = wait_until(secs(60), &format!("the webhook got event {id}"), || {
            let r = rx.for_event(*id);
            async move { (!r.is_empty()).then_some(r) }
        })
        .await;
        let body = reqs[0].json();
        for runs in [sa.runs(), sb.runs(), ss.runs()] {
            for run in runs.iter().filter(|r| r.event_id() == *id) {
                assert_eq!(
                    run.event(),
                    body,
                    "NCA_EVENT of run {} vs the webhook body",
                    run.id
                );
            }
        }
    }
    // Every delivery of infra is delivered after one attempt.
    let infra: Vec<Value> = hh::deliveries(&api, "infra")
        .await
        .into_iter()
        .filter(|d| d["event_id"].as_u64().is_some_and(|i| i > base))
        .collect();
    assert_eq!(infra.len(), upd.len() + oth.len(), "{infra:?}");
    for d in &infra {
        assert_eq!(d["state"], json!("delivered"), "{d}");
        assert_eq!(d["attempts"], json!(1), "{d}");
    }
    // A machine joins: an event no handler listens for starts nothing.
    let before = (sa.count(), sb.count(), sc.count(), ss.count());
    f.join_worker(4, nabedra_container_apps::types::ReserveRequest::default())
        .await;
    f.inject_all(&[hh::worker(2.0)], 4).await;
    cap::wait_events(&api, "machine.joined", 1, 30, "machine.joined").await;
    nap(4_000).await;
    assert_eq!(
        (sa.count(), sb.count(), sc.count(), ss.count()),
        before,
        "an event without a handler started a pod"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ COR-318 ═════════════════════════════════

/// COR-318 [B]: app `web` (2 pods, internal DNS) with a handler for `app.updated` whose run lasts
/// 10 s; 5 events one after the other, so runs go on for about 50 s. Sampled every 500 ms for the
/// whole time (about 100 samples, the record asks 20): `web.internal` on every node whose
/// resolver table has the name (the machines hosting `web` pods: a view lists only the endpoints
/// of apps a machine hosts or may reach) lists exactly the two app pod addresses (never a run's
/// address), `apps.pods` has
/// two pods of kind `app` and at most one of kind `handler`, `AppStatus` has `desired_pods` 2 and
/// `ready_pods` 2. Afterwards: five deliveries, each `delivered` after one attempt, for the five
/// event ids, each with a pod id. Negative control: a handler pod was seen in `apps.pods` and
/// its address is a real, distinct address (so the DNS check could have caught it). The record's
/// route traffic (200 requests, listener counter) is live only.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor318_dns_status_and_pod_kinds_stay_exact_during_five_ten_second_runs() {
    let f = gv::hfleet(
        7,
        hh::big(),
        vec![hh::worker(2.0), hh::worker(2.0)],
        0,
        hh::QUIET,
        None,
    )
    .await;
    let api = f.api();
    f.c.world
        .exit_after("fixture/hnd-web", 0, std::time::Duration::from_secs(10));
    hh::ev_setup_ready(&api).await;
    let dep = f
        .deploy(hh::with_handlers(
            uh::uapp("web", 0.2, 64, 2),
            vec![hh::h("app.updated", &hh::image("web"))],
        ))
        .await;
    f.wait_ready(&dep, 60).await;
    vol::wait_ready_pods(&api, "web", 2, 60).await;
    let mut ips: Vec<String> =
        f.c.world
            .running_of("web/main/")
            .iter()
            .map(|c| c.spec.ip.expect("a pod address").to_string())
            .collect();
    ips.sort();
    assert_eq!(ips.len(), 2, "{ips:?}");
    nap(2_000).await;
    let mut ids = Vec::new();
    for n in 1..=5 {
        ids.push(hh::bump(&api, n).await);
    }
    let script = hh::script(&f, "web");
    let t = Instant::now();
    let (mut samples, mut saw_handler) = (0u32, false);
    let delivered = loop {
        // A machine's resolver table has the names of the apps its own pods host or may reach
        // (its view lists only those endpoints), so `web.internal` is on the machines that host
        // a `web` pod: every node that has the name must list exactly the two app pod addresses.
        let views = gv::dns_views(&f, "web");
        let with: Vec<(usize, &Vec<String>)> = views
            .iter()
            .filter_map(|(i, d)| d.as_ref().map(|d| (*i, d)))
            .collect();
        assert!(
            with.len() >= 2,
            "web.internal is on {} nodes: {views:?}",
            with.len()
        );
        for (i, d) in &with {
            assert_eq!(
                *d,
                &ips,
                "web.internal on node #{i} at sample {samples} (nodes with the name: {:?})",
                with.iter().map(|v| v.0).collect::<Vec<_>>()
            );
        }
        let kinds = hh::pod_kinds(&api, "web").await;
        let apps = kinds.iter().filter(|k| *k == "app").count();
        let handlers = kinds.iter().filter(|k| *k == "handler").count();
        assert_eq!(apps, 2, "pod kinds {kinds:?}");
        assert!(handlers <= 1, "pod kinds {kinds:?}");
        saw_handler |= handlers == 1;
        let st = api.app_status("web").await.ok();
        assert_eq!(st["desired_pods"], json!(2), "{st}");
        assert_eq!(st["ready_pods"], json!(2), "{st}");
        samples += 1;
        let d = hh::deliveries(&api, "web").await;
        if d.len() == 5 && d.iter().all(|x| x["state"] == json!("delivered")) {
            break d;
        }
        assert!(t.elapsed() < secs(180), "the runs did not finish: {d:?}");
        nap(500).await;
    };
    assert!(samples >= 20, "{samples} samples");
    assert!(
        saw_handler,
        "no handler pod was ever listed during the runs"
    );
    let runs = script.runs();
    assert!(runs.len() >= 5, "{} runs", runs.len());
    for r in &runs {
        let ip = r.ip.expect("a run has an address").to_string();
        assert!(!ips.contains(&ip), "a run has an app pod's address");
    }
    let mut got: Vec<u64> = delivered
        .iter()
        .map(|d| d["event_id"].as_u64().unwrap())
        .collect();
    got.sort();
    assert_eq!(got, ids);
    for d in &delivered {
        assert_eq!(d["attempts"], json!(1), "{d}");
        assert!(d["pod_id"].as_str().is_some_and(|p| !p.is_empty()), "{d}");
    }
    f.shutdown().await;
}

// ═════════════════════════════════ COR-325 ═════════════════════════════════

/// COR-325 [B]: three workers of 4, 2 and 8 cores; a 6-core pod can only be on the 8-core one
/// and a 3-core pod only on the 4-core one (the 2-core worker is empty). The empty worker is
/// removed from the cluster; after its last report nothing about it accrues (its rows are equal
/// before and after 10 s) while the others go on. `usage:costs` grouped by `kind` with a sheet
/// whose CPU price makes one core-ms cost one unit: over a 10 s window the priced rows of kind
/// `app` and kind `machine` add up to the capacity of the machines still enrolled times the
/// window (within the settle granularity). Negative control: idle computed without the
/// reservations (the capacity of each machine as machine rows plus the pods' reserved rows) would
/// exceed it by the whole reservation (9 cores x 10 s), far outside the bound. The record's 2
/// hour simulated clock and the 25 ms bound are not reachable in process; the window is 10 s.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor325_a_machine_that_left_accrues_nothing_and_kinds_add_up_to_the_capacity() {
    uh::clear_of_midnight().await;
    let specs = vec![
        Spec::exact(0.25, 256, 10),
        Spec::exact(4.0, 8192, 100),
        Spec::exact(2.0, 8192, 100),
        Spec::exact(8.0, 16384, 100),
    ];
    let f = gv::ufleet(3, specs, 1, uh::Cfg::default()).await;
    let api = f.api();
    f.deploy(uh::uapp("p8", 6.0, 512, 1)).await;
    uh::placed(&api, "p8", 1, 60).await;
    f.deploy(uh::uapp("p4", 3.0, 512, 1)).await;
    uh::placed(&api, "p4", 1, 60).await;
    let lives = uh::lives(&api).await;
    let host = |app: &str| uh::of_app(&lives, app)[0].machine.clone();
    assert_eq!(
        host("p8"),
        f.id(3),
        "premise: the 6-core pod is on the 8-core machine"
    );
    assert_eq!(
        host("p4"),
        f.id(1),
        "premise: the 3-core pod is on the 4-core machine"
    );
    let empty = f.id(2);
    nap(4_000).await;
    let rows_of = |rows: &[Value], m: &str, kind: &str| {
        rows.iter()
            .find(|r| r["group"]["machine_id"] == json!(m) && r["group"]["kind"] == json!(kind))
            .map(uh::qty)
            .unwrap_or([0; 8])
    };
    // The empty machine leaves.
    api.remove_machine(&empty, false).await.ok();
    wait_until(LONG, "the empty machine is gone from the list", || {
        let (api, empty) = (api.clone(), empty.clone());
        async move {
            let ms = api.list_all("/v2/machines", &[]).await;
            (!ms.iter().any(|m| m["id"] == json!(empty))).then_some(())
        }
    })
    .await;
    nap(4_000).await;
    let snap = || async {
        let rows = uh::usage(&api, "machine_id,kind", &[]).await;
        (vol::now_ms(), rows)
    };
    let costs = || async {
        let (s, e) = uh::around_today();
        let sheet = uh::Sheet::new("USD", None, vec![uh::rule(&[], "3600000", "0", "0")]);
        let items = uh::costs_all(
            &api,
            json!({"start": s, "end": e, "group_by": ["kind"], "prices": sheet.json()}),
        )
        .await;
        let sum: f64 = ["app", "machine"]
            .iter()
            .map(|k| {
                uh::by(&items, "kind", k)
                    .unwrap_or_else(|| panic!("no cost row for kind {k}: {items:?}"))["cpu"]
                    .as_str()
                    .expect("cpu")
                    .parse::<f64>()
                    .expect("a decimal")
            })
            .sum();
        (vol::now_ms(), sum)
    };
    let (t0, r0) = snap().await;
    let (c0_t, c0) = costs().await;
    nap(10_000).await;
    let (t1, r1) = snap().await;
    let (c1_t, c1) = costs().await;
    // The machine that left accrues nothing.
    for kind in ["machine", "app"] {
        assert_eq!(
            rows_of(&r0, &empty, kind),
            rows_of(&r1, &empty, kind),
            "the machine that left accrued ({kind} rows)"
        );
    }
    assert!(
        rows_of(&r1, &empty, "machine")[1] > 0,
        "premise: it did accrue before it left"
    );
    // The ones that stayed go on.
    for (i, cap_cores) in [(1usize, 4.0f64), (3, 8.0)] {
        let m = f.id(i);
        let dt = (t1 - t0) as f64;
        let idle = (rows_of(&r1, &m, "machine")[1] - rows_of(&r0, &m, "machine")[1]) as f64;
        let app = (rows_of(&r1, &m, "app")[1] - rows_of(&r0, &m, "app")[1]) as f64;
        assert!(
            (idle + app - cap_cores * dt).abs() <= cap_cores * 2_500.0,
            "machine #{i}: idle {idle} + reserved {app} vs {cap_cores} cores x {dt} ms"
        );
    }
    // Priced rows of both kinds add up to the capacity still enrolled.
    let controller_grew =
        rows_of(&r1, &f.id(0), "machine")[1] > rows_of(&r0, &f.id(0), "machine")[1];
    let enrolled: f64 = if controller_grew { 0.25 } else { 0.0 } + 4.0 + 8.0;
    let dt = (c1_t - c0_t) as f64;
    let got = c1 - c0;
    let want = enrolled * dt;
    let tol = enrolled * 2_500.0;
    assert!(
        (got - want).abs() <= tol,
        "kind app + kind machine cost {got} over {dt} ms; capacity {enrolled} cores gives {want} (+-{tol})"
    );
    let reserved = 9.0 * dt;
    assert!(
        (got - (want + reserved)).abs() > tol,
        "the wrong model (idle ignoring reservations) is not distinguishable"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ EDGE-307 ═════════════════════════════════

/// EDGE-307 [B]: a pod of 1 core and 256 MiB running across 00:00 UTC (the nodes' day clock is
/// moved so that midnight falls about 110 s after the cluster is up): on both days core-ms equals
/// pod-ms exactly and MiB-ms equals 256 times pod-ms exactly (the record: all values equal to
/// the integer), the two days' pod-ms add up to the pod's life within the harness bound, and the
/// first day's row is the same after the pod stopped as it was a few settles after midnight (not
/// changed afterwards). Not shown in process: 23:57:30 / 00:02:30 to the millisecond, 49 hours,
/// a stop at exactly 00:00:00.000 and a wall-clock step: the daemon has no clock hook for them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge307_both_days_of_a_split_are_exact_multiples_and_the_first_day_never_changes() {
    uh::clear_of_midnight().await;
    let mut f = gv::ufleet(4, vec![Spec::roomy(); 3], 1, uh::Cfg::default()).await;
    // Set the day clock after the cluster stands, so a wait for a free lane cannot eat the margin.
    let boundary = vol::now_ms() + 110_000;
    let offset = (-boundary).rem_euclid(uh::DAY);
    for i in 0..3 {
        f.c.nodes[i].cfg.usage_clock_offset_ms = offset;
        f.bounce(i).await;
    }
    let api = f.api();
    let node_day = |real: i64| uh::day_of(real + offset);
    f.deploy(uh::uapp("cross", 1.0, 256, 1)).await;
    uh::placed(&api, "cross", 1, 60).await;
    assert!(
        vol::now_ms() < boundary - 15_000,
        "premise: the pod was placed {} ms before midnight",
        boundary - vol::now_ms()
    );
    while vol::now_ms() < boundary + 8_000 {
        nap(500).await;
    }
    let (d0, d1) = (node_day(boundary - 1), node_day(boundary + 1));
    assert_ne!(d0, d1, "the node clock crossed a day");
    let (s, e) = (node_day(boundary - uh::DAY), node_day(boundary + uh::DAY));
    let day_row = |rows: &[Value], day: &str| {
        rows.iter()
            .find(|r| r["group"]["app_id"] == json!("cross") && r["day"] == json!(day))
            .map(uh::qty)
    };
    let read = || async { uh::usage_in(&api, &s, &e, "app_id", &[("daily", "true")]).await };
    let a0 = day_row(&read().await, &d0).expect("the first day has a row after midnight");
    api.remove_app("cross").await.ok();
    let ls = uh::all_stopped(&api, Some("cross"), 1, 60).await;
    let life = uh::of_app(&ls, "cross")[0].clone();
    nap(5_000).await;
    let rows = read().await;
    let b0 = day_row(&rows, &d0).expect("first day");
    let b1 = day_row(&rows, &d1).expect("second day");
    assert_eq!(a0, b0, "the first day's row changed after midnight");
    for (q, what) in [(b0, "first day"), (b1, "second day")] {
        assert_eq!(q[1], q[0], "{what}: 1 core: core-ms equal pod-ms: {q:?}");
        assert_eq!(
            q[4],
            256 * q[0],
            "{what}: 256 MiB: MiB-ms are 256 x pod-ms: {q:?}"
        );
        assert!(q[0] > 1_000, "{what}: long enough to tell: {q:?}");
    }
    let stop = life.stopped.expect("stopped");
    assert!(
        ((b0[0] + b1[0]) as i64 - (stop - life.placed)).abs() <= uh::TOL_MS + 50,
        "the two days add up to the life of the pod: {} + {} vs {}",
        b0[0],
        b1[0],
        stop - life.placed
    );
    f.shutdown().await;
}

// ═════════════════════════════════ COR-316 (local) ═════════════════════════════════

/// COR-316 [B], local backing, three slots on three machines: the app is removed; the `drop`
/// directories and the ephemeral ones are gone within 60 s, the three `keep` directories hold
/// exactly what was written and every file is unchanged at every sample over the next 150 s (the
/// record says 10 minutes; the daemon has no timer on retained local data that a longer wait
/// would reach, and 150 s is the window a default run affords), their status is `retained`; the
/// app deployed again finds each slot's bytes in `keep` and nothing in `drop`.
///
/// Counts: the record's window is 10 simulated minutes. Default: 150 s. `NCA_FULL=1`: the 600 s
/// of the record, in real time (about 11 minutes in all).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor316_retained_local_data_is_unchanged_and_the_dropped_directories_are_gone() {
    let v = gvfleet(2, 1, vec![vol::w_plain(100); 3], GTune::quiet()).await;
    let api = v.api();
    let app = || {
        vapp("lo")
            .scale(3)
            .cpu(3.0)
            .vol_retain("/keep", "keep", "persistent", Some(GIB), true)
            .vol_retain("/drop", "drop", "persistent", Some(GIB), false)
            .vol("/scr", "scr", "ephemeral", Some(GIB))
    };
    api.deploy(app()).await.ok();
    wait_running(&v.f, "lo", 3, 60).await;
    let (mut keep, mut drop_, mut scr) = (Vec::new(), Vec::new(), Vec::new());
    let mut machines = std::collections::BTreeSet::new();
    for slot in 0..3u32 {
        let c = wait_slot_running(&v.f, "lo", slot, 30).await;
        machines.insert(c.machine);
        put_file(
            &bind_of(&c, "/keep"),
            "bytes",
            &blob(30 + slot as u64, 30_000),
        );
        put_file(
            &bind_of(&c, "/drop"),
            "bytes",
            &blob(40 + slot as u64, 30_000),
        );
        put_file(
            &bind_of(&c, "/scr"),
            "bytes",
            &blob(50 + slot as u64, 1_000),
        );
        keep.push(bind_of(&c, "/keep"));
        drop_.push(bind_of(&c, "/drop"));
        scr.push(bind_of(&c, "/scr"));
    }
    assert_eq!(
        machines.len(),
        3,
        "premise: the slots are on three machines"
    );
    let initial: Vec<_> = keep.iter().map(|d| gv::dir_digest(d)).collect();
    assert!(initial.iter().all(|d| d.len() == 1), "{initial:?}");

    api.remove_app("lo").await.ok();
    wait_until(
        secs(60),
        "the drop and ephemeral directories are gone",
        || {
            let gone = drop_.iter().chain(&scr).all(|d| !d.exists());
            async move { gone.then_some(()) }
        },
    )
    .await;
    for slot in 0..3u32 {
        wait_state(&api, "lo", "keep", Some(slot), "retained", 60).await;
    }
    let t = Instant::now();
    while t.elapsed() < secs(gv::count(150, 600) as u64) {
        for (i, d) in keep.iter().enumerate() {
            assert_eq!(
                gv::dir_digest(d),
                initial[i],
                "keep directory of slot {i} changed after {:?}",
                t.elapsed()
            );
        }
        nap(5_000).await;
    }
    api.deploy(app()).await.ok();
    wait_running(&v.f, "lo", 3, 60).await;
    for slot in 0..3u32 {
        let c = wait_slot_running(&v.f, "lo", slot, 30).await;
        assert_eq!(
            read_file(&bind_of(&c, "/keep"), "bytes"),
            Some(blob(30 + slot as u64, 30_000)),
            "slot {slot} finds its keep bytes"
        );
        assert_eq!(
            read_file(&bind_of(&c, "/drop"), "bytes"),
            None,
            "slot {slot}: drop came back with bytes"
        );
    }
    v.shutdown().await;
}

// ═════════════════════════════════ EDGE-301 ═════════════════════════════════

/// Polls `desired_pods` of `app` every 50 ms until it equals `want` (as `reach`) and returns the
/// time that took, or `None` after `limit`.
async fn reach(
    api: &V2,
    app: &str,
    want: u64,
    limit: std::time::Duration,
) -> Option<std::time::Duration> {
    let t = Instant::now();
    while t.elapsed() < limit {
        let st = api.app_status(app).await;
        if st.status == 200 && st.json["desired_pods"].as_u64() == Some(want) {
            return Some(t.elapsed());
        }
        nap(50).await;
    }
    None
}

async fn push_metric(api: &V2, app: &str, name: &str, value: f64) {
    api.post(
        &format!("/v2/apps/{}/metrics", enc(app)),
        json!({"name": name, "value": value, "pod_id": null, "timestamp": null}),
    )
    .await
    .ok();
}

/// EDGE-301 [B]: the liveness bounds in 5 repeats with a different phase of the push against the
/// evaluation loop (a pseudo-random delay of 0 to 400 ms before each push; interval 250 ms,
/// `scale_up_cooldown` 500 ms, `scale_down_cooldown` 1500 ms). From 0 pods a pushed 250 at target
/// 100 gives 3 desired pods within two intervals plus the up cooldown (1000 ms, 250 ms for the
/// API call and the poll); a pushed 0 gives 0 within the down cooldown plus one interval (1750
/// ms, 250 ms more for the same). Before every push the app stays at 0 for 1 s (so nothing wakes
/// it by itself). A mean rule next to the total rule never changes the wake count.
///
/// Counts: the record's 5 repeats, in the default run and under `NCA_FULL=1` alike (about 30 s).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge301_wake_and_return_to_zero_meet_their_bounds_in_five_repeats() {
    let f = gv::hfleet(2, hh::big(), vec![hh::worker(4.0)], 0, hh::QUIET, None).await;
    let api = f.api();
    let d = api
        .deploy(auto::with_scale(
            svc("z", 0.2, 32),
            auto::policy(0, 3, vec![auto::r_ext("jobs", 100.0, 60_000)], 500, 1_500),
        ))
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(30)).await;
    let mut rng = gv::Seeded(301);
    let (mut wakes, mut sleeps) = (Vec::new(), Vec::new());
    for rep in 0..5 {
        let t = Instant::now();
        while t.elapsed() < secs(1) {
            let st = api.app_status("z").await.ok();
            assert_eq!(
                st["desired_pods"],
                json!(0),
                "repeat {rep}: woke by itself: {st}"
            );
            nap(50).await;
        }
        nap(rng.between(0, 400)).await;
        push_metric(&api, "z", "jobs", 250.0).await;
        let t = Instant::now();
        let up = reach(&api, "z", 3, secs(10))
            .await
            .unwrap_or_else(|| panic!("repeat {rep}: no wake"));
        wakes.push(up);
        assert!(
            up <= std::time::Duration::from_millis(1_250),
            "repeat {rep}: 3 pods after {up:?}, bound 1250 ms (started {:?} ago)",
            t.elapsed()
        );
        push_metric(&api, "z", "jobs", 0.0).await;
        let down = reach(&api, "z", 0, secs(15))
            .await
            .unwrap_or_else(|| panic!("repeat {rep}: no return to 0"));
        sleeps.push(down);
        assert!(
            down <= std::time::Duration::from_millis(2_000),
            "repeat {rep}: back to 0 after {down:?}, bound 2000 ms"
        );
    }
    // A mean rule next to the total rule: it cannot wake the app, the wake count is the total's.
    api.deploy(auto::with_scale(
        svc("zm", 0.2, 32),
        auto::policy(
            0,
            5,
            vec![
                auto::r_ext("jobs", 100.0, 60_000),
                auto::r_custom("m", 10.0, "mean", "external", 60_000),
            ],
            500,
            1_500,
        ),
    ))
    .await
    .ok();
    push_metric(&api, "zm", "m", 1_000.0).await;
    let t = Instant::now();
    while t.elapsed() < secs(2) {
        let st = api.app_status("zm").await.ok();
        assert_eq!(
            st["desired_pods"],
            json!(0),
            "a mean value woke the app: {st}"
        );
        nap(50).await;
    }
    push_metric(&api, "zm", "jobs", 250.0).await;
    // The first count above zero is the total rule's (3); once pods run the mean rule may ask
    // for more (its mean is far above its target), which is not the wake count.
    let first = wait_until(secs(10), "zm wakes", || {
        let api = api.clone();
        async move {
            let n = api.app_status("zm").await.ok()["desired_pods"].as_u64()?;
            (n > 0).then_some(n)
        }
    })
    .await;
    assert_eq!(
        first, 3,
        "the wake count is the total rule's (wakes {wakes:?}, returns {sleeps:?})"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ EDGE-302 ═════════════════════════════════

/// One seed of EDGE-302: a fresh cluster of one controller and 1 to 3 workers, 1 to 4 apps of
/// random size and count (a third with a local persistent volume), one random worker drained
/// with a timeout of 3 to 6 s. Returns the outcome (`refused`, `completed` or `undone`).
async fn edge302_seed(lane: usize, seed: u64) -> &'static str {
    let mut rng = gv::Seeded(seed.wrapping_mul(0x9E37_79B9).wrapping_add(17));
    let n_workers = rng.between(1, 3) as usize;
    let v = gvfleet(lane, 1, vec![vol::w_plain(100); n_workers], GTune::quiet()).await;
    let api = v.api();
    for a in 0..rng.between(1, 4) {
        let cpu = rng.between(1, 6) as f64 * 0.5;
        let scale = rng.between(1, 3) as u32;
        let mut app = vapp(&format!("s{a}")).cpu(cpu).scale(scale);
        if rng.between(0, 2) == 0 {
            app = app.vol("/d", "d", "persistent", Some(GIB));
        }
        let _ = api.deploy(app).await;
    }
    nap(3_000).await;
    let victim = v.workers[rng.between(0, n_workers as u64 - 1) as usize];
    let vid = v.f.id(victim);
    let ids = || {
        v.f.c
            .world
            .running()
            .iter()
            .filter(|c| c.alloc().is_some_and(|a| a.starts_with('s')))
            .map(|c| c.id.clone())
            .collect::<std::collections::BTreeSet<String>>()
    };
    let before = ids();
    let t = Instant::now();
    let r = api.drain(&vid, Some(rng.between(3, 6) * 1_000)).await;
    let outcome = if !r.is_success() {
        assert!(
            t.elapsed() < secs(10),
            "seed {seed}: the refusal took {:?}",
            t.elapsed()
        );
        let m = api.get(&format!("/v2/machines/{vid}")).await.ok();
        assert_eq!(
            m["status"],
            json!("active"),
            "seed {seed}: refused, but {m}"
        );
        assert_eq!(
            ids(),
            before,
            "seed {seed}: a refused drain moved a container"
        );
        "refused"
    } else {
        let done = mach::wait_drain_over(&api, &vid, 90).await;
        if done["state"] == json!("completed") {
            "completed"
        } else {
            mach::wait_machine(&api, &vid, "returns to active", 5, |m| {
                m["status"] == json!("active")
            })
            .await;
            "undone"
        }
    };
    v.shutdown().await;
    outcome
}

/// EDGE-302 [B] (seeds): 20 seeds of random machine and pod counts and sizes, a third of the apps
/// with a local persistent volume; whatever a drain call does, no seed ends with the machine
/// `draining` after a failed call: a refusal answers within 10 s, leaves the machine `active`
/// and every container where it was; a drain that is undone (unsafe, or past its timeout) has
/// the machine `active` within 5 s of its end. The seeds run on three lanes at once. At least two
/// different outcomes must occur among the 20, or the table proved nothing.
///
/// Counts: the record's 20 seeds, in the default run and under `NCA_FULL=1` alike (nothing was
/// cut; about 3 minutes with the three lanes).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_twenty_seeds_a_failed_drain_never_leaves_a_machine_draining() {
    let run = |lane: usize, k: u64| async move {
        let mut out = Vec::new();
        for s in (0..20u64).filter(|s| s % 3 == k) {
            out.push((s, edge302_seed(lane, s).await));
        }
        out
    };
    let (a, b, c) = tokio::join!(run(5, 0), run(6, 1), run(7, 2));
    let all: Vec<(u64, &str)> = a.into_iter().chain(b).chain(c).collect();
    assert_eq!(all.len(), 20);
    let kinds: std::collections::BTreeSet<&str> = all.iter().map(|(_, o)| *o).collect();
    eprintln!("edge302 seeds: {all:?}");
    assert!(kinds.len() >= 2, "every seed ended the same way: {all:?}");
}

// ═════════════════════════════════ COR-320 (start count) ═════════════════════════════════

/// COR-320 [B], the criterion the usage tests leave out: after a label-only deploy the
/// container start count of the pod is still 1 (the runtime was asked to start the pod's
/// container once), the container id is the same, `requires_rollout` is false. Negative control:
/// an image change in the same sequence starts a second container (start count 2, another id), so
/// the count can see a restart.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor320_a_label_only_deploy_leaves_the_container_start_count_at_one() {
    let v = gvfleet(7, 1, vec![vol::w_plain(100); 2], GTune::quiet()).await;
    let api = v.api();
    let alloc = "lab/main/0";
    api.deploy(vapp("lab").scale(1).label("team", "a"))
        .await
        .ok();
    wait_running(&v.f, "lab", 1, 60).await;
    let ids = v.f.containers("lab");
    assert_eq!(ids.len(), 1, "premise: one container: {ids:?}");
    assert_eq!(vol::starts_of(&v.f.c.world, alloc), 1, "premise");

    let dep = api
        .deploy(vapp("lab").scale(1).label("team", "b"))
        .await
        .ok();
    assert_eq!(dep["action"], json!("updated"), "{dep}");
    assert_eq!(dep["changes"][0]["requires_rollout"], json!(false), "{dep}");
    nap(6_000).await;
    assert_eq!(v.f.containers("lab"), ids, "the label change moved the pod");
    assert_eq!(
        vol::starts_of(&v.f.c.world, alloc),
        1,
        "the label-only deploy started a container again"
    );

    // Control: an image change restarts the pod, and the count sees it.
    api.deploy(
        vapp("lab")
            .scale(1)
            .label("team", "b")
            .image("fixture/lab:2"),
    )
    .await
    .ok();
    wait_until(secs(60), "the pod restarts on the new image", || {
        let now = v.f.containers("lab");
        let w = v.f.c.world.clone();
        let ids = ids.clone();
        async move { (now != ids && vol::starts_of(&w, alloc) >= 2).then_some(()) }
    })
    .await;
    v.shutdown().await;
}

// ═════════════════════════════════ EDGE-302 (refusal) ═════════════════════════════════

/// EDGE-302 [B], decision 46: a drain of the machine that stores a local persistent volume is
/// refused with `409 conflict` within 5 s, the message names the app (`pv`) and the volume
/// (`data`), and nothing changes: the machine stays `active`, no drain episode opens, the
/// container id is the same two seconds later and the pod is ready. Control: a machine without
/// such a volume drains (202).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_a_drain_is_refused_naming_the_app_and_the_volume_and_changes_nothing() {
    let v = gvfleet(5, 1, vec![vol::w_plain(100); 2], GTune::quiet()).await;
    let api = v.api();
    api.deploy(
        vapp("pv")
            .scale(1)
            .vol("/data", "data", "persistent", Some(GIB)),
    )
    .await
    .ok();
    wait_running(&v.f, "pv", 1, 60).await;
    let host = wait_slot_running(&v.f, "pv", 0, 30).await.machine;
    let hid = v.f.id(host);
    let ids = v.f.containers("pv");
    assert_eq!(ids.len(), 1, "premise: one container: {ids:?}");

    let t = Instant::now();
    let r = api.drain(&hid, Some(60_000)).await;
    let took = t.elapsed();
    let e = r.expect_error(409, "conflict");
    assert!(took < secs(5), "the drain refusal took {took:?}");
    assert!(
        e.message.contains("pv") && e.message.contains("data"),
        "the drain refusal names neither the app `pv` nor the volume `data`: {}",
        e.message
    );

    nap(2_000).await;
    assert_eq!(v.f.machine_status(host).await, "active");
    assert_eq!(api.drain_status(&hid).await["state"], json!("none"));
    assert_eq!(v.f.containers("pv"), ids, "a refusal moved the pod");
    assert_eq!(api.app_status("pv").await.ok()["ready_pods"], json!(1));

    // Control: a machine that holds no such volume is not refused.
    let other = (1..3).find(|i| *i != host).unwrap();
    let r = api.drain(&v.f.id(other), Some(60_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    v.shutdown().await;
}

/// EDGE-302 [B], decision 46, the `leave` half: a worker that stores a local persistent volume
/// asks to leave (`POST /v2/local/leave` on its own socket). Refused with `409 conflict` within
/// 5 s, the message names the app (`pv`) and the volume (`data`) as the drain's does, and
/// nothing changes. The 3-core pod fits only a worker, so the host is a worker for certain.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: a worker's leave refusal says only 'a local persistent volume': api/v2/local.rs::leave checks the worker's view, whose volumes_v2 section has no local volume row, and the voter's api/peer.rs refusal (local::local_volume_refusal) names no app or volume (decision 46)"]
async fn edge302_a_workers_leave_is_refused_naming_the_app_and_the_volume() {
    let v = gvfleet(6, 1, vec![vol::w_plain(100); 2], GTune::quiet()).await;
    let api = v.api();
    api.deploy(
        vapp("pv")
            .scale(1)
            .cpu(3.0)
            .vol("/data", "data", "persistent", Some(GIB)),
    )
    .await
    .ok();
    wait_running(&v.f, "pv", 1, 60).await;
    let host = wait_slot_running(&v.f, "pv", 0, 30).await.machine;
    assert!(host != 0, "premise: the volume is on a worker, not node 0");
    let hid = v.f.id(host);
    let ids = v.f.containers("pv");

    let t = Instant::now();
    let r = V2::node_local(&v.f.c, host)
        .post("/v2/local/leave", json!({}))
        .await;
    let took = t.elapsed();
    let e = r.expect_error(409, "conflict");
    assert!(took < secs(5), "the leave refusal took {took:?}");
    assert!(
        e.message.contains("pv") && e.message.contains("data"),
        "the leave refusal names neither the app `pv` nor the volume `data`: {}",
        e.message
    );

    nap(2_000).await;
    assert_eq!(v.f.machine_status(host).await, "active");
    assert_eq!(api.drain_status(&hid).await["state"], json!("none"));
    assert_eq!(v.f.containers("pv"), ids, "the refused leave moved the pod");
    assert_eq!(api.app_status("pv").await.ok()["ready_pods"], json!(1));
    v.shutdown().await;
}
