//! App autoscaling and metrics through `/v2` (v2.md §5, §7.1 `scale`, §9 `Metrics` and
//! `AppStatus`, §11.1 cluster metrics, §11.2 `metrics` and `metrics push`, §11.4 machine
//! metrics; plan `cluster/app/scaling.md`, `cluster/app.md`). Rubric records are named in each
//! test's doc comment; `[B]` marks a record `docs/testing/BETA-BLOCKERS.md` lists as a launch
//! blocker. The helpers (`Lab`, the plan's arithmetic, the scripted load) are in
//! `support/v2_autoscaling.rs`; the fake runtime's `set_memory`, `set_memory_default` and
//! `set_stats_failing` were added to `support/fakes.rs` for these tests.
//!
//! The autoscaled count is `AppStatus.desired_pods`. The harness evaluates every 250 ms and
//! samples an autoscaled pod at the same pace, so a decision shows within about a second; every
//! test that measures a cooldown allows 0.35 s for the polling and says so.
//!
//! Tests share six address lanes (test ids 104-109) and at most three clusters run at once.
//! Each test says where its negative control is: a differential control in the same test (the
//! same input with the one property switched, which must give the other outcome) or the
//! mutation that the assertion would catch.

#[path = "support/v2_autoscaling.rs"]
mod asc;
mod support;

use asc::*;
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::v2::*;
use support::wait_until;

const SLACK: f64 = 0.35;

fn feq(v: &Value, x: f64) -> bool {
    v.as_f64().is_some_and(|f| (f - x).abs() < 1e-9)
}

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

// ═════════════════════════════ declaration ═════════════════════════════

/// EDGE-301 [B] (declaration), COR-301 [B] (defaults), IDM-301 [B] (the count is runtime
/// state). An `Autoscale` deploy starts at `min`, stores the default rule and cooldowns
/// explicitly, defaults `min` to 1 and never goes below `min` while idle. Negative control: the
/// two apps differ only in `min` and start at different counts (a build that always starts at
/// 1, or at `max`, fails one of them).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge301_an_autoscale_deploy_starts_at_min_and_stores_its_defaults() {
    let lab = Lab::one(0).await;
    let api = lab.api();
    let r0 = lab.revision().await;
    let d = api
        .deploy(asvc("web", 0.1, 32).set("scale", json!({"min": 3, "max": 6})))
        .await
        .ok();
    assert_eq!(d["action"], json!("created"));
    assert_eq!(d["revision"].as_u64(), Some(r0 + 1));
    lab.wait_running("web", 3, 30).await;
    let st = lab.status("web").await;
    assert_eq!(st["desired_pods"], json!(3), "starts at min: {st}");
    assert_eq!(st["running_pods"], json!(3));
    assert_eq!(st["pending_pods"], json!(0));

    let app = api.get_app("web").await.ok();
    let sc = &app["scale"];
    assert_eq!(sc["min"], json!(3));
    assert_eq!(sc["max"], json!(6));
    let rules = sc["rules"].as_array().expect("rules stored explicitly");
    assert_eq!(rules.len(), 1, "the default rule is stored: {sc}");
    assert_eq!(rules[0]["type"], json!("cpu"));
    assert!(
        feq(&rules[0]["target"], 70.0),
        "default cpu target 70: {sc}"
    );
    assert_eq!(sc["scale_up_cooldown"], json!(30_000));
    assert_eq!(sc["scale_down_cooldown"], json!(300_000));

    // `min` omitted: 1.
    api.deploy(asvc("low", 0.1, 32).set("scale", json!({"max": 4})))
        .await
        .ok();
    lab.wait_running("low", 1, 30).await;
    let low = api.get_app("low").await.ok();
    assert_eq!(low["scale"]["min"], json!(1), "min defaults to 1: {low}");
    assert_eq!(low["scale"]["max"], json!(4));

    // Idle (no CPU use): the CPU rule asks for 0, the count stays at min, never below.
    lab.stays_at("web", 3, secs(3)).await;
    lab.stays_at("low", 1, secs(1)).await;
    // Control: the two apps started at different counts.
    assert_ne!(lab.desired("web").await, lab.desired("low").await);
    // The count is not part of the declaration.
    assert!(app["scale"].get("current").is_none() && app["scale"].get("replicas").is_none());
    lab.shutdown().await;
}

fn bad(scale: Value) -> AppJson {
    with_scale(asvc("bad", 0.1, 32), scale)
}
fn bad_mp(scale: Value) -> AppJson {
    let mut a = bad(scale);
    a.0["pod_spec"]["metrics_port"] = json!(9100);
    a
}

/// EDGE-301 [B], EDGE-010: invalid policies are refused whole, each as `invalid` with its path,
/// the revision unchanged and nothing created, also inside a batch; the accepted table shows
/// the boundary. Negative control: every refused row has an accepted neighbour that differs in
/// the one refused field (min 0 with a CPU rule only vs with an external total; target 101 vs
/// 100; target 0 vs a positive one), so a build that skips a check accepts a refused row.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge301_invalid_policies_are_refused_with_their_path() {
    let lab = Lab::one(1).await;
    let api = lab.api();
    let ext = || r_ext("jobs", 5.0, 60_000);
    let rows: Vec<(&str, AppJson, Option<&str>)> = vec![
        (
            "min 0 with the default rule",
            bad(json!({"min": 0, "max": 3})),
            Some("scale.min"),
        ),
        (
            "min 0 with a CPU rule only",
            bad(json!({"min": 0, "max": 3, "rules": [r_cpu(70.0)]})),
            Some("scale.min"),
        ),
        (
            "min 0 with a memory rule only",
            bad(json!({"min": 0, "max": 3, "rules": [r_mem(70.0)]})),
            Some("scale.min"),
        ),
        (
            "min 0 with an external MEAN rule",
            bad(json!({"min": 0, "max": 3,
                       "rules": [r_custom("q", 10.0, "mean", "external", 60_000)]})),
            Some("scale.min"),
        ),
        (
            "min 0 with an app-sourced total rule",
            bad_mp(json!({"min": 0, "max": 3,
                          "rules": [r_custom("q", 10.0, "total", "app", 60_000)]})),
            Some("scale.min"),
        ),
        (
            "min greater than max",
            bad(json!({"min": 3, "max": 2})),
            Some("scale.min"),
        ),
        (
            "max 0 (with min 0)",
            bad(json!({"min": 0, "max": 0, "rules": [ext()]})),
            Some("scale.max"),
        ),
        (
            "cpu target 0",
            bad(json!({"max": 3, "rules": [r_cpu(0.0)]})),
            Some("scale.rules[0].target"),
        ),
        (
            "cpu target 101",
            bad(json!({"max": 3, "rules": [r_cpu(101.0)]})),
            Some("scale.rules[0].target"),
        ),
        (
            "cpu target negative",
            bad(json!({"max": 3, "rules": [r_cpu(-5.0)]})),
            Some("scale.rules[0].target"),
        ),
        (
            "memory target 0",
            bad(json!({"max": 3, "rules": [r_mem(0.0)]})),
            Some("scale.rules[0].target"),
        ),
        (
            "memory target 100.5",
            bad(json!({"max": 3, "rules": [r_mem(100.5)]})),
            Some("scale.rules[0].target"),
        ),
        (
            "custom target -1",
            bad(json!({"max": 3, "rules": [r_ext("q", -1.0, 60_000)]})),
            Some("scale.rules[0].target"),
        ),
        (
            "custom target 0",
            bad(json!({"max": 3, "rules": [r_ext("q", 0.0, 60_000)]})),
            Some("scale.rules[0].target"),
        ),
        (
            "two cpu rules",
            bad(json!({"max": 3, "rules": [r_cpu(50.0), r_cpu(60.0)]})),
            Some("scale.rules[1].type"),
        ),
        (
            "two memory rules",
            bad(json!({"max": 3, "rules": [r_mem(50.0), r_mem(60.0)]})),
            Some("scale.rules[1].type"),
        ),
        (
            "the same custom name twice",
            bad(json!({"max": 3, "rules": [r_ext("q", 5.0, 60_000), r_ext("q", 6.0, 60_000)]})),
            Some("scale.rules[1].name"),
        ),
        (
            "empty rules",
            bad(json!({"max": 3, "rules": []})),
            Some("scale.rules"),
        ),
        (
            "scale up cooldown 0",
            bad(json!({"max": 3, "scale_up_cooldown": 0})),
            Some("scale.scale_up_cooldown"),
        ),
        (
            "scale down cooldown 0",
            bad(json!({"max": 3, "scale_down_cooldown": 0})),
            Some("scale.scale_down_cooldown"),
        ),
        (
            "app source without metrics_port",
            bad(json!({"max": 3, "rules": [r_custom("q", 5.0, "total", "app", 60_000)]})),
            Some("scale.rules[0].source"),
        ),
        (
            "max_age 0",
            bad(json!({"max": 3, "rules": [r_ext("q", 5.0, 0)]})),
            Some("scale.rules[0].max_age"),
        ),
        (
            "bad custom name",
            bad(json!({"max": 3, "rules": [r_ext("9bad", 5.0, 60_000)]})),
            Some("scale.rules[0].name"),
        ),
        (
            "cpu rule carrying a name",
            bad(json!({"max": 3, "rules": [{"type": "cpu", "target": 50, "name": "x"}]})),
            Some("scale.rules[0].name"),
        ),
        (
            "custom rule without a name",
            bad(json!({"max": 3, "rules": [{"type": "custom", "target": 5,
                                            "source": "external"}]})),
            Some("scale.rules[0].name"),
        ),
        (
            "negative cooldown",
            bad(json!({"max": 3, "scale_down_cooldown": -1})),
            None,
        ),
        ("max missing", bad(json!({"min": 1})), None),
        ("boolean scale", bad(json!(true)), None),
        ("negative fixed scale", bad(json!(-1)), None),
        ("string scale", bad(json!("3")), None),
        ("fractional scale", bad(json!(1.5)), None),
        (
            "unknown field in the policy",
            bad(json!({"max": 3, "burst": 2})),
            None,
        ),
        (
            "unknown rule type",
            bad(json!({"max": 3, "rules": [{"type": "disk", "target": 50}]})),
            None,
        ),
        (
            "target as a string",
            bad(json!({"max": 3, "rules": [{"type": "cpu", "target": "50"}]})),
            None,
        ),
    ];
    let rev = lab.revision().await;
    for (label, app, path) in rows {
        let r = api.deploy(app).await;
        let e = r.expect_error(400, "invalid");
        if let Some(p) = path {
            assert_eq!(e.path.as_deref(), Some(p), "{label}: {}", r.summary());
        }
        assert_eq!(
            lab.revision().await,
            rev,
            "{label}: a refused deploy moved the revision"
        );
        assert_eq!(
            api.get_app("bad").await.status,
            404,
            "{label}: a refused deploy created the app"
        );
    }

    // A refused app inside a batch commits nothing, the valid one included.
    let r = api
        .deploy_batch(vec![
            asvc("fine", 0.1, 32).build(),
            bad(json!({"min": 3, "max": 2})).build(),
        ])
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some("apps[1].scale.min"),
        "{}",
        r.summary()
    );
    assert_eq!(api.get_app("fine").await.status, 404);
    assert_eq!(lab.revision().await, rev);

    // The accepted neighbours (control: each differs from a refused row in one field).
    let accepted: Vec<(&str, Value, u64)> = vec![
        (
            "min 0 with an external total",
            json!({"min": 0, "max": 3, "rules": [ext()]}),
            0,
        ),
        (
            "min 0 with an external total and cpu",
            json!({"min": 0, "max": 3, "rules": [ext(), r_cpu(70.0)]}),
            0,
        ),
        (
            "min 1 with one cpu rule at 100",
            json!({"min": 1, "max": 3, "rules": [r_cpu(100.0)]}),
            1,
        ),
        ("min equal to max", json!({"min": 2, "max": 2}), 2),
        (
            "memory target 100",
            json!({"min": 1, "max": 3, "rules": [r_mem(100.0)]}),
            1,
        ),
        (
            "cpu, memory and a custom rule",
            json!({"min": 1, "max": 3, "rules": [r_cpu(50.0), r_mem(60.0), r_ext("q", 5.0, 1)]}),
            1,
        ),
        (
            "a one-millisecond cooldown",
            json!({"max": 2, "scale_up_cooldown": 1,
                                               "scale_down_cooldown": 1}),
            1,
        ),
        (
            "app source with metrics_port",
            json!({"min": 1, "max": 3,
                   "rules": [r_custom("q", 5.0, "total", "app", 60_000)]}),
            1,
        ),
    ];
    for (i, (label, scale, want)) in accepted.into_iter().enumerate() {
        let id = format!("acc-{i}");
        let app = with_scale(asvc(&id, 0.1, 32), scale);
        let mut app = app;
        app.0["pod_spec"]["metrics_port"] = json!(9100);
        let d = api.deploy(app).await.ok();
        assert_eq!(d["action"], json!("created"), "{label}");
        assert_eq!(lab.desired(&id).await, want, "{label}: starts at min");
    }
    assert_eq!(
        lab.revision().await,
        rev + 8,
        "one revision per accepted app"
    );
    lab.shutdown().await;
}

