//! COR-217 (a run is pinned to its cron revision and image digest), retested after the fix that
//! stores the pinned spec with each run (`run.spec`, `jobs::run_job`): plan `cluster/crons.md`
//! ("Each run is pinned to the cron revision and image digest"), v2.md §7.3, §9 `CronRun`,
//! §11.10, §15. Every test goes through the public `/v2` API of in-process clusters with the
//! fake Docker; what an attempt ran is read from the runtime's create log (`FakeContainer`).
//!
//! # The matrix
//!
//! A cron has two versions (see [`declared`]) that differ in every field a redeploy can change:
//! the command and its arguments, a plain variable, which secret a variable names, the tag's
//! digest (moved and re-resolved with `refresh_images`), cpu, memory, timeout, retries and
//! labels. A run is created under version 1, the cron is redeployed as version 2 while the run
//! is under way, and the later attempt is read:
//!
//! | how the later attempt came about | test |
//! |---|---|
//! | the failed attempt was retried (also: trigger-created, 6 s attempt under a 2 s redeploy) | `retried_attempt_*` |
//! | its start waited for room | `start_that_waited_for_room_*` |
//! | it was placed again after its machine was drained (COR-019 preemption) | `attempt_placed_again_after_a_drain_*` |
//! | after its machine was killed and removed | `attempt_placed_again_after_its_machine_was_killed_*` |
//! | after a leader change in the middle of the run | `attempt_after_a_leader_change_*` |
//! | created by the schedule (and the next occurrence takes version 2) | `scheduled_run_*` |
//!
//! Every test also reads `CronRun` through `GET /v2/runs/{id}` and `GET /v2/runs?cron_id=` every
//! 150 ms (a [`RevWatch`]) and requires the creation revision in every answer. The negative
//! control of a group is the same comparison against the cron's current declaration: it must
//! differ in every field ([`Seen::differs_from`]), so the comparison could have failed.
//!
//! # What is not pinned
//!
//! - Secret *values* (the plan: "Secret versions are not part of a revision"): each attempt takes
//!   the value current when it is placed; which secret a variable names is the revision's.
//! - Labels (plan `cluster/usage.md`: "Each usage row stores a copy of the labels that applied
//!   while it accumulated. Changing a label starts a new row"): a relabel applies to the rest of
//!   a run in progress. `labels_*` records that, through the usage rows.
//! - `NCA_API_KEY`: only handler attempts get one (v2.md §15); DECISIONS 48 also names cron
//!   attempts. `each_cron_attempt_gets_its_own_api_key` asserts the decision.
//!
//! Helpers: `support/v2_crons.rs` (test ids 84-89: at most six clusters run at a time).

#[path = "support/v2_crons.rs"]
mod crons;
mod support;

use crons::*;
use nabedra_container_apps::types::MachineId;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;
use support::fakes::{FakeContainer, FakeWorld};
use support::v2::*;
use support::wait_until;

fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
}

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

fn rev(d: &Value) -> u64 {
    d["revision"]
        .as_u64()
        .unwrap_or_else(|| panic!("no numeric revision in {d}"))
}

const DA: u8 = 0xa1;
const DB: u8 = 0xb2;

/// A digest of 64 identical byte pairs.
fn digest(n: u8) -> String {
    format!("sha256:{}", format!("{n:02x}").repeat(32))
}

// ───────────────────────────── the two versions of a cron ─────────────────────────────

/// What a run's container was created with, the fields a redeploy can change.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Seen {
    digest: String,
    command: Vec<String>,
    x: Option<String>,
    y: Option<String>,
    secret_a: Option<String>,
    secret_b: Option<String>,
    cpu_cap: u64,
    cpu_reserved: u64,
    memory_reserved: u64,
}

impl Seen {
    /// The names of the fields in which `self` and `other` differ.
    fn differs_from(&self, other: &Seen) -> Vec<&'static str> {
        let mut v = Vec::new();
        if self.digest != other.digest {
            v.push("digest");
        }
        if self.command != other.command {
            v.push("command");
        }
        if self.x != other.x {
            v.push("env X");
        }
        if self.y != other.y {
            v.push("env Y");
        }
        if self.secret_a != other.secret_a {
            v.push("secret SECRET_A");
        }
        if self.secret_b != other.secret_b {
            v.push("secret SECRET_B");
        }
        if self.cpu_cap != other.cpu_cap {
            v.push("cpu cap");
        }
        if self.cpu_reserved != other.cpu_reserved {
            v.push("cpu reserved");
        }
        if self.memory_reserved != other.memory_reserved {
            v.push("memory reserved");
        }
        v
    }
}

fn seen(c: &FakeContainer) -> Seen {
    Seen {
        digest: c
            .spec
            .image
            .0
            .split_once('@')
            .map(|(_, d)| d.to_string())
            .unwrap_or_else(|| format!("no digest in {}", c.spec.image.0)),
        command: c
            .spec
            .command
            .iter()
            .chain(c.spec.args.iter())
            .cloned()
            .collect(),
        x: c.spec.env.get("X").cloned(),
        y: c.spec.env.get("Y").cloned(),
        secret_a: c.spec.env.get("SECRET_A").cloned(),
        secret_b: c.spec.env.get("SECRET_B").cloned(),
        cpu_cap: c.spec.cpu_milli,
        cpu_reserved: c.spec.cpu_reserved_milli,
        memory_reserved: c.spec.memory_reserved_bytes,
    }
}

/// What version `v` of a cron makes its container look like when `sec-a` holds `a` (version 1's
/// `SECRET_A`) or `sec-b` holds `a` (version 2's `SECRET_A`); `SECRET_B` is `sec-c`'s `c-1`.
fn want(v: u8, secret_a: &str) -> Seen {
    if v == 1 {
        Seen {
            digest: digest(DA),
            command: vec!["c1".into(), "arg-one".into()],
            x: Some("1".into()),
            y: None,
            secret_a: Some(secret_a.into()),
            secret_b: None,
            cpu_cap: 50,
            cpu_reserved: 50,
            memory_reserved: 16 * MIB,
        }
    } else {
        Seen {
            digest: digest(DB),
            command: vec!["c2".into(), "arg-two".into(), "extra".into()],
            x: Some("2".into()),
            y: Some("2".into()),
            secret_a: Some(secret_a.into()),
            secret_b: Some("c-1".into()),
            cpu_cap: 200,
            cpu_reserved: 200,
            memory_reserved: 32 * MIB,
        }
    }
}

