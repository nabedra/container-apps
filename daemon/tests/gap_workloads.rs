//! Gap tests for the launch-blocker records of autoscaling, capacity events, scheduling, volumes
//! and handlers (COR-301 to COR-313, CON-301, CON-302): the pass criteria that no earlier test
//! shows. Each test names the record and the criterion it closes; the coverage map with every
//! criterion of every record is `notes/coverage/u3-workloads.md` (outside the repository).
//!
//! Helpers: `support/gap_workloads.rs` (seeded tables, the decision clock) and the helper modules
//! of the existing files, included here unchanged (`asc`, `mach`, `cap`, `hh`).
//!
//! Negative controls are differential, as in the other files: a counter the test asserts proves
//! that the input would have told a mutated build (floor instead of ceil, no clamp, a sum of every
//! sample) from the right one, or the same input with the one property switched gives the other
//! outcome.

#![cfg(feature = "integration-faults")]

#[path = "support/v2_autoscaling.rs"]
mod asc;
#[path = "support/v2_capacity.rs"]
mod cap;
#[path = "support/v2_connections_webhooks.rs"]
mod cw;
#[path = "support/gap_workloads.rs"]
mod gap;
#[path = "support/v2_handlers.rs"]
mod hh;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_volumes.rs"]
mod vol;

use asc::*;
use gap::*;
use mach::{Fleet, Spec, Watch};
use nabedra_container_apps::types::{ScaleAggregation, ScaleSource};
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::Rng;
use support::wait_until;
use vol::{
    Log, Tune, Vol, bind_of, blob, nap, put_file, read_file, running, slot_container, slot_status,
    vapp, vfleet, w, wait_slot_running,
};

// ═════════════════════════════ COR-301: the decision table ═════════════════════════════

fn t1_cases(seed: u64) -> Vec<Case> {
    let mut rng = Rng::new(seed * 7919 + 1);
    let cpu_t = [30u64, 40, 50, 60, 70, 80, 90, 100];
    let mem_t = [25u64, 50, 75, 100];
    let mut out = Vec::new();
    for (k, kind) in ["a", "b", "c"].iter().enumerate() {
        let min = 1 + rng.below(3) as u32;
        let max = min + 3 + rng.below(9) as u32; // at most 14
        let n = (min + rng.below((max - min + 1).min(12) as u64) as u32).min(12);
        let rules = match k {
            0 => vec![Rule::Cpu(cpu_t[rng.below(8) as usize])],
            1 => vec![
                Rule::Cpu(cpu_t[rng.below(8) as usize]),
                Rule::Mem(mem_t[rng.below(4) as usize]),
                Rule::Ext {
                    name: "load".into(),
                    target: [50u64, 100, 250][rng.below(3) as usize],
                    total: false,
                    per_pod: false,
                },
            ],
            _ => vec![Rule::Ext {
                name: "queue".into(),
                target: [5u64, 10, 100][rng.below(3) as usize],
                total: true,
                per_pod: false,
            }],
        };
        out.push(Case {
            id: format!("c301s{seed:02}{kind}"),
            min,
            max,
            rules,
            n,
            scraped: false,
        });
    }
    out
}

/// COR-301 [B] (the 20 seeds, the 500 decisions and the oracle of the pass criteria). 20 seeds
/// vary the pod counts (1 to 12), the bounds, the rules (CPU, memory, an app-wide `mean` rule and
/// an app-wide `total` rule, alone and together) and the observed values (random, exactly at the
/// target, zero, enormous and, now and then, negative); 3 apps per seed, 10 rounds each: 600
/// decisions. In every round the test computes `clamp(max(recommendation), min, max)` from the
/// committed count and the values it set, in integers, and the committed count
/// (`AppStatus.desired_pods`) must reach it and stay; `min <= count <= max` at every sample.
/// Negative control: the run counts the decisions whose winning quotient is not a whole number
/// (a build that floors or rounds to nearest commits another count there), the decisions clamped
/// at max and at min (a build without the clamp commits another count there) and those that
/// change the count (a vacuous table); the test fails below fixed floors.
///
/// Counts: 20 seeds and 600 decisions by default and under `NCA_FULL=1` (the record's: 20 seeds,
/// at least 500 decisions; nothing was cut, so the switch changes nothing here).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_seeded_decisions_match_the_oracle_over_600_decisions() {
    let lab = Lab::three(0).await;
    for i in 0..3 {
        lab.inject(i, &Size::exact(60.0, 128 * 1024, 1000)).await;
    }
    // Two tables of ten seeds: the pod addresses of a machine are 254.
    let half = count(20, 20) / 2;
    let mut first: Vec<Case> = (0..half as u64).flat_map(t1_cases).collect();
    let mut stats = run_table(&lab, &mut first, 10, 3_000, 301, false).await;
    remove_cases(&lab, &first).await;
    let mut second: Vec<Case> = (half as u64..2 * half as u64).flat_map(t1_cases).collect();
    let more = run_table(&lab, &mut second, 10, 3_000, 3_010, false).await;
    stats.add(&more);
    eprintln!("cor301 table: {stats:?}");
    assert!(stats.decisions >= 500, "{stats:?}");
    assert!(stats.changes >= 150, "a vacuous table: {stats:?}");
    assert!(
        stats.ceil_differs_from_floor >= 100,
        "floor would pass: {stats:?}"
    );
    assert!(
        stats.at_max >= 40 && stats.at_min >= 40,
        "no clamp needed: {stats:?}"
    );
    lab.shutdown().await;
}

// ═════════════════════════════ COR-302: the decision table of custom samples ═════════════════════════════

fn t2_cases(seed: u64, scraped_slot: bool) -> Case {
    let mut rng = Rng::new(seed * 104729 + 3);
    let min = 1 + rng.below(2) as u32;
    let max = (min + 3 + rng.below(5) as u32).min(8);
    let n = min + rng.below((max - min + 1) as u64) as u32;
    let target = [5u64, 10, 50, 100][rng.below(4) as usize];
    let rules = match seed % 5 {
        0 => vec![Rule::Ext {
            name: "q".into(),
            target,
            total: true,
            per_pod: true,
        }],
        1 => vec![Rule::Ext {
            name: "q".into(),
            target,
            total: true,
            per_pod: false,
        }],
        2 => vec![Rule::Ext {
            name: "q".into(),
            target,
            total: false,
            per_pod: true,
        }],
        3 => vec![
            Rule::Ext {
                name: "q".into(),
                target,
                total: false,
                per_pod: false,
            },
            Rule::Ext {
                name: "w".into(),
                target: 20,
                total: true,
                per_pod: true,
            },
        ],
        _ => vec![
            Rule::Ext {
                name: "q".into(),
                target,
                total: true,
                per_pod: false,
            },
            Rule::Ext {
                name: "w".into(),
                target: 20,
                total: false,
                per_pod: true,
            },
        ],
    };
    let scraped = scraped_slot || matches!(rules[0], Rule::Scraped { .. });
    Case {
        id: format!("c302s{seed:02}"),
        min,
        max: if scraped { max.min(8) } else { max },
        rules,
        n,
        scraped,
    }
}

/// COR-302 [B] (the 20 seeds and 400 evaluations of the pass criteria). On a 3-controller cluster,
/// 20 apps (one per seed, 1 to 8 pods) with custom rules of every kind: per-pod `total`, app-wide
/// `total`, per-pod `mean`, app-wide `mean`, two rules at once, and `total`
/// and `mean` rules together (the scraped rules are the next test's and the existing scrape file's). Each round the per-pod samples are pushed in random order through random
/// controllers, some repeated with the same timestamp (a retry) and some older with another value
/// (a late duplicate that must lose); the oracle sums each pod once. 22 rounds, 440 evaluations,
/// zero mismatches. Negative control: a build that sums every received sample commits a different
/// count whenever a repeat or an older sample was sent, and the table counts the evaluations of
/// each kind (the test fails if none had a duplicate or a stale one).
///
/// Counts: 20 seeds and 440 evaluations by default and under `NCA_FULL=1` (the record's: 20
/// seeds, 400 evaluations; nothing was cut).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_seeded_custom_samples_count_each_pod_once_over_440_evaluations() {
    let lab = Lab::three(1).await;
    for i in 0..3 {
        lab.inject(i, &Size::exact(60.0, 128 * 1024, 1000)).await;
    }
    let mut cases: Vec<Case> = (0..count(20, 20) as u64)
        .map(|s| t2_cases(s, false))
        .collect();
    let stats = run_table(&lab, &mut cases, 22, 3_000, 302, true).await;
    eprintln!("cor302 table: {stats:?}");
    assert!(stats.decisions >= 400, "{stats:?}");
    assert!(stats.changes >= 200, "a vacuous table: {stats:?}");
    lab.shutdown().await;
}

// ═════════════════════════════ COR-303: the decision clock ═════════════════════════════

/// An app at `n` pods that the cluster's own autoscaler leaves alone (min = max), for the
/// decision clock to ask about.
async fn still_app(lab: &Lab, id: &str, n: u32) {
    lab.put(asvc(id, 0.1, 32).scale(n)).await;
    lab.wait_running(id, n as u64, 60).await;
    lab.put(with_scale(
        asvc(id, 0.1, 32),
        policy(n, n, vec![r_cpu(70.0)], 60_000, 60_000),
    ))
    .await;
}

/// COR-303 [B] (a rule exactly `max_age` old counts as valid, one millisecond older is stale; 20
/// seeds that jitter the timing around the boundary). The leader's decision function is asked on
/// the committed snapshot of a real cluster at times chosen to the millisecond: 4 pods at 20 % CPU,
/// rules cpu 70 and a total queue of target 100 with a random `max_age`, the queue sample (800,
/// asking for 8) taken at `t0`. At `t0 + max_age + d` the queue is valid for `d <= 0` and the app
/// scales up to 8; for `d >= 1` the queue is stale, the CPU rule alone would shrink the app to 2,
/// and nothing is committed. Negative control: the two sides of the boundary are the same
/// inputs one millisecond apart; every row has its twin, and a stale queue with the CPU at 140 %
/// still scales up (the CPU rule is valid): so the silence is the stale rule's doing.
///
/// Counts: 20 seeds by default and under `NCA_FULL=1` (the record's 20; nothing was cut).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor303_max_age_boundary_to_the_millisecond_over_20_seeds() {
    let lab = Lab::one_sized(2, &Size::big()).await;
    still_app(&lab, "mb", 4).await;
    let base = DecisionBench::new(&lab).await;
    let mut checks = 0;
    for seed in 0..count(20, 20) as u64 {
        let mut rng = Rng::new(seed + 3030);
        let max_age = 1_000 + rng.below(119_000) as i64;
        let t0 = now_ms_i64() + rng.below(1_000_000) as i64;
        for d in [-1_000i64, -5, -1, 0, 1, 2, 5, 1_000] {
            let at = t0 + max_age + d;
            let rules = vec![
                nabedra_container_apps::types::Metric::Cpu { target: 70.0 },
                ext_total("queue", 100.0, max_age),
            ];
            let mut b = base.fresh();
            b.set_policy("mb", pol(1, 10, rules.clone(), "1s", "1s"), 4);
            b.push_global("mb", "queue", 800.0, t0);
            b.usage_all("mb", 20, at); // 20 % of the request: the CPU rule asks for 2
            let got = b.decide("mb", at);
            if d <= 0 {
                assert_eq!(
                    got,
                    Some(8),
                    "seed {seed}: age {} of {max_age}: valid",
                    max_age + d
                );
            } else {
                assert_eq!(
                    got,
                    None,
                    "seed {seed}: age {} of {max_age}: stale",
                    max_age + d
                );
            }
            checks += 1;
            // Control: the same stale queue, the CPU at 140 %: the valid rule still scales up.
            if d >= 1 {
                let mut b = base.fresh();
                b.set_policy("mb", pol(1, 10, rules, "1s", "1s"), 4);
                b.push_global("mb", "queue", 800.0, t0);
                b.usage_all("mb", 140, at);
                assert_eq!(
                    b.decide("mb", at),
                    Some(8),
                    "seed {seed}: cpu 140 %: ceil(4 x 140 / 70)"
                );
                checks += 1;
            }
        }
    }
    assert!(checks >= 200, "{checks}");
    lab.shutdown().await;
}

/// COR-303 [B] (scenarios (a) to (e) of the pass criteria over 20 seeds and 60 simulated
/// minutes). 4 pods, min 1, max 10, rules cpu 70 and a total external `queue` (target 100,
/// `max_age` 60 s), cooldowns 1 s, the clock stepped one second at a time with a random sub-second
/// phase per seed, the pods reporting their CPU every step. (a) the queue never pushed, CPU 20 %
/// for 60 minutes: zero commits; control: a queue sample of 0 (a real zero demand) commits 2.
/// (b) the queue pushed once (400) then silent: nothing for 30 further minutes although the CPU
/// asks for 2; the CPU at 140 % then commits 8 although the queue is stale (at least one
/// scale-up per seed). (c) the queue resumes with 100 and CPU 20 % at 4 pods: commits 2 at once;
/// at 8 pods after a scale-up half a second ago: nothing until the down cooldown has passed,
/// then 3 (ceil(8 x 20 / 70)). (d) 2 of 4 pods report nothing (a crash loop), the queue fresh at
/// 100: no change for 30 minutes; control: all four report, commits 2. (e) a CPU-only app whose
/// pods report no observation for 30 minutes: no change; control: reports resume, commits 2.
/// Negative control: every scenario ends with its control, so the stillness is the missing data's
/// doing; a build that reads a missing rule as zero demand commits 2 in (a), (d) and (e).
///
/// Counts: 20 seeds and 60 minutes of decision clock in (a) by default and under `NCA_FULL=1`
/// (the record's 20 seeds and 60 minutes; nothing was cut).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor303_missing_data_never_shrinks_over_20_seeds_and_60_simulated_minutes() {
    use nabedra_container_apps::types::Metric;
    let lab = Lab::one_sized(3, &Size::big()).await;
    still_app(&lab, "ms", 8).await; // eight pods run; the cases below count four or eight of them
    let base = DecisionBench::new(&lab).await;
    let both = || {
        vec![
            Metric::Cpu { target: 70.0 },
            ext_total("queue", 100.0, 60_000),
        ]
    };
    let mut scale_ups = 0;
    let mut silent_steps = 0u64;
    let seeds = count(20, 20) as u64;
    for seed in 0..seeds {
        let mut rng = Rng::new(seed + 777);
        let t0 = now_ms_i64() + rng.below(10_000_000) as i64;
        let phase = rng.below(1_000) as i64;
        let tick = |k: i64| t0 + k * 1_000 + phase;
        // (a)
        let mut b = base.fresh();
        b.set_policy("ms", pol(1, 10, both(), "1s", "1s"), 4);
        for k in 0..3_600 {
            b.usage_all("ms", 20, tick(k));
            assert_eq!(b.decide("ms", tick(k)), None, "seed {seed} (a) step {k}");
            silent_steps += 1;
        }
        b.push_global("ms", "queue", 0.0, tick(3_600));
        b.usage_all("ms", 20, tick(3_600));
        assert_eq!(
            b.decide("ms", tick(3_600)),
            Some(2),
            "seed {seed} (a) control"
        );
        // (b)
        let mut b = base.fresh();
        b.set_policy("ms", pol(1, 10, both(), "1s", "1s"), 4);
        b.push_global("ms", "queue", 400.0, tick(0));
        for k in 0..(60 + 1_800) {
            b.usage_all("ms", 20, tick(k));
            assert_eq!(b.decide("ms", tick(k)), None, "seed {seed} (b) step {k}");
            silent_steps += 1;
        }
        let kb = 60 + 1_800;
        b.usage_all("ms", 140, tick(kb));
        assert_eq!(
            b.decide("ms", tick(kb)),
            Some(8),
            "seed {seed} (b) scale-up on the CPU rule"
        );
        scale_ups += 1;
        // (c) after (b): the queue resumes, the CPU falls back.
        b.push_global("ms", "queue", 100.0, tick(kb) + 500);
        b.usage_all("ms", 20, tick(kb) + 500);
        assert_eq!(
            b.decide("ms", tick(kb) + 500),
            None,
            "seed {seed} (c) inside the cooldown"
        );
        b.usage_all("ms", 20, tick(kb) + 999);
        b.push_global("ms", "queue", 100.0, tick(kb) + 999);
        assert_eq!(
            b.decide("ms", tick(kb) + 999),
            None,
            "seed {seed} (c) 1 ms before the cooldown"
        );
        b.usage_all("ms", 20, tick(kb) + 1_000);
        b.push_global("ms", "queue", 100.0, tick(kb) + 1_000);
        assert_eq!(
            b.decide("ms", tick(kb) + 1_000),
            Some(3),
            "seed {seed} (c) after the cooldown"
        );
        // (c) at 4 pods, nothing before.
        let mut b = base.fresh();
        b.set_policy("ms", pol(1, 10, both(), "1s", "1s"), 4);
        b.push_global("ms", "queue", 100.0, tick(0));
        b.usage_all("ms", 20, tick(0));
        assert_eq!(
            b.decide("ms", tick(0)),
            Some(2),
            "seed {seed} (c) at 4 pods"
        );
        // (d)
        let mut b = base.fresh();
        b.set_policy("ms", pol(1, 10, both(), "1s", "1s"), 4);
        for k in 0..1_800 {
            b.push_global("ms", "queue", 100.0, tick(k));
            b.usage_slots("ms", Some(2), 20, tick(k));
            assert_eq!(b.decide("ms", tick(k)), None, "seed {seed} (d) step {k}");
            silent_steps += 1;
        }
        b.usage_all("ms", 20, tick(1_800));
        b.push_global("ms", "queue", 100.0, tick(1_800));
        assert_eq!(
            b.decide("ms", tick(1_800)),
            Some(2),
            "seed {seed} (d) control"
        );
        // (e)
        let mut b = base.fresh();
        b.set_policy(
            "ms",
            pol(1, 10, vec![Metric::Cpu { target: 70.0 }], "1s", "1s"),
            4,
        );
        for k in 0..1_800 {
            assert_eq!(b.decide("ms", tick(k)), None, "seed {seed} (e) step {k}");
            silent_steps += 1;
        }
        b.usage_all("ms", 20, tick(1_800));
        assert_eq!(
            b.decide("ms", tick(1_800)),
            Some(2),
            "seed {seed} (e) control"
        );
    }
    assert_eq!(scale_ups, seeds, "a scale-up in (b) in every seed");
    assert!(silent_steps >= seeds * 9_000, "{silent_steps}");
    lab.shutdown().await;
}

