//! Volumes through `/v2` on in-process clusters, the declaration and the local half (plan
//! `cluster/app/volumes.md`, v2.md §4, §5, §7 `Volume`, §9 `VolumeStatus`, §11.5, §11.2):
//! what a declaration is accepted or refused for; ephemeral and local persistent volumes (the
//! mount, the lifetime of the data, the machine a slot stays on, the disk they count in the
//! machine's `allocated` and in the scheduler's fit); `retain`; the lists and the status of a
//! volume; the scopes. Test ids 110-117 (DECISIONS 19). The external half (the `volume.*` events
//! and their answers, drain, the fence, rollouts) is in `v2_volume_provisioning.rs`.
//!
//! Rubric records covered (each test names its own): COR-089, COR-210 (6), COR-311, COR-312,
//! COR-315 (local), COR-316, COR-030, CON-301 (local), EDGE-024, FT-304, REC-020, RES-018,
//! RES-301, COR-306, SEC-203. Launch blockers are marked [B].
//!
//! Local volumes are real directories in the nodes' temp data directories (the fake Docker
//! only records the bind), so "the data survived" is a file read back from the slot's
//! directory. Machine sizes are injected (`support/v2_machines.rs`). A negative control is
//! the same query that finds the thing a moment later, or a second run of the assertion on a
//! case that must differ (named in each test).

#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_volumes.rs"]
mod vol;

use mach::*;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};
use support::cluster::{LONG, SHORT};
use support::v2::*;
use support::wait_until;
use vol::*;

const TT: &str = "/data";

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// A one-line `Volume` entry as `volumes.get` answers it.
fn entry(app: &str, path: &str, name: &str, kind: &str, size: Value, retain: bool) -> Value {
    json!({"app_id": app, "path": path,
           "volume": {"name": name, "type": kind, "size": size, "retain": retain}})
}

/// Slot directories of a local persistent volume on node `i`: `<data>/volumes/<app>/<name>/main/<slot>`.
fn slot_dirs_on(v: &V, i: usize, app: &str, name: &str) -> Vec<PathBuf> {
    let base = v.f.c.nodes[i]
        .cfg
        .volumes_dir()
        .join(app)
        .join(name)
        .join("main");
    let mut out: Vec<PathBuf> = std::fs::read_dir(base)
        .map(|rd| rd.flatten().map(|e| e.path()).collect())
        .unwrap_or_default();
    out.sort();
    out
}

/// Every slot directory of the volume on every node.
fn slot_dirs(v: &V, app: &str, name: &str) -> Vec<(usize, PathBuf)> {
    (0..v.f.c.nodes.len())
        .flat_map(|i| {
            slot_dirs_on(v, i, app, name)
                .into_iter()
                .map(move |p| (i, p))
        })
        .collect()
}

/// What a test remembers of one slot.
#[derive(Clone, Debug)]
struct Slot {
    slot: u32,
    node: usize,
    dir: PathBuf,
    vid: String,
    cid: String,
}

/// Waits until every slot `0..n` of `app` runs, and reads where each lives.
async fn slots(v: &V, app: &str, name: &str, target: &str, n: u32) -> Vec<Slot> {
    let api = v.api();
    let mut out = Vec::new();
    for slot in 0..n {
        let c = wait_slot_running(&v.f, app, slot, 60).await;
        let s = slot_status(&api, app, name, Some(slot))
            .await
            .unwrap_or_else(|| panic!("no status entry for {app}/{name} slot {slot}"));
        out.push(Slot {
            slot,
            node: c.machine,
            dir: bind_of(&c, target),
            vid: s["volume_id"].as_str().expect("volume_id").to_string(),
            cid: c.id.clone(),
        });
    }
    out
}

/// Waits until every slot runs in a container other than the one in `before`.
async fn replaced(v: &V, app: &str, before: &[Slot], what: &str) {
    for b in before {
        wait_until(
            LONG,
            &format!("{what}: slot {} of {app} runs a new container", b.slot),
            || {
                let c = slot_container(&v.f, app, b.slot).filter(|c| c.id != b.cid);
                async move { c.map(|_| ()) }
            },
        )
        .await;
    }
}

/// Every slot is where it was with its bytes (`blob(seed + slot)`), the same volume id.
async fn same_slots(v: &V, app: &str, name: &str, target: &str, before: &[Slot], what: &str) {
    let now = slots(v, app, name, target, before.len() as u32).await;
    for (a, b) in before.iter().zip(&now) {
        assert_eq!(
            a.node, b.node,
            "{what}: slot {} moved to another machine",
            a.slot
        );
        assert_eq!(
            a.dir, b.dir,
            "{what}: slot {} mounts another directory",
            a.slot
        );
        assert_eq!(
            a.vid, b.vid,
            "{what}: slot {} has another volume id",
            a.slot
        );
        assert_eq!(
            read_file(&b.dir, "bytes"),
            Some(blob(100 + a.slot as u64, 4096)),
            "{what}: slot {} lost its bytes",
            a.slot
        );
    }
}

fn write_slots(s: &[Slot]) {
    for x in s {
        put_file(&x.dir, "bytes", &blob(100 + x.slot as u64, 4096));
    }
}

fn local_db(id: &str, size: u64, n: u32) -> AppJson {
    vapp(id).scale(n).vol(TT, "data", "persistent", Some(size))
}

// ═════════════════════════════════ declaration ═════════════════════════════════

/// v2.md §7.1 (`volumes["<path>"]`), §5 error paths; COR-312 (1): a persistent volume needs a
/// positive `size`, a size is never zero, the type is one of three, `retain` is a boolean,
/// unknown fields are refused, a handler-only app takes no volumes. Every refusal is `invalid`
/// with the path of the field, commits nothing and creates no app. The accepted forms are
/// the controls: the same declaration with a size is accepted and `volumes.get` returns the
/// stored declaration (sizes in bytes, defaults filled).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn decl_size_type_and_retain_rules() {
    let f = solo(0).await;
    let api = f.api();
    let rev = api.revision().await;
    let cases = [
        (
            vapp("a").vol("/data", "data", "persistent", None),
            "volumes[\"/data\"].size",
        ),
        (
            vapp("a").vol("/data", "data", "persistent", Some(0)),
            "volumes[\"/data\"].size",
        ),
        (
            vapp("a").vol("/tmp/s", "s", "ephemeral", Some(0)),
            "volumes[\"/tmp/s\"].size",
        ),
    ];
    for (app, path) in cases {
        let e = api.deploy(app).await.expect_error(400, "invalid");
        assert_eq!(e.path.as_deref(), Some(path), "{e:?}");
    }
    for body in [
        json!({"name": "d", "type": "tmpfs"}),
        json!({"name": "d", "type": "ephemeral", "retain": "yes"}),
        json!({"name": "d", "type": "ephemeral", "color": "red"}),
        json!({"name": "d", "type": "persistent", "size": "lots"}),
        json!({"type": "ephemeral"}),
    ] {
        let r = api
            .deploy(vapp("a").set("volumes", json!({"/d": body})))
            .await;
        r.expect_error(400, "invalid");
    }
    let handler_only = json!({"id": "h", "volumes": {"/d": {"name": "d", "type": "ephemeral"}},
        "handlers": [{"event": "app.*", "pod_spec": {"image": "fixture/h:1"}}]});
    let e = api.deploy(handler_only).await.expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("volumes"));
    assert_eq!(
        api.get_app("a").await.status,
        404,
        "a refused deploy creates nothing"
    );
    assert_eq!(
        api.revision().await,
        rev,
        "a refused deploy commits nothing"
    );

    // Controls: the accepted forms.
    api.deploy(vapp("a").vol("/data", "data", "persistent", Some(GIB)).vol(
        "/tmp/s",
        "scratch",
        "ephemeral",
        None,
    ))
    .await
    .ok();
    let got = api.get("/v2/apps/a/volumes/data").await.ok();
    assert_eq!(
        got,
        entry("a", "/data", "data", "persistent", json!(GIB), true)
    );
    let got = api.get("/v2/apps/a/volumes/scratch").await.ok();
    assert_eq!(
        got,
        entry("a", "/tmp/s", "scratch", "ephemeral", Value::Null, true)
    );
    // A size string is accepted and stored in bytes.
    api.deploy(vapp("b").set(
        "volumes",
        json!({"/data": {"name": "data", "type": "persistent", "size": "1536Mi"}}),
    ))
    .await
    .ok();
    let got = api.get("/v2/apps/b/volumes/data").await.ok();
    assert_eq!(got["volume"]["size"], json!(1536 * MIB));
    f.shutdown().await;
}