/// Version `v` of cron `id`: every field a redeploy can change differs between 1 and 2.
fn declared(id: &str, v: u8, retries: u32, timeout: Option<u64>) -> CronJson {
    let c = cron_json(id).retries(retries);
    let c = match timeout {
        Some(t) => c.timeout_ms(t),
        None => c,
    };
    if v == 1 {
        c.command(&["c1", "arg-one"])
            .env("X", "1")
            .env_secret("SECRET_A", "sec-a")
            .cpu(0.05)
            .memory(16 * MIB)
            .label("team", "one")
    } else {
        c.command(&["c2", "arg-two", "extra"])
            .env("X", "2")
            .env("Y", "2")
            .env_secret("SECRET_A", "sec-b")
            .env_secret("SECRET_B", "sec-c")
            .cpu(0.2)
            .memory(32 * MIB)
            .label("team", "two")
    }
}

/// Every field of [`Seen`] that version 1 and version 2 differ in (all of them).
fn all_fields() -> Vec<&'static str> {
    want(1, "x").differs_from(&Seen {
        secret_a: Some("y".into()),
        ..want(2, "y")
    })
}

async fn put_secrets(api: &V2) {
    for (name, value) in [("sec-a", "a-1"), ("sec-b", "b-1"), ("sec-c", "c-1")] {
        api.secret_put(name, value).await.ok();
    }
}

fn tag_of(id: &str) -> String {
    format!("docker.io/{}", image_of(id))
}

/// The tag of cron `id` resolves to digest `n`.
fn point_tag(w: &FakeWorld, id: &str, n: u8) {
    w.set_tag(&tag_of(id), &digest(n));
}

/// Redeploys `d` after moving the tag to digest B, with `refresh_images`; returns the revision.
async fn redeploy(api: &V2, w: &FakeWorld, id: &str, d: CronJson) -> u64 {
    point_tag(w, id, DB);
    let r = api.cron_refresh(d).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    let up = r.json;
    assert!(
        up["changes"][0]["diff"]
            .to_string()
            .contains("resolved_images"),
        "the refresh took digest B: {up}"
    );
    rev(&up)
}

async fn trigger_id(api: &V2, id: &str) -> (String, u64) {
    let r = api.trigger_ok(id).await;
    (
        r["id"].as_str().expect("run id").to_string(),
        r["revision"].as_u64().expect("revision"),
    )
}

/// The `n`-th (1-based) attempt's container of `run`, once it exists.
async fn attempt_container(w: &FakeWorld, run: &str, n: usize) -> FakeContainer {
    wait_containers(w, run, n, 40).await;
    run_containers(w, run)
        .into_iter()
        .find(|c| attempt_of(c) as usize == n)
        .unwrap_or_else(|| panic!("no container of attempt {n} of {run}"))
}

/// Checks that the container of attempt `n` of `run` is what `want` says, and that it is not
/// what `current` says (the negative control: the comparison could fail).
async fn check_attempt(
    w: &FakeWorld,
    run: &str,
    n: usize,
    want: &Seen,
    current: &Seen,
    label: &str,
    bad: &mut Vec<String>,
) -> FakeContainer {
    let c = attempt_container(w, run, n).await;
    let got = seen(&c);
    let off = got.differs_from(want);
    if !off.is_empty() {
        bad.push(format!(
            "{label}: attempt {n} differs from the creation revision in {off:?}: {got:?}"
        ));
    }
    // Negative control: the same comparison against the current declaration fails in every
    // field (so a run that followed the cron would have been caught by `want` above).
    let off_current = got.differs_from(current);
    if off.is_empty() && off_current.len() != all_fields().len() {
        bad.push(format!(
            "{label}: negative control: attempt {n} equals the current declaration in {:?}",
            all_fields()
                .into_iter()
                .filter(|f| !off_current.contains(f))
                .collect::<Vec<_>>()
        ));
    }
    c
}

// ───────────────────────────── CronRun watch ─────────────────────────────

/// What a [`RevWatch`] saw.
#[derive(Clone, Debug, Default)]
struct RevSeen {
    get: BTreeSet<u64>,
    list: BTreeSet<u64>,
    samples: u64,
    attempts: BTreeSet<u64>,
}

/// Reads one run through `GET /v2/runs/{id}` and the list of its cron every 150 ms.
struct RevWatch {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<RevSeen>,
}

impl RevWatch {
    fn start(api: V2, run: &str, cron: &str) -> RevWatch {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let run = run.to_string();
        let cron = cron.to_string();
        let task = tokio::spawn(async move {
            let mut out = RevSeen::default();
            while !flag.load(Ordering::Relaxed) {
                let g = api.run_get(&run).await;
                if g.status == 200 {
                    if let Some(r) = g.json["revision"].as_u64() {
                        out.get.insert(r);
                    }
                    if let Some(a) = g.json["attempt"].as_u64() {
                        out.attempts.insert(a);
                    }
                    out.samples += 1;
                }
                let l = api
                    .get(&format!("/v2/runs?cron_id={}&limit=200", enc(&cron)))
                    .await;
                if l.status == 200 {
                    for item in l.items() {
                        if item["id"].as_str() == Some(run.as_str()) {
                            if let Some(r) = item["revision"].as_u64() {
                                out.list.insert(r);
                            }
                        }
                    }
                }
                tokio::time::sleep(ms(150)).await;
            }
            out
        });
        RevWatch { stop, task }
    }

    /// Stops and asserts that every answer of `get` and of `list` carried `revision`.
    async fn finish(self, revision: u64, label: &str) -> RevSeen {
        self.stop.store(true, Ordering::Relaxed);
        let seen = self.task.await.expect("watch task");
        let want: BTreeSet<u64> = [revision].into_iter().collect();
        assert!(seen.samples >= 3, "{label}: only {} samples", seen.samples);
        assert_eq!(
            seen.get, want,
            "{label}: revisions in `runs.get` (creation revision {revision})"
        );
        assert_eq!(
            seen.list, want,
            "{label}: revisions in `runs.list` (creation revision {revision})"
        );
        seen
    }
}

#[track_caller]
fn assert_clean(bad: Vec<String>, what: &str) {
    assert!(bad.is_empty(), "{what}: {bad:#?}");
}

// ═════════════════════════════════ retried attempt ═════════════════════════════════