// ═════════════════════════════ COR-301 (e): the square wave ═════════════════════════════

/// COR-301 [B] ((e) of the pass criteria: 20 seeds, a square wave for 5 minutes, then 60 s of
/// silence). `Autoscale(min=2, max=6, scale_up_cooldown="2s", scale_down_cooldown="2s")` with an
/// external total rule of target 100; every second of the simulated 5 minutes a sample of 0 or of
/// 50 times the target (5000, a period of 8 s, a random phase per seed) is pushed, the decision
/// function runs every 250 ms. Every committed count is within 2..6, both 6 and, after it, 2 are
/// reached in every seed, and the count after the 60 s of silence is within 2..6 (no sample is
/// read as zero demand, the count holds). Negative control: the unclamped recommendation at the
/// high value is 50, so a variant without the clamp commits 50 where this commits 6; the test
/// asserts the oracle value.
///
/// Counts: 20 seeds of 5 minutes of decision clock by default and under `NCA_FULL=1` (the
/// record's 20 seeds; nothing was cut).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_square_wave_stays_within_min_and_max_over_20_seeds() {
    let lab = Lab::one_sized(4, &Size::big()).await;
    still_app(&lab, "sw", 2).await;
    let base = DecisionBench::new(&lab).await;
    let high = 50.0 * 100.0;
    assert!(
        (high / 100.0f64).ceil() as u64 > 6,
        "the unclamped count would leave max"
    );
    let mut commits = 0u64;
    let seeds = count(20, 20) as u64;
    for seed in 0..seeds {
        let mut rng = Rng::new(seed + 91);
        let phase = rng.below(8_000) as i64;
        let t0 = now_ms_i64() + rng.below(1_000_000) as i64;
        let mut b = base.fresh();
        b.set_policy(
            "sw",
            pol(2, 6, vec![ext_total("ext", 100.0, 60_000)], "2s", "2s"),
            2,
        );
        let mut seen_six = false;
        let mut seen_two_after_six = false;
        let mut last = 2;
        let wave_end = 5 * 60 * 4;
        for k in 0..wave_end {
            let now = t0 + k * 250;
            if k % 4 == 0 {
                let sec = (k / 4 * 1_000 + phase) / 1_000;
                let v = if sec % 8 < 4 { high } else { 0.0 };
                b.push_global("sw", "ext", v, now);
            }
            if let Some(c) = b.decide("sw", now) {
                assert!(
                    (2..=6).contains(&c),
                    "seed {seed}: committed {c} at step {k}"
                );
                commits += 1;
                last = c;
                seen_six |= c == 6;
                seen_two_after_six |= seen_six && c == 2;
            }
        }
        assert!(
            seen_six && seen_two_after_six,
            "seed {seed}: the wave never reached both ends"
        );
        // Sixty seconds of silence: the last sample goes stale, the count holds.
        for k in wave_end..wave_end + 90 * 4 {
            let now = t0 + k * 250;
            if let Some(c) = b.decide("sw", now) {
                assert!(
                    (2..=6).contains(&c),
                    "seed {seed}: committed {c} in the silence"
                );
                // A scale-up on the last valid sample is possible while it is fresh; never a
                // scale-down once it is stale (more than 60 s old).
                if c < last {
                    assert!(
                        now - (t0 + (wave_end - 4) * 250) <= 60_000,
                        "seed {seed}: shrank on stale data"
                    );
                }
                last = c;
            }
        }
        assert!((2..=6).contains(&b.replicas("sw")), "seed {seed}");
    }
    assert!(commits >= seeds * 40, "{commits}");
    lab.shutdown().await;
}

// ═════════════════════════════ COR-301 (f): mean and total through a member node ═════════════════════════════

/// COR-301 [B] ((f) of the pass criteria). Three controllers; two apps of 2 pods with a custom
/// external rule of target 100, one `mean`, one `total`, pushed through a FOLLOWER controller.
/// `mean`: a push of 300 commits 6 (ceil(2 x 300 / 100)), then a push of 50 commits 3 after the
/// cooldown (ceil(6 x 50 / 100)); `total`: 300 commits 3 and 50 commits 1. The timelines are
/// [2, 6, 3] and [2, 3, 1] (the first point may be missing: a watch starts after a commit). Negative control: the two apps differ only in `aggregation`,
/// and each timeline fails the other's rule (a build that reads `total` as `mean` reaches 6
/// where this reaches 3).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_mean_and_total_pushed_through_a_member_node() {
    let lab = Lab::three(5).await;
    for id in ["fm", "ft"] {
        lab.put(asvc(id, 0.1, 32).scale(2)).await;
    }
    for id in ["fm", "ft"] {
        lab.wait_running(id, 2, 40).await;
    }
    let leader = lab.leader().await;
    let follower = lab.other_than(leader);
    for id in ["fm", "ft"] {
        lab.push_via(follower, id, "m", 300.0, None, None)
            .await
            .ok();
    }
    lab.put(with_scale(
        asvc("fm", 0.1, 32),
        policy(
            1,
            12,
            vec![r_custom("m", 100.0, "mean", "external", 60_000)],
            1_500,
            1_500,
        ),
    ))
    .await;
    lab.put(with_scale(
        asvc("ft", 0.1, 32),
        policy(
            1,
            12,
            vec![r_custom("m", 100.0, "total", "external", 60_000)],
            1_500,
            1_500,
        ),
    ))
    .await;
    let mean = lab.watch("fm", secs(20), |t| t.last() == Some(6)).await;
    let total = lab.watch("ft", secs(20), |t| t.last() == Some(3)).await;
    // (The first sample of a watch may already show the committed count.)
    assert!(
        matches!(mean.counts().as_slice(), [6] | [2, 6]),
        "mean of 300 at 2 pods: {mean:?}"
    );
    assert!(
        matches!(total.counts().as_slice(), [3] | [2, 3]),
        "total of 300: {total:?}"
    );
    for id in ["fm", "ft"] {
        lab.push_via(follower, id, "m", 50.0, None, None).await.ok();
    }
    let mean = lab.watch("fm", secs(20), |t| t.last() == Some(3)).await;
    let total = lab.watch("ft", secs(20), |t| t.last() == Some(1)).await;
    assert!(
        matches!(mean.counts().as_slice(), [3] | [6, 3]),
        "mean of 50 at 6 pods: {mean:?}"
    );
    assert!(
        matches!(total.counts().as_slice(), [1] | [3, 1]),
        "total of 50: {total:?}"
    );
    lab.shutdown().await;
}

// ═════════════════════════════ COR-302: sources, stopped pods, two controllers ═════════════════════════════

/// COR-302 [B] ((c) of the pass criteria, the reverse direction, and the same sample received
/// through every controller). Spec: "for aggregation total the observed total is the app's latest
/// fresh global sample when one exists, otherwise the sum of each pod's latest fresh sample". Three
/// pods have each pushed 100 for `qd` and an app-wide `qd` of 1000 is pushed too, target 100: the
/// app-wide value counts ONCE and the per-pod ones are not added to it: 10, not 13. (v2.md §5
/// makes custom names unique within an app, so "one name from both sources" is not constructible;
/// the mixed global and per-pod case is the one where the sources of one rule can disagree.)
/// Negative control: the same app before the global push asks for 3 (the sum of the pods), so the
/// two samples are different demands and the count tells which one was read.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_global_sample_beside_per_pod_samples_is_counted_instead_of_their_sum() {
    let lab = Lab::one(0).await;
    lab.put(asvc("mxd", 0.1, 32).scale(3)).await;
    lab.wait_running("mxd", 3, 40).await;
    let ids = lab.pod_ids("mxd").await;
    let ts = now_ms_i64();
    for id in &ids {
        lab.push_pod("mxd", "qd", 100.0, id, Some(ts)).await;
    }
    lab.put(with_scale(
        asvc("mxd", 0.1, 32),
        policy(1, 40, vec![r_ext("qd", 100.0, 60_000)], 500, 60_000),
    ))
    .await;
    lab.stays_at("mxd", 3, secs(2)).await; // the sum of the pods: 3 (the control)
    lab.push("mxd", "qd", 1000.0).await; // the app-wide sample
    let t = lab
        .watch("mxd", secs(15), |t| t.last().is_some_and(|c| c > 3))
        .await;
    assert_eq!(
        t.last(),
        Some(10),
        "the global sample alone (1000 / 100), not 1000 + 300: {t:?}"
    );
    lab.shutdown().await;
}

/// COR-302 [B] (a metric that a pod serves under the name of an external rule is invisible to
/// it). Pods serve `q 1000` on their `metrics_port`; the rule on `q` is `external`, and a second
/// rule (`w`, source `app`) keeps the scraper running. The scraped `q` moves nothing for 4 s and
/// `apps.metrics` never lists it; a push of `q` = 500 then commits 5 (the control: the external
/// rule does read `q`, so the stillness is the source rule's).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_scraped_metric_is_invisible_to_an_external_rule_of_the_same_name() {
    let lab = Lab::one(1).await;
    let mut app = asvc("rv", 0.1, 32);
    app.0["pod_spec"]["metrics_port"] = json!(9100);
    // The rules are there from the first deploy (the machine scrapes the pods that carry them).
    lab.put(with_scale(
        app,
        policy(
            2,
            12,
            vec![
                r_ext("q", 100.0, 60_000),
                r_custom("w", 100.0, "total", "app", 60_000),
            ],
            500,
            60_000,
        ),
    ))
    .await;
    lab.wait_running("rv", 2, 40).await;
    for s in 0..2 {
        lab.c.world.set_metrics(
            &format!("rv/main/{s}"),
            Some("# TYPE q gauge\nq 1000\n# TYPE w gauge\nw 1\n"),
        );
    }
    wait_until(secs(30), "apps.metrics shows the scraped w", || {
        let lab = &lab;
        async move {
            let m = lab.app_metrics("rv").await;
            m["custom"].get("w").is_some().then_some(())
        }
    })
    .await;
    lab.stays_at("rv", 2, secs(3)).await;
    let m = lab.app_metrics("rv").await;
    assert!(
        m["custom"].get("q").is_none(),
        "a scraped q reached the store of q: {m}"
    );
    lab.push("rv", "q", 500.0).await;
    lab.wait_desired("rv", 5, 15).await;
    lab.shutdown().await;
}

/// COR-302 (source `app`), COR-301: an app that is already running gets a `Metric.custom(source
/// = "app")` rule by a redeploy that changes only `scale`: its running pods are scraped from then
/// on (every `autoscale_interval`) and the rule decides. Two pods serve `w 300` each, rule `w`
/// total target 100: 6. The count 6 is only reachable from the scraped values (the control).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_rule_added_to_a_running_app_scrapes_its_running_pods() {
    let lab = Lab::one(3).await;
    let mut app = asvc("late", 0.1, 32);
    app.0["pod_spec"]["metrics_port"] = json!(9100);
    lab.put(app.clone().scale(2)).await;
    lab.wait_running("late", 2, 40).await;
    for s in 0..2 {
        lab.c
            .world
            .set_metrics(&format!("late/main/{s}"), Some("# TYPE w gauge\nw 300\n"));
    }
    lab.put(with_scale(
        app,
        policy(
            1,
            12,
            vec![r_custom("w", 100.0, "total", "app", 60_000)],
            500,
            60_000,
        ),
    ))
    .await;
    lab.wait_desired("late", 6, 30).await;
    lab.shutdown().await;
}

/// COR-302 (source `app`), COR-301: six pods of one app spread over three machines each serve
/// `w 150`; the rule `w` is a total of target 100 (min 1, max 12). Every machine scrapes its own
/// pods and every pod counts once: 6 x 150 / 100 = 9. A build that counted only the pods of one
/// machine would see 300 (3) and, with half the pods missing, would not even scale down: the
/// count would stay 6.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_scraped_samples_of_pods_on_every_machine_count_once_each() {
    let lab = Lab::three(4).await;
    for i in 0..3 {
        lab.inject(i, &Size::exact(60.0, 128 * 1024, 1000)).await;
    }
    let mut app = asvc("mm", 0.1, 32);
    app.0["pod_spec"]["metrics_port"] = json!(9100);
    lab.put(with_scale(
        app,
        policy(
            6,
            12,
            vec![r_custom("w", 100.0, "total", "app", 60_000)],
            500,
            60_000,
        ),
    ))
    .await;
    lab.wait_running("mm", 6, 60).await;
    let machines: std::collections::BTreeSet<String> = lab
        .pods("mm")
        .await
        .iter()
        .filter_map(|p| p["machine_id"].as_str().map(str::to_string))
        .collect();
    assert!(
        machines.len() >= 2,
        "the pods are on one machine: {machines:?}"
    );
    for s in 0..6 {
        lab.c
            .world
            .set_metrics(&format!("mm/main/{s}"), Some("# TYPE w gauge\nw 150\n"));
    }
    lab.wait_desired("mm", 9, 30).await;
    lab.stays_at("mm", 9, secs(2)).await;
    lab.shutdown().await;
}

/// COR-302 [B] ((e) of the pass criteria: stopping a pod removes its sample from the next
/// evaluation). Three pods each pushed 100 for a per-pod total rule of target 100: 3. The policy
/// is narrowed to max 2: the count is 2 and the pod of slot 2 stops. The policy is widened again
/// (max 10): the samples of slots 0 and 1 make 200, so the count stays 2 for 4 s; had the stopped
/// pod's 100 stayed, it would be 300 and the app would climb back to 3. Negative control: before
/// the stop the same rule and sample asked for 3.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_the_sample_of_a_stopped_pod_is_dropped() {
    let lab = Lab::one(2).await;
    lab.put(asvc("sp", 0.1, 32).scale(3)).await;
    lab.wait_running("sp", 3, 40).await;
    let ids = lab.pod_ids("sp").await;
    let ts = now_ms_i64();
    for id in &ids {
        lab.push_pod("sp", "q", 100.0, id, Some(ts)).await;
    }
    let with_max = |max: u32| {
        with_scale(
            asvc("sp", 0.1, 32),
            policy(1, max, vec![r_ext("q", 100.0, 60_000)], 500, 500),
        )
    };
    lab.put(with_max(3)).await;
    lab.stays_at("sp", 3, secs(2)).await; // the control: three pods, 300
    lab.put(with_max(2)).await;
    lab.wait_desired("sp", 2, 15).await;
    lab.wait_running("sp", 2, 30).await;
    lab.put(with_max(10)).await;
    lab.stays_at("sp", 2, secs(4)).await;
    lab.shutdown().await;
}

/// COR-302 [B] (a push received through two controllers replaces rather than adds). Three
/// controllers, an app of 3 pods with a per-pod total rule of target 100: every pod's sample (100,
/// one timestamp) is pushed twice through each of the three controllers (6 receipts of each
/// sample): the count stays 3 for 4 s, not 9 or 18. Negative control: a newer sample of 200 for one
/// pod, pushed once, commits 4 (200 + 100 + 100).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_sample_received_through_every_controller_counts_once() {
    let lab = Lab::three(3).await;
    lab.put(asvc("tc", 0.1, 32).scale(3)).await;
    lab.wait_running("tc", 3, 40).await;
    let ids = lab.pod_ids("tc").await;
    let ts = now_ms_i64();
    for _ in 0..2 {
        for node in 0..3 {
            for id in &ids {
                lab.push_via(node, "tc", "q", 100.0, Some(id), Some(ts))
                    .await
                    .ok();
            }
        }
    }
    lab.put(with_scale(
        asvc("tc", 0.1, 32),
        policy(1, 20, vec![r_ext("q", 100.0, 60_000)], 500, 60_000),
    ))
    .await;
    lab.stays_at("tc", 3, secs(4)).await;
    lab.push_via(1, "tc", "q", 200.0, Some(&ids[0]), Some(ts + 1_000))
        .await
        .ok();
    lab.wait_desired("tc", 4, 15).await;
    lab.shutdown().await;
}