// ═════════════════════════════ the formula ═════════════════════════════

struct Row {
    id: &'static str,
    n: u32,
    min: u32,
    max: u32,
    rules: Vec<Value>,
    /// CPU millicores and memory bytes every pod reports.
    cpu: u64,
    mem: u64,
    /// App-wide samples pushed before the policy is switched on.
    globals: Vec<(&'static str, f64)>,
    /// Per-pod samples (name, value per slot); each one is pushed `dup` times with the same
    /// timestamp.
    per_pod: Vec<(&'static str, Vec<f64>)>,
    dup: usize,
    want: u64,
    note: &'static str,
}

const REQ_CPU: u64 = 200; // millicores: `asvc(.., 0.2, ..)`
const REQ_MEM: u64 = 64 * MIB;

fn table() -> Vec<Row> {
    let c = REQ_CPU;
    let m = REQ_MEM;
    let cl = |x: u64, min: u64, max: u64| clamp(x, min, max);
    let mut rows = Vec::new();
    let mut row = |id, n, min, max, rules, cpu, mem, want, note| {
        rows.push(Row {
            id,
            n,
            min,
            max,
            rules,
            cpu,
            mem,
            globals: vec![],
            per_pod: vec![],
            dup: 1,
            want,
            note,
        });
    };
    // (a) CPU only, 4 pods, min 1, max 10.
    row(
        "r01",
        4,
        1,
        10,
        vec![r_cpu(70.0)],
        140,
        16 * MIB,
        cl(rec_usage(4, 140, c, 70), 1, 10),
        "mean exactly at target: no change",
    );
    row(
        "r02",
        4,
        1,
        10,
        vec![r_cpu(70.0)],
        141,
        16 * MIB,
        cl(rec_usage(4, 141, c, 70), 1, 10),
        "70.5 % recommends 5 (ceil, not floor)",
    );
    row(
        "r03",
        4,
        1,
        10,
        vec![r_cpu(70.0)],
        168,
        16 * MIB,
        cl(rec_usage(4, 168, c, 70), 1, 10),
        "84 % recommends 5",
    );
    row(
        "r04",
        4,
        1,
        10,
        vec![r_cpu(70.0)],
        70,
        16 * MIB,
        cl(rec_usage(4, 70, c, 70), 1, 10),
        "35 % recommends 2",
    );
    row(
        "r05",
        4,
        1,
        10,
        vec![r_cpu(70.0)],
        0,
        16 * MIB,
        cl(0, 1, 10),
        "no load: min",
    );
    row(
        "r06",
        4,
        1,
        10,
        vec![r_cpu(100.0)],
        200,
        16 * MIB,
        cl(rec_usage(4, 200, c, 100), 1, 10),
        "target 100, exactly at it",
    );
    row(
        "r07",
        4,
        1,
        10,
        vec![r_cpu(100.0)],
        202,
        16 * MIB,
        cl(rec_usage(4, 202, c, 100), 1, 10),
        "target 100, above it by one millicore",
    );
    // (b) several rules: the highest recommendation wins, then the clamp.
    let multi = |max_age| {
        vec![
            r_cpu(70.0),
            r_mem(80.0),
            r_custom("load", 100.0, "mean", "external", max_age),
        ]
    };
    let hi = rec_usage(4, 100, c, 70)
        .max(rec_usage(4, m, m, 80))
        .max(ceil_div(4 * 250, 100));
    assert_eq!(hi, 10);
    row(
        "r08",
        4,
        1,
        10,
        multi(60_000),
        100,
        m,
        cl(hi, 1, 10),
        "three rules, custom wins",
    );
    row(
        "r09",
        4,
        1,
        8,
        multi(60_000),
        100,
        m,
        cl(hi, 1, 8),
        "the same, clamped to max 8",
    );
    row(
        "r10",
        4,
        3,
        10,
        multi(60_000),
        20,
        m / 10,
        cl(
            rec_usage(4, 20, c, 70)
                .max(rec_usage(4, m / 10, m, 80))
                .max(ceil_div(40, 100)),
            3,
            10,
        ),
        "all low: clamped up to min 3",
    );
    // (c) memory only.
    row(
        "r11",
        3,
        1,
        10,
        vec![r_mem(80.0)],
        20,
        80_530_637,
        cl(rec_usage(3, 80_530_637, m, 80), 1, 10),
        "120 % memory at target 80 recommends 5",
    );
    // (d) values that must never leave min..max.
    row(
        "r12",
        3,
        1,
        8,
        vec![r_cpu(70.0)],
        10_000_000_000,
        16 * MIB,
        8,
        "enormous CPU: max",
    );
    row(
        "r13",
        3,
        2,
        6,
        vec![r_ext("q", 100.0, 60_000)],
        0,
        16 * MIB,
        2,
        "negative sample: min",
    );
    // (e) custom metrics: mean over pods, one value per pod, a global value once.
    row(
        "r14",
        3,
        1,
        12,
        vec![r_custom("m", 100.0, "mean", "external", 60_000)],
        0,
        16 * MIB,
        cl(ceil_div(3 * 200, 100), 1, 12),
        "mean of 200, 100, 300 at 3 pods: 6",
    );
    row(
        "r15",
        3,
        1,
        20,
        vec![r_ext("t", 100.0, 60_000)],
        0,
        16 * MIB,
        cl(ceil_div(600, 100), 1, 20),
        "three pods x 200 pushed three times each: 6, not 18",
    );
    row(
        "r16",
        3,
        1,
        40,
        vec![r_ext("qd", 100.0, 60_000)],
        0,
        16 * MIB,
        cl(ceil_div(1000, 100), 1, 40),
        "a global queue of 1000 counts once: 10, not 30",
    );
    row(
        "r17",
        3,
        1,
        10,
        vec![r_ext("q", 100.0, 60_000)],
        0,
        16 * MIB,
        1,
        "another metric's value is invisible: q=100 recommends 1, 'other'=1000 is ignored",
    );
    rows[10].mem = 80_530_637;
    rows[7].globals = vec![("load", 250.0)];
    rows[8].globals = vec![("load", 250.0)];
    rows[9].globals = vec![("load", 10.0)];
    rows[12].globals = vec![("q", -50.0)];
    rows[13].per_pod = vec![("m", vec![200.0, 100.0, 300.0])];
    rows[14].per_pod = vec![("t", vec![200.0, 200.0, 200.0])];
    rows[14].dup = 3;
    rows[15].globals = vec![("qd", 1000.0)];
    rows[16].globals = vec![("q", 100.0), ("other", 1000.0)];
    rows
}

/// COR-301 [B], COR-302 [B], EDGE-301 [B]: the count is `clamp(max over rules of ceil(n x mean
/// / target), min, max)` for a table of 17 loads (CPU, memory, several rules, per-pod and
/// app-wide custom values, enormous and negative values), computed by the test from the plan's
/// formula; it never leaves `[min, max]` at any sample; every row that must change does (19
/// changes in all are required). Cooldowns are 120 s so each row decides once.
/// Negative control: the oracle rows r02 (70.5 %) and r07 (one millicore above) are exactly the
/// rows a floor, a `>=` or a rounding tolerance gets wrong; r15 and r16 fail a build that sums
/// every received sample.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_the_count_follows_the_plan_formula() {
    let lab = Lab::one_sized(2, &Size::big()).await;
    let api = lab.api();
    let rows = table();
    // Fixed counts first, so every row starts at its own `n`.
    let fixed: Vec<Value> = rows
        .iter()
        .map(|r| asvc(r.id, 0.2, 64).scale(r.n).build())
        .collect();
    let dep = api.deploy_batch(fixed).await.ok();
    for r in &rows {
        lab.wait_running(r.id, r.n as u64, 60).await;
        lab.cpu(r.id, r.cpu);
        lab.mem(r.id, r.mem);
    }
    let _ = dep;
    // Samples that need the app to exist (and per-pod ones its pod ids).
    for r in &rows {
        for (name, v) in &r.globals {
            lab.push(r.id, name, *v).await;
        }
        if !r.per_pod.is_empty() {
            let ids = lab.pod_ids(r.id).await;
            let ts = now_ms_i64();
            for (name, vals) in &r.per_pod {
                for (slot, v) in vals.iter().enumerate() {
                    for _ in 0..r.dup {
                        lab.push_pod(r.id, name, *v, &ids[slot], Some(ts)).await;
                    }
                }
            }
        }
    }
    // Switch every app to its policy in one commit.
    let policies: Vec<Value> = rows
        .iter()
        .map(|r| {
            with_scale(
                asvc(r.id, 0.2, 64),
                policy(r.min, r.max, r.rules.clone(), 120_000, 120_000),
            )
            .build()
        })
        .collect();
    api.deploy_batch(policies).await.ok();
    let changing = rows.iter().filter(|r| r.want != r.n as u64).count();
    assert!(
        changing >= 12,
        "a vacuous table: only {changing} rows change"
    );

    let start = Instant::now();
    let mut stable_since: Option<Instant> = None;
    loop {
        let mut got = Vec::new();
        for r in &rows {
            let n = lab.desired(r.id).await;
            assert!(
                (r.min as u64..=r.max as u64).contains(&n),
                "{}: count {n} left [{}, {}]",
                r.id,
                r.min,
                r.max
            );
            got.push(n);
        }
        if rows.iter().zip(&got).all(|(r, n)| r.want == *n) {
            let since = *stable_since.get_or_insert_with(Instant::now);
            if since.elapsed() > secs(4) {
                break;
            }
        } else {
            stable_since = None;
        }
        if start.elapsed() > secs(60) {
            let table: Vec<String> = rows
                .iter()
                .zip(&got)
                .map(|(r, n)| format!("{} ({}): want {} got {n}", r.id, r.note, r.want))
                .collect();
            panic!("the table did not settle:\n{}", table.join("\n"));
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    lab.shutdown().await;
}

fn now_ms_i64() -> i64 {
    nabedra_container_apps::types::now_ms()
}

// ═════════════════════════════ cooldowns ═════════════════════════════

/// COR-301 [B] (cooldowns delay a commit but never change its value), FT-301 [B] (a change
/// waits its direction's cooldown after the previous change). Up cooldown 2 s, down cooldown
/// 4 s, measured: the first change is not delayed, the next scale-up comes 2 s later, the
/// scale-down 4 s after that, each with the value the formula gives (1 -> 2 -> 4 -> 1).
/// Negative control: the two gaps differ (2 s and 4 s), so a build with one cooldown, none, or
/// the wrong direction fails one bound; the values are the formula's, not shortened or capped.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_scale_up_waits_the_up_cooldown_and_scale_down_the_down_cooldown() {
    let lab = Lab::one(3).await;
    lab.put(with_scale(
        asvc("cd", 0.2, 32),
        policy(1, 4, vec![r_cpu(50.0)], 2_000, 4_000),
    ))
    .await;
    lab.wait_running("cd", 1, 30).await;
    lab.cpu("cd", 200); // 100 % of the request: ceil(1 x 100 / 50) = 2
    let up = lab.watch("cd", secs(20), |t| t.last() == Some(4)).await;
    assert_eq!(
        up.counts(),
        vec![1, 2, 4],
        "values follow the formula: {up:?}"
    );
    let first = up.first_at(2).unwrap().as_secs_f64();
    assert!(
        first < 3.0,
        "the first change is not delayed by a cooldown: {first} s"
    );
    let gap_up = up.gaps()[1];
    assert!(
        (2.0 - SLACK..=2.0 + 2.0).contains(&gap_up),
        "second scale-up {gap_up} s after the first (up cooldown 2 s): {up:?}"
    );
    lab.cpu("cd", 20); // 10 %: ceil(4 x 10 / 50) = 1
    let down = lab.watch("cd", secs(20), |t| t.last() == Some(1)).await;
    assert_eq!(down.counts(), vec![4, 1], "{down:?}");
    let gap_down = down.first_at(1).unwrap().as_secs_f64();
    assert!(
        (4.0 - SLACK..=4.0 + 2.0).contains(&gap_down),
        "scale-down {gap_down} s after the last change (down cooldown 4 s): {down:?}"
    );
    lab.shutdown().await;
}

// ═════════════════════════════ missing and stale data ═════════════════════════════

/// COR-303 [B]: a rule without fresh data never lets the app shrink. (a) a custom rule never
/// reported: 4 pods at 20 % CPU stay 4 for 6 s although the CPU rule alone asks for 2; (b) a
/// sample that goes stale after `max_age` stops counting: no shrink, but a scale-up on the CPU
/// rule goes through (140 % -> 8) and when the sample resumes the app shrinks; (c) a sample
/// that arrives already older than `max_age` (its timestamp) is ignored both ways; (d) a CPU
/// rule whose pods report nothing: no change; (e) two of four pods silent: no change.
/// Negative control in each: the same app shrinks as soon as the missing data is supplied
/// (the push, un-silencing), so the stillness was the rule's doing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor303_missing_or_stale_data_never_shrinks_the_app() {
    let lab = Lab::one(4).await;
    let pol = || {
        policy(
            1,
            10,
            vec![r_cpu(70.0), r_ext("queue", 100.0, 2_000)],
            500,
            500,
        )
    };
    // Four pods each, at 20 % CPU (the CPU rule alone asks for ceil(4 x 20 / 70) = 2).
    for id in ["a", "b", "c", "d", "e"] {
        lab.put(asvc(id, 0.2, 32).scale(4)).await;
    }
    for id in ["a", "b", "c", "d", "e"] {
        lab.wait_running(id, 4, 40).await;
        lab.cpu(id, 40);
    }
    // (d) and (e): their pods report nothing from the start.
    lab.silence("d", true);
    lab.c.world.set_stats_failing("e/main/2", true);
    lab.c.world.set_stats_failing("e/main/3", true);
    for id in ["a", "b", "c"] {
        lab.put(with_scale(asvc(id, 0.2, 32), pol())).await;
    }
    lab.put(with_scale(
        asvc("d", 0.2, 32),
        policy(1, 10, vec![r_cpu(70.0)], 500, 500),
    ))
    .await;
    lab.put(with_scale(
        asvc("e", 0.2, 32),
        policy(1, 10, vec![r_cpu(70.0)], 500, 500),
    ))
    .await;

    // (a) the queue was never pushed.
    lab.stays_at("a", 4, secs(6)).await;
    // (d) no observation at all, (e) half the pods silent.
    lab.stays_at("d", 4, secs(1)).await;
    lab.stays_at("e", 4, secs(1)).await;

    // Controls (a), (d), (e): supply the data and the app shrinks.
    lab.push("a", "queue", 100.0).await;
    lab.wait_desired("a", 2, 15).await;
    lab.silence("d", false);
    lab.wait_desired("d", 2, 15).await;
    lab.c.world.set_stats_failing("e/main/2", false);
    lab.c.world.set_stats_failing("e/main/3", false);
    lab.wait_desired("e", 2, 15).await;

    // (b) a fresh sample keeps the count (queue 400 asks for 4), then goes stale after 2 s.
    lab.push("b", "queue", 400.0).await;
    lab.stays_at("b", 4, secs(1)).await;
    tokio::time::sleep(secs(2)).await; // stale now
    lab.stays_at("b", 4, secs(5)).await;
    lab.cpu("b", 280); // 140 %: ceil(4 x 140 / 70) = 8
    lab.wait_desired("b", 8, 15).await;
    lab.cpu("b", 40);
    lab.push("b", "queue", 100.0).await; // resumed: max(ceil(8 x 20 / 70) = 3, 1) = 3
    lab.wait_desired("b", 3, 15).await;

    // (c) a sample older than max_age by its own timestamp: ignored, up and down.
    let old = now_ms_i64() - 10_000;
    lab.push_pod_app("c", "queue", 1000.0, Some(old)).await;
    lab.stays_at("c", 4, secs(4)).await;
    lab.push("c", "queue", 1000.0).await; // fresh: ceil(1000 / 100) = 10
    lab.wait_desired("c", 10, 15).await;
    lab.shutdown().await;
}

impl Lab {
    /// An app-wide sample with an explicit timestamp (milliseconds).
    async fn push_pod_app(&self, app: &str, name: &str, value: f64, timestamp: Option<i64>) {
        self.push_via(0, app, name, value, None, timestamp)
            .await
            .ok();
    }
}

// ═════════════════════════════ redeploys keep the count ═════════════════════════════

/// App `id` (0.2 cores, 32 MiB) at exactly 6 pods under `up_ms`/`down_ms` cooldowns, then held
/// at 50 % of its request (steady for a target of 50). Returns when the 6 was first seen.
async fn reach_six(lab: &Lab, id: &str, up_ms: u64, down_ms: u64) -> Instant {
    lab.put(asvc(id, 0.2, 32).scale(3)).await;
    lab.wait_running(id, 3, 30).await;
    lab.cpu(id, 200);
    lab.put(with_scale(
        asvc(id, 0.2, 32),
        policy(1, 10, vec![r_cpu(50.0)], up_ms, down_ms),
    ))
    .await;
    lab.wait_desired(id, 6, 15).await;
    let t0 = Instant::now();
    lab.cpu(id, 100);
    lab.wait_running(id, 6, 30).await;
    t0
}

/// IDM-301 [B]: identical redeploys, 20 in a row and 5 rounds of 3 at once, change neither the
/// count, the revision, any pod, nor the cooldown clock: the scale-down that the load asks for
/// right after still comes one down-cooldown (8 s) after the autoscaler's own last change, not
/// after the redeploys. Negative control: a build that resets the count to `min` fails the
/// count (6); one that restarts the clock at each deploy fails the upper bound of the timing
/// (the redeploys end about 3 s after the change, so a reset would show the scale-down no
/// earlier than 11 s).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm301_identical_redeploys_change_nothing_and_keep_the_cooldown() {
    let lab = Lab::one(5).await;
    let api = lab.api();
    let pol = policy(1, 10, vec![r_cpu(50.0)], 3_000, 8_000);
    let t0 = reach_six(&lab, "same", 3_000, 8_000).await;
    let spec = || with_scale(asvc("same", 0.2, 32), pol.clone());
    let rev = lab.revision().await;
    let pods = lab.pod_ids("same").await;
    let containers = lab.slot_ids("same");
    let created = lab.c.world.containers().len();
    for _ in 0..20 {
        let d = api.deploy(spec()).await.ok();
        assert_eq!(d["action"], json!("unchanged"));
        assert_eq!(d["revision"].as_u64(), Some(rev));
    }
    for _ in 0..5 {
        let (a, b, c) = tokio::join!(api.deploy(spec()), api.deploy(spec()), api.deploy(spec()));
        for r in [a, b, c] {
            let d = r.ok();
            assert_eq!(d["action"], json!("unchanged"));
            assert_eq!(d["revision"].as_u64(), Some(rev));
        }
    }
    assert_eq!(lab.desired("same").await, 6);
    assert_eq!(lab.revision().await, rev);
    assert_eq!(lab.pod_ids("same").await, pods, "pod ids unchanged");
    assert_eq!(lab.slot_ids("same"), containers, "no container touched");
    assert_eq!(
        lab.c.world.containers().len(),
        created,
        "no container created"
    );
    assert!(
        t0.elapsed() < secs(6),
        "the redeploys took {:?}",
        t0.elapsed()
    );