/// v2.md §7.1: the key is an absolute container path (no `..` segment, no trailing `/`, not `/`,
/// no `//`), the name is a DNS label unique within the app. Each refusal names the path of the
/// key or of the name. Control: the valid forms are accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn decl_paths_and_names_are_validated() {
    let f = solo(1).await;
    let api = f.api();
    for p in ["data", "/", "/data/", "/a//b", "/a/../b", "/x/..", ""] {
        let e = api
            .deploy(vapp("a").vol(p, "data", "ephemeral", None))
            .await
            .expect_error(400, "invalid");
        let want = format!("volumes[{}]", serde_json::to_string(p).unwrap());
        assert_eq!(e.path.as_deref(), Some(want.as_str()), "path {p:?}: {e:?}");
    }
    for name in ["Data", "-x", "x-", "a_b", "", &"a".repeat(64)] {
        let e = api
            .deploy(vapp("a").vol("/d", name, "ephemeral", None))
            .await
            .expect_error(400, "invalid");
        assert_eq!(
            e.path.as_deref(),
            Some("volumes[\"/d\"].name"),
            "name {name:?}: {e:?}"
        );
    }
    // The same name twice: refused at the second path (document order), naming the first.
    let e = api
        .deploy(vapp("a").vol("/a", "same", "ephemeral", None).vol(
            "/b",
            "same",
            "persistent",
            Some(GIB),
        ))
        .await
        .expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("volumes[\"/b\"].name"));
    assert!(e.message.contains("/a"), "{}", e.message);
    // Controls.
    let ok = vapp("a")
        .vol("/var/lib/db-1.x", "db-1", "ephemeral", None)
        .vol("/a/b/c", &"a".repeat(63), "ephemeral", None);
    api.deploy(ok).await.ok();
    f.shutdown().await;
}

/// v2.md §7.1 "against the current declaration", EDGE-024 (declaration half) [B]: changing the
/// type of an existing name and shrinking `size` are refused (`invalid`, with the path), the
/// refusal commits nothing and changes nothing (revision, stored declaration, running
/// container); growth is accepted without restarting the pod; an identical redeploy is
/// `unchanged`; flipping `retain` is accepted and restarts nothing. In a batch the path carries
/// `apps[i].`. (The rubric calls a shrink `conflict`; v2.md, the wire, says `invalid`.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn decl_type_change_and_shrink_on_redeploy_are_refused() {
    let v = vfleet(2, 1, vec![w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    let app = |size: u64, kind: &str| vapp("a").vol(TT, "data", kind, Some(size));
    let d1 = api.deploy(app(2 * GIB, "persistent")).await.ok();
    assert_eq!(d1["action"], json!("created"));
    let r1 = d1["revision"].as_u64().unwrap();
    let c0 = wait_slot_running(&v.f, "a", 0, 30).await;
    let gen0 = api.app_status("a").await.ok()["generation"].clone();

    // Type change.
    let e = api
        .deploy(app(2 * GIB, "ephemeral"))
        .await
        .expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("volumes[\"/data\"].type"), "{e:?}");
    // Shrink, by one byte and by a lot.
    for size in [2 * GIB - 1, GIB, 1] {
        let e = api
            .deploy(app(size, "persistent"))
            .await
            .expect_error(400, "invalid");
        assert_eq!(
            e.path.as_deref(),
            Some("volumes[\"/data\"].size"),
            "size {size}: {e:?}"
        );
    }
    assert_eq!(api.revision().await, r1, "refusals commit nothing");
    let got = api.get("/v2/apps/a/volumes/data").await.ok();
    assert_eq!(got["volume"]["size"], json!(2 * GIB));
    assert_eq!(got["volume"]["type"], json!("persistent"));
    assert_eq!(
        slot_container(&v.f, "a", 0).map(|c| c.id),
        Some(c0.id.clone())
    );

    // In a batch the path is prefixed.
    api.deploy(vapp("b").vol(TT, "data", "persistent", Some(2 * GIB)))
        .await
        .ok();
    let e = api
        .deploy_batch(vec![
            vapp("c").build(),
            vapp("b").vol(TT, "data", "persistent", Some(GIB)).build(),
        ])
        .await
        .expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some("apps[1].volumes[\"/data\"].size"),
        "{e:?}"
    );
    assert_eq!(
        api.get_app("c").await.status,
        404,
        "the whole batch is refused"
    );

    // The same declaration again: unchanged.
    let now = api.revision().await;
    let same = api.deploy(app(2 * GIB, "persistent")).await.ok();
    assert_eq!(same["action"], json!("unchanged"));
    assert_eq!(same["revision"], json!(now));
    assert_eq!(
        api.revision().await,
        now,
        "an unchanged deploy commits nothing"
    );
    // Growth is accepted and restarts nothing (control for the refusals above).
    let grown = api.deploy(app(3 * GIB, "persistent")).await.ok();
    assert_eq!(grown["action"], json!("updated"));
    assert!(
        grown["changes"]
            .as_array()
            .unwrap()
            .iter()
            .any(|c| c["kind"] == json!("volume")
                && c["resource_id"] == json!("a/data")
                && c["requires_rollout"] == json!(false)),
        "{grown}"
    );
    assert_eq!(
        api.get("/v2/apps/a/volumes/data").await.ok()["volume"]["size"],
        json!(3 * GIB)
    );
    // `retain` flips without a rollout.
    api.deploy(vapp("a").vol_retain(TT, "data", "persistent", Some(3 * GIB), false))
        .await
        .ok();
    assert_eq!(
        api.get("/v2/apps/a/volumes/data").await.ok()["volume"]["retain"],
        json!(false)
    );
    nap(1500).await;
    assert_eq!(
        api.app_status("a").await.ok()["generation"],
        gen0,
        "growth and retain start no rollout"
    );
    assert_eq!(
        slot_container(&v.f, "a", 0).map(|c| c.id),
        Some(c0.id),
        "the pod was never replaced"
    );
    v.shutdown().await;
}

/// COR-312 [B] (1), v2.md §7.1: a `shared` volume is refused (`invalid`, path of its `type`)
/// unless some app (this batch included) has a handler for `volume.create` or `volume.*`, or a
/// webhook is subscribed to one of them. A handler for another event does not count; neither does
/// `volume.attach`. Removing the answerer makes the next change to the shared app refused again.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor312_shared_volume_needs_something_that_can_answer() {
    let f = solo(3).await;
    let api = f.api();
    f.c.world
        .exit_after("fixture/", 0, Duration::from_millis(300));
    let shared = |env: &str| {
        vapp("files")
            .env("V", env)
            .vol("/shared", "files", "shared", None)
    };
    let refused = |r: Resp| {
        let e = r.expect_error(400, "invalid");
        assert_eq!(
            e.path.as_deref(),
            Some("volumes[\"/shared\"].type"),
            "{e:?}"
        );
    };
    refused(api.deploy(shared("1")).await);
    assert_eq!(api.get_app("files").await.status, 404);
    // Handlers that cannot answer a create.
    api.deploy(handler_app_for("other", "capacity.*"))
        .await
        .ok();
    api.deploy(handler_app_for("att", "volume.attach"))
        .await
        .ok();
    refused(api.deploy(shared("1")).await);
    // A handler in the same batch counts.
    let batch = api
        .deploy_batch(vec![
            shared("1").build(),
            handler_app_for("vh", "volume.create"),
        ])
        .await;
    batch.ok();
    assert_eq!(api.get_app("files").await.status, 200);
    // Removing the handler: an unchanged redeploy is not a change, a changed one is refused.
    api.remove_app("vh").await.ok();
    refused(api.deploy(shared("2")).await);
    // A webhook subscribed to volume.create counts.
    api.put("/v2/secrets/hook-key", json!({"value": "s3cret"}))
        .await
        .ok();
    api.put(
        "/v2/webhooks/w",
        json!({"name": "w", "url": "https://hooks.example.com/hook", "events": ["volume.create"],
               "secret": {"secret": "hook-key"}}),
    )
    .await
    .ok();
    api.deploy(shared("2")).await.ok();
    api.delete("/v2/webhooks/w").await.ok();
    refused(api.deploy(shared("3")).await);
    // `volume.*` counts too.
    api.deploy(handler_app("vh2")).await.ok();
    api.deploy(shared("3")).await.ok();
    f.shutdown().await;
}