// ───────────── COR-302: the app-wide sample beside per-pod samples (decision table) ─────────────

/// The samples one custom rule sees: an app-wide one and one per pod (value, age in ms at the time
/// of the decision); `None` is a sample never pushed.
#[derive(Clone, Debug)]
struct Samples {
    global: Option<(f64, i64)>,
    pods: Vec<Option<(f64, i64)>>,
}

const MAX_AGE: i64 = 60_000;

fn fresh(age: i64) -> bool {
    age <= MAX_AGE
}

/// The rule's own recommendation by the plan (`cluster/app/scaling.md`; COR-302): a fresh app-wide
/// sample is the observed value on its own, for total and mean rules; without one, the fresh
/// per-pod samples. `None`: the rule has no valid data. The `bool` is "complete" (the app-wide
/// sample, or every pod reported): only a complete rule may lower the count.
fn expect_rule(total: bool, target: f64, current: u32, s: &Samples) -> Option<(u32, bool)> {
    let ceil = |x: f64| x.ceil().max(0.0) as u32;
    if let Some((g, age)) = s.global {
        if fresh(age) {
            let d = if total {
                ceil(g / target)
            } else {
                ceil(f64::from(current) * g / target)
            };
            return Some((d, true));
        }
    }
    let live: Vec<f64> = s
        .pods
        .iter()
        .filter_map(|p| p.filter(|(_, age)| fresh(*age)).map(|(v, _)| v))
        .collect();
    if live.is_empty() {
        return None;
    }
    let sum: f64 = live.iter().sum();
    let d = if total {
        ceil(sum / target)
    } else {
        ceil(f64::from(current) * (sum / live.len() as f64) / target)
    };
    Some((d, live.len() >= current as usize))
}

/// What the autoscaler commits for the rules given each rule's samples, from the plan: the
/// maximum recommendation of the valid rules, never below the current count while a rule has no
/// valid data or is incomplete, clamped to [min, max]; `None` when that is the current count.
fn expect_decision(
    rules: &[(bool, f64, Samples)],
    current: u32,
    min: u32,
    max: u32,
) -> Option<u32> {
    let mut best: Option<u32> = None;
    let mut hold = false;
    for (total, target, s) in rules {
        match expect_rule(*total, *target, current, s) {
            Some((d, complete)) => {
                best = best.max(Some(d));
                hold |= !complete;
            }
            None => hold = true,
        }
    }
    let mut d = best.unwrap_or(current);
    if hold {
        d = d.max(current);
    }
    let d = d.clamp(min, max);
    (d != current).then_some(d)
}

fn custom(name: &str, target: f64, total: bool) -> nabedra_container_apps::types::Metric {
    nabedra_container_apps::types::Metric::Custom {
        name: name.into(),
        target,
        aggregation: if total {
            ScaleAggregation::Total
        } else {
            ScaleAggregation::Mean
        },
        source: ScaleSource::External,
        max_age: Some(MAX_AGE),
    }
}

/// The leader's decision function asked at `now` for the rules `(name, total, target, samples)`
/// of an app of `current` pods and the policy [min, max].
fn ask(
    base: &DecisionBench,
    rules: &[(&str, bool, f64, Samples)],
    current: u32,
    min: u32,
    max: u32,
    now: i64,
) -> Option<u32> {
    let mut b = base.fresh();
    let metrics = rules
        .iter()
        .map(|(n, total, t, _)| custom(n, *t, *total))
        .collect();
    b.set_policy("mw", pol(min, max, metrics, "1s", "1s"), current);
    let ids = b.pod_ids("mw");
    for (name, _, _, s) in rules {
        if let Some((v, age)) = s.global {
            b.push_global("mw", name, v, now - age);
        }
        for (id, p) in ids.iter().zip(&s.pods) {
            if let Some((v, age)) = p {
                b.push_pod("mw", id, name, *v, now - age);
            }
        }
    }
    b.decide("mw", now)
}

fn per_pod(vals: &[f64]) -> Samples {
    Samples {
        global: None,
        pods: vals.iter().map(|v| Some((*v, 1_000))).collect(),
    }
}

fn with_global(mut s: Samples, v: f64, age: i64) -> Samples {
    s.global = Some((v, age));
    s
}

fn only_global(v: f64, age: i64) -> Samples {
    Samples {
        global: Some((v, age)),
        pods: vec![None; 4],
    }
}

/// COR-302 [B] (the app-wide sample: what the rule observes when it is there, when it went stale
/// and when it is the only one; the plan: "A cluster-wide queue depth is reported once, not repeated
/// by every pod"). The leader's decision function is asked on the committed snapshot of a real
/// cluster (4 pods, target 100, `max_age` 60 s, min 1, max 20 unless said), one case per row; every
/// expected count is written out and also computed by an independent oracle (`expect_decision`).
///
/// Total rule: (a) only per-pod samples [250, 50, 30, 100]: their sum, 5; (b) a fresh app-wide 700
/// beside the same fresh per-pod samples: 7 and not 12 (700 + 430 summed) or 5 (the per-pod sum);
/// (c) the app-wide sample stale by 1 ms while the per-pod ones are fresh: 5; (d) both stale: no
/// change (stale data never shrinks or grows the app), also with the app-wide one alone; (e) an
/// app-wide sample alone, 100, lowers 4 pods to 1 (complete) while per-pod samples of 2 of 4 pods
/// of the same sum do not (incomplete); (f) the recommendation is never above max (a huge
/// sample) or below min (0, with min 2).
///
/// Mean rule: (a) per-pod [200, 100, 300, 400]: mean 250, 10; (b) a fresh app-wide 150 beside them:
/// 6, not 10 and not the mean of all five samples (230, so 10 again); (c) stale app-wide: 10;
/// (d) both stale: no change; (e) app-wide alone lowers (25 gives 1), 2 of 4 pods of the same
/// mean do not; (f) clamps.
///
/// Two rules on one app, one fed app-wide and one per pod, take the larger recommendation; a rule
/// without valid data or incomplete holds the other's lowering.
///
/// Negative control: every "used alone" row (b) also asserts the count a build that sums (or
/// averages) every received sample would commit and that it differs from the right one, and a
/// seeded sweep (random freshness, subsets, targets; 60 cases per seed) compares every decision
/// with the oracle and counts the cases where the two disagree with the sum-everything rule.
///
/// Counts: 3 seeds by default, the record's 20 under `NCA_FULL=1`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_app_wide_samples_table_for_total_and_mean_rules() {
    let lab = Lab::one_sized(4, &Size::big()).await;
    still_app(&lab, "mw", 4).await;
    let base = DecisionBench::new(&lab).await;
    let now = now_ms_i64() + 1_000_000;
    let pods = [250.0, 50.0, 30.0, 100.0];
    let one = |total: bool, s: Samples, min: u32, max: u32| {
        let got = ask(&base, &[("q", total, 100.0, s.clone())], 4, min, max, now);
        let oracle = expect_decision(&[(total, 100.0, s)], 4, min, max);
        assert_eq!(got, oracle, "the decision and the plan's oracle disagree");
        got
    };

    // ── total ──
    assert_eq!(
        one(true, per_pod(&pods), 1, 20),
        Some(5),
        "(a) per-pod sum 430"
    );
    let beside = with_global(per_pod(&pods), 700.0, 1_000);
    assert_eq!(
        one(true, beside, 1, 20),
        Some(7),
        "(b) the app-wide sample alone"
    );
    // Negative control of (b): the three readings are three different counts.
    assert_eq!(
        ((700.0f64 + 430.0) / 100.0).ceil() as u32,
        12,
        "(b) sum of everything"
    );
    assert_eq!(
        one(true, with_global(per_pod(&pods), 700.0, MAX_AGE), 1, 20),
        Some(7),
        "(b) exactly max_age old is still fresh"
    );
    let stale_global = with_global(per_pod(&pods), 700.0, MAX_AGE + 1);
    assert_eq!(
        one(true, stale_global, 1, 20),
        Some(5),
        "(c) stale app-wide: the per-pod sum"
    );
    let both = Samples {
        global: Some((700.0, MAX_AGE + 1)),
        pods: pods.iter().map(|v| Some((*v, MAX_AGE + 1))).collect(),
    };
    assert_eq!(one(true, both, 1, 20), None, "(d) both stale");
    assert_eq!(
        one(true, only_global(700.0, MAX_AGE + 1), 1, 20),
        None,
        "(d) stale alone"
    );
    assert_eq!(
        one(
            true,
            Samples {
                global: None,
                pods: vec![None; 4]
            },
            1,
            20
        ),
        None,
        "(d) nothing was ever pushed"
    );
    assert_eq!(
        one(true, only_global(100.0, 1_000), 1, 20),
        Some(1),
        "(e) app-wide alone lowers"
    );
    assert_eq!(
        one(true, only_global(700.0, 1_000), 1, 20),
        Some(7),
        "(e) app-wide alone raises"
    );
    let two_of_four = Samples {
        global: None,
        pods: vec![Some((50.0, 1_000)), Some((50.0, 1_000)), None, None],
    };
    assert_eq!(
        one(true, two_of_four, 1, 20),
        None,
        "(e) 2 of 4 pods never lower"
    );
    assert_eq!(
        one(true, per_pod(&[25.0; 4]), 1, 20),
        Some(1),
        "(e) all 4 pods lower"
    );
    assert_eq!(
        one(true, only_global(100_000.0, 1_000), 1, 20),
        Some(20),
        "(f) never above max"
    );
    assert_eq!(
        one(true, per_pod(&[100_000.0; 4]), 1, 20),
        Some(20),
        "(f) per pod never above max"
    );
    assert_eq!(
        one(true, only_global(0.0, 1_000), 2, 20),
        Some(2),
        "(f) never below min"
    );
    assert_eq!(
        one(true, per_pod(&[0.0; 4]), 2, 20),
        Some(2),
        "(f) per pod never below min"
    );

    // ── mean ──
    let mp = [200.0, 100.0, 300.0, 400.0];
    assert_eq!(
        one(false, per_pod(&mp), 1, 20),
        Some(10),
        "mean (a) 4 x 250 / 100"
    );
    assert_eq!(
        one(false, with_global(per_pod(&mp), 150.0, 1_000), 1, 20),
        Some(6),
        "mean (b) the app-wide mean alone: 4 x 150 / 100"
    );
    let all_five = (150.0 + 1000.0) / 5.0;
    assert_eq!(
        (4.0f64 * all_five / 100.0).ceil() as u32,
        10,
        "mean (b) control: mean of all five"
    );
    assert_eq!(
        one(false, with_global(per_pod(&mp), 150.0, MAX_AGE + 1), 1, 20),
        Some(10),
        "mean (c) stale app-wide"
    );
    let both = Samples {
        global: Some((150.0, MAX_AGE + 1)),
        pods: mp.iter().map(|v| Some((*v, MAX_AGE + 1))).collect(),
    };
    assert_eq!(one(false, both, 1, 20), None, "mean (d) both stale");
    assert_eq!(
        one(false, only_global(25.0, 1_000), 1, 20),
        Some(1),
        "mean (e) app-wide alone lowers"
    );
    let two_of_four = Samples {
        global: None,
        pods: vec![Some((25.0, 1_000)), Some((25.0, 1_000)), None, None],
    };
    assert_eq!(
        one(false, two_of_four, 1, 20),
        None,
        "mean (e) 2 of 4 pods never lower"
    );
    assert_eq!(
        one(false, only_global(1e6, 1_000), 1, 20),
        Some(20),
        "mean (f) max"
    );
    assert_eq!(
        one(false, only_global(0.0, 1_000), 2, 20),
        Some(2),
        "mean (f) min"
    );

    // ── two rules on one app ──
    let two = |a: Samples, a_total: bool, b: Samples, min: u32| {
        let rules = [
            ("qa", a_total, 100.0, a.clone()),
            ("qb", true, 100.0, b.clone()),
        ];
        let got = ask(&base, &rules, 4, min, 20, now);
        let oracle = expect_decision(&[(a_total, 100.0, a), (true, 100.0, b)], 4, min, 20);
        assert_eq!(got, oracle, "the decision and the plan's oracle disagree");
        got
    };
    assert_eq!(
        two(only_global(300.0, 1_000), true, per_pod(&pods), 1),
        Some(5),
        "qa app-wide 3, qb per pod 5: the larger"
    );
    assert_eq!(
        two(only_global(900.0, 1_000), true, per_pod(&pods), 1),
        Some(9),
        "qa app-wide 9, qb per pod 5: the larger"
    );
    assert_eq!(
        two(only_global(150.0, 1_000), false, per_pod(&pods), 1),
        Some(6),
        "qa a mean fed app-wide 6, qb per pod 5"
    );
    assert_eq!(
        two(only_global(100.0, 1_000), true, per_pod(&[25.0; 4]), 1),
        Some(1),
        "both want 1 and both are complete"
    );
    assert_eq!(
        two(
            only_global(100.0, 1_000),
            true,
            Samples {
                global: None,
                pods: vec![None; 4]
            },
            1
        ),
        None,
        "qb has no data: qa's lowering is held"
    );
    let half = Samples {
        global: None,
        pods: vec![Some((10.0, 1_000)), Some((10.0, 1_000)), None, None],
    };
    assert_eq!(
        two(only_global(100.0, 1_000), true, half, 1),
        None,
        "qb is incomplete (2 of 4 pods): qa's lowering is held"
    );

    // ── the sweep ──
    let mut disagree_with_sum = 0;
    let mut cases = 0;
    for seed in 0..count(3, 20) as u64 {
        let mut rng = Rng::new(seed * 4_391 + 302);
        for _ in 0..60 {
            let total = rng.below(2) == 0;
            let target = [10.0, 50.0, 100.0][rng.below(3) as usize];
            let age = |rng: &mut Rng| match rng.below(4) {
                0 => MAX_AGE + 1 + rng.below(5_000) as i64,
                1 => MAX_AGE,
                _ => rng.below(59_000) as i64,
            };
            let value = |rng: &mut Rng| rng.below(1_200) as f64;
            let global = (rng.below(3) != 0).then(|| (value(&mut rng), age(&mut rng)));
            let pods: Vec<Option<(f64, i64)>> = (0..4)
                .map(|_| (rng.below(4) != 0).then(|| (value(&mut rng), age(&mut rng))))
                .collect();
            let (min, max) = (1 + rng.below(2) as u32, 12 + rng.below(8) as u32);
            let s = Samples { global, pods };
            let got = ask(&base, &[("q", total, target, s.clone())], 4, min, max, now);
            let want = expect_decision(&[(total, target, s.clone())], 4, min, max);
            assert_eq!(
                got, want,
                "seed {seed}: {total} {target} {s:?} min {min} max {max}"
            );
            cases += 1;
            // Negative control: a sum of every fresh sample received.
            if let Some((g, a)) = s.global {
                if fresh(a) && s.pods.iter().flatten().any(|(_, pa)| fresh(*pa)) {
                    let all: f64 = g + s
                        .pods
                        .iter()
                        .flatten()
                        .filter(|(_, pa)| fresh(*pa))
                        .map(|(v, _)| v)
                        .sum::<f64>();
                    let naive = if total {
                        (all / target).ceil()
                    } else {
                        4.0 * all
                            / (1.0
                                + s.pods.iter().flatten().filter(|(_, pa)| fresh(*pa)).count()
                                    as f64)
                            / target
                    };
                    let naive = (naive.ceil() as u32).clamp(min, max);
                    let right = want.unwrap_or(4);
                    if naive != right && naive != 4 {
                        disagree_with_sum += 1;
                    }
                }
            }
        }
    }
    assert!(cases >= 180, "{cases}");
    assert!(
        disagree_with_sum >= 10,
        "the sweep never tells a sum-everything build from the right one ({disagree_with_sum})"
    );
    lab.shutdown().await;
}

/// COR-302 [B] (real time, through `/v2`: an app-wide sample alone lowers the count and the
/// recommendation stays within [min, max]). An app of 4 pods with an external total rule `qd`
/// (target 100, min 2, max 7): no sample, nothing moves; an app-wide 100 (the recommendation is 1,
/// the app-wide value is complete on its own) lowers the app to 2 (min); an app-wide 100000 raises
/// it to 7 (max, never the 1000 it asks for). Negative control: before the first push the count
/// stays at 4 for 2 s (missing data never lowers).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_an_app_wide_sample_alone_lowers_and_raises_within_min_and_max() {
    let lab = Lab::one(5).await;
    lab.put(asvc("aw", 0.1, 32).scale(4)).await;
    lab.wait_running("aw", 4, 40).await;
    lab.put(with_scale(
        asvc("aw", 0.1, 32),
        policy(2, 7, vec![r_ext("qd", 100.0, 60_000)], 500, 500),
    ))
    .await;
    lab.stays_at("aw", 4, secs(2)).await;
    lab.push("aw", "qd", 100.0).await;
    let t = lab.watch("aw", secs(20), |t| t.last() == Some(2)).await;
    assert_eq!(
        t.last(),
        Some(2),
        "an app-wide 100 alone lowers 4 pods to min 2: {t:?}"
    );
    lab.push("aw", "qd", 100_000.0).await;
    let t = lab.watch("aw", secs(20), |t| t.last() == Some(7)).await;
    assert_eq!(
        t.last(),
        Some(7),
        "an app-wide 100000 raises to max 7, not 1000: {t:?}"
    );
    lab.shutdown().await;
}