    lab.cpu("same", 20); // 10 %: ceil(6 x 10 / 50) = 2
    let tl = lab.watch("same", secs(20), |t| t.last() == Some(2)).await;
    assert_eq!(tl.counts(), vec![6, 2], "{tl:?}");
    let at = (tl.start + tl.first_at(2).unwrap())
        .duration_since(t0)
        .as_secs_f64();
    assert!(
        (8.0 - SLACK..=8.0 + 2.5).contains(&at),
        "scale-down {at} s after the change that set the clock (down cooldown 8 s)"
    );
    lab.shutdown().await;
}

/// IDM-301 [B]: a deploy that changes the policy keeps the current count inside the new bounds
/// and clamps it only outside them, in the commit of the policy change (read right after the
/// answer); no pod restarts for it; a rules-only change keeps the count; a PodSpec change rolls
/// out at the current count. Negative control: the four steps end at four different counts
/// (6, 7, 4, 4) and a build that resets the count to `min` (1), to `max`, or that keeps the
/// count unclamped (7 or 6 after step 3) fails one of them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm301_a_policy_change_keeps_the_count_inside_the_new_bounds() {
    let lab = Lab::one(0).await;
    let api = lab.api();
    reach_six(&lab, "pc", 3_000, 60_000).await;
    let long = |min, max, rules: Vec<Value>| {
        with_scale(asvc("pc", 0.2, 32), policy(min, max, rules, 60_000, 60_000))
    };
    let mut ids = lab.slot_ids("pc");
    let mut rev = lab.revision().await;

    // 1. max 10 -> 8: 6 is inside.
    let d = api.deploy(long(1, 8, vec![r_cpu(50.0)])).await.ok();
    assert_eq!(d["action"], json!("updated"));
    assert_eq!(d["revision"].as_u64(), Some(rev + 1));
    rev += 1;
    assert_eq!(lab.desired("pc").await, 6, "inside the new bounds: kept");
    // 2. min 1 -> 7: 6 is below it; it becomes 7 in the same commit.
    api.deploy(long(7, 8, vec![r_cpu(50.0)])).await.ok();
    rev += 1;
    assert_eq!(lab.desired("pc").await, 7, "below the new min: min");
    lab.wait_running("pc", 7, 30).await;
    // 3. min 1, max 4: 7 is above it; it becomes 4.
    api.deploy(long(1, 4, vec![r_cpu(50.0)])).await.ok();
    rev += 1;
    assert_eq!(lab.desired("pc").await, 4, "above the new max: max");
    lab.wait_running("pc", 4, 30).await;
    // 4. rules only: the count stays (steady load, long cooldown).
    api.deploy(long(1, 4, vec![r_cpu(50.0), r_mem(90.0)]))
        .await
        .ok();
    rev += 1;
    assert_eq!(lab.desired("pc").await, 4);
    lab.stays_at("pc", 4, secs(3)).await;
    assert_eq!(lab.revision().await, rev, "one revision per policy change");
    // No pod restarted for any of it: the slots that survive kept their containers.
    let now = lab.slot_ids("pc");
    for (slot, id) in &now {
        assert_eq!(ids.get(slot), Some(id), "slot {slot} was recreated");
    }
    ids = now;

    // 5. A PodSpec change rolls out at the current count (4).
    let status = lab.status("pc").await;
    let g = status["generation"].as_u64().unwrap();
    let d = api
        .deploy(with_scale(
            asvc("pc", 0.2, 32).image("fixture/web:2"),
            policy(1, 4, vec![r_cpu(50.0), r_mem(90.0)], 60_000, 60_000),
        ))
        .await
        .ok();
    assert_eq!(d["changes"][0]["requires_rollout"], json!(true), "{d}");
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let st = lab.status("pc").await;
    assert_eq!(st["desired_pods"], json!(4));
    assert_eq!(st["generation"].as_u64(), Some(g + 1));
    lab.wait_running("pc", 4, 40).await;
    let after = lab.slot_ids("pc");
    assert_eq!(after.len(), 4);
    for (slot, id) in &after {
        assert_ne!(
            ids.get(slot),
            Some(id),
            "slot {slot} still runs the old container"
        );
    }
    lab.shutdown().await;
}