/// COR-217, the failed attempt retried (a run created by `trigger`). Version 1 has `retries=2`
/// and a 30 s timeout; after attempt 1 the cron is redeployed as version 2 (`retries=0`, timeout
/// 2 s, another command, arguments, env, secret names, cpu, memory and digest, with
/// `refresh_images`) and `sec-a` is rotated. Attempts 2 and 3 run version 1's command and
/// arguments, `X=1`, `SECRET_A` as `sec-a`'s value now (`a-2`: the value current when each
/// attempt is placed), no `Y` and no `SECRET_B`, digest A, 0.05 cores and 16 MiB; there are
/// exactly three attempts (the redeployed `retries=0` does not end the run); attempt 3 runs 6 s
/// and succeeds (the redeployed 2 s timeout does not cut it); `runs.get` and `runs.list` show
/// version 1's revision in every answer. A run triggered after the redeploy has version 2's
/// values and revision. Negative control: attempt 2 is compared with version 2 too and differs in
/// every field.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn retried_attempt_keeps_every_field_of_the_creation_revision() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    point_tag(&w, "rp", DA);
    let rev1 = rev(&api.cron_deploy(declared("rp", 1, 2, Some(30_000))).await);
    let (run, run_rev) = trigger_id(&api, "rp").await;
    assert_eq!(run_rev, rev1);
    let watch = RevWatch::start(api.clone(), &run, "rp");
    wait_containers(&w, &run, 1, 30).await;

    let rev2 = redeploy(&api, &w, "rp", declared("rp", 2, 0, Some(2_000))).await;
    assert!(rev2 > rev1);
    api.secret_rotate("sec-a", "a-2").await.ok();
    end_attempt(&w, &run, 1, 1).await;

    let mut bad = Vec::new();
    check_attempt(
        &w,
        &run,
        2,
        &want(1, "a-2"),
        &want(2, "b-1"),
        "retry 1",
        &mut bad,
    )
    .await;
    end_attempt(&w, &run, 2, 1).await;
    check_attempt(
        &w,
        &run,
        3,
        &want(1, "a-2"),
        &want(2, "b-1"),
        "retry 2",
        &mut bad,
    )
    .await;
    // The redeployed 2 s timeout would have cut this attempt at 2 s.
    tokio::time::sleep(secs(6)).await;
    assert_eq!(
        api.run_state(&run).await,
        "running",
        "attempt 3 is cut at the redeployed 2 s timeout"
    );
    end_attempt(&w, &run, 3, 0).await;
    let done = api.wait_terminal(&run, 30).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(done["attempt"], json!(3), "{done}");
    assert_eq!(done["revision"], json!(rev1), "{done}");
    let cs = run_containers(&w, &run);
    assert_eq!(
        cs.len(),
        3,
        "three attempts, not one (the redeployed retries=0)"
    );
    let first = seen(&cs[0]);
    if first != want(1, "a-1") {
        bad.push(format!("attempt 1 {first:?}"));
    }
    assert_clean(
        bad,
        "attempts of the run left the revision they were created with",
    );
    watch.finish(rev1, "retried run").await;

    // A run created after the redeploy takes version 2 (the redeploy was in force).
    let (run2, run2_rev) = trigger_id(&api, "rp").await;
    assert_eq!(run2_rev, rev2);
    end_attempt(&w, &run2, 1, 0).await;
    let done2 = api.wait_terminal(&run2, 30).await;
    assert_eq!(done2["state"], "succeeded", "{done2}");
    assert_eq!(done2["revision"], json!(rev2), "{done2}");
    assert_eq!(
        seen(&run_containers(&w, &run2)[0]),
        want(2, "b-1"),
        "a run created after the redeploy runs version 2"
    );
    assert_eq!(run_containers(&w, &run2).len(), 1, "retries=0 of version 2");
    f.shutdown().await;
}

// ═════════════════════════════════ start that waited for room ═════════════════════════════════

/// COR-217, an attempt whose start waited for room. Version 1 asks for 4 cores, the only machine
/// has 1; the run stays `pending`. The cron is redeployed as version 2 (0.2 cores: it would fit
/// at once, and `retries=0`) and still nothing starts: the run waits for the 4 cores it was
/// created with. When an 8-core machine joins, attempt 1 starts with version 1's values (4 cores
/// reserved, command, env, digest A), fails, and attempt 2 (retries 1 of version 1; version 2 has
/// none) runs them again. `runs.get` and `runs.list` show version 1's revision throughout. A run
/// created after the redeploy needs 0.2 cores and starts with version 2's values. Negative
/// control: the redeployed cron would have fit on the 1-core machine (the later run starts there
/// or on the new one with 200 millicores).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn start_that_waited_for_room_keeps_every_field_of_the_creation_revision() {
    let mut f = Fleet::exact(vec![Spec::exact(1.0, 2048, 50)], 1).await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    point_tag(&w, "rm", DA);
    let rev1 = rev(&api.cron_deploy(declared("rm", 1, 1, None).cpu(4.0)).await);
    let (run, run_rev) = trigger_id(&api, "rm").await;
    assert_eq!(run_rev, rev1);
    let watch = RevWatch::start(api.clone(), &run, "rm");
    tokio::time::sleep(secs(3)).await;
    assert_eq!(api.run_state(&run).await, "pending", "no room for 4 cores");
    assert!(run_containers(&w, &run).is_empty());

    let rev2 = redeploy(&api, &w, "rm", declared("rm", 2, 0, None)).await;
    assert!(rev2 > rev1);
    tokio::time::sleep(secs(5)).await;
    assert_eq!(
        api.run_state(&run).await,
        "pending",
        "version 2 (0.2 cores) fits the machine; the run waits for the 4 cores it was created with"
    );
    assert!(
        run_containers(&w, &run).is_empty(),
        "an attempt started on the redeployed cron's size"
    );

    f.add_worker(Spec::exact(8.0, 8192, 50)).await;
    api.wait_run(&run, "running", 60).await;
    let v1_big = Seen {
        cpu_cap: 4000,
        cpu_reserved: 4000,
        ..want(1, "a-1")
    };
    let mut bad = Vec::new();
    let c1 = check_attempt(
        &w,
        &run,
        1,
        &v1_big,
        &want(2, "b-1"),
        "start after waiting",
        &mut bad,
    )
    .await;
    assert_eq!(c1.machine, 1, "only the 8-core machine has room");
    end_attempt(&w, &run, 1, 1).await;
    let c2 = check_attempt(
        &w,
        &run,
        2,
        &v1_big,
        &want(2, "b-1"),
        "retry after waiting",
        &mut bad,
    )
    .await;
    assert_eq!(c2.machine, 1);
    end_attempt(&w, &run, 2, 0).await;
    let done = api.wait_terminal(&run, 30).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(done["attempt"], json!(2), "{done}");
    assert_eq!(done["revision"], json!(rev1));
    assert_clean(bad, "the delayed run left the revision it was created with");
    watch.finish(rev1, "run that waited for room").await;

    let (run2, run2_rev) = trigger_id(&api, "rm").await;
    assert_eq!(run2_rev, rev2);
    end_attempt(&w, &run2, 1, 0).await;
    api.wait_terminal(&run2, 30).await;
    assert_eq!(seen(&run_containers(&w, &run2)[0]), want(2, "b-1"));
    f.shutdown().await;
}