// ═════════════════════════════ COR-308: capacity.needed at the default grace ═════════════════════════════

/// The fixture of COR-308: workers `a`, `a` (and `b`, joined with the used invite; no zones when
/// `zoned` is false), invites used, expired, unused, six pods of app `a` (1 cpu, 2Gi, a 20Gi
/// ephemeral volume, amd64) filling the three workers, then app `a` raised to 8 pods and app `b`
/// (0.5 cpu, 1Gi, arm64-only) deployed: three pods that no machine can take. Returns the cluster,
/// the wall clock just before the pending pods were asked for, the wall clock at which a pending
/// pod of `a` was first seen in `GET /v2/apps/a/pods` and the first moment as an `Instant`.
async fn pending_fixture(lane: usize, zoned: bool) -> (Fleet, i64, i64, Instant) {
    let z = |s: Spec, name: &str| if zoned { s.zone(name) } else { s };
    let mut f = cap::fleet(
        lane,
        vec![z(cap::worker(2.0), "a"), z(cap::worker(2.0), "a")],
        DEFAULT_GRACE,
    )
    .await;
    let api = f.api();
    f.c.world.set_platforms("docker.io/fixture/a:1", &["amd64"]);
    f.c.world.set_platforms("docker.io/fixture/b:1", &["arm64"]);
    let used = api.invite_with("worker", None, 600_000, 1, true).await;
    cap::join_by_invite(&mut f, z(cap::worker(2.0), "b"), &used.value, None).await;
    api.invite_with("worker", None, 1_500, 1, true).await; // expires before the event
    api.invite_with("worker", None, 600_000, 1, true).await; // the one unused invite
    tokio::time::sleep(Duration::from_millis(1800)).await;
    let app_a = |n: u32| {
        cap::pod("a", 1.0, 2048)
            .image("fixture/a:1")
            .volume("/d", "d", "ephemeral", Some(20 * GIB))
            .scale(n)
    };
    cap::deploy_and_wait(&api, app_a(6), (6, 0)).await;
    let t0 = cap::now_ms();
    let started = Instant::now();
    api.deploy(app_a(8)).await.ok();
    api.deploy(cap::pod("b", 0.5, 1024).image("fixture/b:1"))
        .await
        .ok();
    let seen = wait_until(secs(10), "a pending pod of a is listed", || {
        let api = api.clone();
        async move {
            let at = cap::now_ms();
            api.pods("a")
                .await
                .iter()
                .any(|p| p["status"] == json!("pending"))
                .then_some(at)
        }
    })
    .await;
    (f, t0, seen, started)
}

/// What COR-308 says about the one event: the grace, the payload and its values.
fn check_needed(e: &Value, t0: i64, seen: i64, zoned: bool) {
    let d = &e["data"];
    assert!(
        ev_ts(e) - t0 >= 29_000,
        "emitted {} ms after the pods were asked for: before the 30 s grace",
        ev_ts(e) - t0
    );
    let since = cap::field_ms(d, "pending_since");
    let after = ev_ts(e) - since;
    // 30 s of grace, the second precision of pending_since (up to 1 s earlier than the moment),
    // the 2 s task period and a commit on a loaded machine. `pending_since` is the moment the
    // shortage task opened the episode: up to one task period (2 s) after the pod began to wait.
    assert!(
        (29_000..=34_500).contains(&after),
        "emitted {after} ms after pending_since for a 30 s grace"
    );
    assert_eq!(
        cap::keys_of(d),
        cap::needed_keys(),
        "documented data keys: {d}"
    );
    assert!(
        (seen - 2_000..=seen + 3_000).contains(&since),
        "pending_since {since} against the moment the first pending pod was seen {seen}"
    );
    assert_eq!(d["pending_pods"], json!(3));
    assert!(
        (d["requested"]["cpu"].as_f64().unwrap() - 2.5).abs() < 1e-9,
        "{d}"
    );
    assert_eq!(d["requested"]["memory"], json!("5Gi"));
    assert_eq!(d["requested"]["disk"], json!("40Gi"));
    assert!(
        (d["largest_pod"]["cpu"].as_f64().unwrap() - 1.0).abs() < 1e-9,
        "{d}"
    );
    assert_eq!(d["largest_pod"]["memory"], json!("2Gi"));
    assert_eq!(d["largest_pod"]["disk"], json!("20Gi"));
    assert_eq!(d["architectures"], json!(["amd64", "arm64"]));
    assert_eq!(
        d["preferred_zone"],
        if zoned { json!("b") } else { Value::Null }
    );
    assert!(d["required_zone"].is_null());
    assert_eq!(
        d["joining"],
        json!(1),
        "used and expired invites do not count"
    );
    assert_eq!(d["machines"], json!(3));
}

/// COR-308: at the documented default grace (30 s) nothing is emitted at 28.5 s and exactly one
/// event arrives about 30 s after the first pending time, with the payload of the record: 3
/// pods, requested 2.5 cpu / "5Gi" / "40Gi", largest 1 cpu / "2Gi" / "20Gi", both architectures,
/// preferred zone "b", `joining` 1, `machines` 3. The "no event yet" query is the one that finds
/// the event a moment later (its control), and a build emitting at the first pending time fails
/// the 28.5 s check.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_default_grace_30s_one_event_with_the_payload_of_the_record_zoned() {
    let (f, t0, seen, started) = pending_fixture(0, true).await;
    let api = f.api();
    no_needed_until(
        &api,
        started,
        Duration::from_millis(28_500),
        "before 28.5 s",
    )
    .await;
    let events = cap::wait_events(&api, "capacity.needed", 1, 15, "the capacity.needed").await;
    assert_eq!(events.len(), 1);
    check_needed(&events[0], t0, seen, true);
    cap::stays_at(&api, "capacity.needed", 1, secs(5), "one event per episode").await;
    f.shutdown().await;
}

/// COR-308: the same fixture on machines that report no zone: `preferred_zone` is null (the
/// zoned test above is the control: it gives "b" for the same pods).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_default_grace_30s_without_zones_preferred_zone_is_null() {
    let (f, t0, seen, started) = pending_fixture(1, false).await;
    let api = f.api();
    no_needed_until(
        &api,
        started,
        Duration::from_millis(28_500),
        "before 28.5 s",
    )
    .await;
    let events = cap::wait_events(&api, "capacity.needed", 1, 15, "the capacity.needed").await;
    assert_eq!(events.len(), 1);
    check_needed(&events[0], t0, seen, false);
    f.shutdown().await;
}

/// COR-308: a pending pod deleted at 20 s of a 30 s grace and no other pending: no event at all
/// (held to 40 s); control: the same pod asked for again produces its event about 30 s after
/// the new pending time, with a `pending_since` of the new episode.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_a_pod_deleted_at_20s_of_a_30s_grace_raises_no_event() {
    let f = cap::fleet(2, vec![cap::worker(1.0)], DEFAULT_GRACE).await;
    let api = f.api();
    let big = || cap::pod("big", 3.0, 128);
    let started = Instant::now();
    api.deploy(big()).await.ok();
    no_needed_until(&api, started, Duration::from_secs(20), "up to 20 s").await;
    api.remove_app("big").await.ok();
    no_needed_until(&api, started, Duration::from_secs(40), "up to 40 s").await;
    let again = cap::now_ms();
    api.deploy(big()).await.ok();
    let events = cap::wait_events(&api, "capacity.needed", 1, 45, "control: the new episode").await;
    assert_eq!(events.len(), 1);
    assert!(
        ev_ts(&events[0]) - again >= 29_000,
        "the control event came {} ms after the pod was asked for again",
        ev_ts(&events[0]) - again
    );
    assert!(
        cap::field_ms(&events[0]["data"], "pending_since") >= again - 1_000,
        "the control event belongs to the new episode"
    );
    f.shutdown().await;
}

// ═════════════════════════════ COR-308 (d), COR-309 (d): the same event on three paths ═════════════════════════════

/// COR-308, COR-309 (d): one `capacity.needed` and one `machine.idle` (a 3-core pod no machine
/// can take beside an empty 1-core worker) reach the watch, a webhook receiver and a handler run
/// with the same id and the same body: the handler's `NCA_EVENT` is the envelope of
/// `GET /v2/events`, the webhook body carries the event's `id`, `type` and `data`. Control: a
/// webhook subscribed to another event type receives neither.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor308_cor309_the_same_event_reaches_the_watch_a_webhook_and_a_handler() {
    let t = cap::Timing {
        grace: secs(3),
        repeat: secs(600),
        idle: secs(4),
    };
    let f = hook_fleet(4, hh::big(), vec![hh::worker(1.0)], t).await;
    let api = f.api();
    let rcv = cw::Receiver::start().await;
    let other = cw::Receiver::start().await;
    api.secret_put("hook-key", "whsec-gap-workloads-0001")
        .await
        .ok();
    api.wh_put(cw::wh_json(
        "ops",
        &rcv.url,
        &["capacity.needed", "machine.idle"],
        "hook-key",
    ))
    .await
    .ok();
    api.wh_put(cw::wh_json(
        "elsewhere",
        &other.url,
        &["run.started"],
        "hook-key",
    ))
    .await
    .ok();
    let on_need = hh::script(&f, "need");
    let on_idle = hh::script(&f, "idle");
    on_need.auto(0);
    on_idle.auto(0);
    api.deploy(hh::handler_app(
        "hd",
        vec![
            hh::h("capacity.needed", &hh::image("need")),
            hh::h("machine.idle", &hh::image("idle")),
        ],
    ))
    .await
    .ok();
    api.deploy(cap::pod("big", 3.0, 128)).await.ok();

    let needed = cap::wait_events(&api, "capacity.needed", 1, 30, "capacity.needed").await;
    let idle = cap::wait_events(&api, "machine.idle", 1, 30, "machine.idle").await;
    for (ty, ev, script) in [
        ("capacity.needed", &needed[0], &on_need),
        ("machine.idle", &idle[0], &on_idle),
    ] {
        let id = ev["id"].as_u64().expect("event id");
        // The handler run.
        let runs = script.wait_count(1, 40).await;
        assert_eq!(runs.len(), 1, "{ty}: one run per event");
        assert_eq!(
            &runs[0].event(),
            ev,
            "{ty}: NCA_EVENT is the committed envelope"
        );
        // The webhook.
        let hits = wait_until(secs(30), &format!("the webhook delivery of {ty}"), || {
            let h = rcv.for_event(id);
            async move { (!h.is_empty()).then_some(h) }
        })
        .await;
        assert_eq!(hits.len(), 1, "{ty}: delivered once");
        let body = hits[0].json();
        assert_eq!(body["id"], ev["id"]);
        assert_eq!(body["type"], ev["type"]);
        assert_eq!(
            body["data"], ev["data"],
            "{ty}: the webhook body is the event's data"
        );
        // The watch.
        let r = api
            .raw_stream(
                "/v2/events",
                &[("types", ty), ("cursor", "0"), ("follow", "true")],
                1,
                secs(5),
            )
            .await;
        assert_eq!(
            r.lines().first(),
            Some(ev),
            "{ty}: the watch gives the committed event"
        );
    }
    assert_eq!(
        rcv.ids().len(),
        2,
        "exactly the two events: {:?}",
        rcv.ids()
    );
    assert_eq!(
        other.count(),
        0,
        "control: a webhook of another type got nothing"
    );
    f.shutdown().await;
}

// ═════════════════════════════ COR-309: the default idle_after ═════════════════════════════

/// COR-309 (a) at the documented default `idle_after` (5 minutes): an empty worker has
/// `idle_since` at once; no `machine.idle` until 4:59; exactly one event within seconds of 5:00
/// (the idle task ticks every 5 s and `idle_since` has second precision: the criterion's 5 s
/// becomes 7 s here); payload of the fixture; one minute later still one event and the machine
/// still `active` with nothing but that event committed since. A build emitting on every tick
/// fails the 4:59 check. The one-hour tail of the record is real time and is listed for the live
/// run.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor309_default_idle_after_5_minutes_one_event_and_the_daemon_takes_no_action() {
    let t = cap::Timing {
        grace: secs(30),
        repeat: secs(600),
        idle: secs(300),
    };
    let f = cap::fleet_with(3, vec![cap::worker(2.0)], t, false).await;
    let api = f.api();
    let w = f.id(3);
    let baseline = cap::events_try(&api, &[]).await.unwrap().len();
    cap::release_idle(&f, t).await;
    cap::wait_idle_set(&api, 1, 20, "the empty worker is idle at once").await;
    let since = cap::idle_since(&api, &w).await.expect("idle_since is set");
    while cap::now_ms() < since + 299_000 {
        let e = cap::events_try(&api, &["machine.idle"])
            .await
            .unwrap_or_default();
        assert!(
            e.is_empty(),
            "machine.idle {} ms after idle_since",
            cap::now_ms() - since
        );
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    let events = cap::wait_events(&api, "machine.idle", 1, 15, "the machine.idle at 5:00").await;
    assert_eq!(events.len(), 1);
    let e = &events[0];
    let after = ev_ts(e) - since;
    assert!(
        (299_000..=307_000).contains(&after),
        "event {after} ms after idle_since for idle_after 300 s"
    );
    let d = &e["data"];
    assert_eq!(cap::keys_of(d), cap::idle_keys(), "{d}");
    assert_eq!(d["machine_id"], json!(w));
    assert_eq!(d["pods"], json!(0));
    assert_eq!(d["machines"], json!(1));
    assert_eq!(d["labels"], json!({}));
    cap::stays_at(&api, "machine.idle", 1, secs(60), "one event per episode").await;
    for m in f.machines().await {
        assert_eq!(m["status"], json!("active"), "{m}");
    }
    let all = cap::events_try(&api, &[]).await.unwrap();
    for ev in all.iter().skip(baseline) {
        assert_eq!(
            ev["type"], "machine.idle",
            "the cluster did something besides reporting: {ev}"
        );
    }
    f.shutdown().await;
}

// ═════════════════════════════ COR-310: sets that can be removed together ═════════════════════════════

/// Can `pods` (CPU in millicores) be packed into bins with `free` millicores left? Exhaustive,
/// largest first, equal bins tried once.
fn packs(mut pods: Vec<u64>, free: &mut Vec<u64>) -> bool {
    pods.sort_unstable_by(|a, b| b.cmp(a));
    fn go(pods: &[u64], i: usize, free: &mut Vec<u64>) -> bool {
        if i == pods.len() {
            return true;
        }
        let mut tried: Vec<u64> = Vec::new();
        for b in 0..free.len() {
            if free[b] >= pods[i] && !tried.contains(&free[b]) {
                tried.push(free[b]);
                free[b] -= pods[i];
                let ok = go(pods, i + 1, free);
                free[b] += pods[i];
                if ok {
                    return true;
                }
            }
        }
        false
    }
    go(&pods, 0, free)
}