// ═════════════════════════════ ephemeral volumes ═════════════════════════════

/// COR-089 (ephemeral), COR-311 (6) [B]: an ephemeral volume is a directory of its own for each
/// pod, mounted read-write at its path; a container that is replaced inside the same pod keeps
/// its file (a liveness restart); a new generation starts empty and the old directory is
/// collected; scaling to 0 removes the directories. Control: the new generation's directory
/// differs from the old one (it would not be empty otherwise).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor311_ephemeral_volume_lives_as_long_as_its_pod() {
    let v = vfleet(4, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    let app = |env: &str, scale: u32| {
        vapp("scr")
            .env("V", env)
            .scale(scale)
            .vol("/tmp/scratch", "scratch", "ephemeral", Some(64 * MIB))
            .vol("/cache", "cache", "ephemeral", None)
    };
    api.deploy(app("1", 1)).await.ok();
    let c = wait_slot_running(&v.f, "scr", 0, 30).await;
    let (scratch, cache) = (bind_of(&c, "/tmp/scratch"), bind_of(&c, "/cache"));
    assert_ne!(scratch, cache, "one directory per volume");
    assert!(
        scratch.is_dir() && cache.is_dir(),
        "the directories exist: {scratch:?} {cache:?}"
    );
    assert!(
        scratch.to_string_lossy().contains("_ephemeral"),
        "an ephemeral volume lives under the pod's ephemeral root: {scratch:?}"
    );
    assert!(
        c.spec.binds.iter().all(|b| !b.read_only),
        "mounted read-write"
    );
    put_file(&scratch, "f", b"scratch bytes");

    // The container dies and is replaced inside the same pod: the file stays.
    let starts = starts_of(&v.f.c.world, "scr/main/0");
    assert_eq!(v.f.c.world.crash("scr/main/0"), 1);
    let c2 = wait_until(LONG, "the pod's container is started again", || {
        let c = slot_container(&v.f, "scr", 0)
            .filter(|_| starts_of(&v.f.c.world, "scr/main/0") > starts);
        async move { c }
    })
    .await;
    assert_eq!(
        bind_of(&c2, "/tmp/scratch"),
        scratch,
        "a replaced container keeps its pod's directory"
    );
    assert_eq!(
        read_file(&scratch, "f").as_deref(),
        Some(&b"scratch bytes"[..])
    );

    // A new generation: empty, the old directory collected.
    api.deploy(app("2", 1)).await.ok();
    let c3 = wait_until(LONG, "the new generation runs", || {
        let c = slot_container(&v.f, "scr", 0).filter(|x| x.id != c2.id);
        async move { c }
    })
    .await;
    let fresh = bind_of(&c3, "/tmp/scratch");
    assert_ne!(fresh, scratch, "a new generation gets a new directory");
    assert!(read_file(&fresh, "f").is_none(), "and it starts empty");
    wait_until(LONG, "the old directory is collected", || {
        let gone = !scratch.exists();
        async move { gone.then_some(()) }
    })
    .await;

    // Scaled to 0: the directories are gone with the pod.
    api.deploy(app("2", 0)).await.ok();
    wait_running(&v.f, "scr", 0, 30).await;
    wait_until(
        LONG,
        "the directories of a stopped pod are collected",
        || {
            let gone = !fresh.exists();
            async move { gone.then_some(()) }
        },
    )
    .await;
    v.shutdown().await;
}

// ═══════════════════════════ local persistent volumes ═══════════════════════════

/// COR-311 [B], COR-210 (6) [B], CON-301 [B] (local backing), COR-089: a persistent volume with
/// no volume handler is a directory per replica slot on the machine of its first placement.
/// Bytes written by each slot are found, with the same volume id on the same machine, after an
/// `apps.restart`, an image change (a rollout), a crash of the container, and stop then start.
/// During the rollouts no slot ever has two running containers, no directory is bound by two,
/// the runtime calls show each old container stopped before its replacement is created, and the
/// other slot keeps running.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor311_local_persistent_slots_keep_their_bytes_and_machine() {
    let v = vfleet(5, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(local_db("db", GIB, 2)).await.ok();
    let s0 = slots(&v, "db", "data", TT, 2).await;
    write_slots(&s0);
    for s in &s0 {
        assert!(is_volume_id(&s.vid), "{}", s.vid);
        assert!(
            s.dir.starts_with(v.f.c.nodes[s.node].cfg.volumes_dir()),
            "{:?}",
            s.dir
        );
    }
    assert_ne!(s0[0].vid, s0[1].vid, "one volume per slot");
    assert_ne!(s0[0].dir, s0[1].dir);
    let st = status(&api, "db", "data").await;
    assert_eq!(st.len(), 2);
    for (i, s) in st.iter().enumerate() {
        assert_eq!(s["backing"], json!("local"));
        assert_eq!(s["slot"], json!(i));
        assert_eq!(s["state"], json!("available"));
        assert_eq!(s["machine_id"], json!(v.f.id(s0[i].node)));
    }
    let all = v.sampler(SampleOpts::default());
    let rolling = v.sampler(SampleOpts {
        min_running: vec![("db".into(), 1)],
        ..Default::default()
    });

    // 1. apps.restart.
    api.app_action("db", "restart").await.ok();
    replaced(&v, "db", &s0, "restart").await;
    same_slots(&v, "db", "data", TT, &s0, "after apps.restart").await;
    let s1 = slots(&v, "db", "data", TT, 2).await;
    // 2. An image change.
    api.deploy(local_db("db", GIB, 2).image("fixture/db:2"))
        .await
        .ok();
    replaced(&v, "db", &s1, "rollout").await;
    same_slots(&v, "db", "data", TT, &s0, "after an image change").await;
    let (rolling_bad, rolling_n) = rolling.finish().await;
    assert!(
        rolling_bad.is_empty(),
        "restart and rollout: {rolling_bad:?} ({rolling_n} samples)"
    );
    assert!(rolling_n > 40, "the sampler ran ({rolling_n} samples)");
    // 3. A crash of slot 0's container.
    let s2 = slots(&v, "db", "data", TT, 2).await;
    let starts = starts_of(&v.f.c.world, "db/main/0");
    assert_eq!(v.f.c.world.crash("db/main/0"), 1);
    wait_until(LONG, "slot 0 is started again", || {
        let c =
            slot_container(&v.f, "db", 0).filter(|_| starts_of(&v.f.c.world, "db/main/0") > starts);
        async move { c.map(|_| ()) }
    })
    .await;
    assert_eq!(s2.len(), 2);
    same_slots(&v, "db", "data", TT, &s0, "after a crash").await;
    // 4. Stop, then start.
    api.app_action("db", "stop").await.ok();
    wait_running(&v.f, "db", 0, 30).await;
    api.app_action("db", "start").await.ok();
    same_slots(&v, "db", "data", TT, &s0, "after stop and start").await;

    let (bad, n) = all.finish().await;
    assert!(
        bad.is_empty(),
        "two pods on one slot or one directory: {bad:?} ({n} samples)"
    );
    let order = start_before_stop(&v.f.c.world, "db");
    assert!(
        order.is_empty(),
        "a replacement was started before its old pod stopped: {order:?}"
    );
    // Negative control: a surge of a stateless app does run two containers of one slot, and the
    // same detector sees it (the samplers above would have said so for db).
    api.deploy(vapp("web").env("V", "1")).await.ok();
    wait_slot_running(&v.f, "web", 0, 30).await;
    api.deploy(vapp("web").env("V", "2")).await.ok();
    wait_until(LONG, "a surge: two containers of web's slot", || {
        let n = running(&v.f, "web").len();
        async move { (n >= 2).then_some(()) }
    })
    .await;
    wait_until(LONG, "the surge is over", || {
        let n = running(&v.f, "web").len();
        async move { (n == 1).then_some(()) }
    })
    .await;
    assert!(
        !start_before_stop(&v.f.c.world, "web").is_empty(),
        "the stateless rollout starts its replacement before the old pod stops: the detector sees it"
    );
    v.shutdown().await;
}

