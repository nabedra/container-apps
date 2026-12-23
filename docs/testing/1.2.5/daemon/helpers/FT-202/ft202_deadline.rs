//! FT-202, the in-process part (EXPECTED.md beside this file): the removed test
//! `v2_rollout_deadline::ft202_the_ten_minute_deadline_on_the_real_clock` (last at `e24aced2^`)
//! on admin API v3. `run.sh process` copies this file into `daemon/tests/` on the runner and
//! removes it again; it is not part of the repository's suites.
//!
//! Five clusters of three controllers at once over the fake Docker, one per variant of v2: (a)
//! never passes ready, (b) exits with code 1, (c) its image pull fails, (d) becomes ready at
//! 9 min 30 s, (e) becomes ready at 10 min 30 s. All times are from the moment the deploy call of
//! v2 was sent; every cluster is watched once a second until 10 min 45 s.

mod support;

use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::{Duration, Instant};
use support::fakes::{FakeContainer, FakeHealth, Op, digest_of};
use support::v3::start_cluster_v3;
use support::{Admin, Cluster};

const MIB: u64 = 1 << 20;
/// The record: failed "by 10 min 5 s".
const FAILED_BY: Duration = Duration::from_secs(605);
const WATCH_UNTIL: Duration = Duration::from_secs(645);
/// The record: "a fixed redeploy completes within 120 s".
const FIXED_WITHIN: Duration = Duration::from_secs(120);
const PRIVATE: &str = "private.example";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Case {
    A,
    B,
    C,
    D,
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
    fn test_id(self) -> u8 {
        74 + (self.letter() as u8 - b'a')
    }
    fn ready_at(self) -> Option<Duration> {
        match self {
            Case::D => Some(Duration::from_secs(9 * 60 + 30)),
            Case::E => Some(Duration::from_secs(10 * 60 + 30)),
            _ => None,
        }
    }
    fn halts(self) -> bool {
        self != Case::D
    }
}

fn spec(app: &str, image: &str) -> Value {
    json!({"id": app, "image": image, "scale": 3, "port": 8080, "health": "/h",
           "reserved_cpu": 0.05, "reserved_memory": 32 * MIB})
}

/// The deployment's id and revision.
async fn deploy(api: &Admin, spec: Value) -> Result<(String, u64), String> {
    let r = api
        .post("/v3/deploy", json!({"resources": [{"kind": "app", "spec": spec}]}))
        .await
        .map_err(|e| format!("deploy: {e}"))?;
    match (r["id"].as_str(), r["revision"].as_u64()) {
        (Some(id), Some(revision)) => Ok((id.to_string(), revision)),
        _ => Err(format!("deploy answered {r}")),
    }
}

async fn deployment(api: &Admin, id: &str) -> Option<(String, String)> {
    let r = api.get(&format!("/v3/deployments/{id}")).await.ok()?;
    Some((
        r["state"].as_str()?.to_string(),
        r["message"].as_str().unwrap_or_default().to_string(),
    ))
}

async fn pods(api: &Admin, app: &str) -> Option<Vec<Value>> {
    api.list_all(&format!("/v3/apps/{app}/pods")).await.ok()
}

async fn history(api: &Admin, app: &str) -> Option<Vec<Value>> {
    api.list_all(&format!("/v3/apps/{app}/history")).await.ok()
}

async fn generation(api: &Admin, app: &str) -> u64 {
    api.get(&format!("/v3/apps/{app}/status"))
        .await
        .ok()
        .and_then(|s| s["generation"].as_u64())
        .unwrap_or(0)
}