/// COR-310, 20 seeds: random clusters of five workers (1 to 4 cores) loaded to 30 to 55 percent
/// with pods of 0.5 or 1 core. The set `removable_set` reports for the committed snapshot is
/// checked against a brute-force oracle: all the pods of the reported machines can be packed
/// into the room of the machines that stay (so no two machines count on the same spare room).
/// Non-vacuous: at least 8 seeds report a machine. Control: the per-machine evaluation (each
/// machine alone) is wrong, by the same oracle, in at least one seed, so the oracle tells the two
/// apart. The scheduler's own function is called on a real committed snapshot of a real cluster.
///
/// Counts: 20 seeds by default and under `NCA_FULL=1` (the record's 20; nothing was cut).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor310_random_clusters_every_reported_set_fits_on_the_machines_that_stay_over_20_seeds() {
    let t = cap::Timing {
        grace: secs(600),
        repeat: secs(600),
        idle: secs(600),
    };
    let f = cap::fleet(5, vec![cap::worker(4.0); 5], t).await;
    let api = f.api();
    let ids: Vec<nabedra_container_apps::types::MachineId> =
        (3..8).map(|i| f.c.nodes[i].id()).collect();
    let (mut nonempty, mut naive_wrong, mut reported_total) = (0usize, 0usize, 0usize);
    let mut deployed: Vec<String> = Vec::new();
    let seeds = count(20, 20) as u64;
    for seed in 1..=seeds {
        let mut rng = Rng::new(seed * 104_729 + 7);
        for a in deployed.drain(..) {
            let _ = api.remove_app(&a).await;
        }
        wait_until(secs(30), "every pod of the last seed is gone", || async {
            f.placements().await.is_empty().then_some(())
        })
        .await;
        let sizes: Vec<u64> = (0..5).map(|_| 1 + rng.below(4)).collect();
        let specs: Vec<Spec> = sizes.iter().map(|c| cap::worker(*c as f64)).collect();
        f.inject_all(&specs, 3).await;
        let budget = sizes.iter().sum::<u64>() * 1000 * (30 + rng.below(26)) / 100;
        let mut spent = 0u64;
        let mut apps: Vec<(String, u64)> = Vec::new();
        for k in 0..6 {
            let cpu = [500u64, 1000][rng.below(2) as usize];
            let scale = 1 + rng.below(3);
            if spent + cpu * scale > budget {
                break;
            }
            spent += cpu * scale;
            let id = format!("r{seed}x{k}");
            api.deploy(cap::pod(&id, cpu as f64 / 1000.0, 128).scale(scale as u32))
                .await
                .ok();
            apps.push((id.clone(), cpu));
            deployed.push(id);
        }
        let placed = f.settled(Duration::from_millis(1200)).await;
        // CPU used and the pods' sizes, per worker.
        let mut pods_on: Vec<Vec<u64>> = vec![Vec::new(); 5];
        for (app, cpu) in &apps {
            for node in placed.get(app).cloned().unwrap_or_default() {
                pods_on[node - 3].push(*cpu);
            }
        }
        let free: Vec<u64> = (0..5)
            .map(|i| sizes[i] * 1000 - pods_on[i].iter().sum::<u64>())
            .collect();
        let feasible = |set: &[usize]| -> bool {
            let pods: Vec<u64> = set.iter().flat_map(|i| pods_on[*i].clone()).collect();
            let mut bins: Vec<u64> = (0..5)
                .filter(|i| !set.contains(i))
                .map(|i| free[i])
                .collect();
            packs(pods, &mut bins)
        };
        let snap = {
            let l = f.c.leader().await;
            f.c.nodes[l]
                .cluster()
                .group_state()
                .expect("the leader is a voter")
                .snapshot()
                .expect("snapshot")
        };
        let reported: Vec<usize> = nabedra_container_apps::scheduler::removable_set(&snap, &ids)
            .into_iter()
            .map(|m| ids.iter().position(|x| *x == m).expect("a candidate"))
            .collect();
        assert!(
            feasible(&reported),
            "seed {seed}: sizes {sizes:?} pods {pods_on:?}: reported {reported:?} cannot be packed onto the others"
        );
        let naive: Vec<usize> = (0..5).filter(|i| feasible(&[*i])).collect();
        for r in &reported {
            assert!(
                naive.contains(r),
                "seed {seed}: {r} is not removable even alone"
            );
        }
        if !feasible(&naive) {
            naive_wrong += 1;
        }
        if !reported.is_empty() {
            nonempty += 1;
        }
        reported_total += reported.len();
    }
    assert!(
        nonempty >= 8,
        "only {nonempty} of {seeds} seeds reported a machine (vacuous)"
    );
    assert!(
        naive_wrong >= 1,
        "control: the per-machine evaluation was never wrong, so the oracle did not tell it from the set evaluation ({reported_total} machines reported)"
    );
    f.shutdown().await;
}

/// The committed snapshot of the leader (what the idle pass reads).
async fn leader_snapshot(f: &Fleet) -> nabedra_container_apps::state::ClusterSnapshot {
    let l = f.c.leader().await;
    f.c.nodes[l]
        .cluster()
        .group_state()
        .expect("the leader is a voter")
        .snapshot()
        .expect("snapshot")
}

/// COR-310 (e), on a real cluster with the volume handler played by the fake cloud: a worker
/// in zone a runs a pod whose external disk is in zone a. (1) The only other machine is a
/// worker in zone b with plenty of room: the zone-a worker is NOT in `removable_set` (the pod
/// is placeable only inside the disk's zone), while the empty zone-b worker is (the cluster
/// is evaluated, the function is not just returning nothing). (2) A second zone-a worker joins:
/// the zone-a worker with the pod is now reported, and the set of three candidates is the
/// pod's old host plus the zone-b worker, never both zone-a workers. The only thing that
/// changed between (1) and (2) is room in zone a, which is the record's negative control.
/// (3) With the pod gone (app stopped) the machine that hosted the disk is reported: external
/// disks do not block a machine (the live `machine.idle` of such a host is shown by
/// `cor314_scale_down_detaches_after_the_idle_time_and_the_host_becomes_idle`).
///
/// Counts: one cluster, no seeds; the record's 20-seed random phase is the test above.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor310_e_a_pod_with_an_external_disk_is_removable_only_where_its_zone_has_room() {
    use nabedra_container_apps::scheduler::removable_set;
    let mut v = vfleet(6, 1, vec![w("z-a", "i-a0")], Tune::quiet()).await;
    v.with_handler().await;
    let cloud = v.cloud();
    let api = v.api();
    api.deploy(ext_app("db", 1, 1)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let za0 = c.machine;
    assert_eq!(za0, v.workers[0], "the pod runs on the only worker");
    wait_until(secs(30), "the disk is available", || async {
        slot_status(&api, "db", "data", Some(0))
            .await
            .filter(|s| s["state"] == json!("available") && s["backing"] == json!("external"))
    })
    .await;
    // (1) room only in zone b.
    let zb = vol::add_worker(&mut v, w("z-b", "i-b0")).await;
    let (za0_id, zb_id) = (v.f.c.nodes[za0].id(), v.f.c.nodes[zb].id());
    wait_until(
        secs(30),
        "the committed snapshot has the empty zone-b worker as removable",
        || async {
            let snap = leader_snapshot(&v.f).await;
            removable_set(&snap, &[zb_id])
                .contains(&zb_id)
                .then_some(())
        },
    )
    .await;
    let snap = leader_snapshot(&v.f).await;
    let both = removable_set(&snap, &[za0_id, zb_id]);
    assert!(
        !both.contains(&za0_id),
        "the zone-a worker is reported removable though its pod's disk is in zone a and only zone b has room: {both:?}"
    );
    assert!(
        removable_set(&snap, &[za0_id]).is_empty(),
        "the zone-a worker alone is reported removable"
    );
    assert!(
        both.contains(&zb_id),
        "the empty zone-b worker is not reported"
    );
    // (2) room in zone a.
    let za1 = vol::add_worker(&mut v, w("z-a", "i-a1")).await;
    let za1_id = v.f.c.nodes[za1].id();
    wait_until(
        secs(30),
        "the zone-a worker is removable once zone a has room",
        || async {
            let snap = leader_snapshot(&v.f).await;
            removable_set(&snap, &[za0_id])
                .contains(&za0_id)
                .then_some(())
        },
    )
    .await;
    let snap = leader_snapshot(&v.f).await;
    let set = removable_set(&snap, &[za0_id, za1_id, zb_id]);
    assert_eq!(
        set,
        [za0_id, zb_id].into_iter().collect(),
        "the pod's host and the zone-b worker go together; the second zone-a worker stays as the pod's home"
    );
    // (3) only the disk is left on the machine.
    api.app_action("db", "stop").await.ok();
    wait_until(secs(60), "the pod is gone", || async {
        running(&v.f, "db").is_empty().then_some(())
    })
    .await;
    let snap = leader_snapshot(&v.f).await;
    assert!(
        removable_set(&snap, &[za0_id]).contains(&za0_id),
        "a machine with no pod is blocked by the external disk it hosted"
    );
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════ COR-306: one deploy call, and the random phase ═════════════════════════════

/// COR-306: one `POST /v2/apps:deploy` with an app that fits nowhere (1.5 cpu while every
/// machine has 1 cpu left, though 2 cpu are free in total) and a small one: within 30 s the small
/// app runs, the big one is pending with a message that names the CPU, no container exists for
/// it, and the app status says the same; when a filler pod leaves, the pod is placed within 5 s of the
/// removal request (three scheduler passes of 100 ms after the filler is gone). Control: the small app, in the same call,
/// is placed in the same pass.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_a_pod_that_fits_nowhere_does_not_hold_back_the_other_apps_of_the_call() {
    mach::set_first_id(hh::FIRST_ID);
    let specs = vec![
        cap::ctl(),
        Spec::exact(2.0, 4096, 100),
        Spec::exact(2.0, 4096, 100),
    ];
    let f = Fleet::exact(0, specs, 1).await;
    let api = f.api();
    let dep = f.deploy(mach::svc("fill", 1.0, 512).scale(2)).await;
    f.wait_ready(&dep, 30).await;
    let dep = f
        .deploy_batch(vec![
            mach::svc("wide", 1.5, 512).build(),
            mach::svc("small", 0.5, 512).build(),
        ])
        .await;
    wait_until(secs(30), "small runs, wide is pending", || async {
        let apps = f.dep_apps(&dep).await;
        let get = |id: &str| apps.iter().find(|a| a["app_id"] == json!(id)).cloned();
        let (w, s) = (get("wide")?, get("small")?);
        (s["running_pods"] == json!(1) && w["pending_pods"] == json!(1)).then_some(())
    })
    .await;
    let pods = api.pods("wide").await;
    assert_eq!(pods.len(), 1);
    assert_eq!(pods[0]["status"], json!("pending"), "{}", pods[0]);
    let msg = pods[0]["message"].as_str().unwrap_or("").to_string();
    assert!(msg.contains("CPU"), "the reason names the CPU: {msg}");
    let st_msg = api.app_status("wide").await.ok()["message"]
        .as_str()
        .unwrap_or("")
        .to_string();
    assert!(
        st_msg.contains(&msg),
        "AppStatus.message carries the pod's reason: {st_msg}"
    );
    assert!(
        f.containers("wide").is_empty(),
        "a container exists for a pending pod"
    );
    wait_until(secs(10), "the container of small exists", || async {
        (f.containers("small").len() == 1).then_some(())
    })
    .await;
    // Room appears: a pod leaves.
    let left = Instant::now();
    api.remove_app("fill").await.ok();
    wait_until(secs(10), "wide is placed", || async {
        (f.containers("wide").len() == 1).then_some(())
    })
    .await;
    assert!(
        left.elapsed() <= secs(5),
        "the pod waited {:?} for room that was free",
        left.elapsed()
    );
    f.shutdown().await;
}

#[derive(Clone, Debug)]
struct RApp {
    id: String,
    cpu_milli: u64,
    mem_mib: u64,
    disk_gib: u64,
    image: &'static str,
    scale: u32,
    live: bool,
}

impl RApp {
    fn json(&self) -> Value {
        let mut a = cap::pod(&self.id, self.cpu_milli as f64 / 1000.0, self.mem_mib)
            .image(self.image)
            .scale(self.scale);
        if self.disk_gib > 0 {
            a = a.volume("/d", "d", "ephemeral", Some(self.disk_gib * GIB));
        }
        a.build()
    }
    fn runs_on(&self, arch: &str) -> bool {
        match self.image {
            "fixture/amd:1" => arch == "amd64",
            "fixture/arm:1" => arch == "arm64",
            _ => true,
        }
    }
}

/// The seeds of part `k` (of `parts`) of a seeded test that runs `default_total` seeds normally
/// and `full_total` under `NCA_FULL=1`. Normally everything runs in part 0 and the other parts
/// are empty (so the whole file at the default count is what it was before the split); under
/// `NCA_FULL=1` the seeds are shared out evenly, so the parts can run as parallel jobs.
fn part_seeds(
    default_total: usize,
    full_total: usize,
    parts: usize,
    k: usize,
) -> std::ops::RangeInclusive<u64> {
    if !full() {
        return if k == 0 {
            1..=default_total as u64
        } else {
            1..=0
        };
    }
    let (lo, hi) = (full_total * k / parts, full_total * (k + 1) / parts);
    lo as u64 + 1..=hi as u64
}