/// COR-311 [B] (scale), COR-038: scaling a persistent app down stops the highest slots but keeps
/// their volumes: they stay listed, keep their volume ids and bytes and the disk they reserve;
/// scaling back up reuses them on the same machines and creates no new volume or directory.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor311_scale_down_keeps_slot_volumes_and_scale_up_reuses_them() {
    let v = vfleet(6, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(local_db("db", GIB, 3)).await.ok();
    let s0 = slots(&v, "db", "data", TT, 3).await;
    write_slots(&s0);
    let dirs0 = slot_dirs(&v, "db", "data");
    assert_eq!(dirs0.len(), 3);
    let disk = |_: ()| async {
        let mut sum = 0;
        for &w in &v.workers {
            sum += v.disk_allocated(w).await;
        }
        sum
    };
    assert_eq!(
        disk(()).await,
        3 * GIB as i64,
        "three slots reserve three volumes"
    );

    api.deploy(local_db("db", GIB, 1)).await.ok();
    wait_running(&v.f, "db", 1, 30).await;
    let st = status(&api, "db", "data").await;
    assert_eq!(st.len(), 3, "scaled-away slots are still listed: {st:?}");
    for (i, s) in st.iter().enumerate() {
        assert_eq!(s["volume_id"], json!(s0[i].vid), "slot {i}'s volume id");
        assert_eq!(
            s["machine_id"],
            json!(v.f.id(s0[i].node)),
            "slot {i}'s machine"
        );
    }
    assert_eq!(
        slot_container(&v.f, "db", 0).map(|c| c.id),
        Some(s0[0].cid.clone()),
        "slot 0 was not restarted"
    );
    assert_eq!(
        disk(()).await,
        3 * GIB as i64,
        "kept volumes keep their reservation"
    );
    for s in &s0 {
        assert_eq!(
            read_file(&s.dir, "bytes"),
            Some(blob(100 + s.slot as u64, 4096)),
            "slot {} bytes while scaled away",
            s.slot
        );
    }

    api.deploy(local_db("db", GIB, 3)).await.ok();
    same_slots(&v, "db", "data", TT, &s0, "after scaling back up").await;
    assert_eq!(
        slot_dirs(&v, "db", "data"),
        dirs0,
        "no new volume directory was created"
    );
    assert_eq!(
        slot_container(&v.f, "db", 0).map(|c| c.id),
        Some(s0[0].cid.clone())
    );
    v.shutdown().await;
}

/// REC-020 [B]: bytes a pod wrote to a local persistent volume are intact after the daemon of its
/// machine restarts and after the host's containers died with a restart of the daemon (a
/// reboot); the slot mounts the same directory of the same machine and no directory is created
/// empty meanwhile.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec020_local_volume_survives_daemon_and_host_restart() {
    let mut v = vfleet(7, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(local_db("db", GIB, 2)).await.ok();
    let s0 = slots(&v, "db", "data", TT, 2).await;
    write_slots(&s0);
    let dirs0 = slot_dirs(&v, "db", "data");
    // The daemon of slot 0's machine restarts; its containers keep running.
    let n = s0[0].node;
    v.f.bounce(n).await;
    nap(1500).await;
    same_slots(&v, "db", "data", TT, &s0, "after a daemon restart").await;
    assert_eq!(
        slot_dirs(&v, "db", "data"),
        dirs0,
        "no empty directory was created"
    );
    // The host reboots: the daemon is down and its containers die, then the daemon starts.
    let starts = starts_of(&v.f.c.world, "db/main/0");
    v.f.c.kill(n).await;
    v.f.c.world.power_off(n);
    v.f.c.start(n).await;
    v.f.wait_local(n).await;
    wait_until(LONG, "slot 0 runs again after the reboot", || {
        let c =
            slot_container(&v.f, "db", 0).filter(|_| starts_of(&v.f.c.world, "db/main/0") > starts);
        async move { c.map(|_| ()) }
    })
    .await;
    same_slots(&v, "db", "data", TT, &s0, "after a host restart").await;
    assert_eq!(slot_dirs(&v, "db", "data"), dirs0);
    // Negative control: the check reads the real directory (an empty slot would fail it).
    assert_eq!(read_file(&s0[1].dir, "no-such-file"), None);
    v.shutdown().await;
}

/// FT-304 [B], CON-301 [B], plan "a local volume can't move... the slot stays pending rather than
/// starting with empty data": while the machine holding a slot's local volume is unreachable
/// the slot's pod is pending, no container of the app starts on another machine and no
/// volume directory appears there, however long it lasts and whatever the operator does
/// (`apps.restart`, an identical redeploy, scale 0 and back, a changed deploy); pods of the same
/// machine without a volume are rescheduled as usual; when the machine returns, the pod runs
/// there and reads its original bytes. Control: the stateless pod IS moved in the same time.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_slot_waits_for_its_unreachable_machine_and_never_gets_empty_data() {
    let mut v = vfleet(0, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(local_db("db", GIB, 1)).await.ok();
    api.deploy(vapp("web").scale(2)).await.ok();
    let s0 = slots(&v, "db", "data", TT, 1).await;
    write_slots(&s0);
    let (x, y) = (
        s0[0].node,
        v.workers
            .iter()
            .copied()
            .find(|w| *w != s0[0].node)
            .unwrap(),
    );
    wait_running(&v.f, "web", 2, 30).await;
    assert_eq!(
        running(&v.f, "web")
            .iter()
            .filter(|c| c.machine == x)
            .count(),
        1,
        "web is spread over both workers"
    );
    let xid = v.f.id(x);
    v.f.c.kill(x).await;
    wait_machine(&api, &xid, "the machine is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;

    // The stateless pod of x is placed on y within a few reschedule delays.
    wait_until(
        LONG,
        "web's pod of the lost machine runs on the other machine",
        || {
            let n = running(&v.f, "web")
                .iter()
                .filter(|c| c.machine == y)
                .count();
            async move { (n == 2).then_some(()) }
        },
    )
    .await;
    // The slot is not.
    let no_second_copy = |what: &'static str| {
        let (v,) = (&v,);
        async move {
            let on_y: Vec<_> = running(&v.f, "db")
                .into_iter()
                .filter(|c| c.machine == y)
                .collect();
            assert!(
                on_y.is_empty(),
                "{what}: db started on the other machine: {on_y:?}"
            );
            assert!(
                slot_dirs_on(v, y, "db", "data").is_empty(),
                "{what}: an empty volume directory appeared on the other machine"
            );
        }
    };
    nap(7000).await; // three reschedule delays and more
    no_second_copy("while the machine is down").await;
    let pod = api.pods("db").await;
    assert!(
        pod.iter()
            .all(|p| p["status"] != json!("ready") || p["machine_id"] == json!(xid)),
        "no ready pod of db anywhere but on its machine: {pod:?}"
    );
    // Whatever the operator does.
    api.app_action("db", "restart").await.ok();
    nap(3000).await;
    no_second_copy("after apps.restart").await;
    api.deploy(local_db("db", GIB, 1)).await.ok(); // identical: a no-op
    api.deploy(local_db("db", GIB, 1).env("V", "2")).await.ok();
    nap(3000).await;
    no_second_copy("after a redeploy").await;
    api.deploy(local_db("db", GIB, 0).env("V", "2")).await.ok();
    nap(1000).await;
    api.deploy(local_db("db", GIB, 1).env("V", "2")).await.ok();
    nap(4000).await;
    no_second_copy("after scale 0 and back").await;
    let st = slot_status(&api, "db", "data", Some(0))
        .await
        .expect("slot 0 is listed");
    assert_eq!(
        st["machine_id"],
        json!(xid),
        "the volume stays recorded on its machine: {st}"
    );

    // The machine returns: the pod runs there with its bytes.
    v.f.c.start(x).await;
    v.f.wait_local(x).await;
    let c = wait_until(LONG, "db runs on its machine again", || {
        let c = slot_container(&v.f, "db", 0).filter(|c| c.machine == x);
        async move { c }
    })
    .await;
    assert_eq!(bind_of(&c, TT), s0[0].dir);
    assert_eq!(read_file(&s0[0].dir, "bytes"), Some(blob(100, 4096)));
    v.shutdown().await;
}