/// IDM-301 [B], COR-038: a fixed scale becomes an Autoscale at the current count clamped into
/// the bounds (3 -> min 5 -> 5; autoscaling is live: it climbs to max under load); an Autoscale
/// becomes a fixed count exactly (2) and stops reacting to load (stays 2 for 4 s under the load
/// that made it climb); switching back starts from the current 2. Negative control: the same
/// load moved the autoscaled app from 5 to 8 before the switch, so the stillness afterwards is
/// the fixed scale's doing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm301_switching_between_fixed_and_autoscale() {
    let lab = Lab::one(1).await;
    let api = lab.api();
    lab.put(asvc("sw", 0.2, 32).scale(3)).await;
    lab.wait_running("sw", 3, 30).await;
    lab.cpu("sw", 200); // 100 %
    api.deploy(with_scale(
        asvc("sw", 0.2, 32),
        policy(5, 8, vec![r_cpu(50.0)], 500, 60_000),
    ))
    .await
    .ok();
    assert_eq!(lab.desired("sw").await, 5, "fixed 3 -> Autoscale(min 5): 5");
    lab.wait_desired("sw", 8, 20).await; // autoscaling is live
    let d = api.deploy(asvc("sw", 0.2, 32).scale(2)).await.ok();
    assert_eq!(d["action"], json!("updated"));
    assert_eq!(
        lab.desired("sw").await,
        2,
        "Autoscale -> fixed 2: exactly 2"
    );
    assert_eq!(api.get_app("sw").await.ok()["scale"], json!(2));
    lab.stays_at("sw", 2, secs(4)).await;
    lab.wait_running("sw", 2, 30).await;
    // Back to a policy: starts from the current count (inside 1..6).
    api.deploy(with_scale(
        asvc("sw", 0.2, 32),
        policy(1, 6, vec![r_cpu(50.0)], 500, 60_000),
    ))
    .await
    .ok();
    assert_eq!(lab.desired("sw").await, 2, "fixed 2 -> Autoscale(1..6): 2");
    lab.wait_desired("sw", 6, 20).await;
    lab.shutdown().await;
}

/// IDM-301 [B], COR-205 [B] (the autoscaled count is runtime state), CON-007: the autoscaler's
/// changes never move the cluster revision or the app's history; an unrelated redeploy (a label)
/// adds one revision and keeps the count without restarting a pod; a change that rolls pods out
/// (env) keeps the count and rolls out at it; stop and start keep it. Negative control: the
/// label deploy is the only step that moves the revision (+1) and the autoscaler's four changes
/// before it do not, so a build that commits a revision per count change fails the first
/// equality.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm301_the_count_is_runtime_state_not_a_revision() {
    let lab = Lab::one(2).await;
    let api = lab.api();
    lab.put(asvc("rt", 0.2, 32).scale(2)).await;
    lab.wait_running("rt", 2, 30).await;
    lab.cpu("rt", 200);
    let pol = policy(1, 6, vec![r_cpu(50.0)], 500, 60_000);
    api.deploy(with_scale(asvc("rt", 0.2, 32), pol.clone()))
        .await
        .ok();
    let rev = lab.revision().await;
    let hist = api.get("/v2/apps/rt/history").await.ok()["items"]
        .as_array()
        .unwrap()
        .len();
    assert_eq!(hist, 2, "the fixed deploy and the policy deploy");
    lab.wait_desired("rt", 6, 20).await; // 2 -> 4 -> 6: two autoscaler changes
    lab.cpu("rt", 100);
    lab.wait_running("rt", 6, 30).await;
    assert_eq!(
        lab.revision().await,
        rev,
        "autoscaler changes move no revision"
    );
    let h = api.get("/v2/apps/rt/history").await.ok();
    assert_eq!(h["items"].as_array().unwrap().len(), hist);
    for item in h["items"].as_array().unwrap() {
        assert!(
            item["spec"]["scale"].is_object() || item["spec"]["scale"] == json!(2),
            "a revision holds the declared scale only: {item}"
        );
    }

    // An unrelated redeploy: the count and the pods stay.
    let ids = lab.slot_ids("rt");
    let d = api
        .deploy(with_scale(
            asvc("rt", 0.2, 32).label("team", "x"),
            pol.clone(),
        ))
        .await
        .ok();
    assert_eq!(d["action"], json!("updated"));
    assert_eq!(d["revision"].as_u64(), Some(rev + 1));
    assert_eq!(lab.desired("rt").await, 6);
    assert_eq!(lab.slot_ids("rt"), ids, "a label restarts nothing");

    // Stop and start keep the count.
    api.app_action("rt", "stop").await.ok();
    let st = lab.status("rt").await;
    assert_eq!(
        (st["stopped"].clone(), st["desired_pods"].clone()),
        (json!(true), json!(6)),
        "a stopped app keeps its autoscaled count: {st}"
    );
    api.app_action("rt", "start").await.ok();
    assert_eq!(
        lab.desired("rt").await,
        6,
        "started again at the autoscaled count"
    );
    lab.wait_running("rt", 6, 30).await;
    assert_eq!(
        lab.revision().await,
        rev + 1,
        "stop and start move no revision"
    );

    // A rollout runs at the current count.
    let g = lab.status("rt").await["generation"].as_u64().unwrap();
    let d = api
        .deploy(with_scale(
            asvc("rt", 0.2, 32).label("team", "x").env("A", "1"),
            pol,
        ))
        .await
        .ok();
    assert_eq!(d["changes"][0]["requires_rollout"], json!(true));
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let st = lab.status("rt").await;
    assert_eq!(st["desired_pods"], json!(6));
    assert_eq!(st["generation"].as_u64(), Some(g + 1));
    lab.shutdown().await;
}

// ═════════════════════════════ custom metrics ═════════════════════════════

/// `n` fixed pods of `id`, running; returns their pod ids by slot.
async fn pods_at(lab: &Lab, id: &str, n: u32, app: Option<AppJson>) -> Vec<String> {
    let a = app.unwrap_or_else(|| asvc(id, 0.1, 32));
    lab.put(a.scale(n)).await;
    lab.wait_running(id, n as u64, 40).await;
    lab.pod_ids(id).await
}

fn with_mp(mut a: AppJson) -> AppJson {
    a.0["pod_spec"]["metrics_port"] = json!(9100);
    a
}

/// COR-302 [B] (a), (b): a total rule counts each pod once and a global value once. Three pods
/// push 200 each, every sample three times with the same timestamp: the count is 6, not 18;
/// a newer value of one pod REPLACES its old one (400 + 200 + 200 = 8 after the up cooldown),
/// it does not add. A global queue of 1000 at target 100 asks for 10 and stays 10 when 10 pods
/// exist (not 30, not 100). Negative control: the timeline is exactly [3, 6, 8] and [3, 10], so
/// a build that sums every received sample (18, 40) or counts the global value per pod fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_total_rule_counts_each_pod_and_a_global_value_once() {
    let lab = Lab::one(3).await;
    let ids = pods_at(&lab, "tp", 3, None).await;
    let ts = now_ms_i64();
    for _ in 0..3 {
        for id in &ids {
            lab.push_pod("tp", "t", 200.0, id, Some(ts)).await;
        }
    }
    lab.put(with_scale(
        asvc("tp", 0.1, 32),
        policy(1, 20, vec![r_ext("t", 100.0, 60_000)], 2_000, 60_000),
    ))
    .await;
    let up = lab.watch("tp", secs(15), |t| t.last() == Some(6)).await;
    assert_eq!(up.counts(), vec![3, 6], "600 / 100, each pod once: {up:?}");
    lab.push_pod("tp", "t", 400.0, &ids[0], Some(now_ms_i64()))
        .await;
    let up = lab.watch("tp", secs(15), |t| t.last() == Some(8)).await;
    assert_eq!(up.counts(), vec![6, 8], "(400 + 200 + 200) / 100: {up:?}");

    // A global value is counted once however many pods there are.
    pods_at(&lab, "gq", 3, None).await;
    lab.push("gq", "qd", 1000.0).await;
    lab.put(with_scale(
        asvc("gq", 0.1, 32),
        policy(1, 40, vec![r_ext("qd", 100.0, 60_000)], 500, 60_000),
    ))
    .await;
    let up = lab.watch("gq", secs(15), |t| t.last() == Some(10)).await;
    assert_eq!(up.counts(), vec![3, 10], "{up:?}");
    lab.wait_running("gq", 10, 40).await;
    lab.push("gq", "qd", 1000.0).await; // a retried push
    lab.stays_at("gq", 10, secs(3)).await;
    lab.shutdown().await;
}

/// COR-302 [B] (c), (d): a rule reads only the samples of its own name and source. `other`
/// pushed at 1000 never moves a rule on `q`; `q2` pushed externally is invisible to a rule that
/// scrapes `q2` from the app (that rule has no data, so the app cannot shrink and the external
/// push cannot grow it); `q` then raises the count. A mean rule divides by the pods: samples of
/// 200, 100 and 300 give 6. Negative control: the same app rises at once when `q` itself is
/// pushed (3 -> 5), and a build that shared one value across names or sources would grow on
/// `other` or `q2` while the app sat at 3 for 3 s.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_rule_reads_only_its_own_name_and_source() {
    let lab = Lab::one(4).await;
    let ids = pods_at(&lab, "iso", 3, Some(with_mp(asvc("iso", 0.1, 32)))).await;
    lab.push("iso", "other", 1000.0).await;
    lab.push("iso", "q2", 1000.0).await;
    lab.push_pod("iso", "other", 1000.0, &ids[0], None).await;
    lab.put(with_scale(
        with_mp(asvc("iso", 0.1, 32)),
        policy(
            1,
            10,
            vec![
                r_ext("q", 100.0, 60_000),
                r_custom("q2", 100.0, "total", "app", 60_000),
            ],
            500,
            60_000,
        ),
    ))
    .await;
    lab.stays_at("iso", 3, secs(3)).await;
    lab.push("iso", "q", 500.0).await;
    lab.wait_desired("iso", 5, 15).await;
    lab.stays_at("iso", 5, secs(2)).await;

    // The mean of per-pod samples.
    let ids = pods_at(&lab, "mn", 3, None).await;
    let ts = now_ms_i64();
    for (id, v) in ids.iter().zip([200.0, 100.0, 300.0]) {
        lab.push_pod("mn", "m", v, id, Some(ts)).await;
    }
    lab.put(with_scale(
        asvc("mn", 0.1, 32),
        policy(
            1,
            12,
            vec![r_custom("m", 100.0, "mean", "external", 60_000)],
            60_000,
            60_000,
        ),
    ))
    .await;
    lab.wait_desired("mn", 6, 15).await;
    lab.shutdown().await;
}

/// COR-302 [B] (f), COR-127: a push is accepted through any controller (leader or follower) and
/// reaches the leader's decision; a read-scoped key, an infrastructure key and no key are
/// refused and record nothing. Negative control: the refused pushes name a metric `denied` that
/// the rule would act on at once (1000 at target 100), and the count stays 1 while the accepted
/// push through a follower moves it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_push_through_a_follower_reaches_the_leader_and_scopes_hold() {
    let lab = Lab::three(5).await;
    lab.put(with_scale(
        asvc("fp", 0.1, 32),
        policy(
            1,
            12,
            vec![r_ext("denied", 100.0, 60_000), r_ext("q", 100.0, 60_000)],
            500,
            60_000,
        ),
    ))
    .await;
    lab.wait_running("fp", 1, 30).await;
    let leader = lab.leader().await;
    let follower = lab.other_than(leader);
    let read = scoped_credential(&lab.c, 0, "read").await;
    let infra = scoped_credential(&lab.c, 0, "infrastructure").await;
    let body = json!({"name": "denied", "value": 1000.0});
    let path = "/v2/apps/fp/metrics";
    for (who, bearer, status, code) in [
        ("read key", Some(read.as_str()), 403, "forbidden"),
        ("infrastructure key", Some(infra.as_str()), 403, "forbidden"),
        ("no key", None, 401, "unauthenticated"),
    ] {
        for node in [leader, follower] {
            let r = V2::node_tls(&lab.c, node, bearer)
                .post(path, body.clone())
                .await;
            r.expect_error(status, code);
            let _ = who;
        }
    }
    assert!(
        lab.app_metrics("fp").await["custom"]
            .get("denied")
            .is_none(),
        "a refused push recorded a sample"
    );
    lab.stays_at("fp", 1, secs(3)).await;
    // Accepted through the follower and through the leader.
    lab.push_via(follower, "fp", "q", 300.0, None, None)
        .await
        .ok();
    lab.wait_desired("fp", 3, 15).await;
    lab.push_via(leader, "fp", "q", 600.0, None, None)
        .await
        .ok();
    lab.wait_desired("fp", 6, 15).await;
    lab.shutdown().await;
}