// ═════════════════════════════════ drained machine ═════════════════════════════════

/// A 3-controller cluster with one roomy worker (node 3) that takes the run.
async fn roomy() -> Fleet {
    Fleet::exact(
        vec![
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(8.0, 8192, 50),
        ],
        3,
    )
    .await
}

/// COR-217, an attempt placed again after its machine was drained. Version 1 has `retries=0`;
/// the run is under way on the worker, the worker is drained, the cron is redeployed as version
/// 2 (`retries=2`, every other field changed), and the leader's drain decision 11 minutes after
/// the drain began (a simulated clock, as `drain_keeps_new_runs_away_and_preempts...`) stops the
/// attempt. The next attempt (not counted against `retries`) starts on another machine with
/// version 1's values; `runs.get` and `runs.list` show version 1's revision; the run succeeds at
/// attempt 2. Negative control: version 2 differs in every field.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn attempt_placed_again_after_a_drain_keeps_every_field_of_the_creation_revision() {
    let f = roomy().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    point_tag(&w, "dp", DA);
    let rev1 = rev(&api.cron_deploy(declared("dp", 1, 0, None)).await);
    let (run, run_rev) = trigger_id(&api, "dp").await;
    assert_eq!(run_rev, rev1);
    let watch = RevWatch::start(api.clone(), &run, "dp");
    api.wait_run(&run, "running", 30).await;
    assert_eq!(run_containers(&w, &run)[0].machine, 3, "the roomy worker");
    let wid = f.id(3);
    let d = api
        .post(
            &format!("/v2/machines/{wid}:drain"),
            json!({"timeout": null}),
        )
        .await;
    assert_eq!(d.status, 202, "{}", d.summary());
    let rev2 = redeploy(&api, &w, "dp", declared("dp", 2, 2, None)).await;
    assert!(rev2 > rev1);

    let leader = f.leader().await;
    let cluster = f.c.nodes[leader].cluster();
    let snap = cluster.group_state().unwrap().snapshot().unwrap();
    let id: MachineId = f.c.nodes[3].id();
    let since = [(id, now() - 11 * MINUTE)].into_iter().collect();
    let cmds = nabedra_container_apps::jobs::drain_pass(&snap, now(), &since, &BTreeSet::new());
    assert!(!cmds.is_empty(), "the drain pass stops the attempt");
    let raft = cluster.raft.as_ref().unwrap();
    for c in cmds {
        raft.propose(c, None).await.unwrap().unwrap();
    }
    wait_until(secs(40), "attempt 2 starts elsewhere", || async {
        let r = api.run_get(&run).await.json;
        (r["attempt"] == json!(2) && r["state"] == json!("running")).then_some(())
    })
    .await;
    let mut bad = Vec::new();
    let c2 = check_attempt(
        &w,
        &run,
        2,
        &want(1, "a-1"),
        &want(2, "b-1"),
        "attempt after the drain",
        &mut bad,
    )
    .await;
    assert_ne!(c2.machine, 3, "another machine than the drained one");
    end_attempt(&w, &run, 2, 0).await;
    let done = api.wait_terminal(&run, 30).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(done["attempt"], json!(2), "{done}");
    assert_eq!(done["revision"], json!(rev1), "{done}");
    assert_eq!(run_containers(&w, &run).len(), 2);
    assert_clean(
        bad,
        "the preempted run left the revision it was created with",
    );
    watch.finish(rev1, "run on a drained machine").await;
    f.shutdown().await;
}

// ═════════════════════════════════ killed machine ═════════════════════════════════

/// COR-217, an attempt placed again after its machine was killed. Version 1 has `retries=1`, the
/// run is under way on the worker, the cron is redeployed as version 2 (`retries=0`), the
/// worker's daemon is stopped and its containers die (power off), the leader commits the machine
/// `unreachable`, the machine is force-removed, and attempt 2 starts on another machine with
/// version 1's values (version 2's `retries=0` would have failed the run instead). `runs.get`
/// and `runs.list` show version 1's revision throughout, also while the attempt is `unknown`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn attempt_placed_again_after_its_machine_was_killed_keeps_every_field_of_the_creation_revision()
 {
    let mut f = roomy().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    point_tag(&w, "kp", DA);
    let rev1 = rev(&api.cron_deploy(declared("kp", 1, 1, None)).await);
    let (run, run_rev) = trigger_id(&api, "kp").await;
    assert_eq!(run_rev, rev1);
    let watch = RevWatch::start(api.clone(), &run, "kp");
    api.wait_run(&run, "running", 30).await;
    assert_eq!(run_containers(&w, &run)[0].machine, 3, "the roomy worker");
    let wid = f.id(3);
    let rev2 = redeploy(&api, &w, "kp", declared("kp", 2, 0, None)).await;
    assert!(rev2 > rev1);

    f.c.kill(3).await;
    w.power_off(3);
    wait_until(
        secs(60),
        "the killed worker is reported unreachable",
        || async {
            let m = api.get(&format!("/v2/machines/{wid}")).await.json;
            (m["status"] == json!("unreachable")).then_some(())
        },
    )
    .await;
    assert_eq!(
        api.run_state(&run).await,
        "running",
        "the attempt of an unreachable machine is not retried (FT-029)"
    );
    api.delete(&format!("/v2/machines/{wid}?force=true"))
        .await
        .ok();
    wait_until(secs(60), "attempt 2 starts on another machine", || async {
        let r = api.run_get(&run).await.json;
        (r["attempt"] == json!(2) && r["state"] == json!("running")).then_some(())
    })
    .await;
    let mut bad = Vec::new();
    let c2 = check_attempt(
        &w,
        &run,
        2,
        &want(1, "a-1"),
        &want(2, "b-1"),
        "attempt after the kill",
        &mut bad,
    )
    .await;
    assert_ne!(c2.machine, 3);
    end_attempt(&w, &run, 2, 0).await;
    let done = api.wait_terminal(&run, 30).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(done["attempt"], json!(2), "{done}");
    assert_eq!(done["revision"], json!(rev1), "{done}");
    assert_clean(bad, "the run of a killed machine left its revision");
    watch.finish(rev1, "run on a killed machine").await;
    f.shutdown().await;
}