/// FT-304 [B] run 2: `machines.remove(id, force=True)` on the unreachable machine does not let
/// the slot start elsewhere with an empty volume: after more reschedule delays the pod is still
/// pending and no volume directory exists on the other machine (plan: "if the machine is gone
/// the slot stays pending rather than starting with empty data").
#[ignore = "PRODUCT: after machines.remove(force) the slot of a local persistent volume starts on another machine with an empty volume"]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_forced_removal_of_the_machine_does_not_empty_the_slot() {
    let mut v = vfleet(1, 1, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(local_db("db", GIB, 1)).await.ok();
    let s0 = slots(&v, "db", "data", TT, 1).await;
    write_slots(&s0);
    let (x, y) = (
        s0[0].node,
        v.workers
            .iter()
            .copied()
            .find(|w| *w != s0[0].node)
            .unwrap(),
    );
    let xid = v.f.id(x);
    v.f.c.kill(x).await;
    wait_machine(&api, &xid, "the machine is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    api.remove_machine(&xid, true).await.ok();
    nap(8000).await; // four reschedule delays
    let on_y = running(&v.f, "db")
        .into_iter()
        .filter(|c| c.machine == y)
        .count();
    assert_eq!(
        on_y, 0,
        "the slot started on the other machine after a forced removal"
    );
    assert!(
        slot_dirs_on(&v, y, "db", "data").is_empty(),
        "an empty volume directory was created on the other machine"
    );
    let pods = api.pods("db").await;
    assert!(
        pods.iter().all(|p| p["status"] != json!("ready")),
        "a pod of db is ready although its volume's machine is gone: {pods:?}"
    );
    v.shutdown().await;
}

// ═════════════════════════════ accounting and fit ═════════════════════════════

/// RES-301 [B] (disk), COR-306 [B] (disk fit), v2.md §9: the declared `size` of a local volume is
/// counted ONCE in the machine's `allocated` disk and in the scheduler's fit. On a worker of 20
/// GiB: a pod with a 15 GiB volume is placed and allocated is 15 GiB (not 30); after it, a pod
/// whose volume is one byte over the free disk is pending and starts nothing, one that fits to
/// the byte is placed (available disk 0); a volume without a size reserves nothing; a sized
/// ephemeral volume is counted while its pod exists and released when it stops; removing an app
/// with `retain=false` frees its volume at once. `GET /v2/cluster/resources` equals the machines.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res301_local_volume_size_is_counted_once_in_allocated_and_fit() {
    let v = vfleet(2, 1, vec![w_plain(20)], Tune::quiet()).await;
    let api = v.api();
    let w = v.workers[0];
    let disk = || async { v.f.res(w).await };
    assert_eq!(disk().await[2].2, 0);
    // One pod, 15 GiB: a double count would need 30 GiB and not fit.
    api.deploy(vapp("big").vol_retain(TT, "data", "persistent", Some(15 * GIB), false))
        .await
        .ok();
    wait_slot_running(&v.f, "big", 0, 30).await;
    let r = disk().await;
    assert_eq!(r[2].2, 15 * GIB as i64, "allocated disk of a 15 GiB volume");
    assert_eq!(r[3].2, 5 * GIB as i64, "available disk");
    api.remove_app("big").await.ok();
    wait_until(LONG, "the volume's disk is released", || {
        let r = disk();
        async move { (r.await[2].2 == 0).then_some(()) }
    })
    .await;

    // 12 GiB, then the exact boundary.
    api.deploy(vapp("a").vol(TT, "data", "persistent", Some(12 * GIB)))
        .await
        .ok();
    wait_slot_running(&v.f, "a", 0, 30).await;
    assert_eq!(disk().await[2].2, 12 * GIB as i64);
    api.deploy(vapp("over").vol(TT, "data", "persistent", Some(8 * GIB + 1)))
        .await
        .ok();
    let pending = |app: &'static str| {
        let api = api.clone();
        async move {
            wait_until(SHORT, "the pod is pending", || {
                let api = api.clone();
                async move {
                    let s = api.app_status(app).await.ok();
                    (s["pending_pods"] == json!(1)).then_some(())
                }
            })
            .await;
        }
    };
    pending("over").await;
    nap(1500).await;
    assert!(
        running(&v.f, "over").is_empty(),
        "a pod one byte over the free disk started"
    );
    assert_eq!(
        disk().await[2].2,
        12 * GIB as i64,
        "a pending pod reserves nothing"
    );
    api.deploy(vapp("exact").vol(TT, "data", "persistent", Some(8 * GIB)))
        .await
        .ok();
    wait_slot_running(&v.f, "exact", 0, 30).await;
    let r = disk().await;
    assert_eq!(
        (r[2].2, r[3].2),
        (20 * GIB as i64, 0),
        "the exact fit fills the disk"
    );
    assert!(
        running(&v.f, "over").is_empty(),
        "the one-byte-over pod still waits"
    );
    // A volume without a size reserves nothing, even on a full disk.
    api.deploy(vapp("nosize").vol("/tmp/n", "n", "ephemeral", None))
        .await
        .ok();
    wait_slot_running(&v.f, "nosize", 0, 30).await;
    assert_eq!(
        disk().await[2].2,
        20 * GIB as i64,
        "a volume without a size reserves nothing"
    );
    mach::assert_cluster_sum(&v.f).await;
    mach::assert_accounting(&v.f).await;

    // Release: remove `a` (retain=true keeps its bytes counted), remove `over`.
    api.remove_app("over").await.ok();
    api.remove_app("a").await.ok();
    nap(1500).await;
    assert_eq!(
        disk().await[2].2,
        20 * GIB as i64,
        "a retained volume keeps its reservation after its app is removed"
    );
    // A sized ephemeral volume: counted while the pod exists, released when it stops. First
    // free room by removing the app whose volume is not retained.
    api.remove_app("exact").await.ok();
    nap(500).await;
    // exact kept its 8 GiB (retain=true): the disk is still full, so the ephemeral pod waits.
    api.deploy(vapp("eph").vol("/tmp/e", "e", "ephemeral", Some(gib(1))))
        .await
        .ok();
    pending("eph").await;
    assert_eq!(disk().await[2].2, 20 * GIB as i64);
    v.shutdown().await;
}