/// COR-302 [B] (validation of a push), COR-127: a bad name, a value that is not a number, an
/// unknown app, a pod that is not the app's, a timestamp more than a minute in the future or
/// negative, an unknown field: each refused as the plan says, with the field in `path`; names
/// at the boundary of the pattern and a timestamp 5 s ahead are accepted; a replay of the same
/// push with the same `Idempotency-Key` returns the original answer. Negative control: every
/// refused body has an accepted twin differing in the one field.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_push_is_validated() {
    let lab = Lab::one(0).await;
    let api = lab.api();
    let ids = pods_at(&lab, "pv", 2, None).await;
    pods_at(&lab, "other", 1, None).await;
    let other_ids = lab.pod_ids("other").await;
    let path = "/v2/apps/pv/metrics";
    let now = now_ms_i64();
    let long = "a".repeat(129);
    let max = "a".repeat(128);
    let refused: Vec<(&str, Value, Option<&str>)> = vec![
        (
            "digit first",
            json!({"name": "9bad", "value": 1.0}),
            Some("name"),
        ),
        ("empty", json!({"name": "", "value": 1.0}), Some("name")),
        ("hyphen", json!({"name": "a-b", "value": 1.0}), Some("name")),
        ("space", json!({"name": "a b", "value": 1.0}), Some("name")),
        (
            "129 characters",
            json!({"name": long, "value": 1.0}),
            Some("name"),
        ),
        ("value as text", json!({"name": "q", "value": "NaN"}), None),
        ("value null", json!({"name": "q", "value": null}), None),
        ("value missing", json!({"name": "q"}), None),
        ("name missing", json!({"value": 1.0}), None),
        (
            "a pod of another app",
            json!({"name": "q", "value": 1.0, "pod_id": other_ids[0]}),
            Some("pod_id"),
        ),
        (
            "a pod that does not exist",
            json!({"name": "q", "value": 1.0, "pod_id": "pv:9:1"}),
            Some("pod_id"),
        ),
        (
            "ten minutes ahead",
            json!({"name": "q", "value": 1.0, "timestamp": now + 600_000}),
            Some("timestamp"),
        ),
        (
            "negative timestamp",
            json!({"name": "q", "value": 1.0, "timestamp": -5}),
            Some("timestamp"),
        ),
        (
            "unknown field",
            json!({"name": "q", "value": 1.0, "extra": 1}),
            None,
        ),
    ];
    for (label, body, field) in refused {
        let r = api.post(path, body).await;
        let e = r.expect_error(400, "invalid");
        if let Some(f) = field {
            assert_eq!(e.path.as_deref(), Some(f), "{label}: {}", r.summary());
        }
    }
    // Accepted twins.
    for (label, body) in [
        ("underscore first", json!({"name": "_x", "value": 1.0})),
        ("colon inside", json!({"name": "a:b", "value": 1.0})),
        ("128 characters", json!({"name": max, "value": 1.0})),
        ("negative value", json!({"name": "neg", "value": -3.5})),
        ("zero", json!({"name": "zero", "value": 0})),
        (
            "five seconds ahead",
            json!({"name": "soon", "value": 1.0, "timestamp": now_ms_i64() + 5_000}),
        ),
        (
            "its own pod",
            json!({"name": "mine", "value": 1.0, "pod_id": ids[1]}),
        ),
        (
            "an old timestamp",
            json!({"name": "old", "value": 1.0, "timestamp": 1_000}),
        ),
    ] {
        let r = api.post(path, body).await;
        assert!(r.is_success(), "{label}: {}", r.summary());
        assert_eq!(r.json, json!({}), "{label}");
    }
    // Unknown app: 404 for the push and the read.
    api.post("/v2/apps/nope/metrics", json!({"name": "q", "value": 1.0}))
        .await
        .expect_error(404, "not_found");
    api.get("/v2/apps/nope/metrics")
        .await
        .expect_error(404, "not_found");
    // Idempotent replay.
    let body = json!({"name": "idem", "value": 5.0});
    let key = fresh_key();
    let a = api
        .call("POST", path)
        .json(body.clone())
        .key(&key)
        .send()
        .await;
    let b = api
        .call("POST", path)
        .json(body.clone())
        .key(&key)
        .send()
        .await;
    assert_eq!((a.status, a.body.clone()), (b.status, b.body.clone()));
    lab.shutdown().await;
}

// ═════════════════════════════ scale to zero ═════════════════════════════

/// EDGE-301 [B], COR-301 [B], EDGE-018: an app with `min = 0` and an external total rule rests
/// at zero (no pod, no reservation, deployment and status `ready`), wakes on a pushed value
/// (250 at target 100 gives 3 pods), returns to zero after the down cooldown when the value is
/// zero, and a mean rule next to it neither wakes it nor changes the wake count. Negative
/// control: the app stays at 0 for 3 s before the push and for 3 s while only the mean metric
/// is pushed (so a build that starts at 1, or wakes on a mean value, fails).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge301_scale_to_zero_wakes_on_a_pushed_value_and_returns() {
    let lab = Lab::one(1).await;
    let api = lab.api();
    let machine = lab.id(0);
    let allocated = || async {
        let r = api
            .get(&format!("/v2/machines/{machine}/resources"))
            .await
            .ok();
        milli_of(&r["allocated"])
    };
    let base = allocated().await;
    let d = api
        .deploy(with_scale(
            asvc("z", 0.2, 32),
            policy(0, 3, vec![r_ext("jobs", 100.0, 60_000)], 500, 1_500),
        ))
        .await
        .ok();
    assert_eq!(d["action"], json!("created"));
    let ready = api.wait_ready(d["id"].as_str().unwrap(), secs(20)).await;
    assert_eq!(
        ready["state"],
        json!("ready"),
        "zero pods is ready: {ready}"
    );
    let st = lab.status("z").await;
    assert_eq!(
        (
            st["desired_pods"].as_u64(),
            st["running_pods"].as_u64(),
            st["pending_pods"].as_u64(),
            st["ready_pods"].as_u64(),
            st["stopped"].as_bool(),
            st["state"].as_str()
        ),
        (
            Some(0),
            Some(0),
            Some(0),
            Some(0),
            Some(false),
            Some("ready")
        ),
        "{st}"
    );
    assert!(lab.pods("z").await.is_empty());
    assert!(lab.c.world.running_of("z/main/").is_empty());
    assert_eq!(allocated().await, base, "no reservation at zero");
    lab.stays_at("z", 0, secs(3)).await;

    // Wake: 250 at target 100 is 3 pods.
    lab.push("z", "jobs", 250.0).await;
    let up = lab.watch("z", secs(20), |t| t.last() == Some(3)).await;
    assert_eq!(up.counts(), vec![0, 3], "{up:?}");
    lab.wait_running("z", 3, 40).await;
    assert_eq!(allocated().await, base + 600, "3 x 0.2 cores reserved");
    // Back to zero when the value is zero.
    lab.push("z", "jobs", 0.0).await;
    let down = lab.watch("z", secs(20), |t| t.last() == Some(0)).await;
    assert_eq!(down.counts(), vec![3, 0], "{down:?}");
    until_empty(&lab, "z").await;
    // The reservation goes with the last container (the machine reports it a moment later).
    wait_until(secs(20), "the reservation is released", || async {
        (allocated().await == base).then_some(())
    })
    .await;
    let st = lab.status("z").await;
    assert_eq!(st["state"], json!("ready"));

    // A mean rule beside the total rule: alone it cannot wake the app.
    api.deploy(with_scale(
        asvc("zm", 0.2, 32),
        policy(
            0,
            5,
            vec![
                r_ext("jobs", 100.0, 60_000),
                r_custom("m", 10.0, "mean", "external", 60_000),
                r_cpu(50.0),
            ],
            500,
            1_500,
        ),
    ))
    .await
    .ok();
    lab.push("zm", "m", 1000.0).await;
    lab.stays_at("zm", 0, secs(3)).await;
    lab.push("zm", "jobs", 250.0).await;
    let up = lab
        .watch("zm", secs(20), |t| t.last().is_some_and(|n| n > 0))
        .await;
    assert_eq!(
        up.counts()[..2],
        [0, 3],
        "the wake count is the total rule's: {up:?}"
    );
    lab.shutdown().await;
}

async fn until_empty(lab: &Lab, app: &str) {
    wait_until(
        secs(30),
        &format!("{app}: every container gone"),
        || async move {
            lab.c
                .world
                .running_of(&format!("{app}/main/"))
                .is_empty()
                .then_some(())
        },
    )
    .await;
}

// ═════════════════════════════ stopped, rollout, order of release ═════════════════════════════

/// COR-301 [B], COR-205 [B]: a stopped app is not scaled. An app at 2 pods with an external
/// rule is stopped, a value that asks for 10 is pushed and lives 2 s (its `max_age`), the app
/// is started after the value went stale: it is back at 2, not at 10. Negative control: an
/// identical app that is NOT stopped goes to 10 on the same push.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_a_stopped_app_is_not_scaled() {
    let lab = Lab::one(2).await;
    let api = lab.api();
    let pol = || policy(1, 10, vec![r_ext("queue", 100.0, 2_000)], 500, 500);
    for id in ["stopped", "running"] {
        pods_at(&lab, id, 2, None).await;
        lab.push(id, "queue", 200.0).await;
        lab.put(with_scale(asvc(id, 0.1, 32), pol())).await;
    }
    lab.stays_at("stopped", 2, secs(1)).await;
    api.app_action("stopped", "stop").await.ok();
    // A stopped app keeps its count in `desired_pods` and says `stopped` on its own flag (the
    // status of a stopped app is not "0 pods wanted": the count is runtime state that survives).
    let st = lab.status("stopped").await;
    assert_eq!(st["stopped"], json!(true), "{st}");
    assert_eq!(st["desired_pods"], json!(2), "{st}");
    let rev = lab.revision().await;
    lab.push("stopped", "queue", 1000.0).await;
    lab.push("running", "queue", 1000.0).await;
    lab.wait_desired("running", 10, 15).await; // control
    tokio::time::sleep(secs(3)).await; // the value is stale now
    let st = lab.status("stopped").await;
    assert_eq!(
        st["desired_pods"],
        json!(2),
        "a stopped app is not scaled (the pushed 1000 asks for 10; the control app went there): {st}"
    );
    assert_eq!(st["running_pods"], json!(0), "{st}");
    assert!(
        lab.c.world.running_of("stopped/main/").is_empty(),
        "a stopped app started a container"
    );
    api.app_action("stopped", "start").await.ok();
    assert_eq!(
        lab.desired("stopped").await,
        2,
        "the count survived the stop"
    );
    lab.stays_at("stopped", 2, secs(3)).await;
    lab.wait_running("stopped", 2, 30).await;
    assert_eq!(
        lab.revision().await,
        rev,
        "stop and start are not declarative"
    );
    lab.shutdown().await;
}