// ═════════════════════════════════ leader change ═════════════════════════════════

/// COR-217, a later attempt after a leader change in the middle of the run. Three controllers
/// and a worker; version 1 has `retries=1`; the run is under way on the worker; the leader's
/// daemon is stopped; through a surviving controller the cron is redeployed as version 2
/// (`retries=0`); attempt 1 fails and the new leader places attempt 2 with version 1's values.
/// `runs.get` and `runs.list` (read through a surviving controller) show version 1's revision
/// throughout.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn attempt_after_a_leader_change_keeps_every_field_of_the_creation_revision() {
    let mut f = roomy().await;
    let w = f.world();
    let old = f.leader().await;
    let keep = (0..3).find(|i| *i != old).expect("another controller");
    let api = f.v2(keep);
    put_secrets(&api).await;
    point_tag(&w, "lp", DA);
    let rev1 = rev(&api.cron_deploy(declared("lp", 1, 1, None)).await);
    let (run, run_rev) = trigger_id(&api, "lp").await;
    assert_eq!(run_rev, rev1);
    let watch = RevWatch::start(api.clone(), &run, "lp");
    api.wait_run(&run, "running", 30).await;
    assert_eq!(run_containers(&w, &run)[0].machine, 3, "the roomy worker");

    f.c.kill(old).await;
    let new = f.leader().await;
    assert_ne!(new, old, "a different controller leads now");
    // The write may meet the election: retry until it is committed.
    point_tag(&w, "lp", DB);
    let rev2 = wait_until(
        secs(60),
        "the redeploy is committed after the leader change",
        || {
            let api = api.clone();
            async move {
                let r = api.cron_refresh(declared("lp", 2, 0, None)).await;
                (r.status == 200).then(|| rev(&r.json))
            }
        },
    )
    .await;
    assert!(rev2 > rev1);
    end_attempt(&w, &run, 1, 1).await;
    wait_until(
        secs(60),
        "attempt 2 is placed by the new leader",
        || async {
            let r = api.run_get(&run).await.json;
            (r["attempt"] == json!(2) && r["state"] == json!("running")).then_some(())
        },
    )
    .await;
    let mut bad = Vec::new();
    check_attempt(
        &w,
        &run,
        2,
        &want(1, "a-1"),
        &want(2, "b-1"),
        "attempt after the leader change",
        &mut bad,
    )
    .await;
    end_attempt(&w, &run, 2, 0).await;
    let done = api.wait_terminal(&run, 30).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(done["attempt"], json!(2), "{done}");
    assert_eq!(done["revision"], json!(rev1), "{done}");
    assert_clean(bad, "the run across a leader change left its revision");
    watch.finish(rev1, "run across a leader change").await;
    f.shutdown().await;
}

// ═════════════════════════════════ scheduled run ═════════════════════════════════

/// COR-217, a run created by the schedule. An every-minute interval cron (on the epoch grid)
/// has version 1 with `retries=1`; every attempt fails 5 s after it starts. Right after the run
/// of the first occurrence appears the cron is redeployed as version 2 (`retries=0`, every field
/// changed). The scheduled run makes two attempts with version 1's values and reports version
/// 1's revision throughout; the run of the next occurrence has version 2's revision, one attempt,
/// and version 2's values. Takes about two minutes (two minute boundaries).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scheduled_run_keeps_every_field_of_the_creation_revision_and_the_next_takes_the_new_one() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    point_tag(&w, "sc", DA);
    exit_when(&w, "sc", 1, secs(5));
    let rev1 = rev(&api
        .cron_deploy(declared("sc", 1, 1, None).schedule("1m"))
        .await);
    let first = wait_until(
        secs(130),
        "the run of the first occurrence exists",
        || async { api.runs_of("sc").await.into_iter().next() },
    )
    .await;
    let run = first["id"].as_str().unwrap().to_string();
    assert_eq!(first["revision"], json!(rev1), "{first}");
    let watch = RevWatch::start(api.clone(), &run, "sc");
    let rev2 = redeploy(&api, &w, "sc", declared("sc", 2, 0, None).schedule("1m")).await;
    assert!(rev2 > rev1);
    let done = api.wait_terminal(&run, 60).await;
    assert_eq!(done["state"], "failed", "{done}");
    assert_eq!(
        done["attempt"],
        json!(2),
        "retries=1 of the creation revision: {done}"
    );
    assert_eq!(done["revision"], json!(rev1), "{done}");
    let mut bad = Vec::new();
    let cs = run_containers(&w, &run);
    assert_eq!(cs.len(), 2, "two attempts");
    for (i, c) in cs.iter().enumerate() {
        let got = seen(c);
        let off = got.differs_from(&want(1, "a-1"));
        if !off.is_empty() {
            bad.push(format!("attempt {} differs in {off:?}: {got:?}", i + 1));
        }
        if got.differs_from(&want(2, "b-1")).len() != all_fields().len() {
            bad.push(format!("negative control, attempt {}: {got:?}", i + 1));
        }
    }
    assert_clean(
        bad,
        "the scheduled run left the revision it was created with",
    );
    watch.finish(rev1, "scheduled run").await;

    // The next occurrence is created under version 2.
    let second = wait_until(
        secs(130),
        "the run of the next occurrence exists",
        || async {
            api.runs_of("sc")
                .await
                .into_iter()
                .find(|r| r["id"].as_str() != Some(run.as_str()))
        },
    )
    .await;
    let run2 = second["id"].as_str().unwrap().to_string();
    assert_eq!(second["revision"], json!(rev2), "{second}");
    let done2 = api.wait_terminal(&run2, 60).await;
    assert_eq!(done2["state"], "failed", "{done2}");
    assert_eq!(
        done2["attempt"],
        json!(1),
        "retries=0 of version 2: {done2}"
    );
    let cs2 = run_containers(&w, &run2);
    assert_eq!(cs2.len(), 1);
    assert_eq!(seen(&cs2[0]), want(2, "b-1"));
    f.shutdown().await;
}

// ═════════════════════════════════ both at once ═════════════════════════════════