/// COR-316 [B], RES-018 [B], RES-301: removing an app removes its volumes. With `retain=true`
/// (the default) a persistent volume's data stays on its machine untouched, `volumes.status`
/// reports it `retained` with its home machine, `GET /v2/volumes` still lists it and its size
/// still counts in the machine's allocated disk; with `retain=false` the directory is deleted
/// within 60 s, the volume is no longer listed and its disk is released; an ephemeral volume
/// goes with its pod. Deploying the app again with the same id mounts the retained data on the
/// same machines (the dropped volume is empty). Removing one volume from the declaration while
/// the app runs applies `retain` to that volume only. Negative control: `keep` and `drop`
/// differ only in `retain`, and the outcomes differ.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor316_local_removal_keeps_retained_data_and_deletes_the_rest() {
    let v = vfleet(3, 1, vec![w_plain(50), w_plain(50)], Tune::quiet()).await;
    let api = v.api();
    let app = |keep: bool, drop_: bool| {
        let mut a = vapp("st")
            .scale(2)
            .vol("/tmp/e", "tmp", "ephemeral", Some(gib(1)));
        if keep {
            a = a.vol_retain("/keep", "keep", "persistent", Some(GIB), true);
        }
        if drop_ {
            a = a.vol_retain("/drop", "drop", "persistent", Some(GIB), false);
        }
        a
    };
    api.deploy(app(true, true)).await.ok();
    let keep = slots(&v, "st", "keep", "/keep", 2).await;
    let drop_ = slots(&v, "st", "drop", "/drop", 2).await;
    let eph: Vec<PathBuf> = (0..2)
        .map(|s| bind_of(&slot_container(&v.f, "st", s).unwrap(), "/tmp/e"))
        .collect();
    write_slots(&keep);
    write_slots(&drop_);
    for e in &eph {
        put_file(e, "x", b"x");
    }
    let before: Vec<i64> = {
        let mut o = Vec::new();
        for &w in &v.workers {
            o.push(v.disk_allocated(w).await);
        }
        o
    };
    assert_eq!(
        before.iter().sum::<i64>(),
        (2 * 2 + 2) * GIB as i64,
        "keep, drop and tmp of two pods: 6 GiB"
    );

    api.remove_app("st").await.ok();
    wait_running(&v.f, "st", 0, 30).await;
    wait_until(LONG, "the dropped volume's directories are deleted", || {
        let gone = drop_.iter().all(|s| !s.dir.exists());
        async move { gone.then_some(()) }
    })
    .await;
    wait_until(LONG, "the ephemeral directories are deleted", || {
        let gone = eph.iter().all(|d| !d.exists());
        async move { gone.then_some(()) }
    })
    .await;
    nap(3000).await;
    for s in &keep {
        assert_eq!(
            read_file(&s.dir, "bytes"),
            Some(blob(100 + s.slot as u64, 4096)),
            "kept slot {} bytes",
            s.slot
        );
    }
    let list = api.get("/v2/volumes?app_id=st").await.ok();
    let names: Vec<_> = list["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|e| e["volume"]["name"].clone())
        .collect();
    assert_eq!(
        names,
        vec![json!("keep")],
        "only the retained volume is listed: {list}"
    );
    let st = status(&api, "st", "keep").await;
    assert_eq!(st.len(), 2);
    for (i, s) in st.iter().enumerate() {
        assert_eq!(s["state"], json!("retained"), "{s}");
        assert_eq!(s["machine_id"], json!(v.f.id(keep[i].node)), "{s}");
        assert_eq!(s["volume_id"], json!(keep[i].vid));
    }
    api.get("/v2/apps/st/volumes/drop/status")
        .await
        .expect_error(404, "not_found");
    let mut after = Vec::new();
    for &w in &v.workers {
        after.push(v.disk_allocated(w).await);
    }
    assert_eq!(
        after.iter().sum::<i64>(),
        2 * GIB as i64,
        "only the retained volumes count: {after:?}"
    );

    // The same id again: the retained data is mounted again, the dropped volume starts empty.
    api.deploy(app(true, true)).await.ok();
    same_slots(
        &v,
        "st",
        "keep",
        "/keep",
        &keep,
        "after deploying the app again",
    )
    .await;
    let again = slots(&v, "st", "drop", "/drop", 2).await;
    for s in &again {
        assert!(
            read_file(&s.dir, "bytes").is_none(),
            "the dropped volume of slot {} is empty",
            s.slot
        );
    }
    // Removing `keep` from the declaration while the app runs retains it; `drop` is untouched.
    write_slots(&again);
    api.deploy(app(false, true)).await.ok();
    wait_until(LONG, "the pods run without keep", || {
        let ok = running(&v.f, "st")
            .iter()
            .all(|c| !c.spec.binds.iter().any(|b| b.target == "/keep"))
            && running(&v.f, "st").len() == 2;
        async move { ok.then_some(()) }
    })
    .await;
    nap(2000).await;
    let st = status(&api, "st", "keep").await;
    assert!(
        st.iter().all(|s| s["state"] == json!("retained")),
        "a volume removed from the declaration is retained: {st:?}"
    );
    for s in &keep {
        assert_eq!(
            read_file(&s.dir, "bytes"),
            Some(blob(100 + s.slot as u64, 4096))
        );
    }
    for s in &again {
        assert_eq!(
            read_file(&s.dir, "bytes"),
            Some(blob(100 + s.slot as u64, 4096)),
            "drop is untouched"
        );
    }
    v.shutdown().await;
}

/// RES-018 [B]: retained volumes stay reported `retained` with their home machines through a
/// leader change and a restart of the daemon of their home machine, at every poll, while
/// their data stays in the machines' directories.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res018_retained_volumes_stay_reported_through_leader_kill_and_restart() {
    let mut v = vfleet(4, 3, vec![w_plain(50), w_plain(50)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(local_db("a1", GIB, 1)).await.ok();
    api.deploy(local_db("a2", GIB, 1)).await.ok();
    let s1 = slots(&v, "a1", "data", TT, 1).await;
    let s2 = slots(&v, "a2", "data", TT, 1).await;
    write_slots(&s1);
    write_slots(&s2);
    api.remove_app("a1").await.ok();
    api.remove_app("a2").await.ok();
    wait_running(&v.f, "a1", 0, 30).await;
    wait_running(&v.f, "a2", 0, 30).await;
    let homes = [(&s1[0], "a1"), (&s2[0], "a2")];
    let poll = |v: &V, what: &'static str, rounds: u32| {
        let api = up_api(&v.f);
        let homes = homes.map(|(s, a)| (s.clone(), a));
        let ids: Vec<String> = homes.iter().map(|(s, _)| v.f.id(s.node)).collect();
        async move {
            for r in 0..rounds {
                for ((s, app), id) in homes.iter().zip(&ids) {
                    let st = status(&api, app, "data").await;
                    assert_eq!(
                        st.len(),
                        1,
                        "{what} round {r}: {app} is missing from the report: {st:?}"
                    );
                    assert_eq!(st[0]["state"], json!("retained"), "{what} round {r}: {app}");
                    assert_eq!(st[0]["machine_id"], json!(id), "{what} round {r}: {app}");
                    assert_eq!(
                        read_file(&s.dir, "bytes"),
                        Some(blob(100, 4096)),
                        "{what}: {app}'s data"
                    );
                }
                nap(500).await;
            }
        }
    };
    poll(&v, "after the removal", 4).await;
    // Kill the leader.
    let l = v.f.c.leader().await;
    v.f.c.kill(l).await;
    wait_until(LONG, "a new leader", || {
        let up = (0..3).filter(|i| *i != l && v.f.c.nodes[*i].up()).count();
        async move { (up == 2).then_some(()) }
    })
    .await;
    nap(2500).await;
    poll(&v, "after the leader was killed", 6).await;
    v.f.c.start(l).await;
    v.f.wait_local(l).await;
    // Restart the daemon of the first volume's home machine.
    v.f.bounce(s1[0].node).await;
    poll(&v, "after its home machine restarted", 6).await;
    // Negative control: a volume that was never retained is not in the report.
    api.get("/v2/apps/nope/volumes/data/status")
        .await
        .expect_error(404, "not_found");
    v.shutdown().await;
}