/// COR-303 [B], CON-014 [B]: nothing scales down during a rollout, and a rollout never has more
/// than one extra copy of a slot. Four pods at 5 % CPU (the rule asks for 1) are being rolled
/// out to an image whose pods are not ready: the count stays 4 for 6 s; the new pods become
/// healthy, the rollout completes at 4 pods, and then the same load takes the count down.
/// Negative control: after the rollout the count does fall to 1 (the rule did ask for it).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor303_nothing_scales_down_during_a_rollout() {
    let lab = Lab::one(3).await;
    let api = lab.api();
    lab.put(asvc("ro", 0.2, 32).scale(4)).await;
    lab.wait_running("ro", 4, 30).await;
    lab.cpu("ro", 100); // 50 %: steady for target 50
    let pol = || policy(1, 8, vec![r_cpu(50.0)], 500, 500);
    lab.put(with_scale(asvc("ro", 0.2, 32), pol())).await;
    lab.stays_at("ro", 4, secs(1)).await;
    // Roll out an image whose pods never become ready.
    let digest = lab.c.world.resolve("docker.io/fixture/web:2");
    lab.c.world.set_healthy(&digest, false);
    let d = api
        .deploy(with_scale(
            asvc("ro", 0.2, 32).image("fixture/web:2"),
            pol(),
        ))
        .await
        .ok();
    let dep = d["id"].as_str().unwrap().to_string();
    lab.cpu("ro", 10); // 5 %: ceil(4 x 5 / 50) = 1
    assert_ne!(
        api.deployment_status(&dep).await.ok()["state"],
        json!("ready")
    );
    lab.stays_at("ro", 4, secs(6)).await;
    assert_ne!(
        api.deployment_status(&dep).await.ok()["state"],
        json!("ready"),
        "the rollout was meant to be still running"
    );
    // The new pods become healthy; the rollout completes at 4 pods.
    lab.c.world.set_healthy(&digest, true);
    lab.cpu("ro", 100);
    api.wait_ready(&dep, secs(90)).await;
    assert_eq!(lab.desired("ro").await, 4);
    lab.wait_running("ro", 4, 40).await;
    for slot in 0..4 {
        assert!(
            lab.c.world.max_running(&format!("ro/main/{slot}")) <= 2,
            "slot {slot} had more than two copies at once"
        );
    }
    // Control: the same low load, rollout over, takes the count down.
    lab.cpu("ro", 10);
    lab.wait_desired("ro", 1, 20).await;
    lab.shutdown().await;
}

/// COR-038, EDGE-018 [fixed scale]: redeploying a fixed `scale` adds and releases the highest
/// slots, never restarts the pods that stay, never changes the generation, and `scale=0` keeps
/// the declaration. 2 -> 5 keeps the containers of slots 0 and 1 and adds 2..4; 5 -> 3 releases
/// 4 and 3; -> 0 runs nothing and reads `desired_pods` 0 with the app not stopped; -> 3 starts
/// slots 0..2; `restart` makes a new generation and the slots are still 0..2; the same count
/// again commits nothing. Negative control: a build that releases the lowest slot first fails
/// the `slot_ids` equality after 5 -> 3.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor038_a_fixed_scale_adds_and_releases_the_highest_slots() {
    let lab = Lab::one(4).await;
    let api = lab.api();
    let app = |n| asvc("ms", 0.1, 32).scale(n);
    lab.put(app(2)).await;
    lab.wait_running("ms", 2, 30).await;
    let g = lab.status("ms").await["generation"].clone();
    let two = lab.slot_ids("ms");
    let mut rev = lab.revision().await;

    let d = api.deploy(app(5)).await.ok();
    rev += 1;
    assert_eq!(
        (d["action"].as_str(), d["revision"].as_u64()),
        (Some("updated"), Some(rev))
    );
    lab.wait_running("ms", 5, 30).await;
    let five = lab.slot_ids("ms");
    for s in [0, 1] {
        assert_eq!(five[&s], two[&s], "slot {s} restarted by a scale-up");
    }
    assert_eq!(
        lab.status("ms").await["generation"],
        g,
        "no rollout for a scale"
    );

    api.deploy(app(3)).await.ok();
    rev += 1;
    lab.wait_running("ms", 3, 30).await;
    let three = lab.slot_ids("ms");
    for s in [0, 1, 2] {
        assert_eq!(three[&s], five[&s], "slot {s} was not the one kept");
    }
    assert_eq!(lab.status("ms").await["generation"], g);

    let d = api.deploy(app(0)).await.ok();
    rev += 1;
    api.wait_ready(d["id"].as_str().unwrap(), secs(20)).await;
    until_empty(&lab, "ms").await;
    let st = lab.status("ms").await;
    assert_eq!(
        (st["desired_pods"].as_u64(), st["stopped"].as_bool()),
        (Some(0), Some(false))
    );
    assert_eq!(
        api.get_app("ms").await.ok()["scale"],
        json!(0),
        "the declaration is kept"
    );

    api.deploy(app(3)).await.ok();
    rev += 1;
    lab.wait_running("ms", 3, 30).await;
    assert_eq!(
        lab.status("ms").await["generation"],
        g,
        "same generation after zero"
    );

    let same = api.deploy(app(3)).await.ok();
    assert_eq!(same["action"], json!("unchanged"));
    assert_eq!(lab.revision().await, rev);
    api.app_action("ms", "restart").await.ok();
    lab.wait_running("ms", 3, 60).await;
    assert_ne!(lab.status("ms").await["generation"], g);
    lab.shutdown().await;
}

/// COR-038 [autoscaled], CON-008: the autoscaler releases the highest slots first too (6 -> 2
/// keeps the containers of slots 0 and 1; slots 2..5 are gone), and several clients changing the
/// fixed scale at once leave the count of the last commit with slots exactly `0..r-1`. Negative
/// control: the container ids of the kept slots are compared with the ones before, so a build
/// that removes the lowest slots (or recreates the pods) fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor038_scale_down_removes_the_highest_slots_and_racing_scales_settle() {
    let lab = Lab::three(5).await;
    // Cooldowns of 3 s / 8 s like IDM-301: with 0.5 s / 1.5 s the autoscaler went on from 6 to 9
    // (up) or from 2 to 1 (down: 2 pods at 10 % ask for ceil(2 x 10 / 50) = 1) between two polls
    // under load, so the count the test waits for was not observed (3 failures in 6 runs).
    let t0 = reach_six(&lab, "down", 3_000, 8_000).await;
    let _ = t0;
    let before = lab.slot_ids("down");
    let generation = lab.status("down").await["generation"].clone();
    lab.cpu("down", 20); // 10 %: ceil(6 x 10 / 50) = 2
    lab.wait_desired("down", 2, 20).await;
    lab.wait_running("down", 2, 40).await;
    let after = lab.slot_ids("down");
    assert_eq!(after.keys().copied().collect::<Vec<_>>(), vec![0, 1]);
    for s in [0, 1] {
        assert_eq!(after[&s], before[&s], "slot {s} was recreated");
    }
    assert_eq!(lab.status("down").await["generation"], generation);
    lab.shutdown().await;
}

/// CON-008: several clients changing the fixed scale at once through three controllers leave
/// the count of the last commit (the newest revision) with exactly that many pods running.
/// Negative control: the counts of the three racers differ in every round, so a build that
/// applies a stale one (not the newest revision's) shows a count other than the history's.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con008_racing_scale_changes_settle_on_the_last_commit() {
    let lab = Lab::three(3).await;
    {
        lab.put(asvc("race", 0.1, 32).scale(1)).await;
        lab.wait_running("race", 1, 30).await;
        let mut last: Option<(u64, u64)> = None; // (revision, scale) of the highest revision
        for round in 0..8u32 {
            let counts = [2 + (round % 3), 5 - (round % 3), 8 - (round % 4)];
            let (v0, v1, v2) = (lab.v2(0), lab.v2(1), lab.v2(2));
            let (a, b, c) = tokio::join!(
                v0.deploy(asvc("race", 0.1, 32).scale(counts[0])),
                v1.deploy(asvc("race", 0.1, 32).scale(counts[1])),
                v2.deploy(asvc("race", 0.1, 32).scale(counts[2])),
            );
            for (r, n) in [(a, counts[0]), (b, counts[1]), (c, counts[2])] {
                let d = r.ok();
                let rev = d["revision"].as_u64().unwrap();
                if d["action"] != json!("unchanged") && last.is_none_or(|l| rev >= l.0) {
                    last = Some((rev, n as u64));
                }
            }
        }
        let (_, want) = last.expect("some deploy committed");
        let h = lab.api().get("/v2/apps/race/history").await.ok();
        let newest = h["items"][0]["spec"]["scale"].as_u64().unwrap();
        assert_eq!(
            newest, want,
            "the newest revision holds the last committed count"
        );
        assert_eq!(
            lab.desired("race").await,
            want,
            "the count is the last commit's"
        );
        lab.wait_running("race", want, 60).await;
    }
    lab.shutdown().await;
}

// ═════════════════════════════ capacity ═════════════════════════════

/// COR-306 [B], RES-202 [B] (autoscaling side): scale-up pods that do not fit stay pending and
/// are never placed over capacity. A 1-core machine holds four 0.25-core pods; the rule asks for
/// 8: four run, four are pending (`pending_pods` 4, four containers, the machine's `available`
/// never negative at any sample); when a second machine joins the pending pods run, again never
/// over capacity, and the load going away then takes the count down releasing the highest slots
/// (8 -> 2). Negative control: the count really is 8 while only 4 run (the autoscaler is not
/// held back by missing room), and `available` goes from 0 to 1.0 core when the machine joins.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_scale_up_pods_that_do_not_fit_stay_pending() {
    let mut lab = Lab::one_sized(0, &Size::exact(1.0, 4096, 100)).await;
    let watch = lab.watch_capacity();
    lab.put(with_scale(
        asvc("cap", 0.25, 32),
        policy(1, 8, vec![r_cpu(50.0)], 500, 3_000),
    ))
    .await;
    lab.cpu("cap", 250); // 100 %
    lab.wait_desired("cap", 8, 30).await;
    wait_until(secs(30), "four pods run and four are pending", || async {
        let s = lab.api().app_status("cap").await;
        (s.json["running_pods"] == json!(4) && s.json["pending_pods"] == json!(4)).then_some(())
    })
    .await;
    // Hold: nothing more is placed, nothing over capacity.
    let start = Instant::now();
    while start.elapsed() < secs(4) {
        let s = lab.status("cap").await;
        assert_eq!(s["running_pods"], json!(4), "{s}");
        assert_eq!(s["pending_pods"], json!(4), "{s}");
        assert!(lab.c.world.running_of("cap/main/").len() <= 4);
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let m = lab
        .api()
        .get(&format!("/v2/machines/{}/resources", lab.id(0)))
        .await
        .ok();
    assert_eq!(milli_of(&m["available"]), 0, "the machine is full: {m}");
    assert_eq!(milli_of(&m["allocated"]), 1000);

    // Room appears: the pending pods run.
    lab.add_worker(&Size::exact(1.0, 4096, 100)).await;
    lab.wait_running("cap", 8, 60).await;
    // The load goes away: 8 -> 2 releasing slots 7..2.
    let before = lab.slot_ids("cap");
    lab.cpu("cap", 25); // 10 %: ceil(8 x 10 / 50) = 2
    lab.wait_desired("cap", 2, 30).await;
    lab.wait_running("cap", 2, 60).await;
    let after = lab.slot_ids("cap");
    for s in [0, 1] {
        assert_eq!(after[&s], before[&s], "slot {s} was recreated");
    }
    let (violations, samples) = watch.finish().await;
    assert!(samples > 20, "only {samples} samples");
    assert!(violations.is_empty(), "over capacity: {violations:?}");
    lab.shutdown().await;
}

// ═════════════════════════════ limits ═════════════════════════════

/// RES-012, RES-013 (creation side), COR-306: a container is created with the documented
/// limits: the CPU limit is `max_cpu` when set, else `cpu`, and the memory limit `max_memory`
/// when set, else `memory`; the reservation (what the scheduler counts) is `cpu` and `memory`
/// whatever the cap; a changed cap is a new generation with the new limits; `max_cpu` below
/// `cpu` and `max_memory` below `memory` are refused with their path. Negative control: the
/// four apps differ only in their caps and get four different limit pairs.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res012_013_containers_get_the_documented_limits() {
    let lab = Lab::one(1).await;
    let api = lab.api();
    let capped = |id: &str, max_cpu: Option<f64>, max_mem: Option<u64>| {
        let mut a = asvc(id, 0.25, 64);
        a.0["pod_spec"]["max_cpu"] = json!(max_cpu);
        a.0["pod_spec"]["max_memory"] = json!(max_mem);
        a
    };
    let apps = vec![
        capped("both", Some(0.5), Some(128 * MIB)),
        capped("cpuonly", Some(0.75), None),
        capped("memonly", None, Some(256 * MIB)),
        capped("none", None, None),
    ];
    for a in &apps {
        lab.put(a.clone()).await;
    }
    for id in ["both", "cpuonly", "memonly", "none"] {
        lab.wait_running(id, 1, 30).await;
    }
    let limits = |id: &str| {
        let c = lab.c.world.running_of(&format!("{id}/main/"));
        assert_eq!(c.len(), 1, "{id}");
        (c[0].spec.cpu_milli, c[0].spec.memory_bytes)
    };
    assert_eq!(limits("both"), (500, 128 * MIB));
    assert_eq!(limits("cpuonly"), (750, 64 * MIB));
    assert_eq!(limits("memonly"), (250, 256 * MIB));
    assert_eq!(limits("none"), (250, 64 * MIB));
    // The reservation is the request, not the cap.
    let m = api
        .get(&format!("/v2/machines/{}/resources", lab.id(0)))
        .await
        .ok();
    assert_eq!(milli_of(&m["allocated"]), 4 * 250, "{m}");
    assert_eq!(m["allocated"]["memory"].as_u64(), Some(4 * 64 * MIB), "{m}");

    // A changed cap is a new generation with the new limits.
    let d = api
        .deploy(capped("both", Some(0.6), Some(192 * MIB)))
        .await
        .ok();
    assert_eq!(d["changes"][0]["requires_rollout"], json!(true));
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    lab.wait_running("both", 1, 40).await;
    assert_eq!(limits("both"), (600, 192 * MIB));

    // Refused.
    let r = api.deploy(capped("bad", Some(0.1), None)).await;
    assert_eq!(
        r.expect_error(400, "invalid").path.as_deref(),
        Some("pod_spec.max_cpu")
    );
    let r = api.deploy(capped("bad", None, Some(32 * MIB))).await;
    assert_eq!(
        r.expect_error(400, "invalid").path.as_deref(),
        Some("pod_spec.max_memory")
    );
    // Equal to the request is allowed.
    api.deploy(capped("equal", Some(0.25), Some(64 * MIB)))
        .await
        .ok();
    lab.shutdown().await;
}