/// COR-217, a run created after the redeploy while the older run is still under way. Both
/// retry: run 1 (version 1) and run 2 (created after the redeploy, version 2) are `running` at
/// once, each with its own revision in `runs.get` and in the one list that holds both; run 1's
/// attempt 2 starts with version 1's values while run 2's attempt 1 still runs, and run 2's
/// attempt 2 starts with version 2's. Negative control: each attempt is compared with the other
/// version and differs in every field.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_run_created_after_the_redeploy_and_the_older_run_run_side_by_side_with_their_own_values()
{
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    point_tag(&w, "sb", DA);
    let rev1 = rev(&api.cron_deploy(declared("sb", 1, 1, None)).await);
    let (run1, r1) = trigger_id(&api, "sb").await;
    assert_eq!(r1, rev1);
    let watch1 = RevWatch::start(api.clone(), &run1, "sb");
    wait_containers(&w, &run1, 1, 30).await;
    let rev2 = redeploy(&api, &w, "sb", declared("sb", 2, 1, None)).await;
    assert!(rev2 > rev1);
    let (run2, r2) = trigger_id(&api, "sb").await;
    assert_eq!(r2, rev2);
    let watch2 = RevWatch::start(api.clone(), &run2, "sb");
    api.wait_run(&run1, "running", 30).await;
    api.wait_run(&run2, "running", 30).await;

    let mut bad = Vec::new();
    check_attempt(
        &w,
        &run1,
        1,
        &want(1, "a-1"),
        &want(2, "b-1"),
        "run 1 attempt 1",
        &mut bad,
    )
    .await;
    check_attempt(
        &w,
        &run2,
        1,
        &want(2, "b-1"),
        &want(1, "a-1"),
        "run 2 attempt 1",
        &mut bad,
    )
    .await;
    // Run 1 retries while run 2 is still on its first attempt.
    end_attempt(&w, &run1, 1, 1).await;
    check_attempt(
        &w,
        &run1,
        2,
        &want(1, "a-1"),
        &want(2, "b-1"),
        "run 1 attempt 2",
        &mut bad,
    )
    .await;
    assert_eq!(api.run_state(&run2).await, "running");
    assert_eq!(run_containers(&w, &run2).len(), 1, "run 2 is on attempt 1");
    end_attempt(&w, &run2, 1, 1).await;
    check_attempt(
        &w,
        &run2,
        2,
        &want(2, "b-1"),
        &want(1, "a-1"),
        "run 2 attempt 2",
        &mut bad,
    )
    .await;
    assert_eq!(
        api.run_get(&run1).await.json["revision"],
        json!(rev1),
        "run 1 is still version 1's while run 2 retries"
    );
    end_attempt(&w, &run1, 2, 0).await;
    end_attempt(&w, &run2, 2, 0).await;
    for (run, r) in [(&run1, rev1), (&run2, rev2)] {
        let done = api.wait_terminal(run, 30).await;
        assert_eq!(done["state"], "succeeded", "{done}");
        assert_eq!(done["attempt"], json!(2), "{done}");
        assert_eq!(done["revision"], json!(r), "{done}");
    }
    assert_clean(bad, "the two runs did not keep their own values");
    watch1.finish(rev1, "older run").await;
    watch2.finish(rev2, "newer run").await;
    f.shutdown().await;
}

// ═════════════════════════════════ pause, resume, removal ═════════════════════════════════

/// COR-217 with `pause`, `resume` and `remove` while a run is under way (v2.md §11.10: pause
/// holds scheduled occurrences only, runs already `pending` or `running` go on; `DELETE` is
/// `409` while a run is `pending` or `running`; plan: "`crons.remove` refuses active runs").
/// Version 1 (`retries=1`, an expression that never fires during the test) has a run under way;
/// the cron is paused and redeployed as version 2; removing it is `409 conflict` naming the run
/// and changes nothing; attempt 1 fails and attempt 2 still starts, with version 1's values
/// (pause does not hold a run); `resume` and a second removal attempt change neither the run nor
/// its revision; once the run succeeded the removal commits. Negative control: the same removal
/// succeeds when no run is active; the run's revision is version 1's in every answer.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pause_resume_and_removal_while_a_run_is_under_way_leave_the_run_on_its_revision() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    point_tag(&w, "pr", DA);
    let never_soon = "0 0 1 1 *";
    let rev1 = rev(&api
        .cron_deploy(declared("pr", 1, 1, None).schedule(never_soon))
        .await);
    let (run, run_rev) = trigger_id(&api, "pr").await;
    assert_eq!(run_rev, rev1);
    let watch = RevWatch::start(api.clone(), &run, "pr");
    wait_containers(&w, &run, 1, 30).await;

    assert_eq!(api.cron_action("pr", "pause").await.status, 200);
    let rev2 = redeploy(
        &api,
        &w,
        "pr",
        declared("pr", 2, 0, None).schedule(never_soon),
    )
    .await;
    assert!(rev2 > rev1);
    let before = api.revision().await;
    let e = api.cron_delete("pr").await.expect_error(409, "conflict");
    assert!(e.message.contains(&run), "the refusal names the run: {e:?}");
    assert_eq!(
        api.cron_get("pr").await.status,
        200,
        "the cron is still there"
    );
    assert_eq!(
        api.revision().await,
        before,
        "a refused removal commits nothing"
    );
    assert_eq!(
        api.run_state(&run).await,
        "running",
        "the removal did not touch the run"
    );

    // The paused cron's run still retries: pause holds the schedule only.
    end_attempt(&w, &run, 1, 1).await;
    let mut bad = Vec::new();
    check_attempt(
        &w,
        &run,
        2,
        &want(1, "a-1"),
        &want(2, "b-1"),
        "attempt while paused",
        &mut bad,
    )
    .await;
    assert_eq!(api.cron_action("pr", "resume").await.status, 200);
    api.cron_delete("pr").await.expect_error(409, "conflict");
    assert_eq!(api.run_state(&run).await, "running");
    end_attempt(&w, &run, 2, 0).await;
    let done = api.wait_terminal(&run, 30).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(done["attempt"], json!(2), "{done}");
    assert_eq!(done["revision"], json!(rev1), "{done}");
    assert_clean(bad, "the paused run left its revision");
    watch
        .finish(rev1, "run through pause, resume and refused removals")
        .await;

    // No run is active now: the removal commits (the control of the 409 above).
    let removed = api.cron_delete("pr").await.ok();
    assert_eq!(removed["removed"], json!(true), "{removed}");
    assert_eq!(api.cron_get("pr").await.status, 404);
    f.shutdown().await;
}

