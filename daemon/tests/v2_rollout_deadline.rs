//! FT-202, the ten-minute path of a rollout on the real clock: "a rollout whose new pods are not
//! healthy within 10 minutes halts with the old pods serving and is reported `failed`; a new pod
//! that becomes healthy before the 10 minutes end completes the rollout normally".
//! `v2_rollouts.rs` covers the crash-loop and the first 50 s of the others; the deadline itself,
//! `PROGRESS_DEADLINE_MS` (10 minutes, a constant nothing shortens: decision 58b, the tests run on
//! the real clock), is waited for here.
//!
//! One test, five clusters at once (each three controllers over the fake Docker, its own test
//! id), so that one run of about 12 minutes shows every case of the record: a 3-pod app serving
//! v1, then v2 variants (a) never passes ready, (b) exits with code 1 at once, (c) its image pull
//! fails, (d) becomes ready at 9 min 30 s, (e) becomes ready at 10 min 30 s. All times are measured
//! from the moment the deploy call of v2 was sent. Every cluster is watched until 10 min 45 s
//! (the deployment every second, the pods and the app status every 2 s, the containers of the
//! fake Docker every second) and a case does not stop at its first failed check: its violations
//! are collected and every case's outcome is printed before the test judges them, so a run that
//! fails still shows all five.
//!
//! The record, for (a), (b), (c), (e): "the 3 old container IDs are unchanged and ready for the
//! whole period, the deployment is `failed` by 10 min 5 s (earlier for (b)), `apps.history()`
//! gains only the v2 revision (no automatic revision), and a fixed redeploy completes within
//! 120 s". For (d): "the rollout completes and never reports `failed`". Negative controls (the
//! record: "a build that rolls back on failure adds a revision and fails"; "a build that removes
//! an old pod when its replacement starts rather than when it is ready fails"): the history check
//! and the old-container check each run, at the end of every case, on the history a rolling-back
//! build leaves and on the containers a build that retires early leaves, and must refuse both.
//!
//! Slow: eleven minutes of real clock and a full 12 with the redeploys. Run it with
//! `cargo test --test v2_rollout_deadline -- --ignored --nocapture` (the other tests of this suite
//! that wait for a real quiet window are `#[ignore]` the same way).

#[path = "support/v2_machines.rs"]
mod mach;
#[path = "support/v2_rollout_deadline.rs"]
mod rd;
mod support;

use rd::*;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::{Duration, Instant};
use support::v2::V2;

/// The record: failed "by 10 min 5 s".
const FAILED_BY: Duration = Duration::from_secs(605);
/// The record, case (b): "earlier" than the deadline; the crash-loop rule fires within seconds
/// (the existing test allows 150 s).
const CRASH_FAILED_BY: Duration = Duration::from_secs(150);
/// Every cluster is watched until here.
const WATCH_UNTIL: Duration = Duration::from_secs(645);
/// The record: "a fixed redeploy completes within 120 s".
const FIXED_WITHIN: Duration = Duration::from_secs(120);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Case {
    /// v2 never passes ready.
    A,
    /// v2 exits with code 1 at once.
    B,
    /// v2's image pull fails.
    C,
    /// v2 becomes ready at 9 min 30 s.
    D,
    /// v2 becomes ready at 10 min 30 s.
    E,
}

impl Case {
    fn letter(self) -> char {
        match self {
            Case::A => 'a',
            Case::B => 'b',
            Case::C => 'c',
            Case::D => 'd',
            Case::E => 'e',
        }
    }
    fn app(self) -> String {
        format!("dl{}", self.letter())
    }
    fn image(self, v: u32) -> String {
        format!("fixture/{}:{v}", self.app())
    }
    /// The loopback range of the cluster (the ids 74 to 78 are free in this file).
    fn test_id(self) -> u8 {
        74 + (self.letter() as u8 - b'a')
    }
    /// When v2's pods start to answer ready.
    fn ready_at(self) -> Option<Duration> {
        match self {
            Case::D => Some(Duration::from_secs(9 * 60 + 30)),
            Case::E => Some(Duration::from_secs(10 * 60 + 30)),
            _ => None,
        }
    }
    /// The cases whose rollout must halt.
    fn halts(self) -> bool {
        self != Case::D
    }
}