// ═════════════════════════════ metrics reads ═════════════════════════════

fn cpu_of(v: &Value) -> Option<f64> {
    v["cpu_usage"].as_f64()
}

/// Sum of the non-null `cpu_usage` and `memory_usage` of a list of pods (`None` when none had
/// a sample).
fn sum_pods(pods: &[Value]) -> (Option<f64>, Option<i64>) {
    let cpus: Vec<f64> = pods.iter().filter_map(cpu_of).collect();
    let mems: Vec<i64> = pods
        .iter()
        .filter_map(|p| p["memory_usage"].as_i64())
        .collect();
    (
        (!cpus.is_empty()).then(|| cpus.iter().sum()),
        (!mems.is_empty()).then(|| mems.iter().sum()),
    )
}

fn agree(got: &Value, want: (Option<f64>, Option<i64>), what: &str) {
    match want.0 {
        Some(c) => assert!(
            got["cpu_usage"].as_f64().is_some_and(|g| near(g, c, 1e-9)),
            "{what}: cpu_usage {} != {c}",
            got["cpu_usage"]
        ),
        None => assert!(
            got["cpu_usage"].is_null(),
            "{what}: cpu_usage {}",
            got["cpu_usage"]
        ),
    }
    match want.1 {
        Some(m) => assert_eq!(
            got["memory_usage"].as_i64(),
            Some(m),
            "{what}: memory_usage"
        ),
        None => assert!(got["memory_usage"].is_null(), "{what}: memory_usage"),
    }
}

/// COR-127 [B]: the pod, app, machine and cluster views agree and report what the runtime
/// measured, against the declared reservation. Two apps on two machines: `m1` (2 pods, 0.2-core
/// and 64 MiB requests) uses 120 m + 80 m and 40 MiB + 24 MiB, `m2` 30 m and 8 MiB, `m4` never
/// reports. Each pod shows its own figures (60 % and 40 % of the request), the app is the sum of
/// its pods, each machine the sum of its pods, the cluster the sum of everything; a pod that
/// does not report has `null` and adds nothing, and the app, machine or cluster that has no
/// sample at all says `null`, not 0; when it reports it shows 0; a stopped app's pods leave the
/// views. Negative control: `m4` is `null` while its neighbours have numbers, and becomes `0`
/// when it reports, so a build that answers 0 for missing data fails the `null` checks.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor127_pod_app_machine_and_cluster_metrics_agree() {
    let lab = Lab::new(3, 2, 1).await;
    let api = lab.api();
    lab.silence("m4", true);
    for (id, min) in [("m1", 2), ("m2", 1), ("m4", 1)] {
        lab.put(with_scale(
            asvc(id, 0.2, 64),
            policy(min, min, vec![r_cpu(50.0)], 500, 500),
        ))
        .await;
    }
    lab.cpu_of("m1", 0, 120);
    lab.cpu_of("m1", 1, 80);
    lab.mem_of("m1", 0, 40 * MIB);
    lab.mem_of("m1", 1, 24 * MIB);
    lab.cpu_of("m2", 0, 30);
    lab.mem_of("m2", 0, 8 * MIB);
    for (id, n) in [("m1", 2), ("m2", 1), ("m4", 1)] {
        lab.wait_running(id, n, 40).await;
    }
    // Wait for the first samples.
    wait_until(secs(20), "every pod of m1 and m2 reports", || async {
        let mut pods = lab.pods("m1").await;
        pods.extend(lab.pods("m2").await);
        (pods.len() == 3
            && pods
                .iter()
                .all(|p| p["cpu_usage"].is_number() && p["memory_usage"].is_number()))
        .then_some(())
    })
    .await;

    let p1 = lab.pods("m1").await;
    assert_eq!(p1.len(), 2);
    assert!(near(cpu_of(&p1[0]).unwrap(), 0.12, 1e-9) && near(cpu_of(&p1[1]).unwrap(), 0.08, 1e-9));
    assert_eq!(p1[0]["memory_usage"].as_i64(), Some(40 * MIB as i64));
    assert_eq!(p1[1]["memory_usage"].as_i64(), Some(24 * MIB as i64));
    // Against the reservation: 0.12 of 0.2 cores is 60 %, 40 MiB of 64 MiB is 62.5 %.
    assert!(near(cpu_of(&p1[0]).unwrap() / 0.2, 0.6, 1e-9));
    assert!(near(
        p1[0]["memory_usage"].as_f64().unwrap() / (64.0 * MIB as f64),
        0.625,
        1e-9
    ));
    let p4 = lab.pods("m4").await;
    assert!(
        p4[0]["cpu_usage"].is_null() && p4[0]["memory_usage"].is_null(),
        "{p4:?}"
    );

    let now = now_ms_i64();
    let m1 = lab.app_metrics("m1").await;
    agree(&m1, sum_pods(&p1), "app m1");
    assert_eq!(m1["custom"], json!({}));
    assert!(
        (now - m1["timestamp"].as_i64().unwrap()).abs() < 10_000,
        "{m1}"
    );
    let m2 = lab.app_metrics("m2").await;
    agree(&m2, sum_pods(&lab.pods("m2").await), "app m2");
    let m4 = lab.app_metrics("m4").await;
    agree(&m4, (None, None), "app m4 (never sampled)");

    // Machines: the sum of the pods placed on each.
    let mut machines_cpu = 0.0;
    let mut machines_with_samples = 0;
    for i in 0..2 {
        let id = lab.id(i);
        let pods = api.list_all(&format!("/v2/machines/{id}/pods"), &[]).await;
        let want = sum_pods(&pods);
        let got = api.get(&format!("/v2/machines/{id}/metrics")).await.ok();
        agree(&got, want, &format!("machine {id}"));
        if let Some(c) = want.0 {
            machines_cpu += c;
            machines_with_samples += 1;
        }
    }
    assert!(machines_with_samples >= 1);
    // The cluster: everything (0.12 + 0.08 + 0.03 cores; 64 MiB + 8 MiB).
    let cluster = api.get("/v2/cluster/metrics").await.ok();
    agree(&cluster, (Some(0.23), Some(72 * MIB as i64)), "cluster");
    assert!(
        near(machines_cpu, 0.23, 1e-9),
        "machines sum to {machines_cpu}"
    );

    // m4 reports now: 0, not null.
    lab.silence("m4", false);
    wait_until(secs(15), "m4 reports", || async {
        lab.app_metrics("m4").await["cpu_usage"]
            .is_number()
            .then_some(())
    })
    .await;
    assert_eq!(lab.app_metrics("m4").await["cpu_usage"].as_f64(), Some(0.0));
    assert_eq!(lab.pods("m4").await[0]["cpu_usage"].as_f64(), Some(0.0));

    // A stopped app's pods leave the views.
    api.app_action("m1", "stop").await.ok();
    wait_until(secs(30), "m1's usage leaves the views", || async {
        let a = lab.app_metrics("m1").await;
        let c = api.get("/v2/cluster/metrics").await.ok();
        (a["cpu_usage"].is_null() && near(c["cpu_usage"].as_f64()?, 0.03, 1e-9)).then_some(())
    })
    .await;
    wait_until(secs(20), "m1's pods leave the pod list", || async {
        lab.pods("m1").await.is_empty().then_some(())
    })
    .await;
    lab.shutdown().await;
}

/// COR-127 [B]: a pod that runs under a FIXED scale is sampled at least every 60 s (the plan's
/// bound for an app that is not autoscaled): its `cpu_usage` and `memory_usage` are `null`
/// before the first sample and the figures the runtime measured within 60 s. Negative control:
/// the reads are `null` at the start of the wait and numbers at the end, so an app that never
/// gets sampled fails by timing out.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor127_a_fixed_scale_pod_is_sampled_within_a_minute() {
    let lab = Lab::one(4).await;
    pods_at(&lab, "fx", 1, None).await;
    lab.cpu("fx", 50);
    lab.mem("fx", 20 * MIB);
    let start = Instant::now();
    let mut was_null = false;
    loop {
        let p = lab.pods("fx").await;
        let m = lab.app_metrics("fx").await;
        if p[0]["cpu_usage"].is_null() {
            was_null = true;
            assert!(
                m["cpu_usage"].is_null(),
                "the app view has data the pod does not"
            );
        } else {
            assert!(near(cpu_of(&p[0]).unwrap(), 0.05, 1e-9), "{p:?}");
            assert_eq!(p[0]["memory_usage"].as_i64(), Some(20 * MIB as i64));
            break;
        }
        assert!(start.elapsed() < secs(60), "no sample within 60 s");
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    let _ = was_null;
    wait_until(secs(5), "the app view agrees", || async {
        let m = lab.app_metrics("fx").await;
        (near(m["cpu_usage"].as_f64()?, 0.05, 1e-9)).then_some(())
    })
    .await;
    lab.shutdown().await;
}

/// COR-127 [B], COR-302: `Metrics.custom` holds the latest value per name over the app-wide and
/// the per-pod samples; a sample with an older timestamp never replaces a newer one of the same
/// key, one with the same timestamp replaces it, one for a pod that is gone leaves with the pod.
/// Negative control: each step's expected value differs from the previous one and from the value
/// a "last received wins" build would show (the older pushes arrive last).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor127_custom_metrics_show_the_latest_value_per_name() {
    let lab = Lab::one(5).await;
    let ids = pods_at(&lab, "cm", 2, None).await;
    let t = now_ms_i64();
    async fn q(lab: &Lab) -> Option<f64> {
        lab.app_metrics("cm").await["custom"]["queue"].as_f64()
    }
    lab.push_via(0, "cm", "queue", 12.0, None, Some(t - 3_000))
        .await
        .ok();
    assert_eq!(q(&lab).await, Some(12.0));
    // An older per-pod sample does not win over the newer app-wide one.
    lab.push_via(0, "cm", "queue", 5.0, Some(&ids[0]), Some(t - 5_000))
        .await
        .ok();
    assert_eq!(q(&lab).await, Some(12.0));
    // An older sample of the same key (arriving last) changes nothing.
    lab.push_via(0, "cm", "queue", 99.0, None, Some(t - 6_000))
        .await
        .ok();
    assert_eq!(
        q(&lab).await,
        Some(12.0),
        "an older sample replaced a newer one"
    );
    // The same timestamp replaces.
    lab.push_via(0, "cm", "queue", 40.0, None, Some(t - 3_000))
        .await
        .ok();
    assert_eq!(q(&lab).await, Some(40.0));
    // A newer one wins; a newer per-pod one wins over the app-wide.
    lab.push_via(0, "cm", "queue", 77.0, None, Some(t - 1_000))
        .await
        .ok();
    assert_eq!(q(&lab).await, Some(77.0));
    lab.push_via(0, "cm", "queue", 8.0, Some(&ids[0]), Some(t - 500))
        .await
        .ok();
    assert_eq!(q(&lab).await, Some(8.0));
    // Another name lives beside it.
    lab.push_via(0, "cm", "depth", 3.5, None, None).await.ok();
    let m = lab.app_metrics("cm").await;
    assert_eq!(m["custom"]["depth"].as_f64(), Some(3.5), "{m}");
    assert_eq!(m["custom"]["queue"].as_f64(), Some(8.0), "{m}");
    // A pod's sample leaves with the pod.
    lab.push_via(0, "cm", "gone", 9.0, Some(&ids[1]), None)
        .await
        .ok();
    assert_eq!(
        lab.app_metrics("cm").await["custom"]["gone"].as_f64(),
        Some(9.0)
    );
    lab.put(asvc("cm", 0.1, 32).scale(1)).await;
    wait_until(
        secs(20),
        "the sample of the removed pod is gone",
        || async {
            lab.app_metrics("cm").await["custom"]
                .get("gone")
                .is_none()
                .then_some(())
        },
    )
    .await;
    assert_eq!(
        lab.app_metrics("cm").await["custom"]["depth"].as_f64(),
        Some(3.5)
    );
    lab.shutdown().await;
}