async fn wait_state(api: &Admin, id: &str, want: &str, limit: Duration) -> Result<Duration, String> {
    let start = Instant::now();
    loop {
        let now = deployment(api, id).await;
        if let Some((state, message)) = &now {
            if state == want {
                return Ok(start.elapsed());
            }
            if matches!(state.as_str(), "failed" | "superseded" | "stopped") {
                return Err(format!("deployment {id} is {state}: {message}"));
            }
        }
        if start.elapsed() > limit {
            return Err(format!("deployment {id} was not {want} within {limit:?}: {now:?}"));
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

fn running(cluster: &Cluster, app: &str) -> Vec<FakeContainer> {
    cluster.world.running_of(&format!("{app}/"))
}

fn summary(pods: &[Value]) -> String {
    pods.iter()
        .map(|p| {
            format!(
                "[{} {} ready={} gen={} msg={}]",
                p["id"], p["state"], p["ready"], p["generation"], p["message"]
            )
        })
        .collect::<Vec<_>>()
        .join(" ")
}

#[derive(Debug, Default)]
struct Seen {
    violations: Vec<String>,
    omitted: usize,
    failed_at: Option<Duration>,
    ready_at: Option<Duration>,
    flipped_at: Option<Duration>,
    states: Vec<(u64, String)>,
    message: String,
    samples: usize,
    old_running: usize,
    old_ready: usize,
    pod_reads: usize,
    most_new_pods: usize,
}

impl Seen {
    fn bad(&mut self, case: Case, at: Duration, what: String) {
        println!("FT-202 ({}) VIOLATION at {at:?}: {what}", case.letter());
        if self.violations.len() < 12 {
            self.violations.push(format!("({}) at {at:?}: {what}", case.letter()));
        } else {
            self.omitted += 1;
        }
    }
}

async fn run_case(case: Case) -> Vec<String> {
    let c = case.letter();
    let app = case.app();
    let zero = Duration::ZERO;
    let mut o = Seen::default();
    let mut cluster = start_cluster_v3(case.test_id(), &[false, false, false]).await;
    let api = cluster.admin_of(0);

    let v2_image = if case == Case::C {
        cluster.world.require_login(PRIVATE, "user", "password");
        format!("{PRIVATE}/{app}@{}", digest_of("ft202-c-v2"))
    } else {
        case.image(2)
    };
    let v2 = digest_of(&format!("ft202-{c}-v2"));
    if case != Case::C {
        cluster.world.set_tag(&v2_image, &v2);
        cluster.world.set_tag(&format!("docker.io/{v2_image}"), &v2);
    }

    // v1, three pods ready.
    let (d1, _) = deploy(&api, spec(&app, &case.image(1)))
        .await
        .unwrap_or_else(|e| panic!("({c}) v1: {e}"));
    wait_state(&api, &d1, "ready", Duration::from_secs(180))
        .await
        .unwrap_or_else(|e| panic!("({c}) v1: {e}"));
    let old_ids: BTreeSet<String> = running(&cluster, &app).iter().map(|c| c.id.clone()).collect();
    assert_eq!(old_ids.len(), 3, "({c}) v1 runs {old_ids:?}");
    let g1 = generation(&api, &app).await;
    let before = history(&api, &app).await.unwrap_or_else(|| panic!("({c}) no history"));

    // v2 and what it does.
    match case {
        Case::A | Case::D | Case::E => cluster.world.set_health(
            &v2,
            FakeHealth {
                ready: false,
                live: true,
            },
        ),
        Case::B => cluster.world.exit_after(&v2, 1, Duration::from_millis(300)),
        Case::C => {}
    }
    let t0 = Instant::now();
    let (d2, v2_revision) = deploy(&api, spec(&app, &v2_image))
        .await
        .unwrap_or_else(|e| panic!("({c}) v2: {e}"));
    println!("FT-202 ({c}): v2 deployed, deployment {d2}, revision {v2_revision}");

    let mut tick = 0u64;
    let mut gone: BTreeSet<String> = BTreeSet::new();
    let mut last = String::new();
    loop {
        let at = t0.elapsed();
        if at >= WATCH_UNTIL {
            break;
        }
        if let Some(when) = case.ready_at()
            && o.flipped_at.is_none()
            && at >= when
        {
            cluster.world.set_health(
                &v2,
                FakeHealth {
                    ready: true,
                    live: true,
                },
            );
            o.flipped_at = Some(at);
            println!("FT-202 ({c}): v2 answers ready from {at:?}");
        }
        o.samples += 1;

        if let Some((state, message)) = deployment(&api, &d2).await {
            if state != last {
                println!("FT-202 ({c}): deployment {state} at {at:?} {message}");
                o.states.push((at.as_secs(), state.clone()));
                last = state.clone();
            }
            if state == "failed" && o.failed_at.is_none() {
                o.failed_at = Some(at);
                o.message = message.clone();
            }
            if state == "ready" && o.ready_at.is_none() {
                o.ready_at = Some(at);
            }
            if case.halts() {
                if state != "failed" && o.failed_at.is_some() {
                    o.bad(case, at, format!("the deployment left `failed` for `{state}`"));
                }
                if matches!(state.as_str(), "ready" | "superseded") {
                    o.bad(case, at, format!("a halted rollout reads `{state}`"));
                }
            } else if state == "failed" {
                o.bad(case, at, format!("the rollout read `failed`: {message}"));
            }
        }

        // The old pods: a halted rollout keeps all three for the whole watch; (d) keeps them
        // until its new pods can be ready.
        let must_keep = case.halts() || o.flipped_at.is_none();
        let now: BTreeSet<String> = running(&cluster, &app).iter().map(|c| c.id.clone()).collect();
        if must_keep {
            if old_ids.is_subset(&now) {
                o.old_running += 1;
            } else {
                let fresh: Vec<String> = old_ids
                    .iter()
                    .filter(|id| !now.contains(*id) && !gone.contains(*id))
                    .cloned()
                    .collect();
                if !fresh.is_empty() {
                    o.bad(case, at, format!("old containers gone: {fresh:?}"));
                    gone.extend(fresh);
                }
            }
        }
        if let Some(list) = pods(&api, &app).await {
            let old_ready = list
                .iter()
                .filter(|p| p["generation"].as_u64() == Some(g1) && p["ready"] == json!(true))
                .count();
            if must_keep {
                o.pod_reads += 1;
                if old_ready == 3 {
                    o.old_ready += 1;
                } else {
                    o.bad(case, at, format!("{old_ready} old pods ready, not 3: {}", summary(&list)));
                }
            }
            let new_pods = list
                .iter()
                .filter(|p| p["generation"].as_u64() != Some(g1) && !p["machine_id"].is_null())
                .filter(|p| !matches!(p["state"].as_str(), Some("draining" | "stopped")))
                .count();
            o.most_new_pods = o.most_new_pods.max(new_pods);
        }
        if let Ok(status) = api.get(&format!("/v3/apps/{app}/status")).await
            && status["state"] == json!("failed")
            && !case.halts()
        {
            o.bad(case, at, format!("the app status read `failed`: {status}"));
        }

        tick += 1;
        tokio::time::sleep_until(tokio::time::Instant::from_std(t0 + Duration::from_secs(tick))).await;
    }

    let end = t0.elapsed();
    let after = history(&api, &app).await.unwrap_or_default();
    let added = after.len() as i64 - before.len() as i64;
    let only_v2 = added == 1 && after[0]["id"].as_u64() == Some(v2_revision) && after[1..] == before[..];
    if !only_v2 {
        o.bad(case, end, format!("history gained {added}, or an entry changed: {after:?}"));
    }
    let revision = api
        .get("/v3/cluster/status")
        .await
        .ok()
        .and_then(|s| s["revision"].as_u64());
    let desired = api
        .get(&format!("/v3/apps/{app}"))
        .await
        .map(|a| a["image"].to_string())
        .unwrap_or_default();
    let pulls_refused = cluster
        .world
        .registry_uses()
        .iter()
        .filter(|u| u.call == "pull" && !u.accepted)
        .count();
    let stops = cluster
        .world
        .calls()
        .iter()
        .filter(|call| {
            call.op == Op::Stop
                && call.container.as_ref().is_some_and(|id| old_ids.contains(id))
        })
        .count();

    let mut fixed: Option<Duration> = None;
    let mut fixed_pods = String::new();
    if case.halts() {
        match o.failed_at {
            None => o.bad(case, end, "the deployment never read `failed`".into()),
            Some(at) if at > FAILED_BY => o.bad(case, at, format!("`failed` only at {at:?}")),
            Some(_) => {}
        }
        // The variant happened.
        if case == Case::B && !o.message.contains("crash-looping") {
            o.bad(case, end, format!("harness: (b) failed for another reason: {}", o.message));
        }
        if case == Case::C && pulls_refused == 0 {
            o.bad(case, end, "harness: (c) no pull was refused".into());
        }
        if stops != 0 {
            o.bad(case, end, format!("{stops} stop calls reached the old containers"));
        }
        if revision != Some(v2_revision) {
            o.bad(case, end, format!("cluster revision {revision:?}, v2's {v2_revision}"));
        }
        let wanted = if case == Case::C {
            format!("{PRIVATE}/{app}")
        } else {
            format!("{app}:2")
        };
        if !desired.contains(&wanted) {
            o.bad(case, end, format!("the desired image is {desired}, not v2's"));
        }

        let t3 = Instant::now();
        match deploy(&api, spec(&app, &case.image(3))).await {
            Err(e) => o.bad(case, end, format!("the fixed redeploy: {e}")),
            Ok((d3, _)) => match wait_state(&api, &d3, "ready", FIXED_WITHIN).await {
                Err(e) => o.bad(case, end, format!("the fixed redeploy: {e}")),
                Ok(_) => {
                    fixed = Some(t3.elapsed());
                    let g3 = generation(&api, &app).await;
                    let list = pods(&api, &app).await.unwrap_or_default();
                    fixed_pods = summary(&list);
                    let new_ready = list
                        .iter()
                        .filter(|p| p["generation"].as_u64() == Some(g3) && p["ready"] == json!(true))
                        .count();
                    if new_ready != 3 {
                        o.bad(case, end, format!("after the fixed redeploy: {fixed_pods}"));
                    }
                }
            },
        }
    } else {
        if o.ready_at.is_none() {
            o.bad(case, end, "the rollout never read `ready`".into());
        }
        let g2 = generation(&api, &app).await;
        let list = pods(&api, &app).await.unwrap_or_default();
        let now = running(&cluster, &app);
        fixed_pods = summary(&list);
        let new_ready = list
            .iter()
            .filter(|p| p["generation"].as_u64() == Some(g2) && p["ready"] == json!(true))
            .count();
        if list.len() != 3 || new_ready != 3 || now.len() != 3 || now.iter().any(|c| old_ids.contains(&c.id)) {
            o.bad(case, end, format!("after the rollout: {fixed_pods}, containers {}", now.len()));
        }
    }

    println!(
        "RESULT FT-202 in-process ({c}): failed first read {:?} (by 605 s: {}), ready first read {:?}, \
         ready flipped {:?}, states {:?}, message {:?}",
        o.failed_at,
        o.failed_at.is_some_and(|a| a <= FAILED_BY),
        o.ready_at,
        o.flipped_at,
        o.states,
        o.message
    );
    println!(
        "RESULT FT-202 in-process ({c}): {} samples; old containers all running in {}, old pods all ready in \
         {} of {} pod reads; most new pods with a machine {}; stop calls on old containers {stops}; history \
         gained {added} (only v2: {only_v2}); cluster revision {revision:?}, v2's {v2_revision}; desired image \
         {desired}; refused pulls {pulls_refused}",
        o.samples, o.old_running, o.old_ready, o.pod_reads, o.most_new_pods
    );
    println!(
        "RESULT FT-202 in-process ({c}): {} {fixed:?}; pods at the end: {fixed_pods}; {} violations",
        if case.halts() { "fixed redeploy ready in" } else { "no redeploy" },
        o.violations.len() + o.omitted
    );
    cluster.shutdown_all().await;
    if o.omitted > 0 {
        o.violations.push(format!("({c}) and {} more", o.omitted));
    }
    o.violations
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn ft202_the_ten_minute_deadline_on_the_real_clock() {
    let started = Instant::now();
    let (a, b, c, d, e) = tokio::join!(
        run_case(Case::A),
        run_case(Case::B),
        run_case(Case::C),
        run_case(Case::D),
        run_case(Case::E)
    );
    let violations: Vec<String> = [a, b, c, d, e].concat();
    println!(
        "SUMMARY FT-202 in-process: the five cases ran for {:?}, {} violations",
        started.elapsed(),
        violations.len()
    );
    assert!(violations.is_empty(), "FT-202 violations:\n{}", violations.join("\n"));
}