// ═════════════════════════════════ timeout, retries ═════════════════════════════════

/// COR-217 (timeout): a redeployed longer timeout does not extend a run created with a short one
/// and the failure message names the pinned timeout; a redeployed shorter one does not cut a
/// longer one.
///
/// `tt`: version 1 has a 3 s timeout and `retries=1`; version 2 a 20 s timeout and `retries=0`.
/// A run created before the redeploy has two attempts that are each stopped about 3 s after they
/// started (read from the runtime's start and stop calls), fails with `the run timed out after
/// 3000 ms`, and does so within 15 s. A run created after the redeploy is still `running` 7 s in
/// (its 20 s timeout), which is the control that the redeploy was in force.
///
/// `tl`: version 1 has a 30 s timeout, version 2 a 2 s one. A run created before whose attempt
/// lasts 6 s succeeds; a run created after the redeploy fails with `timed out after 2000 ms`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_redeployed_timeout_neither_extends_nor_cuts_a_run_created_with_another() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;

    // short -> long
    api.cron_deploy(declared("tt", 1, 1, Some(3_000))).await;
    let (a, _) = trigger_id(&api, "tt").await;
    wait_containers(&w, &a, 1, 30).await;
    api.cron_deploy(declared("tt", 2, 0, Some(20_000))).await;
    let (b, _) = trigger_id(&api, "tt").await;
    let done = api.wait_terminal(&a, 45).await;
    assert_eq!(done["state"], "failed", "{done}");
    assert_eq!(
        done["attempt"],
        json!(2),
        "retries=1 of the creation revision: {done}"
    );
    let message = done["message"].as_str().unwrap_or_default();
    assert!(
        message.contains("timed out after 3000 ms"),
        "the failure message names the pinned timeout, not the redeployed 20000 ms: {done}"
    );
    let created = done["created_at"].as_i64().unwrap();
    let finished = done["finished_at"].as_i64().unwrap();
    assert!(
        finished - created < 18_000,
        "two attempts of 3 s end the run within 18 s, not at the redeployed 20 s: {done}"
    );
    // The run turns terminal a moment before the controller's stop call reaches Docker.
    for _ in 0..100 {
        if attempt_spans(&w, &a).iter().all(|(_, end)| end.is_some()) {
            break;
        }
        tokio::time::sleep(ms(100)).await;
    }
    for (i, (start, end)) in attempt_spans(&w, &a).into_iter().enumerate() {
        let end = end.unwrap_or_else(|| panic!("attempt {} was never stopped", i + 1));
        let lasted = end.duration_since(start);
        assert!(
            lasted >= ms(1_500) && lasted <= secs(9),
            "attempt {} was stopped after {lasted:?}: the pinned timeout is 3 s",
            i + 1
        );
    }
    // Control: the run created after the redeploy has the 20 s timeout.
    api.wait_run(&b, "running", 30).await;
    tokio::time::sleep(secs(5)).await;
    assert_eq!(
        api.run_state(&b).await,
        "running",
        "negative control: a run of version 2 is not cut at 3 s"
    );
    assert_eq!(run_containers(&w, &b).len(), 1, "retries=0 of version 2");
    api.run_cancel(&b).await.ok();

    // long -> short
    api.cron_deploy(declared("tl", 1, 0, Some(30_000))).await;
    let (c, _) = trigger_id(&api, "tl").await;
    wait_containers(&w, &c, 1, 30).await;
    api.cron_deploy(declared("tl", 2, 0, Some(2_000))).await;
    tokio::time::sleep(secs(6)).await;
    assert_eq!(
        api.run_state(&c).await,
        "running",
        "a 6 s attempt is cut at the redeployed 2 s timeout"
    );
    end_attempt(&w, &c, 1, 0).await;
    let ok = api.wait_terminal(&c, 30).await;
    assert_eq!(ok["state"], "succeeded", "{ok}");
    // Control: a run created after the redeploy is cut at 2 s and says so.
    let (d, _) = trigger_id(&api, "tl").await;
    let cut = api.wait_terminal(&d, 30).await;
    assert_eq!(cut["state"], "failed", "{cut}");
    assert!(
        cut["message"]
            .as_str()
            .unwrap_or_default()
            .contains("timed out after 2000 ms"),
        "{cut}"
    );
    f.shutdown().await;
}

/// COR-217 (retries, the other direction): version 1 has `retries=0`, version 2 `retries=2`. A
/// run created before the redeploy fails at attempt 1 and is not retried (no second container
/// within 5 s); a run created after it makes three attempts. (The direction 2 to 0 is
/// `retried_attempt_keeps_every_field_of_the_creation_revision`.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_redeployed_larger_retries_does_not_give_an_older_run_more_attempts() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    api.cron_deploy(declared("rz", 1, 0, None)).await;
    let (a, rev_a) = trigger_id(&api, "rz").await;
    wait_containers(&w, &a, 1, 30).await;
    let rev2 = rev(&api.cron_deploy(declared("rz", 2, 2, None)).await);
    assert!(rev2 > rev_a);
    end_attempt(&w, &a, 1, 1).await;
    let done = api.wait_terminal(&a, 30).await;
    assert_eq!(done["state"], "failed", "{done}");
    assert_eq!(done["attempt"], json!(1), "{done}");
    assert_eq!(done["revision"], json!(rev_a), "{done}");
    tokio::time::sleep(secs(5)).await;
    assert_eq!(
        run_containers(&w, &a).len(),
        1,
        "no second attempt for a run created with retries=0"
    );
    // Control: a run created after the redeploy has three attempts.
    let (b, rev_b) = trigger_id(&api, "rz").await;
    assert_eq!(rev_b, rev2);
    for n in 1..=3 {
        end_attempt(&w, &b, n, 1).await;
    }
    let done_b = api.wait_terminal(&b, 30).await;
    assert_eq!(done_b["state"], "failed", "{done_b}");
    assert_eq!(done_b["attempt"], json!(3), "{done_b}");
    assert_eq!(run_containers(&w, &b).len(), 3);
    f.shutdown().await;
}

// ═════════════════════════════════ secrets ═════════════════════════════════