/// COR-306, random phase: random deploys, scales, stops, starts and removals on four workers (2
/// and 4 cores amd64, 2 cores arm64, 2 cores amd64 with 15 GiB of disk) with fake manifests
/// (amd64-only, arm64-only, multi-arch). A watcher reads every machine's `available` every 40
/// ms: never negative in any dimension. At every quiescent checkpoint (every 10 operations): no
/// pod runs on an architecture its image lacks, and no pod is pending while a machine has the
/// CPU, memory, disk and architecture for it. Non-vacuous: pods are pending, and in some of the
/// checkpoints a pod is pending for disk only (a machine with the CPU and memory but too little
/// disk), so a build that ignored the volume size would over-commit the disk, fail the watcher,
/// or place the pod and fail the "pending" count.
///
/// Counts (the record's: 20 seeds of 200 operations): 6 seeds of 50 operations by default, all
/// in part a; 20 seeds of 200 operations under `NCA_FULL=1`, in four parts of 5 seeds
/// (`cor306_random_part_a` to `_d`, estimated 10 to 20 minutes each, run them as parallel jobs).
async fn cor306_random_phase(part: usize) {
    let seeds = part_seeds(6, 20, 4, part);
    if seeds.is_empty() {
        eprintln!("part {part} has no seeds at the default count (NCA_FULL=1 runs 20 seeds)");
        return;
    }
    let ops = count(50, 200);
    mach::set_first_id(hh::FIRST_ID);
    let specs = vec![
        cap::ctl(),
        Spec::exact(2.0, 4096, 100),
        Spec::exact(4.0, 8192, 100),
        Spec::exact(2.0, 4096, 100).arch("arm64"),
        Spec::exact(2.0, 4096, 15),
    ];
    let f = Fleet::exact(0, specs.clone(), 1).await;
    f.c.world
        .set_platforms("docker.io/fixture/amd:1", &["amd64"]);
    f.c.world
        .set_platforms("docker.io/fixture/arm:1", &["arm64"]);
    f.c.world
        .set_platforms("docker.io/fixture/multi:1", &["amd64", "arm64"]);
    let api = f.api();
    let watch = Watch::start(api.clone());
    let (mut pending_seen, mut disk_only, mut checkpoints, mut ops_total) =
        (0usize, 0usize, 0usize, 0usize);
    let mut all: Vec<String> = Vec::new();
    for seed in seeds {
        let mut rng = Rng::new(seed * 7_368_787 + 11);
        for id in all.drain(..) {
            let _ = api.remove_app(&id).await;
        }
        wait_until(secs(30), "the last seed's pods are gone", || async {
            f.placements().await.is_empty().then_some(())
        })
        .await;
        let mut apps: Vec<RApp> = Vec::new();
        for op in 1..=ops {
            ops_total += 1;
            let live: Vec<usize> = (0..apps.len()).filter(|i| apps[*i].live).collect();
            // At most eight apps exist at a time (a removed one leaves room for a new one).
            let existing = apps.iter().filter(|a| !a.id.is_empty()).count();
            match rng.below(10) {
                0..=3 if existing < 8 => {
                    let a = RApp {
                        id: format!("s{seed}a{}", apps.len()),
                        cpu_milli: [250u64, 500, 750, 1000, 1500][rng.below(5) as usize],
                        mem_mib: [256u64, 512, 1024][rng.below(3) as usize],
                        disk_gib: [0u64, 10, 40, 40][rng.below(4) as usize],
                        image: ["fixture/amd:1", "fixture/arm:1", "fixture/multi:1"]
                            [rng.below(3) as usize],
                        scale: 1 + rng.below(4) as u32,
                        live: true,
                    };
                    api.deploy(a.json()).await.ok();
                    all.push(a.id.clone());
                    apps.push(a);
                }
                0..=6 if !live.is_empty() => {
                    let i = live[rng.below(live.len() as u64) as usize];
                    apps[i].scale = 1 + rng.below(5) as u32;
                    api.deploy(apps[i].json()).await.ok();
                }
                7 if !live.is_empty() => {
                    let i = live[rng.below(live.len() as u64) as usize];
                    api.app_action(&apps[i].id, "stop").await.ok();
                    apps[i].live = false;
                }
                8 => {
                    let stopped: Vec<usize> = (0..apps.len())
                        .filter(|i| !apps[*i].live && !apps[*i].id.is_empty())
                        .collect();
                    if let Some(&i) = stopped.first() {
                        api.app_action(&apps[i].id, "start").await.ok();
                        apps[i].live = true;
                    }
                }
                _ if !live.is_empty() => {
                    let i = live[rng.below(live.len() as u64) as usize];
                    api.remove_app(&apps[i].id).await.ok();
                    apps[i].live = false;
                    apps[i].id = String::new();
                }
                _ => {}
            }
            tokio::time::sleep(Duration::from_millis(rng.below(60))).await;
            if op % 10 != 0 {
                continue;
            }
            // A quiescent checkpoint.
            checkpoints += 1;
            f.settled(Duration::from_millis(1200)).await;
            for i in f.enrolled() {
                for p in f.pods_on(i).await {
                    let app = apps.iter().find(|a| p["app_id"] == json!(a.id));
                    if let Some(a) = app {
                        assert!(
                            a.runs_on(&specs[i].arch),
                            "seed {seed} op {op}: {} ({}) runs on node {i} ({})",
                            a.id,
                            a.image,
                            specs[i].arch
                        );
                    }
                }
            }
            let mut avail = Vec::new();
            for i in 1..specs.len() {
                avail.push(f.res(i).await[3]);
            }
            for a in apps.iter().filter(|a| a.live) {
                let pending = api
                    .pods(&a.id)
                    .await
                    .into_iter()
                    // Unplaced: no machine yet. A pod placed on a machine that is still
                    // starting its container is also listed as "pending", but is not stranded.
                    .filter(|p| p["status"] == json!("pending") && p["machine_id"].is_null())
                    .count();
                if pending == 0 {
                    continue;
                }
                pending_seen += pending;
                let (mut feasible, mut only_disk) = (false, false);
                for (k, av) in avail.iter().enumerate() {
                    let spec = &specs[k + 1];
                    if !a.runs_on(&spec.arch) {
                        continue;
                    }
                    let cpu_mem = av.0 >= a.cpu_milli as i64 && av.1 >= (a.mem_mib * MIB) as i64;
                    let disk = av.2 >= (a.disk_gib * GIB) as i64;
                    feasible |= cpu_mem && disk;
                    only_disk |= cpu_mem && !disk;
                }
                assert!(
                    !feasible,
                    "seed {seed} op {op}: {} ({} mCPU, {} MiB, {} GiB disk, {}, scale {}) has a pod pending while a machine has room: available {avail:?}; pods {:?}",
                    a.id,
                    a.cpu_milli,
                    a.mem_mib,
                    a.disk_gib,
                    a.image,
                    a.scale,
                    api.pods(&a.id).await
                );
                if only_disk {
                    disk_only += 1;
                }
            }
        }
    }
    let (violations, samples) = watch.finish().await;
    assert!(
        violations.is_empty(),
        "over-committed machines: {violations:?}"
    );
    assert!(samples > 200, "the watcher took {samples} samples");
    assert!(
        pending_seen > 0,
        "no pod was ever pending in {checkpoints} checkpoints (vacuous)"
    );
    assert!(
        disk_only > 0,
        "no pod was ever pending for disk alone in {ops_total} operations (vacuous)"
    );
    f.shutdown().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_random_part_a() {
    cor306_random_phase(0).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_random_part_b() {
    cor306_random_phase(1).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_random_part_c() {
    cor306_random_phase(2).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_random_part_d() {
    cor306_random_phase(3).await;
}

/// COR-306, "total reservations never exceed allocatable, including with scale-ups, rollouts and
/// drains racing" (the random phase above has scales, stops and removals, but no rollout and no
/// drain). Four workers of 4 cores and four apps of three pods of 1 core: twelve of the sixteen
/// cores, so a drain (which leaves twelve) and a rollout's surge cannot both have room. Each
/// round rolls two apps (an env change, a surge rollout), scales a third one between two and three
/// pods (never above the twelve cores that still fit when a worker is drained, or the drain is
/// refused as unsafe: that answer is counted and accepted, at least half must be taken), and
/// drains one worker with a short deadline, all without waiting for each other; the machine is
/// uncordoned when the drain is over. The watcher reads every machine's `available` every 40 ms
/// the whole time: never negative in any dimension. After each round, once things are quiet,
/// `available` is allocatable minus allocated on every machine (`mach::assert_accounting`).
/// Non-vacuous: pods were pending at some point (so the room really ran out), every drain
/// ended, and the watcher took samples all the time. Control: the same watcher sees a violation
/// when a loaded machine is made smaller than what it holds (the shrunk machine's `available`
/// goes negative), so a silent watcher means the cluster stayed within bounds, not that the
/// watcher is blind.
///
/// Counts: 6 rounds by default (40 s), 40 under `NCA_FULL=1` (the record does not
/// give a count for this part; 40 rounds is 160 drains and rollouts, measured 3.6 minutes).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor306_available_never_goes_negative_while_rollouts_scale_ups_and_drains_race() {
    let rounds = count(6, 40);
    mach::set_first_id(hh::FIRST_ID);
    let worker = || Spec::exact(4.0, 8192, 100);
    let mut specs = vec![cap::ctl()];
    specs.extend((0..4).map(|_| worker()));
    let f = Fleet::exact(1, specs, 1).await;
    let api = f.api();
    let apps = ["ra", "rb", "rc", "rd"];
    let mk = |id: &str, scale: u32, v: usize| {
        cap::pod(id, 1.0, 1024)
            .scale(scale)
            .env("V", &v.to_string())
    };
    for a in apps {
        api.deploy(mk(a, 3, 0)).await.ok();
    }
    wait_until(secs(60), "twelve pods run", || async {
        (apps.iter().map(|a| f.containers(a).len()).sum::<usize>() == 12).then_some(())
    })
    .await;
    let watch = Watch::start(api.clone());
    let (mut pending_seen, mut drains, mut refused, mut rng) =
        (0usize, 0usize, 0usize, Rng::new(306_306));
    let mut scale = [3u32; 4];
    for k in 1..=rounds {
        let w = 1 + k % 4;
        let id = f.id(w);
        // The rollouts and a scale change go in at once, and the drain with them.
        for j in 0..2 {
            let a = (k + j) % 4;
            api.deploy(mk(apps[a], scale[a], k)).await.ok();
        }
        let a = (k + 2) % 4;
        scale[a] = [2u32, 3, 3][rng.below(3) as usize];
        api.deploy(mk(apps[a], scale[a], k)).await.ok();
        let r = api.drain(&id, Some(8_000)).await;
        if r.status >= 300 {
            // A drain that would strand pods (the cluster is nearly full) is refused: that is an
            // answer, not a failure; the books are checked all the same.
            eprintln!("round {k}: drain of {id} refused: {}", r.summary());
            refused += 1;
            f.settled(Duration::from_millis(1500)).await;
            mach::assert_accounting(&f).await;
            continue;
        }
        let start = Instant::now();
        loop {
            for a in apps {
                pending_seen += api
                    .pods(a)
                    .await
                    .iter()
                    .filter(|p| p["status"] == json!("pending"))
                    .count();
            }
            let st = api.get(&format!("/v2/machines/{id}/drain")).await;
            if st.status == 200 && st.json["state"] != json!("running") {
                break;
            }
            assert!(
                start.elapsed() < secs(90),
                "round {k}: the drain of {id} did not end: {}",
                st.json
            );
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
        drains += 1;
        f.c.admin()
            .await
            .machine_action(f.c.nodes[w].id(), "uncordon", json!({}))
            .await
            .ok();
        f.settled(Duration::from_millis(1500)).await;
        mach::assert_accounting(&f).await;
    }
    let (violations, samples) = watch.finish().await;
    assert!(
        violations.is_empty(),
        "over-committed machines while rollouts and drains raced: {violations:?}"
    );
    assert!(
        samples as usize > rounds * 20,
        "the watcher took {samples} samples in {rounds} rounds"
    );
    assert_eq!(drains + refused, rounds);
    assert!(
        drains * 2 >= rounds,
        "only {drains} of {rounds} drains were accepted ({refused} refused): too few to show a race"
    );
    assert!(
        pending_seen > 0,
        "no pod was ever pending in {rounds} rounds, so the room never ran out (vacuous)"
    );
    // Control: the watcher does see a machine that holds more than it has.
    let placed = f.settled(Duration::from_millis(1500)).await;
    let loaded = (1..5)
        .max_by_key(|i| placed.values().flatten().filter(|n| *n == i).count())
        .expect("workers");
    let small = Watch::start(api.clone());
    f.inject(loaded, &Spec::exact(0.5, 8192, 100)).await;
    tokio::time::sleep(secs(4)).await;
    let (seen, _) = small.finish().await;
    f.inject(loaded, &worker()).await;
    assert!(
        !seen.is_empty(),
        "control: the watcher saw nothing while machine {loaded} held pods with 0.5 cores of allocatable"
    );
    f.shutdown().await;
}

// ═════════════════════════════ COR-307: spread then pack ═════════════════════════════

/// What the seeds of a placement run saw (summed over seeds and lanes).
#[derive(Default, Debug, Clone)]
struct PlaceStats {
    /// Pods placed and checked against the oracle.
    steps: usize,
    /// Steps at which every worker had room for the pod.
    all_room: usize,
    /// Steps whose candidates differed in free CPU after the spread: an emptiest-first build
    /// chooses another machine there (the control of the pack rule).
    decisive: usize,
    /// Steps at which the zone preference decided between machines with equal pod counts: a build
    /// with no zone preference chooses another machine there.
    zone_decisive: usize,
    /// Steps at which a build that balances zones before machines would have chosen another
    /// machine than the one the daemon chose (a candidate sat in a zone holding fewer pods).
    zone_first_differs: usize,
    /// (seed, chosen worker at every step): the trace compared by the determinism test.
    traces: Vec<(u64, Vec<usize>)>,
}

impl PlaceStats {
    fn add(&mut self, o: PlaceStats) {
        self.steps += o.steps;
        self.all_room += o.all_room;
        self.decisive += o.decisive;
        self.zone_decisive += o.zone_decisive;
        self.zone_first_differs += o.zone_first_differs;
        self.traces.extend(o.traces);
    }
}

/// Zone of each worker (`None`: no zone, so the machine is its own failure domain).
type Zones = Vec<Option<&'static str>>;

fn no_zones(workers: usize) -> Zones {
    vec![None; workers]
}

fn fleet_specs(zones: &Zones) -> Vec<Spec> {
    let mut specs = vec![cap::ctl()];
    for z in zones {
        let s = Spec::exact(16.0, 32768, 200);
        specs.push(match z {
            Some(z) => s.zone(z),
            None => s,
        });
    }
    specs
}

/// Waits until no pod of any app is placed anywhere.
async fn nothing_placed(f: &Fleet) {
    wait_until(secs(60), "the last seed's pods are gone", || async {
        f.placements().await.is_empty().then_some(())
    })
    .await;
}

/// One seed of the placement table on a fleet of one controller and `zones.len()` workers of 16
/// cores and 32 GiB: two filler apps leave the machines with different free CPU; then `apps` apps
/// of 1 to 20 pods each (250, 500 or 1000 mCPU, 2 GiB per CPU) are raised one pod at a time. At
/// every step the oracle of the record is applied to what the machines could take (the workers
/// whose `available` covered the pod before the deploy): the pod goes to a machine that fits;
/// among those, to one holding the fewest pods of the app; among those, to one in the zone
/// holding the fewest pods of the app (a machine without a zone is its own zone); among those, to
/// the one with the least free CPU (the fullest; memory is proportional to CPU in every pod and
/// machine, so the measure agrees whichever the daemon uses). When every machine had room at every
/// step the per-machine counts of the app differ by at most 1 in the end. Removes its apps at the
/// end and waits for the machines to be empty (so the next seed starts from the same state).
async fn placement_seed(f: &Fleet, zones: &Zones, seed: u64, apps: usize, tag: &str) -> PlaceStats {
    let started = Instant::now();
    let workers = zones.len();
    let api = f.api();
    let mut rng = Rng::new(seed * 15_485_863 + workers as u64);
    let mut st = PlaceStats::default();
    let sized = |id: &str, c_milli: u64, n: u32| {
        cap::pod(id, c_milli as f64 / 1000.0, c_milli * 2048 / 1000).scale(n)
    };
    let mut deployed: Vec<String> = Vec::new();
    for k in 0..2 {
        let id = format!("f{tag}{seed}x{k}");
        let c = [250u64, 500, 1000][rng.below(3) as usize];
        let dep = f.deploy(sized(&id, c, 1 + rng.below(8) as u32)).await;
        f.wait_ready(&dep, 30).await;
        deployed.push(id);
    }
    let zone_key = |m: usize| -> String {
        match zones[m] {
            Some(z) => z.to_string(),
            None => format!("machine-{m}"),
        }
    };
    let mut trace: Vec<usize> = Vec::new();
    for k in 0..apps {
        let id = format!("t{tag}{seed}x{k}");
        let c = [250u64, 500, 1000][rng.below(3) as usize];
        let n = 1 + rng.below(20) as u32;
        deployed.push(id.clone());
        let mut counts: Vec<usize> = vec![0; workers];
        let mut all_room = true;
        for s in 1..=n {
            let mut avail = Vec::new();
            for i in 1..=workers {
                avail.push(f.res(i).await[3]);
            }
            let fits: Vec<usize> = (0..workers)
                .filter(|i| {
                    avail[*i].0 >= c as i64 && avail[*i].1 >= (c * 2048 / 1000 * MIB) as i64
                })
                .collect();
            if fits.is_empty() {
                // Nothing has room: the app cannot grow (no pod is left pending on purpose).
                all_room = false;
                break;
            }
            api.deploy(sized(&id, c, s)).await.ok();
            let after = wait_until(secs(30), "the new pod is placed", || async {
                let p = f.placement(&id).await;
                (p.len() == s as usize).then_some(p)
            })
            .await;
            let mut now: Vec<usize> = vec![0; workers];
            for node in &after {
                now[node - 1] += 1;
            }
            let grown: Vec<usize> = (0..workers).filter(|i| now[*i] != counts[*i]).collect();
            assert_eq!(
                grown.len(),
                1,
                "seed {seed} {id} step {s}: {counts:?} -> {now:?}"
            );
            let chosen = grown[0];
            st.steps += 1;
            trace.push(chosen);
            if fits.len() == workers {
                st.all_room += 1;
            } else {
                all_room = false;
            }
            assert!(
                fits.contains(&chosen),
                "seed {seed} {id} step {s}: the pod went to machine {chosen}, which had no room (fits {fits:?}, available {avail:?})"
            );
            let fewest = fits.iter().map(|i| counts[*i]).min().unwrap();
            assert_eq!(
                counts[chosen], fewest,
                "seed {seed} {id} step {s}: counts {counts:?}, fits {fits:?}, the pod went to machine {chosen}"
            );
            let tied: Vec<usize> = fits
                .iter()
                .copied()
                .filter(|i| counts[*i] == fewest)
                .collect();
            let zcount = |m: usize| -> usize {
                (0..workers)
                    .filter(|o| zone_key(*o) == zone_key(m))
                    .map(|o| counts[o])
                    .sum()
            };
            let fewest_zone = tied.iter().map(|m| zcount(*m)).min().unwrap();
            assert_eq!(
                zcount(chosen),
                fewest_zone,
                "seed {seed} {id} step {s}: counts {counts:?}, zones {zones:?}, tied {tied:?}, the pod went to machine {chosen}"
            );
            if tied.iter().any(|m| zcount(*m) != fewest_zone) {
                st.zone_decisive += 1;
            }
            // A build that balances zones before machines: any fitting machine in a zone
            // holding fewer pods than the chosen machine's zone.
            if fits.iter().any(|m| zcount(*m) < zcount(chosen)) {
                st.zone_first_differs += 1;
            }
            let pool: Vec<usize> = tied
                .iter()
                .copied()
                .filter(|m| zcount(*m) == fewest_zone)
                .collect();
            let least = pool.iter().map(|i| avail[*i].0).min().unwrap();
            assert_eq!(
                avail[chosen].0,
                least,
                "seed {seed} {id} step {s}: candidates {pool:?} free CPU {:?}, chose {chosen}",
                pool.iter().map(|i| avail[*i].0).collect::<Vec<_>>()
            );
            if pool.iter().any(|i| avail[*i].0 != least) {
                st.decisive += 1;
            }
            counts = now;
        }
        if all_room && n > 1 {
            let (lo, hi) = (counts.iter().min().unwrap(), counts.iter().max().unwrap());
            // Without zones every machine is its own domain, so the counts stay within 1.
            if zones.iter().all(Option::is_none) {
                assert!(
                    hi - lo <= 1,
                    "seed {seed} {id}: final counts {counts:?} differ by more than 1"
                );
            }
        }
    }
    for id in &deployed {
        let _ = api.remove_app(id).await;
    }
    nothing_placed(f).await;
    eprintln!(
        "cor307 {tag} seed {seed}: {} placements in {:?}",
        trace.len(),
        started.elapsed()
    );
    st.traces.push((seed, trace));
    st
}

/// `seeds` over four lanes at once (each a cluster of its own, seed `s` on lane `s % 4`).
async fn place_seeds(
    lanes: [usize; 4],
    zones: &Zones,
    seeds: Vec<u64>,
    apps: usize,
    tag: &'static str,
) -> PlaceStats {
    let run = |k: usize| {
        let mine: Vec<u64> = seeds
            .iter()
            .copied()
            .filter(|s| *s as usize % 4 == k)
            .collect();
        let lane = lanes[k];
        let zones = zones.clone();
        async move {
            let mut st = PlaceStats::default();
            if mine.is_empty() {
                return st;
            }
            mach::set_first_id(hh::FIRST_ID);
            let f = Fleet::exact(lane, fleet_specs(&zones), 1).await;
            for seed in mine {
                st.add(placement_seed(&f, &zones, seed, apps, tag).await);
            }
            f.shutdown().await;
            st
        }
    };
    let (a, b, c, d) = tokio::join!(run(0), run(1), run(2), run(3));
    let mut all = a;
    for o in [b, c, d] {
        all.add(o);
    }
    all
}

fn report_placements(what: &str, st: &PlaceStats) {
    eprintln!(
        "{what}: {} placements in {} seeds, {} with room on every machine, {} decided by the pack rule, {} by the zone preference, {} where zones-first would differ",
        st.steps,
        st.traces.len(),
        st.all_room,
        st.decisive,
        st.zone_decisive,
        st.zone_first_differs
    );
}

/// COR-307, no zones (3 or 7 machines): the oracle of [`placement_seed`] over the seeds of part
/// `k` (of `parts`). Counts (the record's: 1,000 seeds each with random free capacity, several
/// apps and 1 to 20 pods per app): 3 seeds (3 machines) or 2 (7 machines) by default, all in part
/// a; 1,000 under `NCA_FULL=1`, shared out over the parts (each seed raises three apps, about 30
/// placements, four seeds at a time on four clusters). Negative controls inside the test: steps
/// decided by the pack rule (an emptiest-first build chooses another machine there) must exist.
async fn cor307_no_zones(workers: usize, lanes: [usize; 4], parts: usize, k: usize) {
    let default_total = if workers == 3 { 3 } else { 2 };
    let seeds: Vec<u64> = part_seeds(default_total, 1000, parts, k).collect();
    if seeds.is_empty() {
        eprintln!("part {k} has no seeds at the default count (NCA_FULL=1 runs 1000)");
        return;
    }
    let st = place_seeds(lanes, &no_zones(workers), seeds.clone(), 3, "u").await;
    report_placements(&format!("cor307 {workers} machines part {k}"), &st);
    assert!(st.steps >= seeds.len() * 3, "{st:?}");
    assert!(
        st.all_room * 2 >= st.steps,
        "only {} of {} steps had room on every machine",
        st.all_room,
        st.steps
    );
    assert!(
        st.decisive >= seeds.len().min(10),
        "only {} steps were decided by the pack rule (vacuous)",
        st.decisive
    );
}

macro_rules! cor307_parts {
    ($workers:expr, $lanes:expr, $parts:expr, $($name:ident => $k:expr),+) => {
        $(
            #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
            async fn $name() {
                cor307_no_zones($workers, $lanes, $parts, $k).await;
            }
        )+
    };
}

// 3 machines: 1,000 seeds in five parts (parts of 200 seeds, measured 5.2 minutes each).
cor307_parts!(3, [0, 1, 2, 3], 5,
    cor307_three_machines_part_a => 0,
    cor307_three_machines_part_b => 1,
    cor307_three_machines_part_c => 2,
    cor307_three_machines_part_d => 3,
    cor307_three_machines_part_e => 4);

// 7 machines: 1,000 seeds in eight parts (125 seeds each, estimated 5 minutes each).
cor307_parts!(7, [4, 5, 6, 7], 8,
    cor307_seven_machines_part_a => 0,
    cor307_seven_machines_part_b => 1,
    cor307_seven_machines_part_c => 2,
    cor307_seven_machines_part_d => 3,
    cor307_seven_machines_part_e => 4,
    cor307_seven_machines_part_f => 5,
    cor307_seven_machines_part_g => 6,
    cor307_seven_machines_part_h => 7);

/// COR-307, zones: 6 machines in 3 zones (2 per zone) and 4 machines in 2 zones (3 + 1), 20 seeds
/// each with random free room (the fillers), five apps of 1 to 20 pods per seed (about 50
/// placements a seed, 1,000 and more in all). Every placement is checked against the oracle of
/// [`placement_seed`]: a machine that fits, the fewest pods of the app first, then the zone
/// holding the fewest pods of the app, then the fullest; none left pending while a machine fits
/// (the app stops growing only when no machine fits). Controls (the three mutants of the record):
/// steps decided by the pack rule (an emptiest-first build fails there), by the zone preference
/// (a build with no zone preference fails there) and steps where balancing zones before machines
/// would have chosen another machine (that build fails there) must all occur. Counts: 20 seeds
/// per layout by default and under `NCA_FULL=1` (the record's 20; nothing was cut).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor307_zoned_clusters_spread_over_machines_then_zones_then_pack_over_20_seeds() {
    let n = count(20, 20) as u64;
    let seeds: Vec<u64> = (1..=n).collect();
    let even: Zones = vec![
        Some("z-a"),
        Some("z-a"),
        Some("z-b"),
        Some("z-b"),
        Some("z-c"),
        Some("z-c"),
    ];
    let uneven: Zones = vec![Some("z-a"), Some("z-a"), Some("z-a"), Some("z-b")];
    let (a, b) = tokio::join!(
        place_seeds([0, 1, 2, 3], &even, seeds.clone(), 5, "e"),
        place_seeds([4, 5, 6, 7], &uneven, seeds.clone(), 5, "x")
    );
    let mut all = a;
    all.add(b);
    report_placements("cor307 zoned", &all);
    assert!(
        all.steps >= 1000,
        "only {} placements (the record asks 1,000)",
        all.steps
    );
    assert!(all.decisive >= 10, "pack rule never decided: {all:?}");
    assert!(
        all.zone_decisive >= 10,
        "zone preference never decided: {all:?}"
    );
    assert!(
        all.zone_first_differs >= 10,
        "a zones-first build would never have chosen otherwise: {all:?}"
    );
}

/// COR-307 (determinism): the same state and the same pod give the same placement. Each seed runs
/// twice on one cluster with a zoned layout (6 machines in 3 zones): the second run starts from
/// the empty machines the first left, with the same app ids, and the machine chosen at every one
/// of the ~30 steps is the same. Control: the traces are long and not all the same machine (a
/// build that chose by chance would differ between the runs; a constant would prove nothing).
/// Counts: 3 seeds by default, 20 under `NCA_FULL=1` (the record: "re-running a seed gives
/// identical placements", over its 20 seeds).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor307_re_running_a_seed_gives_identical_placements() {
    let seeds = count(3, 20) as u64;
    let zones: Zones = vec![
        Some("z-a"),
        Some("z-a"),
        Some("z-b"),
        Some("z-b"),
        Some("z-c"),
        Some("z-c"),
    ];
    mach::set_first_id(hh::FIRST_ID);
    let f = Fleet::exact(0, fleet_specs(&zones), 1).await;
    let mut distinct_machines = std::collections::BTreeSet::new();
    let mut steps = 0usize;
    for seed in 1..=seeds {
        let first = placement_seed(&f, &zones, seed, 3, "d").await;
        let second = placement_seed(&f, &zones, seed, 3, "d").await;
        let (t1, t2) = (&first.traces[0].1, &second.traces[0].1);
        assert_eq!(
            t1, t2,
            "seed {seed}: the same state and pods were placed differently the second time"
        );
        distinct_machines.extend(t1.iter().copied());
        steps += t1.len();
    }
    assert!(steps >= seeds as usize * 3, "{steps} steps");
    assert!(
        distinct_machines.len() >= 4,
        "the traces used only {distinct_machines:?} (vacuous)"
    );
    f.shutdown().await;
}

// ═════════════════════════════ CON-302: handler runs never overlap ═════════════════════════════

/// Plays the handler containers of `s`: every run that appears ends after a seeded delay of 100
/// to 500 ms, a quarter of the first attempts with exit code 1 (the daemon retries them), the
/// rest with 0.
fn drive_runs(
    s: hh::Script,
    stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        let mut seen: std::collections::BTreeSet<String> = Default::default();
        while !stop.load(std::sync::atomic::Ordering::Relaxed) {
            let next = s.running().into_iter().find(|r| !seen.contains(&r.id));
            let Some(run) = next else {
                tokio::time::sleep(Duration::from_millis(10)).await;
                continue;
            };
            seen.insert(run.id.clone());
            let mut rng = Rng::new(run.event_id() * 31 + run.attempt() as u64);
            let delay = 100 + rng.below(400);
            let code = if run.attempt() == 1 && rng.below(4) == 0 {
                1
            } else {
                0
            };
            tokio::time::sleep(Duration::from_millis(delay)).await;
            s.release(code);
            let t = Instant::now();
            while s.get(&run.id).running() && t.elapsed() < secs(2) {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            s.hold();
        }
    })
}

/// CON-302: two apps with an `app.updated` handler each; events committed in random bursts
/// (several in the same instant), runs of seeded duration with a quarter of the first attempts
/// failing, the leader restarted twice in the first part and the controller that runs a handler
/// killed in the second. Per app: never more than one run container at any instant (a 5 ms
/// sampler and the fake runtime's high-water mark), runs start in event-id order (a retried
/// event repeats before the next one starts), every event ends `delivered`. The two apps do run
/// at the same time at some instant (the sampler sees two containers, so it would see two of
/// one app).
///
/// Counts (the record: 20 seeds of 30 events, run durations 1 to 120 s on a simulated clock, here
/// 100 to 500 ms on the real clock): 2 seeds of 8 to 11 events by default; 20 seeds of 30 events
/// under `NCA_FULL=1` (600 events, estimated 10 to 15 minutes). A seed's bursts are random; the
/// leader is restarted twice in every seed but the last, and the controller that runs a handler
/// is killed in the last one.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con302_random_bursts_failures_restarts_and_a_kill_never_overlap_the_runs_of_an_app() {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    let mut f = hh::fleet(2, hh::big(), vec![], hh::QUIET).await;
    let api = f.api();
    hh::ev_setup(&api).await;
    let (a, b) = (hh::script(&f, "ra"), hh::script(&f, "rb"));
    a.hold();
    b.hold();
    for (app, img) in [("ra", "ra"), ("rb", "rb")] {
        api.deploy(hh::handler_app(
            app,
            vec![hh::h("app.updated", &hh::image(img))],
        ))
        .await
        .ok();
    }
    let stop = Arc::new(AtomicBool::new(false));
    let drivers = [
        drive_runs(a.clone(), stop.clone()),
        drive_runs(b.clone(), stop.clone()),
    ];
    // The sampler.
    let max = Arc::new([AtomicUsize::new(0), AtomicUsize::new(0)]);
    let both = Arc::new(AtomicUsize::new(0));
    let sampler = {
        let (a, b, stop, max, both) = (
            a.clone(),
            b.clone(),
            stop.clone(),
            max.clone(),
            both.clone(),
        );
        tokio::spawn(async move {
            while !stop.load(Ordering::Relaxed) {
                let (na, nb) = (a.running().len(), b.running().len());
                max[0].fetch_max(na, Ordering::Relaxed);
                max[1].fetch_max(nb, Ordering::Relaxed);
                if na > 0 && nb > 0 {
                    both.fetch_add(1, Ordering::Relaxed);
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
    };
    let mut want: Vec<u64> = Vec::new();
    let mut n_label = 0u64;
    let seeds = count(2, 20) as u64;
    for part in 1..=seeds {
        let mut rng = Rng::new(part * 6_700_417 + 3);
        let before = hh::last_id(&api, "app.updated").await;
        let target = if full() {
            30
        } else {
            8 + rng.below(4) as usize
        };
        let mut sent = 0usize;
        let mut burst_no = 0;
        while sent < target {
            let burst = (1 + rng.below(4) as usize).min(target - sent);
            let mut js = tokio::task::JoinSet::new();
            for _ in 0..burst {
                n_label += 1;
                let (api, n) = (f.api(), n_label);
                js.spawn(async move { api.deploy(hh::ev_app(n)).await.is_success() });
            }
            while js.join_next().await.is_some() {}
            sent += burst;
            burst_no += 1;
            if part < seeds && (burst_no == 2 || burst_no == 4) {
                // The leader is restarted while runs are going.
                // (One that holds a run's container is left alone: the restart of that node is
                // FT-305's, and what its container does is not what this test measures.)
                let leader = f.c.leader().await;
                let holds_run = a
                    .running()
                    .iter()
                    .chain(b.running().iter())
                    .any(|r| r.node == leader);
                if !holds_run {
                    f.bounce(leader).await;
                }
            }
            tokio::time::sleep(Duration::from_millis(rng.below(300))).await;
        }
        let api2 = f.api();
        let events = api2.events_after(before, &["app.updated"]).await;
        want.extend(
            events
                .iter()
                .filter(|e| e["app_id"] == json!("ev"))
                .map(|e| e["id"].as_u64().unwrap()),
        );
        if part == seeds {
            // The controller running a handler dies with its container.
            let run = wait_until(secs(60), "a run is going", || async {
                a.running().first().or(b.running().first()).cloned()
            })
            .await;
            let victim = run.node;
            f.c.kill(victim).await;
            f.c.world.power_off(victim);
        }
        let api2 = f.api();
        for app in ["ra", "rb"] {
            let wanted = want.clone();
            wait_until(
                secs(240),
                &format!("every event of {app} is delivered"),
                || {
                    let api2 = api2.clone();
                    let wanted = wanted.clone();
                    async move {
                        let d = hh::deliveries(&api2, app).await;
                        wanted
                            .iter()
                            .all(|id| {
                                d.iter().any(|x| {
                                    x["event_id"] == json!(id) && x["state"] == json!("delivered")
                                })
                            })
                            .then_some(())
                    }
                },
            )
            .await;
        }
    }
    stop.store(true, Ordering::Relaxed);
    for d in drivers {
        let _ = d.await;
    }
    let _ = sampler.await;
    assert!(
        want.len() >= seeds as usize * if full() { 30 } else { 8 },
        "{} events in all",
        want.len()
    );
    for (k, (s, img)) in [(&a, "fixture/hnd-ra"), (&b, "fixture/hnd-rb")]
        .into_iter()
        .enumerate()
    {
        assert!(
            max[k].load(Ordering::Relaxed) <= 1,
            "app {k}: the sampler saw {} runs at once",
            max[k].load(Ordering::Relaxed)
        );
        assert_eq!(
            f.c.world.max_running_image(img),
            1,
            "app {k}: runs overlapped"
        );
        let started: Vec<u64> = s.runs().iter().map(hh::Run::event_id).collect();
        let mut sorted = started.clone();
        sorted.sort_unstable();
        assert_eq!(
            started, sorted,
            "app {k}: runs started out of event order: {started:?}"
        );
        for id in &want {
            assert!(started.contains(id), "app {k}: event {id} never ran");
        }
    }
    let retried = a
        .runs()
        .iter()
        .chain(b.runs().iter())
        .filter(|r| r.attempt() >= 2)
        .count();
    assert!(retried > 0, "no run was ever retried (vacuous)");
    assert!(
        both.load(Ordering::Relaxed) > 0,
        "the runs of the two apps never overlapped (the sampler could not have seen an overlap)"
    );
    f.shutdown().await;
}

// ═════════════════════════════ COR-312: the handler comes and goes ═════════════════════════════

const TT: &str = "/data";

fn ext_app(id: &str, gib: u64, n: u32) -> support::v2::AppJson {
    vapp(id)
        .scale(n)
        .vol(TT, "data", "persistent", Some(gib * mach::GIB))
}

/// COR-312 (2): a persistent volume declared while no volume handler exists is a local
/// directory; a handler subscribed afterwards changes nothing for it: after a rollout and a
/// restart the slot still runs on the same machine with the same file (same bytes) and the log
/// has no `volume.*` event for the app at all. Control: an app declared after the handler gets
/// its `volume.create` in the same log (the log would show one for the local app).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor312_a_handler_subscribed_later_leaves_a_local_volume_alone() {
    let v = vfleet(
        5,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    let api = v.api();
    let early = |env: &str| ext_app("early", 1, 1).env("V", env);
    api.deploy(early("1")).await.ok();
    let c1 = wait_slot_running(&v.f, "early", 0, 30).await;
    let bytes = blob(21, 64 * 1024);
    put_file(&bind_of(&c1, TT), "bytes", &bytes);
    v.with_handler().await;
    let cloud = v.cloud();
    // A rollout and a restart.
    api.deploy(early("2")).await.ok();
    wait_until(secs(60), "the rollout replaced the container", || {
        let (f, id) = (&v.f, c1.id.clone());
        async move { slot_container(f, "early", 0).filter(|c| c.id != id) }
    })
    .await;
    api.app_action("early", "restart").await.ok();
    nap(2000).await;
    let c3 = wait_slot_running(&v.f, "early", 0, 60).await;
    assert_eq!(c3.machine, c1.machine, "a local slot stays on its machine");
    assert_eq!(
        read_file(&bind_of(&c3, TT), "bytes"),
        Some(bytes),
        "the local volume's bytes"
    );
    assert_eq!(
        slot_status(&api, "early", "data", Some(0)).await.unwrap()["backing"],
        json!("local")
    );
    // Decision 53 (record criterion 2, scale to 2): the backing is recorded when the declared
    // volume is first created and holds for every slot of it, slots added later included. Slot 1,
    // created now that a volume handler is subscribed, is a local directory too, slot 0 is not
    // touched, and no `volume.*` event is emitted for either (checked below).
    api.deploy(ext_app("early", 1, 2).env("V", "2")).await.ok();
    let s1 = wait_slot_running(&v.f, "early", 1, 60).await;
    assert_eq!(
        slot_status(&api, "early", "data", Some(1)).await.unwrap()["backing"],
        json!("local"),
        "a slot added after the handler subscribed took the handler's backing"
    );
    assert_eq!(
        slot_status(&api, "early", "data", Some(0)).await.unwrap()["backing"],
        json!("local")
    );
    assert_eq!(
        slot_container(&v.f, "early", 0).map(|c| c.id),
        Some(c3.id.clone()),
        "adding a slot restarted slot 0"
    );
    assert!(
        bind_of(&s1, TT).starts_with(v.f.c.nodes[s1.machine].cfg.volumes_dir()),
        "slot 1's volume is not a directory of its own machine: {:?}",
        bind_of(&s1, TT)
    );
    assert_eq!(
        read_file(&bind_of(&c3, TT), "bytes").map(|b| b.len()),
        Some(64 * 1024),
        "slot 0 kept its bytes"
    );
    // Control: a volume declared now is external and has its request in the same log.
    api.deploy(ext_app("late", 5, 1)).await.ok();
    let mut log = Log::new(api.clone());
    log.wait("volume.create", "late", 1, 40).await;
    log.refresh().await;
    let mine: Vec<String> = log
        .events
        .iter()
        .filter(|e| e["app_id"] == json!("early") || e["data"]["app_id"] == json!("early"))
        .map(|e| e["type"].as_str().unwrap_or("").to_string())
        .collect();
    assert!(mine.is_empty(), "volume events for the local app: {mine:?}");
    cloud.stop().await;
    v.shutdown().await;
}

/// COR-312 (3): the handler app is removed while an external slot runs: its pod keeps running,
/// untouched. The app is stopped (the disk is asked to detach) and started: the pod does not
/// start (nobody answers), no handler run exists anywhere (the handler app is gone: its
/// deliveries are a 404). The handler app is deployed again and the answers flow: the pod runs
/// again with the same bytes, and the new handler got deliveries. Control: nothing in the first
/// part is answered by the fake cloud only because the test mutes it, the second part unmutes it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor312_with_the_handler_removed_a_slot_that_needs_a_disk_operation_waits_until_a_handler_is_back()
 {
    let v = vfleet(
        4,
        1,
        vec![w("z-a", "i-a0")],
        Tune::quiet().repeat(3).idle(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    api.deploy(ext_app("late", 5, 1)).await.ok();
    let c1 = wait_slot_running(&v.f, "late", 0, 60).await;
    let bytes = blob(22, 32 * 1024);
    put_file(&bind_of(&c1, TT), "bytes", &bytes);

    cloud.mute("detach");
    cloud.mute("attach");
    api.remove_app("vh").await.ok();
    nap(3000).await;
    assert_eq!(
        slot_container(&v.f, "late", 0).map(|c| c.id),
        Some(c1.id.clone()),
        "removing the handler touched a running pod"
    );
    api.app_action("late", "stop").await.ok();
    log.wait("volume.detach", "late", 1, 30).await;
    api.app_action("late", "start").await.ok();
    nap(7000).await;
    assert!(
        running(&v.f, "late").is_empty(),
        "the pod runs although its disk operation is unanswered and no handler exists"
    );
    api.get("/v2/apps/vh/deliveries")
        .await
        .expect_error(404, "not_found");

    cloud.unmute("detach");
    cloud.unmute("attach");
    v.with_handler().await;
    let c2 = wait_slot_running(&v.f, "late", 0, 90).await;
    assert_eq!(read_file(&bind_of(&c2, TT), "bytes"), Some(bytes));
    let got = api.list_all("/v2/apps/vh/deliveries", &[]).await;
    assert!(!got.is_empty(), "the new handler app got no delivery");
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════ CON-301: racing operations ═════════════════════════════

/// CON-301, scaled: two apps of three persistent slots on three workers and three controllers,
/// one with local volumes (declared before a volume handler exists) and one with external disks
/// (a fake cloud answers `volume.*` and tracks the attachments). Operations race without
/// waiting for each other: six rollouts of both apps (one a rollback to an older generation),
/// `scale` 3 to 1 to 3 during a rollout, a drain attempt of a machine (refused: it holds a local
/// volume), two leader restarts, then a stop and a start. A 40 ms sampler: never two running
/// containers of one slot, never one volume directory under two running containers, never one
/// disk mounted on two nodes; the cloud never sees a disk attached twice; the runtime's call log
/// never starts a slot's container before the previous one was stopped or removed; at least 30
/// replacements; every slot still reads its own bytes at the end. The record's 20 seeds with a
/// partition and delayed removal reports are the live run's and FT-303's; the sampler is the
/// control (the same one finds the surge of an ephemeral slot in `v2_volume_provisioning.rs`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con301_racing_rollouts_flapping_a_drain_stop_start_and_leader_restarts_never_mount_a_slot_twice()
 {
    use vol::{SampleOpts, start_before_stop, starts_of, wait_running};
    let mut v = vfleet(
        4,
        3,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1"), w("z-b", "i-b0")],
        Tune::quiet().idle(2),
    )
    .await;
    let api = v.api();
    let app = |id: &str, n: u32, env: u32| ext_app(id, 1, n).env("V", &env.to_string());
    api.deploy(app("loc", 3, 1)).await.ok();
    wait_running(&v.f, "loc", 3, 90).await;
    v.with_handler().await;
    let cloud = v.cloud();
    api.deploy(app("ext", 3, 1)).await.ok();
    wait_running(&v.f, "ext", 3, 120).await;
    for id in ["loc", "ext"] {
        for s in 0..3u32 {
            let c = wait_slot_running(&v.f, id, s, 60).await;
            put_file(&bind_of(&c, TT), "bytes", &blob(100 + s as u64, 4096));
        }
    }
    let sampler = v.sampler(SampleOpts::default());

    for n in 2..=7u32 {
        let api = v.api();
        // Step 5 is a rollback to the generation of step 2.
        let env = if n == 5 { 2 } else { n };
        let before: Vec<Option<String>> = ["loc", "ext"]
            .iter()
            .flat_map(|id| (0..3u32).map(move |s| (*id, s)))
            .map(|(id, s)| slot_container(&v.f, id, s).map(|c| c.id))
            .collect();
        api.deploy(app("loc", 3, env)).await.ok();
        api.deploy(app("ext", 3, env)).await.ok();
        nap(700).await;
        match n {
            3 => {
                // `scale` 3 to 1 to 3 during the rollout.
                for id in ["loc", "ext"] {
                    api.deploy(app(id, 1, env)).await.ok();
                }
                nap(300).await;
                for id in ["loc", "ext"] {
                    api.deploy(app(id, 3, env)).await.ok();
                }
            }
            4 => {
                let target = v.f.id(v.workers[0]);
                let r = api.drain(&target, Some(30_000)).await;
                assert!(
                    !r.is_success(),
                    "a machine with a local volume was drained: {}",
                    r.summary()
                );
            }
            _ => {}
        }
        if n == 3 || n == 6 {
            let l = v.f.c.leader().await;
            v.f.c.kill(l).await;
            v.f.c.start(l).await;
            v.f.wait_local(l).await;
        }
        // The rollout is over when every slot runs a container that is not the one it had.
        wait_until(
            secs(240),
            &format!("step {n}: every slot has a new container"),
            || {
                let (f, before) = (&v.f, before.clone());
                async move {
                    let now: Vec<Option<String>> = ["loc", "ext"]
                        .iter()
                        .flat_map(|id| (0..3u32).map(move |s| (*id, s)))
                        .map(|(id, s)| slot_container(f, id, s).map(|c| c.id))
                        .collect();
                    now.iter()
                        .zip(&before)
                        .all(|(a, b)| a.is_some() && a != b)
                        .then_some(())
                }
            },
        )
        .await;
    }
    let api = v.api();
    for id in ["loc", "ext"] {
        api.app_action(id, "stop").await.ok();
    }
    nap(2500).await;
    for id in ["loc", "ext"] {
        api.app_action(id, "start").await.ok();
    }
    wait_running(&v.f, "loc", 3, 180).await;
    wait_running(&v.f, "ext", 3, 180).await;
    nap(2000).await;

    let (bad, samples) = sampler.finish().await;
    assert!(bad.is_empty(), "{bad:?} ({samples} samples)");
    assert!(samples > 200, "{samples} samples");
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    let mut starts = 0;
    for id in ["loc", "ext"] {
        let b = start_before_stop(&v.f.c.world, id);
        assert!(
            b.is_empty(),
            "{id}: a container was started before the old one stopped: {b:?}"
        );
        for s in 0..3u32 {
            starts += starts_of(&v.f.c.world, &format!("{id}/main/{s}"));
            let c = wait_slot_running(&v.f, id, s, 30).await;
            assert_eq!(
                read_file(&bind_of(&c, TT), "bytes"),
                Some(blob(100 + s as u64, 4096)),
                "{id} slot {s}: its bytes"
            );
        }
    }
    // Six slots start once and are replaced at least 30 times in all.
    assert!(
        starts >= 36,
        "only {starts} container starts for six slots (vacuous)"
    );
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════ COR-311: whose volume it is ═════════════════════════════

/// COR-311 (7): two apps that each declare a persistent volume named `p` get separate volumes:
/// distinct volume ids and distinct directories for every slot of both apps; each slot reads
/// only its own marker and its directory holds no other file; the volume `p` of `b` holds none of
/// `a`'s markers and `a`'s slots see only their own. After `b` is restarted and `a` is redeployed
/// with a new image the same holds and no id changed. (A pod cannot be asked to mount another
/// app's volume: the declaration names a volume of the app itself, v2.md section 7.1; the
/// record's "rejected at deploy" is proposed as reworded in the coverage map.) Negative control:
/// a build that keys the directory by volume name alone gives `a` and `b` one directory, which
/// the "distinct directories" and the "own marker" checks catch; the markers are written first
/// and read back after the restart and the rollout, so a shared directory would show a foreign
/// file.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor311_two_apps_with_a_persistent_volume_of_the_same_name_get_separate_volumes() {
    let v = vfleet(
        3,
        1,
        vec![vol::w_plain(100), vol::w_plain(100)],
        Tune::quiet(),
    )
    .await;
    let api = v.api();
    let decl = |id: &str, n: u32| {
        vapp(id)
            .scale(n)
            .vol(TT, "p", "persistent", Some(mach::GIB))
    };
    api.deploy(decl("a", 2)).await.ok();
    api.deploy(decl("b", 1)).await.ok();
    let slots: [(&str, u32); 3] = [("a", 0), ("a", 1), ("b", 0)];
    let mut dirs = Vec::new();
    let mut ids = Vec::new();
    for (app, slot) in slots {
        let c = wait_slot_running(&v.f, app, slot, 60).await;
        let dir = bind_of(&c, TT);
        put_file(&dir, "marker", format!("{app}{slot}").as_bytes());
        let st = slot_status(&api, app, "p", Some(slot))
            .await
            .unwrap_or_else(|| panic!("no status entry for {app}/p slot {slot}"));
        ids.push(st["volume_id"].as_str().expect("volume_id").to_string());
        dirs.push(dir);
    }
    let own = |dirs: &[std::path::PathBuf], what: &str| {
        for (i, (app, slot)) in slots.iter().enumerate() {
            assert_eq!(
                read_file(&dirs[i], "marker"),
                Some(format!("{app}{slot}").into_bytes()),
                "{what}: {app} slot {slot} reads another file than its own"
            );
            let mut names: Vec<String> = std::fs::read_dir(&dirs[i])
                .expect("the volume directory")
                .flatten()
                .map(|e| e.file_name().to_string_lossy().to_string())
                .collect();
            names.sort();
            assert_eq!(
                names,
                vec!["marker".to_string()],
                "{what}: {app} slot {slot} holds foreign files"
            );
        }
    };
    let distinct = |what: &str, ids: &[String], dirs: &[std::path::PathBuf]| {
        let mut i2 = ids.to_vec();
        i2.sort();
        i2.dedup();
        assert_eq!(i2.len(), 3, "{what}: volume ids {ids:?} are not distinct");
        let mut d2 = dirs.to_vec();
        d2.sort();
        d2.dedup();
        assert_eq!(d2.len(), 3, "{what}: directories {dirs:?} are not distinct");
    };
    distinct("at the start", &ids, &dirs);
    own(&dirs, "at the start");
    let listed = api.list_all("/v2/volumes", &[]).await;
    for app in ["a", "b"] {
        assert!(
            listed.iter().any(|e| e["app_id"] == json!(app)),
            "volumes.list names no volume of {app}: {listed:?}"
        );
    }
    // A restart of `b` and a rollout of `a`: nothing moves between the two.
    let before: Vec<String> = (0..2)
        .map(|s| slot_container(&v.f, "a", s).expect("a runs").id)
        .collect();
    api.app_action("b", "restart").await.ok();
    api.deploy(decl("a", 2).image("fixture/db:2")).await.ok();
    for (s, old) in before.iter().enumerate() {
        wait_until(secs(60), "a's slot runs a new container", || {
            let (f, old) = (&v.f, old.clone());
            async move { slot_container(f, "a", s as u32).filter(|c| c.id != old) }
        })
        .await;
    }
    nap(1500).await;
    let mut dirs2 = Vec::new();
    let mut ids2 = Vec::new();
    for (app, slot) in slots {
        let c = wait_slot_running(&v.f, app, slot, 60).await;
        dirs2.push(bind_of(&c, TT));
        let st = slot_status(&api, app, "p", Some(slot)).await.unwrap();
        ids2.push(st["volume_id"].as_str().unwrap().to_string());
    }
    assert_eq!(ids, ids2, "a volume id changed");
    assert_eq!(dirs, dirs2, "a slot mounts another directory");
    distinct("after the restart and the rollout", &ids2, &dirs2);
    own(&dirs2, "after the restart and the rollout");
    v.shutdown().await;
}

/// COR-311 (3), shared: a shared volume never forces a stop-then-start rollout. An app of two
/// replicas on a shared volume (answered by the test through an infrastructure key, the NFS export
/// is a directory of the fake host) is rolled out to another image: the rollout surges as a
/// stateless app does (the runtime log shows a replacement started before its old pod stopped),
/// the app never runs fewer than two containers during it (polled every 20 ms until both are
/// replaced), and the file written before the rollout is read by the new pods in the same
/// directory. Negative control: the same detector (`start_before_stop`) finds nothing for a local
/// persistent app in `v2_volumes.rs::cor311_local_persistent_slots_keep_their_bytes_and_machine`,
/// so a build that rolled a shared volume stop-then-start fails the surge check and the minimum.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor311_a_shared_volume_rolls_out_by_surge_not_stop_then_start() {
    let v = vfleet(
        3,
        1,
        vec![w("z-a", "i-a0"), w("z-b", "i-b0")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let infra = v.infra_client(0);
    let mut log = Log::new(api.clone());
    let files = |env: &str| {
        vapp("files")
            .scale(2)
            .env("V", env)
            .vol("/shared", "files", "shared", None)
    };
    api.deploy(files("1")).await.ok();
    let ev = log.wait("volume.create", "files", 1, 30).await;
    let vid = ev[0]["data"]["volume_id"].as_str().unwrap().to_string();
    let r = vol::answer(
        &infra,
        &vid,
        "ready",
        json!({"external_id": "fs-1", "nfs": "fs-1.efs.example.com:/files/files"}),
    )
    .await
    .ok();
    assert_eq!(r["applied"], json!(true));
    vol::wait_running(&v.f, "files", 2, 60).await;
    let old: Vec<_> = running(&v.f, "files");
    let dir = bind_of(&old[0], "/shared");
    put_file(&dir, "shared.txt", b"before the rollout");
    let old_ids: Vec<String> = old.iter().map(|c| c.id.clone()).collect();

    api.deploy(files("2")).await.ok();
    let (mut least, mut polls) = (usize::MAX, 0usize);
    let t0 = Instant::now();
    loop {
        let now = running(&v.f, "files");
        least = least.min(now.len());
        polls += 1;
        let replaced = now.len() == 2 && now.iter().all(|c| !old_ids.contains(&c.id));
        if replaced {
            break;
        }
        assert!(
            t0.elapsed() < secs(60),
            "the rollout did not replace both pods: {now:?}"
        );
        nap(20).await;
    }
    assert!(polls > 5, "only {polls} polls during the rollout");
    assert!(
        least >= 2,
        "the app ran only {least} containers during the rollout (a stop-then-start rollout)"
    );
    assert!(
        !vol::start_before_stop(&v.f.c.world, "files").is_empty(),
        "no replacement was started before its old pod stopped: the rollout did not surge"
    );
    for c in running(&v.f, "files") {
        assert_eq!(bind_of(&c, "/shared"), dir, "the export's directory moved");
        assert_eq!(
            read_file(&bind_of(&c, "/shared"), "shared.txt"),
            Some(b"before the rollout".to_vec())
        );
    }
    v.shutdown().await;
}

// === END ===