/// COR-127 [B], SEC-202 [B]: an unknown app or machine is 404; a machine id that is not an id is
/// 404; a read-scoped key reads the app, machine and cluster views and may not push; an
/// infrastructure key reads machine metrics only; no key is 401. Negative control: the same
/// paths with the admin key answer 200 for the known app and machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor127_metrics_reads_are_404_for_unknown_ids_and_scoped() {
    let lab = Lab::one(0).await;
    let api = lab.api();
    pods_at(&lab, "known", 1, None).await;
    let machine = lab.id(0);
    let read = V2::node_tls(&lab.c, 0, Some(&scoped_credential(&lab.c, 0, "read").await));
    let infra = V2::node_tls(
        &lab.c,
        0,
        Some(&scoped_credential(&lab.c, 0, "infrastructure").await),
    );
    let none = V2::node_tls(&lab.c, 0, None);
    for path in [
        "/v2/apps/known/metrics".to_string(),
        format!("/v2/machines/{machine}/metrics"),
        "/v2/cluster/metrics".to_string(),
    ] {
        assert_eq!(api.get(&path).await.status, 200, "admin {path}");
        assert_eq!(read.get(&path).await.status, 200, "read {path}");
        none.get(&path).await.expect_error(401, "unauthenticated");
        let infra_ok = path.contains("/machines/");
        let r = infra.get(&path).await;
        if infra_ok {
            assert_eq!(r.status, 200, "infrastructure {path}");
        } else {
            r.expect_error(403, "forbidden");
        }
    }
    for path in [
        "/v2/apps/nope/metrics",
        "/v2/machines/00000000000000ff/metrics",
        "/v2/machines/not-an-id/metrics",
        "/v2/machines/0/metrics",
    ] {
        api.get(path).await.expect_error(404, "not_found");
        read.get(path).await.expect_error(404, "not_found");
    }
    read.post("/v2/apps/known/metrics", json!({"name": "q", "value": 1.0}))
        .await
        .expect_error(403, "forbidden");
    assert!(lab.app_metrics("known").await["custom"].get("q").is_none());
    lab.shutdown().await;
}

/// COR-302 [B] (a retried push): the same push with the same `Idempotency-Key` answers the same
/// thing (a push is latest-value-wins and keeps no receipt, so a retry is harmless). Negative
/// control: a push with a fresh key and another body is accepted and shows its value.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_push_honours_idempotency_keys() {
    let lab = Lab::one(1).await;
    let api = lab.api();
    pods_at(&lab, "ik", 1, None).await;
    let path = "/v2/apps/ik/metrics";
    let key = fresh_key();
    let body = json!({"name": "idem", "value": 5.0});
    let a = api
        .call("POST", path)
        .json(body.clone())
        .key(&key)
        .send()
        .await;
    let b = api
        .call("POST", path)
        .json(body.clone())
        .key(&key)
        .send()
        .await;
    assert_eq!(
        (a.status, a.body.clone()),
        (b.status, b.body.clone()),
        "a replay answers alike"
    );
    let other = json!({"name": "idem", "value": 6.0});
    let fresh = api.call("POST", path).json(other.clone()).send().await;
    assert!(fresh.is_success(), "{}", fresh.summary());
    assert_eq!(
        lab.app_metrics("ik").await["custom"]["idem"].as_f64(),
        Some(6.0)
    );
    lab.shutdown().await;
}

/// COR-302 [B] (decision: a metrics push keeps no receipt): the same `Idempotency-Key` used for
/// another body is accepted and ignored, never `409`; the latest value wins. Negative control:
/// the first push shows its value before the second one overwrites it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_push_ignores_the_idempotency_key_and_the_latest_value_wins() {
    let lab = Lab::one(1).await;
    let api = lab.api();
    pods_at(&lab, "ik2", 1, None).await;
    let path = "/v2/apps/ik2/metrics";
    let key = fresh_key();
    api.call("POST", path)
        .json(json!({"name": "idem", "value": 5.0}))
        .key(&key)
        .send()
        .await
        .ok();
    assert_eq!(
        lab.app_metrics("ik2").await["custom"]["idem"].as_f64(),
        Some(5.0)
    );
    let second = api
        .call("POST", path)
        .json(json!({"name": "idem", "value": 6.0}))
        .key(&key)
        .send()
        .await;
    assert!(
        second.is_success(),
        "the key is accepted and ignored: {}",
        second.summary()
    );
    assert_eq!(
        lab.app_metrics("ik2").await["custom"]["idem"].as_f64(),
        Some(6.0),
        "the latest value wins"
    );
    lab.shutdown().await;
}

// ═════════════════════════════ durability ═════════════════════════════

/// FT-301 [B], IDM-301 [B]: a leader change keeps the count, the policy and the cooldown clock,
/// and causes no flapping. Three controllers; an app climbs 1 -> 2 -> 4 -> 6 (up cooldown 1 s);
/// the load drops and the leader is killed at once; the new leader waits out the 12 s down
/// cooldown measured from the LAST change (the 4 -> 6 commit), so the count stays 6 until about
/// 12 s after it and then falls to 2 once; the policy read from another controller is unchanged;
/// the old leader comes back and nothing moves. Negative control: a clock kept only in the
/// leader's memory restarts at the election, so the fall would come no earlier than 12 s after
/// it (the upper bound of the window); one that forgot the clock would fall at the election
/// (the lower bound).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft301_a_leader_change_keeps_the_count_the_policy_and_the_cooldown() {
    let mut lab = Lab::three(2).await;
    let pol = policy(1, 6, vec![r_cpu(50.0)], 1_000, 12_000);
    lab.put(with_scale(asvc("lc", 0.1, 32), pol.clone())).await;
    lab.wait_running("lc", 1, 30).await;
    let declared = lab.api().get_app("lc").await.ok()["scale"].clone();
    lab.cpu("lc", 100); // 100 % of 0.1 core
    let up = lab.watch("lc", secs(30), |t| t.last() == Some(6)).await;
    assert_eq!(up.counts(), vec![1, 2, 4, 6], "{up:?}");
    let t6 = up.start + up.first_at(6).unwrap();
    lab.cpu("lc", 10); // 10 %: ceil(6 x 10 / 50) = 2
    let leader = lab.leader().await;
    lab.c.kill(leader).await;
    let survivor = lab.other_than(leader);
    let tl = lab.watch("lc", secs(30), |t| t.last() == Some(2)).await;
    assert_eq!(tl.counts(), vec![6, 2], "no flapping, one fall: {tl:?}");
    let at = (tl.start + tl.first_at(2).unwrap())
        .duration_since(t6)
        .as_secs_f64();
    assert!(
        (12.0 - SLACK..=12.0 + 3.0).contains(&at),
        "the fall came {at} s after the last change (down cooldown 12 s)"
    );
    assert_eq!(
        lab.api().get_app("lc").await.ok()["scale"],
        declared,
        "the policy changed"
    );
    // The old leader returns; nothing moves.
    lab.c.start(leader).await;
    lab.wait_local(leader).await;
    lab.stays_at("lc", 2, secs(4)).await;
    for i in 0..3 {
        assert_eq!(lab.desired_via(i, "lc").await, Some(2), "node {i}");
    }
    let _ = survivor;
    lab.shutdown().await;
}

/// FT-301 [B], IDM-301 [B]: the restart of every controller keeps the count, the policy, the
/// revision and the cooldown clock. An app climbs to 4 (down cooldown 25 s), the load drops, all
/// three controllers stop and start again; the app is still at 4 with the same policy and
/// revision, its containers untouched (they kept running), and the fall to 1 comes about 25 s
/// after the last change, measured in wall time across the outage. Negative control: a clock
/// that restarts with the daemon would put the fall 25 s after the restart (the upper bound
/// excludes it), one lost entirely would put it right at the restart (the lower bound).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft301_restarting_every_controller_keeps_count_policy_and_cooldown() {
    let mut lab = Lab::three(3).await;
    let pol = policy(1, 4, vec![r_cpu(50.0)], 500, 25_000);
    lab.put(with_scale(asvc("rs", 0.1, 32), pol.clone())).await;
    lab.wait_running("rs", 1, 30).await;
    lab.cpu("rs", 100);
    let up = lab.watch("rs", secs(30), |t| t.last() == Some(4)).await;
    assert_eq!(up.counts(), vec![1, 2, 4], "{up:?}");
    let t4 = up.start + up.first_at(4).unwrap();
    lab.wait_running("rs", 4, 30).await;
    let containers = lab.slot_ids("rs");
    let rev = lab.revision().await;
    let declared = lab.api().get_app("rs").await.ok()["scale"].clone();
    lab.cpu("rs", 10); // 10 %: ceil(4 x 10 / 50) = 1
    let down_for = lab.restart_controllers().await;
    assert!(down_for < secs(20), "the outage took {down_for:?}");
    assert_eq!(lab.desired("rs").await, 4, "the count survived");
    assert_eq!(lab.revision().await, rev);
    assert_eq!(lab.api().get_app("rs").await.ok()["scale"], declared);
    assert_eq!(lab.slot_ids("rs"), containers, "the pods kept running");
    let tl = lab.watch("rs", secs(40), |t| t.last() == Some(1)).await;
    assert_eq!(tl.counts(), vec![4, 1], "{tl:?}");
    let at = (tl.start + tl.first_at(1).unwrap())
        .duration_since(t4)
        .as_secs_f64();
    assert!(
        (25.0 - SLACK..=25.0 + 4.0).contains(&at),
        "the fall came {at} s after the last change (down cooldown 25 s, outage {down_for:?})"
    );
    lab.shutdown().await;
}

/// COR-303 [B] (the 60 s bound for CPU), FT-301: a CPU or memory sample older than 60 s is stale.
/// Four pods report 10 % CPU (the rule asks for 1) and then stop reporting; the down cooldown
/// is 70 s so the decision falls after the last sample went stale: the count stays 4 for 10 s
/// past the cooldown. When the pods report again the count falls to 1. Negative control: the
/// final step, the same load fresh, is what the app would have done.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor303_cpu_samples_older_than_sixty_seconds_are_stale() {
    let lab = Lab::one(2).await;
    lab.put(asvc("st", 0.2, 32).scale(2)).await;
    lab.wait_running("st", 2, 30).await;
    lab.cpu("st", 200); // 100 %
    lab.put(with_scale(
        asvc("st", 0.2, 32),
        policy(1, 4, vec![r_cpu(50.0)], 500, 70_000),
    ))
    .await;
    lab.wait_desired("st", 4, 20).await; // the change that starts the 70 s clock
    let t0 = Instant::now();
    lab.cpu("st", 20); // 10 %
    tokio::time::sleep(secs(1)).await; // fresh low samples reach the leader
    lab.silence("st", true);
    // The last sample is at most ~1.2 s after t0: stale from t0 + 61.2 s; the cooldown ends at
    // t0 + 70 s.
    let hold = secs(80).saturating_sub(t0.elapsed());
    lab.stays_at("st", 4, hold).await;
    lab.silence("st", false);
    lab.wait_desired("st", 1, 20).await;
    lab.shutdown().await;
}

// === END ===