/// COR-217 with secrets, decision 65: a secret that only an active run's pinned revision names
/// cannot be removed. Version 1's `SECRET_A` names `sec-a`; version 2's names `sec-b` (and
/// `SECRET_B` names `sec-c`), so after the redeploy no current declaration names `sec-a`, but the
/// run under way (`retries=1`) will place attempt 2 with it. Removing `sec-a` is `409 conflict`
/// naming the run; attempt 2 then starts with `sec-a`'s value; an unreferenced secret is removed
/// (control); once the run ended `sec-a` is removed.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: decision 65 requires the 409 to name the run; state/secrets.rs answers only 'still pinned to an active allocation'"]
async fn a_secret_named_only_by_an_active_runs_pinned_revision_cannot_be_removed() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    api.secret_put("sec-unused", "u-1").await.ok();
    point_tag(&w, "sr", DA);
    api.cron_deploy(declared("sr", 1, 1, None)).await;
    let (run, _) = trigger_id(&api, "sr").await;
    wait_containers(&w, &run, 1, 30).await;
    redeploy(&api, &w, "sr", declared("sr", 2, 1, None)).await;

    assert_eq!(api.secret_remove("sec-unused").await.status, 200, "control");
    let e = api
        .secret_remove("sec-a")
        .await
        .expect_error(409, "conflict");
    assert!(
        e.message.contains(&run),
        "the refusal names the run that pins the secret: {e:?}"
    );
    end_attempt(&w, &run, 1, 1).await;
    let c2 = attempt_container(&w, &run, 2).await;
    assert_eq!(seen(&c2).secret_a.as_deref(), Some("a-1"));
    end_attempt(&w, &run, 2, 0).await;
    api.wait_terminal(&run, 30).await;
    // Nothing active pins it any more.
    let removed = api.secret_remove("sec-a").await;
    assert_eq!(removed.status, 200, "{}", removed.summary());
    f.shutdown().await;
}

// ═════════════════════════════════ API keys ═════════════════════════════════

/// DECISIONS 48: "A handler or cron attempt that follows a preempted, failed or lost attempt gets
/// a new `NCA_API_KEY`". A cron with `retries=2` is redeployed between its attempts; every
/// attempt's container carries an `NCA_API_KEY` and the three keys differ. (v2.md §15 and the
/// plan define the variable for handler pods only.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: decision 48 names cron attempts, but a cron attempt gets no NCA_API_KEY (only handler attempts do: state/handlers.rs); v2.md section 15 lists handler pods only"]
async fn each_cron_attempt_gets_its_own_api_key_also_when_the_cron_was_redeployed_between_attempts()
{
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    api.cron_deploy(declared("ak", 1, 2, None)).await;
    let (run, _) = trigger_id(&api, "ak").await;
    wait_containers(&w, &run, 1, 30).await;
    end_attempt(&w, &run, 1, 1).await;
    api.cron_deploy(declared("ak", 2, 2, None)).await;
    end_attempt(&w, &run, 2, 1).await;
    wait_containers(&w, &run, 3, 30).await;
    let keys: Vec<Option<String>> = run_containers(&w, &run)
        .iter()
        .map(|c| c.spec.env.get("NCA_API_KEY").cloned())
        .collect();
    assert!(
        keys.iter().all(Option::is_some),
        "every attempt has a key: {} of 3",
        keys.iter().flatten().count()
    );
    let distinct: BTreeSet<&Option<String>> = keys.iter().collect();
    assert_eq!(distinct.len(), 3, "each attempt has its own key");
    f.shutdown().await;
}

// ═════════════════════════════════ labels ═════════════════════════════════

fn today_utc(offset_days: i64) -> String {
    (chrono::Utc::now() + chrono::Duration::days(offset_days))
        .format("%Y-%m-%d")
        .to_string()
}

/// Labels are not part of a run's pinned spec (plan `cluster/usage.md`: "Each usage row stores
/// a copy of the labels that applied while it accumulated. Changing a label starts a new row
/// for the rest of the day, so relabeling never changes past costs"; "Changing labels never
/// restarts pods"). A cron with `team=one` has a run whose attempt 1 runs 6 s; the cron is
/// redeployed with `team=two`; attempt 1 fails, attempt 2 runs 6 s and succeeds. The usage rows
/// grouped by `label:team` show time under both `one` (before the relabel) and `two` (after it,
/// attempt 2 included): at least 3 s each (the relabel reaches the machine through the view and
/// the next settle). Records what happens: this is not the "creation revision's value" the
/// other fields have.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn labels_follow_the_cron_as_the_plan_says_and_split_the_usage_rows() {
    let f = Fleet::exact_settling(vec![Spec::exact(4.0, 4096, 50)], 1, Some(secs(1))).await;
    let api = f.api();
    let w = f.world();
    put_secrets(&api).await;
    api.cron_deploy(declared("lb", 1, 1, None)).await;
    let (run, _) = trigger_id(&api, "lb").await;
    wait_containers(&w, &run, 1, 30).await;
    tokio::time::sleep(secs(6)).await;
    api.cron_deploy(declared("lb", 2, 1, None)).await;
    tokio::time::sleep(secs(5)).await;
    end_attempt(&w, &run, 1, 1).await;
    wait_containers(&w, &run, 2, 30).await;
    tokio::time::sleep(secs(6)).await;
    end_attempt(&w, &run, 2, 0).await;
    api.wait_terminal(&run, 30).await;
    let (start, end) = (today_utc(-1), today_utc(1));
    let pod_ms = |rows: &[Value], team: &str| -> i64 {
        rows.iter()
            .filter(|r| r["group"]["label:team"] == json!(team))
            .map(|r| r["pod_ms"].as_i64().unwrap_or(0))
            .sum()
    };
    let rows = wait_until(secs(40), "usage rows under both labels", || {
        let api = api.clone();
        let (start, end) = (start.clone(), end.clone());
        async move {
            let rows = api
                .list_all(
                    "/v2/usage",
                    &[
                        ("start", start.as_str()),
                        ("end", end.as_str()),
                        ("group_by", "label:team"),
                    ],
                )
                .await;
            let one = rows
                .iter()
                .filter(|r| r["group"]["label:team"] == json!("one"))
                .map(|r| r["pod_ms"].as_i64().unwrap_or(0))
                .sum::<i64>();
            let two = rows
                .iter()
                .filter(|r| r["group"]["label:team"] == json!("two"))
                .map(|r| r["pod_ms"].as_i64().unwrap_or(0))
                .sum::<i64>();
            (one >= 3_000 && two >= 3_000).then_some(rows)
        }
    })
    .await;
    println!(
        "labels: team=one {} ms, team=two {} ms",
        pod_ms(&rows, "one"),
        pod_ms(&rows, "two")
    );
    f.shutdown().await;
}