/// What one cluster showed.
#[derive(Debug)]
struct Outcome {
    case: Case,
    violations: Vec<String>,
    omitted: usize,
    /// The first time the deployment read `failed`, from the v2 deploy.
    failed_seen: Option<Duration>,
    /// The first time the app status read `failed`.
    app_failed_seen: Option<Duration>,
    /// The first time the deployment read `ready` (case d).
    ready_seen: Option<Duration>,
    /// When the harness made the new pods ready.
    flipped_at: Option<Duration>,
    /// The deployment's state changes, with the time of the first sample that read them.
    transitions: Vec<(Duration, String)>,
    failed_message: Option<String>,
    /// The most pods of the new generation present at once.
    max_new_pods: usize,
    /// How long the fixed redeploy took to read `ready`.
    fixed_ready_in: Option<Duration>,
    history_added: Option<usize>,
    samples: usize,
}

impl Outcome {
    fn new(case: Case) -> Outcome {
        Outcome {
            case,
            violations: Vec::new(),
            omitted: 0,
            failed_seen: None,
            app_failed_seen: None,
            ready_seen: None,
            flipped_at: None,
            transitions: Vec::new(),
            failed_message: None,
            max_new_pods: 0,
            fixed_ready_in: None,
            history_added: None,
            samples: 0,
        }
    }

    fn bad(&mut self, at: Duration, what: String) {
        eprintln!(
            "FT-202 ({}) VIOLATION at {at:?}: {what}",
            self.case.letter()
        );
        if self.violations.len() < 12 {
            self.violations
                .push(format!("({}) at {at:?}: {what}", self.case.letter()));
        } else {
            self.omitted += 1;
        }
    }
}

/// The record's "gains only the v2 revision": one new entry, the v2 revision, on top of the
/// history as it was, nothing older changed.
fn history_verdict(before: &[Value], after: &[Value], v2_revision: u64) -> Result<(), String> {
    if after.len() != before.len() + 1 {
        return Err(format!(
            "the history went from {} to {} entries (only the v2 revision may be added)",
            before.len(),
            after.len()
        ));
    }
    if after[0]["id"] != json!(v2_revision) {
        return Err(format!(
            "the newest entry is {}, not the v2 revision {v2_revision}",
            after[0]["id"]
        ));
    }
    if after[1..] != *before {
        return Err("an older entry changed".into());
    }
    Ok(())
}

/// The record's "the 3 old container IDs are unchanged": every old container still runs.
fn old_verdict(old: &BTreeSet<String>, now: &[Ctr]) -> Result<(), String> {
    let gone: Vec<&String> = old
        .iter()
        .filter(|id| !now.iter().any(|c| &c.id == *id))
        .collect();
    if gone.is_empty() {
        Ok(())
    } else {
        Err(format!("old containers are gone: {gone:?}"))
    }
}