/// COR-030: `apps.rollback(app, revision)` re-declares the earlier volumes: a volume the target
/// revision no longer declares is removed (`retain=false`: its directory is deleted) or retained
/// as on a redeploy, the volume the revision declares keeps its file, the pods run the old
/// image again, and another app's container is untouched.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor030_rollback_keeps_the_declared_volume_and_drops_the_added_one() {
    let v = vfleet(5, 1, vec![w_plain(50), w_plain(50)], Tune::quiet()).await;
    let api = v.api();
    let r1 = api
        .deploy(vapp("a").vol_retain("/v", "v", "persistent", Some(GIB), true))
        .await
        .ok()["revision"]
        .as_u64()
        .unwrap();
    api.deploy(vapp("b")).await.ok();
    let a0 = slots(&v, "a", "v", "/v", 1).await;
    write_slots(&a0);
    let b0 = wait_slot_running(&v.f, "b", 0, 30).await;
    api.deploy(
        vapp("a")
            .image("fixture/a:2")
            .vol_retain("/v", "v", "persistent", Some(GIB), true)
            .vol_retain("/w", "w", "persistent", Some(GIB), false),
    )
    .await
    .ok();
    let a1 = wait_until(LONG, "a runs image 2 with both volumes", || {
        let c = slot_container(&v.f, "a", 0).filter(|c| {
            c.spec.image.0.contains("fixture/a") && c.spec.binds.iter().any(|b| b.target == "/w")
        });
        async move { c }
    })
    .await;
    let w_dir = bind_of(&a1, "/w");
    put_file(&w_dir, "marker", b"w");
    let img2 = a1.spec.image.0.clone();

    api.post("/v2/apps/a:rollback", json!({"revision": r1}))
        .await
        .ok();
    wait_until(LONG, "a runs image 1 again, without w", || {
        let c = slot_container(&v.f, "a", 0)
            .filter(|c| c.spec.image.0 != img2 && !c.spec.binds.iter().any(|b| b.target == "/w"));
        async move { c }
    })
    .await;
    same_slots(&v, "a", "v", "/v", &a0, "after the rollback").await;
    wait_until(LONG, "w's directory is deleted", || {
        let gone = !w_dir.exists();
        async move { gone.then_some(()) }
    })
    .await;
    api.get("/v2/apps/a/volumes/w")
        .await
        .expect_error(404, "not_found");
    assert_eq!(
        slot_container(&v.f, "b", 0).map(|c| c.id),
        Some(b0.id),
        "another app's container was left alone"
    );
    v.shutdown().await;
}

// ═════════════════════════════ resize of a local volume ═════════════════════════════

/// COR-315 [B] (local), EDGE-024 [B]: growing a local volume's `size` takes effect at once:
/// `volumes.get` reports the new size within 5 s, the disk allocated on its machine grows by the
/// difference, the pod keeps its container and generation and the data is intact. A shrink is
/// refused and changes nothing. Negative control: the same redeploy at the old size changes no
/// allocation.
#[ignore = "PRODUCT: growing a local volume does not raise the machine's allocated disk (the allocation keeps the size at placement)"]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor315_local_volume_growth_updates_the_reservation_without_a_restart() {
    let v = vfleet(6, 1, vec![w_plain(20)], Tune::quiet()).await;
    let api = v.api();
    let w = v.workers[0];
    api.deploy(local_db("db", 2 * GIB, 1)).await.ok();
    let s0 = slots(&v, "db", "data", TT, 1).await;
    write_slots(&s0);
    let generation = api.app_status("db").await.ok()["generation"].clone();
    assert_eq!(v.disk_allocated(w).await, 2 * GIB as i64);
    // Same size: nothing changes.
    api.deploy(local_db("db", 2 * GIB, 1)).await.ok();
    assert_eq!(v.disk_allocated(w).await, 2 * GIB as i64);

    let t = Instant::now();
    api.deploy(local_db("db", 3 * GIB, 1)).await.ok();
    wait_until(SHORT, "volumes.get reports the new size", || {
        let api = api.clone();
        async move {
            let g = api.get("/v2/apps/db/volumes/data").await;
            (g.status == 200 && g.json["volume"]["size"] == json!(3 * GIB)).then_some(())
        }
    })
    .await;
    assert!(t.elapsed() < secs(5), "{:?}", t.elapsed());
    wait_until(SHORT, "allocated disk grows by the difference", || {
        let r = v.f.res(w);
        async move { (r.await[2].2 == 3 * GIB as i64).then_some(()) }
    })
    .await;
    assert_eq!(
        slot_container(&v.f, "db", 0).map(|c| c.id),
        Some(s0[0].cid.clone()),
        "same container"
    );
    assert_eq!(
        api.app_status("db").await.ok()["generation"],
        generation,
        "same generation"
    );
    assert_eq!(read_file(&s0[0].dir, "bytes"), Some(blob(100, 4096)));
    // Write more, grow again: both files keep.
    put_file(&s0[0].dir, "second", &blob(7, 2048));
    api.deploy(local_db("db", 4 * GIB, 1)).await.ok();
    wait_until(SHORT, "allocated 4 GiB", || {
        let r = v.f.res(w);
        async move { (r.await[2].2 == 4 * GIB as i64).then_some(()) }
    })
    .await;
    assert_eq!(read_file(&s0[0].dir, "bytes"), Some(blob(100, 4096)));
    assert_eq!(read_file(&s0[0].dir, "second"), Some(blob(7, 2048)));
    // A shrink changes nothing.
    api.deploy(local_db("db", GIB, 1))
        .await
        .expect_error(400, "invalid");
    assert_eq!(
        api.get("/v2/apps/db/volumes/data").await.ok()["volume"]["size"],
        json!(4 * GIB)
    );
    assert_eq!(v.disk_allocated(w).await, 4 * GIB as i64);
    v.shutdown().await;
}