/// Polls the deployment until it reads `want`; `Err` when it reads another final state, the limit
/// passes or the answer is an error twice in a row.
async fn wait_state(api: &V2, dep: &str, want: &str, limit: Duration) -> Result<Duration, String> {
    let start = Instant::now();
    loop {
        let r = api.deployment_status(dep).await;
        if r.status == 200 {
            match r.json["state"].as_str() {
                Some(s) if s == want => return Ok(start.elapsed()),
                Some(s @ ("failed" | "superseded" | "stopped")) => {
                    return Err(format!("deployment {dep} is {s}: {}", r.json));
                }
                _ => {}
            }
        }
        if start.elapsed() > limit {
            return Err(format!(
                "deployment {dep} was not {want} within {limit:?}: {} {}",
                r.status, r.json
            ));
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

async fn pods_of(api: &V2, app: &str) -> Option<Vec<Value>> {
    let r = api.get(&format!("/v2/apps/{app}/pods?limit=1000")).await;
    (r.status == 200).then(|| r.json["items"].as_array().cloned().unwrap_or_default())
}

async fn history_of(api: &V2, app: &str) -> Option<Vec<Value>> {
    let r = api.get(&format!("/v2/apps/{app}/history?limit=1000")).await;
    (r.status == 200).then(|| r.json["items"].as_array().cloned().unwrap_or_default())
}

async fn run_case(case: Case) -> Outcome {
    let mut o = Outcome::new(case);
    let app = case.app();
    let rt = Rt::start(case.test_id()).await;
    let api = rt.api();
    let zero = Duration::ZERO;

    // v1, three pods ready.
    let d1 = api.deploy(svc(&app, &case.image(1), 3)).await;
    if d1.status >= 300 {
        o.bad(zero, format!("deploying v1: {} {}", d1.status, d1.json));
        rt.shutdown().await;
        return o;
    }
    let d1_id = d1.json["id"].as_str().unwrap_or_default().to_string();
    if let Err(e) = wait_state(&api, &d1_id, "ready", Duration::from_secs(180)).await {
        o.bad(zero, format!("v1 did not become ready: {e}"));
        rt.shutdown().await;
        return o;
    }
    let old = rt.ctrs(&app);
    let old_ids: BTreeSet<String> = old.iter().map(|c| c.id.clone()).collect();
    if old_ids.len() != 3 {
        o.bad(
            zero,
            format!("v1 runs {} containers: {old:?}", old_ids.len()),
        );
        rt.shutdown().await;
        return o;
    }
    let hist_before = history_of(&api, &app).await.unwrap_or_default();

    // v2 and what it does.
    let v2 = rt.digest(&case.image(2));
    match case {
        Case::A | Case::D | Case::E => rt.health(&v2, false, true),
        Case::B => rt.c.world.exit_after(&v2, 1, Duration::from_millis(300)),
        Case::C => rt.c.world.fail_pulls(&v2, u32::MAX),
    }
    let t0 = Instant::now();
    let d2 = api.deploy(svc(&app, &case.image(2), 3)).await;
    if d2.status >= 300 {
        o.bad(zero, format!("deploying v2: {} {}", d2.status, d2.json));
        rt.shutdown().await;
        return o;
    }
    let d2_id = d2.json["id"].as_str().unwrap_or_default().to_string();
    let v2_rev = d2.json["revision"].as_u64().unwrap_or(0);
    let g2 = generation_of(&api.app_status(&app).await.json);
    eprintln!(
        "FT-202 ({}): v2 deployed, deployment {d2_id}, revision {v2_rev}, generation {g2}",
        case.letter()
    );

    // The watch: once a second to 10 min 45 s.
    let mut tick = 0u64;
    let mut reported_gone: BTreeSet<String> = BTreeSet::new();
    let mut last_state = String::new();
    loop {
        let el = t0.elapsed();
        if el >= WATCH_UNTIL {
            break;
        }
        if let Some(at) = case.ready_at()
            && o.flipped_at.is_none()
            && el >= at
        {
            rt.health(&v2, true, true);
            o.flipped_at = Some(el);
            eprintln!("FT-202 ({}): v2 answers ready from {el:?}", case.letter());
        }
        o.samples += 1;

        // The deployment.
        let r = api.deployment_status(&d2_id).await;
        if r.status == 200 {
            let st = r.json["state"].as_str().unwrap_or("?").to_string();
            if st != last_state {
                eprintln!(
                    "FT-202 ({}): deployment {st} at {el:?} {}",
                    case.letter(),
                    r.json["message"]
                );
                o.transitions.push((el, st.clone()));
                if st == "failed" {
                    o.failed_message = r.json["message"].as_str().map(str::to_string);
                }
                last_state = st.clone();
            }
            if st == "failed" && o.failed_seen.is_none() {
                o.failed_seen = Some(el);
            }
            if st == "ready" && o.ready_seen.is_none() {
                o.ready_seen = Some(el);
            }
            if case.halts() {
                if st != "failed" && o.failed_seen.is_some() {
                    o.bad(el, format!("the deployment left `failed` for `{st}`"));
                }
                if matches!(st.as_str(), "ready" | "superseded") {
                    o.bad(
                        el,
                        format!("the deployment of a halted rollout reads `{st}`"),
                    );
                }
            } else {
                if st == "failed" {
                    o.bad(el, format!("the rollout read `failed`: {}", r.json));
                }
                if o.ready_seen.is_some() && st != "ready" {
                    o.bad(el, format!("the completed rollout left `ready` for `{st}`"));
                }
            }
        }

        // The old containers (the fake Docker answers at once). A halted rollout keeps all
        // three for the whole watch; case (d) keeps them until its new pods can be ready.
        let now = rt.ctrs(&app);
        let must_keep = case.halts() || o.flipped_at.is_none();
        if must_keep && let Err(e) = old_verdict(&old_ids, &now) {
            // Report each lost container once.
            let fresh: Vec<&String> = old_ids
                .iter()
                .filter(|id| !now.iter().any(|c| &c.id == *id) && !reported_gone.contains(*id))
                .collect();
            if !fresh.is_empty() {
                o.bad(el, e);
                reported_gone.extend(fresh.into_iter().cloned());
            }
        }

        // The pods and the app status, every 2 s.
        if tick % 2 == 0 {
            if let Some(pods) = pods_of(&api, &app).await {
                let serving_old = pods
                    .iter()
                    .filter(|p| p["generation"] != json!(g2) && p["ready"] == json!(true))
                    .count();
                if must_keep && serving_old != 3 {
                    o.bad(
                        el,
                        format!("{serving_old} old pods ready, not 3: {}", summary(&pods)),
                    );
                }
                let new_present = pods
                    .iter()
                    .filter(|p| p["generation"] == json!(g2) && !p["machine_id"].is_null())
                    .filter(|p| !matches!(p["status"].as_str(), Some("draining" | "stopped")))
                    .count();
                o.max_new_pods = o.max_new_pods.max(new_present);
            }
            let s = api.app_status(&app).await;
            if s.status == 200 {
                let st = s.json["state"].as_str().unwrap_or("?");
                if st == "failed" && o.app_failed_seen.is_none() {
                    o.app_failed_seen = Some(el);
                    if !case.halts() {
                        o.bad(el, format!("the app status read `failed`: {}", s.json));
                    }
                }
            }
        }

        tick += 1;
        tokio::time::sleep_until(tokio::time::Instant::from_std(
            t0 + Duration::from_secs(tick),
        ))
        .await;
    }

    // Judged at the end of the watch.
    let end = t0.elapsed();
    let hist_after = history_of(&api, &app).await.unwrap_or_default();
    if case.halts() {
        match o.failed_seen {
            None => o.bad(end, "the deployment never read `failed`".into()),
            Some(at) => {
                let by = if case == Case::B {
                    CRASH_FAILED_BY
                } else {
                    FAILED_BY
                };
                if at > by {
                    o.bad(
                        at,
                        format!(
                            "the deployment read `failed` only at {at:?}, the record says by {by:?}"
                        ),
                    );
                }
            }
        }
        let stopped = rt.stops_of(&old.iter().map(|c| c.id.clone()).collect::<Vec<_>>());
        if stopped != 0 {
            o.bad(
                end,
                format!("{stopped} stop calls reached the old containers"),
            );
        }
        let rev_now = api.revision().await;
        if rev_now != v2_rev {
            o.bad(
                end,
                format!("the cluster revision is {rev_now}, the v2 revision {v2_rev}: the daemon committed one of its own"),
            );
        }
        let app_now = api.get_app(&app).await;
        if app_now.json["pod_spec"]["image"] != json!(format!("docker.io/{}", case.image(2))) {
            o.bad(
                end,
                format!(
                    "the desired image is {}, not v2 (the daemon rolled back by itself)",
                    app_now.json["pod_spec"]["image"]
                ),
            );
        }
    } else {
        match o.ready_seen {
            None => o.bad(end, "the rollout never read `ready`".into()),
            Some(at) => eprintln!("FT-202 (d): the rollout completed at {at:?}"),
        }
        let pods = pods_of(&api, &app).await.unwrap_or_default();
        let now = rt.ctrs(&app);
        if pods.len() != 3
            || !pods
                .iter()
                .all(|p| p["generation"] == json!(g2) && p["ready"] == json!(true))
        {
            o.bad(end, format!("after the rollout: {}", summary(&pods)));
        }
        if now.len() != 3
            || now
                .iter()
                .any(|c| c.generation != g2 || old_ids.contains(&c.id))
        {
            o.bad(end, format!("after the rollout the containers are {now:?}"));
        }
    }
    // The history gained only the v2 revision (case d: it did too, the redeploy is the only
    // change).
    match history_verdict(&hist_before, &hist_after, v2_rev) {
        Ok(()) => o.history_added = Some(hist_after.len() - hist_before.len()),
        Err(e) => o.bad(end, e),
    }

    // Negative controls (decision 73), on this run's own data.
    // A build that rolls back on failure adds a revision of its own on top of v2.
    let mut rolled_back = hist_after.clone();
    rolled_back.insert(0, json!({"id": v2_rev + 1, "action": "rollback"}));
    if history_verdict(&hist_before, &rolled_back, v2_rev).is_ok() {
        o.bad(
            end,
            "control: a history with a rollback revision passed".into(),
        );
    }
    // A build that removes an old pod when its replacement starts has lost one by now.
    let early: Vec<Ctr> = old.iter().skip(1).cloned().collect();
    if old_verdict(&old_ids, &early).is_ok() {
        o.bad(end, "control: a retired old container passed".into());
    }
    if old_verdict(&old_ids, &old).is_err() {
        o.bad(end, "control: the old containers themselves failed".into());
    }

    // The fixed redeploy completes within 120 s (the halted rollouts).
    if case.halts() {
        let t3 = Instant::now();
        let d3 = api.deploy(svc(&app, &case.image(3), 3)).await;
        if d3.status >= 300 {
            o.bad(
                end,
                format!("the fixed redeploy: {} {}", d3.status, d3.json),
            );
        } else {
            let d3_id = d3.json["id"].as_str().unwrap_or_default().to_string();
            match wait_state(&api, &d3_id, "ready", FIXED_WITHIN).await {
                Ok(took) => {
                    o.fixed_ready_in = Some(t3.elapsed());
                    eprintln!(
                        "FT-202 ({}): the fixed redeploy was ready in {took:?}",
                        case.letter()
                    );
                }
                Err(e) => o.bad(end, format!("the fixed redeploy: {e}")),
            }
            let g3 = generation_of(&api.app_status(&app).await.json);
            let pods = pods_of(&api, &app).await.unwrap_or_default();
            if pods.len() != 3
                || !pods
                    .iter()
                    .all(|p| p["generation"] == json!(g3) && p["ready"] == json!(true))
            {
                o.bad(end, format!("after the fixed redeploy: {}", summary(&pods)));
            }
            let st = api.deployment_status(&d2_id).await;
            eprintln!(
                "FT-202 ({}): after the fix the failed deployment reads {}",
                case.letter(),
                st.json["state"]
            );
        }
    }
    rt.shutdown().await;
    o
}

/// FT-202 [B] (a) to (e): the ten-minute path, the five cases of the record at once on the real
/// clock (see the module header). The old pods keep serving, the deployment reads `failed` by
/// 10 min 5 s with no revision of the daemon's own and a fixed redeploy completes within 120 s
/// for (a), (b), (c) and (e); (d), ready at 9 min 30 s, completes and never reads `failed`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "slow: 11 minutes, run with --ignored"]
async fn ft202_the_ten_minute_deadline_on_the_real_clock() {
    let started = Instant::now();
    let (a, b, c, d, e) = tokio::join!(
        run_case(Case::A),
        run_case(Case::B),
        run_case(Case::C),
        run_case(Case::D),
        run_case(Case::E)
    );
    let all = [a, b, c, d, e];
    eprintln!("FT-202: the five cases ran for {:?}", started.elapsed());
    for o in &all {
        eprintln!(
            "FT-202 ({}): failed seen at {:?}, app status failed at {:?}, ready seen at {:?}, \
             v2 ready flipped at {:?}, fixed redeploy ready in {:?}, history gained {:?}, at most \
             {} new pods, {} samples, deployment states {:?}, message {:?}, {} violations",
            o.case.letter(),
            o.failed_seen,
            o.app_failed_seen,
            o.ready_seen,
            o.flipped_at,
            o.fixed_ready_in,
            o.history_added,
            o.max_new_pods,
            o.samples,
            o.transitions,
            o.failed_message,
            o.violations.len() + o.omitted
        );
    }
    let violations: Vec<String> = all
        .iter()
        .flat_map(|o| {
            o.violations.iter().cloned().chain(
                (o.omitted > 0).then(|| format!("({}) and {} more", o.case.letter(), o.omitted)),
            )
        })
        .collect();
    assert!(
        violations.is_empty(),
        "FT-202 violations:\n{}",
        violations.join("\n")
    );
}

// ═════════════════ a surge pod that is pending never starts the clock ═════════════════

/// How long the surge pod waits for room: past the ten minutes (and the record's 10 min 5 s).
const PENDING_FOR: Duration = Duration::from_secs(11 * 60);
/// A pod placed at `p` may read `failed` no earlier than this after `p` (the clock is ten
/// minutes; the slack is the second the pod list is polled at, twice, and the placement time the
/// harness sees is never earlier than the real one).
const CLOCK_NOT_BEFORE: Duration = Duration::from_secs(595);

/// The record's "(only pods that were placed count: a surge pod that is pending for lack of room
/// never starts that clock)", judged on the first time the deployment read `failed`: it must be
/// after the surge pod was placed, no earlier than the ten minutes of its own clock and by
/// 10 min 5 s of it.
fn clock_verdict(placed_at: Option<Duration>, failed_at: Duration) -> Result<(), String> {
    let Some(p) = placed_at else {
        return Err(format!(
            "the deployment read `failed` at {failed_at:?} and no new pod had been placed"
        ));
    };
    let Some(after) = failed_at.checked_sub(p) else {
        return Err(format!(
            "the deployment read `failed` at {failed_at:?}, before the pod was placed at {p:?}"
        ));
    };
    if after < CLOCK_NOT_BEFORE {
        return Err(format!(
            "the deployment read `failed` {after:?} after the placement ({p:?}): the clock did not run its ten minutes from the placement"
        ));
    }
    if after > FAILED_BY {
        return Err(format!(
            "the deployment read `failed` {after:?} after the placement, the record says by {FAILED_BY:?}"
        ));
    }
    Ok(())
}

fn flag(violations: &mut Vec<String>, at: Duration, what: String) {
    eprintln!("FT-202 (pending surge) VIOLATION at {at:?}: {what}");
    violations.push(format!("at {at:?}: {what}"));
}

/// FT-202 [B], the words "only pods that were placed count: a surge pod that is pending for lack
/// of room never starts that clock". They are in the record's SPECIFICATION (the invariant's
/// statement), not in its pass criteria; the test is written from them either way.
///
/// Three controllers of exactly 2 CPU each, an app of 3 pods of 1.5 CPU serving v1 (all ready),
/// then v2, whose surge pod fits nowhere and is never ready once placed. Measured from the v2
/// deploy, for 11 minutes (past the 10-minute `PROGRESS_DEADLINE_MS` and the record's 10 min
/// 5 s): the deployment never reads `failed`, the app never reads `failed`, one surge pod of the
/// new generation is listed pending (no machine) and none is placed, the three old pods stay
/// ready with their container ids and none is stopped. Then a machine with room joins: the surge
/// pod is placed, and the ten-minute clock runs from that placement: the deployment does not read
/// `failed` before 9 min 55 s after the placement and reads it by 10 min 5 s after it, with the
/// old pods still serving, the history gaining only the v2 revision, and a fixed redeploy
/// completing within 120 s. Negative control (decision 73): `clock_verdict` refuses the histories
/// of a build that counts the pending pod (a `failed` at 10 min 5 s of the deploy while nothing
/// was placed, and one 5 minutes after the placement).
///
/// Takes about 23 minutes on the real clock.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "slow: about 23 minutes, run with --ignored"]
async fn ft202_a_pending_surge_pod_never_starts_the_clock_and_the_clock_runs_from_its_placement() {
    let started = Instant::now();
    let app = "dlp";
    let img = |v: u32| format!("fixture/dlp:{v}");
    let pod = |v: u32| svc(app, &img(v), 3).cpu(1.5).memory(256 * MIB);
    let mut f = mach::Fleet::exact(0, vec![mach::Spec::exact(2.0, 2048, 20); 3], 3).await;
    let api = f.api();
    let mut bad: Vec<String> = Vec::new();

    // v1: three pods, ready.
    let d1 = api.deploy(pod(1)).await.ok();
    let d1_id = d1["id"].as_str().expect("deployment id").to_string();
    wait_state(&api, &d1_id, "ready", Duration::from_secs(180))
        .await
        .expect("v1 ready");
    let old = ctrs_in(&f.c, app);
    let old_ids: BTreeSet<String> = old.iter().map(|c| c.id.clone()).collect();
    assert_eq!(old_ids.len(), 3, "v1 runs {old:?}");
    let hist_before = history_of(&api, app).await.unwrap_or_default();

    // v2 never answers ready, and has no room.
    let v2 = f.c.world.resolve(&format!("docker.io/{}", img(2)));
    f.c.world.set_health(
        &v2,
        support::fakes::FakeHealth {
            ready: false,
            live: true,
        },
    );
    let t0 = Instant::now();
    let d2 = api.deploy(pod(2)).await.ok();
    let d2_id = d2["id"].as_str().expect("deployment id").to_string();
    let v2_rev = d2["revision"].as_u64().expect("revision");
    let g2 = generation_of(&api.app_status(app).await.json);
    eprintln!(
        "FT-202 (pending surge): v2 deployed, deployment {d2_id}, revision {v2_rev}, generation {g2}"
    );

    let mut room_at: Option<Duration> = None;
    let mut placed_at: Option<Duration> = None;
    let mut failed_at: Option<Duration> = None;
    let mut pending_message: Option<String> = None;
    let mut pending_samples = 0usize;
    let mut last_state = String::new();
    let mut reported_gone: BTreeSet<String> = BTreeSet::new();
    let mut tick = 0u64;
    loop {
        let el = t0.elapsed();
        if room_at.is_none() && el >= PENDING_FOR {
            let idx = f.add_worker(mach::Spec::exact(2.0, 2048, 20)).await;
            room_at = Some(t0.elapsed());
            eprintln!(
                "FT-202 (pending surge): a machine with room joined (node {idx}) at {:?}",
                room_at.unwrap()
            );
            continue;
        }
        if let Some(r) = room_at
            && placed_at.is_none()
            && el > r + Duration::from_secs(120)
        {
            flag(
                &mut bad,
                el,
                "no surge pod was placed within 120 s of the machine with room".into(),
            );
            break;
        }
        if let Some(p) = placed_at
            && el >= p + Duration::from_secs(640)
        {
            break; // the same watch as the other cases: until the deadline and a little more
        }

        // The deployment.
        let r = api.deployment_status(&d2_id).await;
        if r.status == 200 {
            let st = r.json["state"].as_str().unwrap_or("?").to_string();
            if st != last_state {
                eprintln!(
                    "FT-202 (pending surge): deployment {st} at {el:?} {}",
                    r.json["message"]
                );
                last_state = st.clone();
            }
            if st == "failed" && failed_at.is_none() {
                failed_at = Some(el);
                if let Err(e) = clock_verdict(placed_at, el) {
                    flag(&mut bad, el, e);
                }
                if placed_at.is_none() {
                    break; // the defect is shown; the rest of the watch cannot add to it
                }
            }
            if failed_at.is_some() && st != "failed" {
                flag(
                    &mut bad,
                    el,
                    format!("the deployment left `failed` for `{st}`"),
                );
            }
            if matches!(st.as_str(), "ready" | "superseded") {
                flag(&mut bad, el, format!("the deployment reads `{st}`"));
            }
        }

        // The old containers and the pods.
        let now = ctrs_in(&f.c, app);
        if let Err(e) = old_verdict(&old_ids, &now) {
            let fresh: Vec<&String> = old_ids
                .iter()
                .filter(|id| !now.iter().any(|c| &c.id == *id) && !reported_gone.contains(*id))
                .collect();
            if !fresh.is_empty() {
                flag(&mut bad, el, e);
                reported_gone.extend(fresh.into_iter().cloned());
            }
        }
        if let Some(pods) = pods_of(&api, app).await {
            let serving_old = pods
                .iter()
                .filter(|p| p["generation"] != json!(g2) && p["ready"] == json!(true))
                .count();
            if serving_old != 3 {
                flag(
                    &mut bad,
                    el,
                    format!("{serving_old} old pods ready, not 3: {}", summary(&pods)),
                );
            }
            let new_placed = pods
                .iter()
                .filter(|p| p["generation"] == json!(g2) && !p["machine_id"].is_null())
                .count();
            let new_pending: Vec<&Value> = pods
                .iter()
                .filter(|p| p["generation"] == json!(g2) && p["machine_id"].is_null())
                .collect();
            if new_placed > 0 && placed_at.is_none() {
                placed_at = Some(el);
                eprintln!("FT-202 (pending surge): the surge pod is placed at {el:?}");
                if room_at.is_none() {
                    flag(
                        &mut bad,
                        el,
                        format!(
                            "a new pod was placed before any room existed: {}",
                            summary(&pods)
                        ),
                    );
                }
            }
            if placed_at.is_none() {
                if new_pending.is_empty() {
                    flag(
                        &mut bad,
                        el,
                        format!("no pending surge pod is listed: {}", summary(&pods)),
                    );
                } else {
                    pending_samples += 1;
                    pending_message = new_pending[0]["message"].as_str().map(str::to_string);
                }
            }
        }
        let s = api.app_status(app).await;
        if s.status == 200 && s.json["state"] == json!("failed") && failed_at.is_none() {
            flag(
                &mut bad,
                el,
                format!("the app status reads `failed`: {}", s.json),
            );
        }

        tick += 1;
        tokio::time::sleep_until(tokio::time::Instant::from_std(
            t0 + Duration::from_secs(tick),
        ))
        .await;
    }
    let end = t0.elapsed();
    eprintln!(
        "FT-202 (pending surge): pending samples {pending_samples} (message {pending_message:?}), room at {room_at:?}, placed at {placed_at:?}, failed at {failed_at:?}, watch ended at {end:?}"
    );
    if failed_at.is_none() && placed_at.is_some() {
        flag(
            &mut bad,
            end,
            "the deployment never read `failed` after the placement".into(),
        );
    }
    if let (Some(p), Some(fa)) = (placed_at, failed_at) {
        eprintln!(
            "FT-202 (pending surge): failed {:?} after the placement",
            fa.saturating_sub(p)
        );
    }

    // After the failure: nothing was stopped, the history gained only v2, v2 stays desired.
    let stopped = stops_in(&f.c, &old.iter().map(|c| c.id.clone()).collect::<Vec<_>>());
    if stopped != 0 {
        flag(
            &mut bad,
            end,
            format!("{stopped} stop calls reached the old containers"),
        );
    }
    let hist_after = history_of(&api, app).await.unwrap_or_default();
    if let Err(e) = history_verdict(&hist_before, &hist_after, v2_rev) {
        flag(&mut bad, end, e);
    }
    let app_now = api.get_app(app).await;
    if app_now.json["pod_spec"]["image"] != json!(format!("docker.io/{}", img(2))) {
        flag(
            &mut bad,
            end,
            format!(
                "the desired image is {}, not v2 (the daemon rolled back by itself)",
                app_now.json["pod_spec"]["image"]
            ),
        );
    }

    // Negative control (decision 73): a build that counts the pending pod reads `failed` ten
    // minutes after the deploy while nothing is placed, or five minutes into the placed pod's
    // clock; the check that judged the run refuses both and accepts a clock of its own.
    let p = placed_at.unwrap_or(PENDING_FOR);
    assert!(
        clock_verdict(None, Duration::from_secs(605)).is_err(),
        "control: a `failed` with nothing placed passed"
    );
    assert!(
        clock_verdict(Some(p), p + Duration::from_secs(300)).is_err(),
        "control: a `failed` five minutes after the placement passed"
    );
    assert!(
        clock_verdict(Some(p), p + Duration::from_secs(603)).is_ok(),
        "control: a clock of ten minutes from the placement failed"
    );

    // The fixed redeploy completes within 120 s (there is room only once the machine joined).
    if placed_at.is_none() {
        f.shutdown().await;
        panic!("FT-202 pending-surge violations:\n{}", bad.join("\n"));
    }
    let t3 = Instant::now();
    let d3 = api.deploy(pod(3)).await;
    if d3.status >= 300 {
        flag(
            &mut bad,
            end,
            format!("the fixed redeploy: {} {}", d3.status, d3.json),
        );
    } else {
        let d3_id = d3.json["id"].as_str().unwrap_or_default().to_string();
        match wait_state(&api, &d3_id, "ready", FIXED_WITHIN).await {
            Ok(_) => eprintln!(
                "FT-202 (pending surge): the fixed redeploy was ready in {:?}",
                t3.elapsed()
            ),
            Err(e) => flag(&mut bad, end, format!("the fixed redeploy: {e}")),
        }
    }
    eprintln!(
        "FT-202 (pending surge): the test ran for {:?}",
        started.elapsed()
    );
    f.shutdown().await;
    assert!(
        bad.is_empty(),
        "FT-202 pending-surge violations:\n{}",
        bad.join("\n")
    );
}