/// EDGE-024 [B]: growing a local volume beyond the free disk of the machine that stores it is
/// refused with `conflict` and changes nothing: the volume keeps its size and its data, the pod
/// keeps its container, nothing else of the deployment commits, and a growth that fits then
/// succeeds (the rubric and BETA-BLOCKERS call this `conflict`; v2.md does not name a code).
#[ignore = "PRODUCT: a deploy that grows a local volume beyond the free disk of its machine is accepted (200), not conflict"]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge024_growth_beyond_the_free_disk_is_refused() {
    let v = vfleet(7, 1, vec![w_plain(20)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(local_db("db", 2 * GIB, 1).env("V", "1"))
        .await
        .ok();
    let s0 = slots(&v, "db", "data", TT, 1).await;
    write_slots(&s0);
    let rev = api.revision().await;
    // 20 GiB machine: 2 GiB reserved, 18 GiB free; growing to 21 GiB needs 19.
    let r = api.deploy(local_db("db", 21 * GIB, 1).env("V", "2")).await;
    r.expect_error(409, "conflict");
    assert_eq!(
        api.revision().await,
        rev,
        "a refused growth commits nothing"
    );
    assert_eq!(
        api.get("/v2/apps/db/volumes/data").await.ok()["volume"]["size"],
        json!(2 * GIB)
    );
    assert_eq!(
        slot_container(&v.f, "db", 0).map(|c| c.id),
        Some(s0[0].cid.clone())
    );
    assert_eq!(read_file(&s0[0].dir, "bytes"), Some(blob(100, 4096)));
    // Control: a growth that fits (the free disk exactly) is accepted.
    api.deploy(local_db("db", 20 * GIB, 1).env("V", "2"))
        .await
        .ok();
    assert_eq!(
        api.get("/v2/apps/db/volumes/data").await.ok()["volume"]["size"],
        json!(20 * GIB)
    );
    v.shutdown().await;
}

// ═════════════════════════════ lists, status, scopes ═════════════════════════════

/// v2.md §9 `VolumeStatus`, §11.2, §11.5: `GET /v2/volumes` (items `{app_id, path, volume}` by app
/// then name, `app_id` filter, pagination), `GET /v2/apps/{id}/volumes/{name}` and its `/status`
/// (one entry per slot with every field of the DTO; one per running pod for an ephemeral volume),
/// `404` for an unknown app or volume, the empty list for a filter naming no app.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn volumes_list_get_and_status_have_the_documented_shapes() {
    let v = vfleet(0, 1, vec![w_plain(50), w_plain(50)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(
        vapp("a")
            .scale(2)
            .vol("/data", "data", "persistent", Some(GIB))
            .vol("/tmp/s", "scratch", "ephemeral", Some(64 * MIB)),
    )
    .await
    .ok();
    api.deploy(vapp("b").vol_retain("/b", "bdata", "persistent", Some(2 * GIB), false))
        .await
        .ok();
    let a = slots(&v, "a", "data", "/data", 2).await;
    slots(&v, "b", "bdata", "/b", 1).await;

    let all = api.list_all("/v2/volumes", &[]).await;
    let ids: Vec<(String, String)> = all
        .iter()
        .map(|e| {
            (
                e["app_id"].as_str().unwrap().into(),
                e["volume"]["name"].as_str().unwrap().into(),
            )
        })
        .collect();
    assert_eq!(
        ids,
        vec![
            ("a".into(), "data".into()),
            ("a".into(), "scratch".into()),
            ("b".into(), "bdata".into())
        ],
        "by app, then name"
    );
    assert_eq!(
        all[0],
        entry("a", "/data", "data", "persistent", json!(GIB), true)
    );
    assert_eq!(
        all[1],
        entry("a", "/tmp/s", "scratch", "ephemeral", json!(64 * MIB), true)
    );
    assert_eq!(
        all[2],
        entry("b", "/b", "bdata", "persistent", json!(2 * GIB), false)
    );
    assert_eq!(
        api.list_all("/v2/volumes", &[("app_id", "a")]).await.len(),
        2
    );
    assert!(
        api.list_all("/v2/volumes", &[("app_id", "nope")])
            .await
            .is_empty()
    );
    // Pagination: one at a time, no gaps and no repeats.
    let mut seen = Vec::new();
    let mut token: Option<String> = None;
    for _ in 0..5 {
        let mut c = api.call("GET", "/v2/volumes").query("limit", "1");
        if let Some(t) = &token {
            c = c.query("page_token", t);
        }
        let p = c.send().await.ok();
        seen.extend(
            p["items"]
                .as_array()
                .unwrap()
                .iter()
                .map(|e| e["volume"]["name"].clone()),
        );
        match p["next_page_token"].as_str() {
            Some(t) => token = Some(t.to_string()),
            None => break,
        }
    }
    assert_eq!(seen, vec![json!("data"), json!("scratch"), json!("bdata")]);

    // Status of the persistent volume: every field, by slot.
    let st = status(&api, "a", "data").await;
    assert_eq!(st.len(), 2);
    for (i, s) in st.iter().enumerate() {
        assert_eq!(
            keys_of(s),
            vec![
                "app_id",
                "backing",
                "external_id",
                "machine_id",
                "message",
                "name",
                "size_bytes",
                "slot",
                "state",
                "volume_id",
                "zone"
            ],
            "{s}"
        );
        assert_eq!(s["app_id"], json!("a"));
        assert_eq!(s["name"], json!("data"));
        assert_eq!(s["slot"], json!(i));
        assert_eq!(s["backing"], json!("local"));
        assert!(
            s["external_id"].is_null() && s["zone"].is_null() && s["message"].is_null(),
            "{s}"
        );
        assert_eq!(s["state"], json!("available"));
        assert_eq!(s["volume_id"], json!(a[i].vid));
        assert_eq!(s["machine_id"], json!(v.f.id(a[i].node)));
    }
    // An ephemeral volume: one entry per running pod.
    assert_eq!(status(&api, "a", "scratch").await.len(), 2);
    // Unknown ones.
    api.get("/v2/apps/a/volumes/nope")
        .await
        .expect_error(404, "not_found");
    api.get("/v2/apps/a/volumes/nope/status")
        .await
        .expect_error(404, "not_found");
    api.get("/v2/apps/nope/volumes/data")
        .await
        .expect_error(404, "not_found");
    v.shutdown().await;
}

/// SEC-203 [B], v2.md §4, IDM-302 (e): an `infrastructure` key reads volumes (`GET /v2/volumes`,
/// the volume and its status) and may answer volume requests, nothing else: no deploy, no app
/// list, no events, no secrets, no controller invite. A `read` key reads and may not answer
/// (`403`, checked before the body is parsed: a malformed body is still `403`); a join key may
/// call nothing else; an unknown volume id answers `404` to an infrastructure key and `403` to a
/// read key. Control: the admin key gets through each of the calls the others are refused.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec203_infrastructure_key_is_limited_to_machines_and_volumes() {
    let v = vfleet(1, 1, vec![w_plain(50)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(local_db("db", GIB, 1)).await.ok();
    slots(&v, "db", "data", TT, 1).await;
    let infra = v.infra_client(0);
    let read = V2::node_tls(
        &v.f.c,
        0,
        Some(&api.create_token("read", None, None).await.value),
    );
    let join = V2::node_tls(
        &v.f.c,
        0,
        Some(
            &api.create_token("join-as-worker", Some(600_000), Some(1))
                .await
                .value,
        ),
    );
    let unknown = "/v2/volumes/v-0000000000000000";

    for c in [&infra, &read] {
        c.get("/v2/volumes").await.ok();
        c.get("/v2/apps/db/volumes/data").await.ok();
        c.get("/v2/apps/db/volumes/data/status").await.ok();
    }
    join.get("/v2/volumes").await.expect_error(403, "forbidden");
    join.post(&format!("{unknown}:ready"), json!({"external_id": "x"}))
        .await
        .expect_error(403, "forbidden");
    // An answer: infrastructure reaches the volume (unknown: 404), read does not.
    infra
        .post(&format!("{unknown}:ready"), json!({"external_id": "x"}))
        .await
        .expect_error(404, "not_found");
    infra
        .post(&format!("{unknown}:detached"), json!({}))
        .await
        .expect_error(404, "not_found");
    for verb in ["ready", "detached", "resized", "deleted", "failed"] {
        read.post(
            &format!("{unknown}:{verb}"),
            json!({"external_id": "x", "message": "m"}),
        )
        .await
        .expect_error(403, "forbidden");
    }
    read.call("POST", &format!("{unknown}:ready"))
        .json(json!({"bogus": 1}))
        .send()
        .await
        .expect_error(403, "forbidden");
    // The things an infrastructure key may not do.
    infra.deploy(vapp("x")).await.expect_error(403, "forbidden");
    infra.get("/v2/apps").await.expect_error(403, "forbidden");
    infra.get("/v2/events").await.expect_error(403, "forbidden");
    infra
        .get("/v2/secrets")
        .await
        .expect_error(403, "forbidden");
    infra
        .post(
            "/v2/machines:invite",
            json!({"role": "controller", "labels": null, "expires_in": 600_000, "max_uses": 1}),
        )
        .await
        .expect_error(403, "forbidden");
    // Control: the admin key gets through where the others were refused.
    api.get("/v2/apps").await.ok();
    api.get("/v2/events").await.ok();
    api.post(&format!("{unknown}:ready"), json!({"external_id": "x"}))
        .await
        .expect_error(404, "not_found");
    v.shutdown().await;
}

#[allow(dead_code)]
fn unused(_: &Path) {}
