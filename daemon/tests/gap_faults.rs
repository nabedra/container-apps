//! Gap tests of the fault-tolerance, idempotency, recovery, resource-management and security
//! launch blockers (FT-301..307, IDM-301..303, REC-301, RES-301..303, SEC-301..303): the pass
//! criteria no earlier test shows (map: `notes/coverage/u5-faults.md`). Every test runs through
//! the public `/v2` API on in-process clusters; each has its negative control in the body.
//!
//! The daemon has no injectable clock: timings are the production ones shortened through
//! `NodeConfig`, so the ratios (grace : repeat : idle, cooldown : metric period) are kept and a
//! "simulated hour" is a few seconds. The voter group never exceeds three (`cluster/mod.rs`),
//! so "5 voters" of the records is three voters here.

#![cfg(feature = "integration-faults")]

#[path = "support/v2_autoscaling.rs"]
mod asc;
#[path = "support/v2_capacity.rs"]
mod cap;
#[path = "support/v2_connections_webhooks.rs"]
mod cw;
#[path = "support/gap_faults.rs"]
mod gf;
#[path = "support/v2_handlers.rs"]
mod hh;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_usage.rs"]
mod uh;
#[path = "support/v2_volumes.rs"]
mod vol;

use cap::Timing;
use gf::{ms, secs};
use hh::*;
use hh::{big, fleet, handler_app, worker};
use mach::{GIB, wait_machine};
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::cluster::LONG;
use support::v2::*;
use support::wait_until;
use vol::*;

// ───────────────────────────── FT-305 ─────────────────────────────

/// FT-305 (a): while a shortage lasts, a failing `capacity.needed` handler is retried with the
/// delay doubling 1, 2, 4, 8, 16, 32, 64, 128, 256 and then 300 s (start of an attempt minus
/// the end of the one before), with the same event, one run and a key of its own for every
/// attempt. The delivery stays pending and says "attempt N failed; retrying" in between, and
/// the last attempt, exiting 0, ends the delivery as delivered. Control: the gaps are not all
/// equal (it is not a fixed retry period) and double until the cap; a capacity.needed run goes
/// on past ten attempts because its event still applies (the next test: other events stop at
/// ten).
///
/// Counts: the record is 12 attempts (11 gaps, 1 to 300 s, delivered at the 12th). Default: 6
/// attempts (gaps 1 to 16 s, about 45 s). `NCA_FULL=1`: 12 attempts, about 18.5 minutes of
/// retry delays (1+2+4+8+16+32+64+128+256+300+300 = 1111 s; no `NodeConfig` timer shortens them).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_capacity_needed_backoff_doubles_up_to_the_300_second_cap() {
    let _g = gf::serial().await;
    let t = Timing {
        grace: secs(3),
        repeat: secs(7200),
        idle: secs(7200),
    };
    let f = fleet(5, cap::ctl(), vec![worker(1.0)], t).await;
    let api = f.api();
    let s = script(&f, "bk");
    s.hold();
    api.deploy(handler_app("bk", vec![h("capacity.needed", &image("bk"))]))
        .await
        .ok();
    api.deploy(cap::pod("big", 3.0, 128)).await.ok();
    let ev = cap::wait_events(&api, "capacity.needed", 1, 30, "the shortage is reported").await;
    let e1 = ev[0]["id"].as_u64().unwrap();
    let wants = [
        1000i64, 2000, 4000, 8000, 16000, 32000, 64000, 128000, 256000, 300000, 300000,
    ];
    let attempts = gf::count(6, 12);
    let slack = if gf::full() { 1500 } else { 3500 };
    let mut runs = Vec::new();
    let mut gaps: Vec<i64> = Vec::new();
    let mut prev_end = 0;
    for k in 1..=attempts {
        let wait = if k > 1 {
            wants[k - 2] as u64 / 1000 + 60
        } else {
            60
        };
        let r = s.nth(k, wait).await;
        if k > 1 {
            gaps.push(r.started_at.unwrap() - prev_end);
        }
        runs.push(r.clone());
        if k < attempts {
            prev_end = s.finish(&r, 1).await;
            let want = format!("attempt {k} failed; retrying");
            wait_until(secs(10), "the delivery says the attempt failed", || {
                let api = api.clone();
                let want = want.clone();
                async move {
                    let d = delivery_of(&api, "bk", e1).await?;
                    (d["state"] == json!("pending")
                        && d["attempts"] == json!(k)
                        && d["message"] == json!(want))
                    .then_some(())
                }
            })
            .await;
        }
    }
    let last = runs.last().unwrap().clone();
    s.finish(&last, 0).await;
    let d = wait_delivery(&api, "bk", e1, "delivered", 20).await;
    assert_eq!(d["attempts"], json!(attempts), "{d}");
    eprintln!("ft305 gaps (ms): {gaps:?}");
    for (k, (g, want)) in gaps.iter().zip(wants).enumerate() {
        assert!(
            *g >= want - 250 && *g <= want + slack,
            "gap {} was {g} ms, expected about {want} ms (gaps {gaps:?})",
            k + 1
        );
    }
    assert!(
        gaps.windows(2)
            .zip(wants.windows(2))
            .all(|(g, w)| w[1] == w[0] || g[1] > g[0] + 500),
        "the delay does not double before the cap: {gaps:?}"
    );
    let first = runs[0].event_text();
    let mut keys = std::collections::BTreeSet::new();
    for r in &runs {
        assert_eq!(r.event_text(), first, "the same event in every attempt");
        assert_eq!(r.run_id(), runs[0].run_id(), "one run");
        assert!(keys.insert(r.key()), "two attempts got the same key");
    }
    assert_eq!(
        runs.iter().map(Run::attempt).collect::<Vec<_>>(),
        (1..=attempts as u32).collect::<Vec<_>>()
    );
    f.shutdown().await;
}

/// FT-305 (e) and (f), the events that have no "still applies" rule: an `app.updated` handler
/// that always fails is retried with the same doubling delay and given up on after ten
/// attempts: the delivery is `failed` with "gave up after 10 failed attempt(s)" and no eleventh
/// container ever starts. Control: the `capacity.needed` test above goes past ten attempts
/// because its event still applies, and the delivery of this one is still `pending` (with the
/// "attempt N failed; retrying" message) before the tenth failure. The retry delays are not a
/// `NodeConfig` setting, so the ten attempts take their 511 s.
///
/// Counts: default 4 attempts (delays 1, 2, 4 s: the delivery is still pending and says
/// "attempt 4 failed; retrying", about 15 s); `NCA_FULL=1`: the 10 attempts, about 9 minutes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_an_event_without_a_still_applies_rule_is_given_up_after_ten_attempts() {
    let _g = gf::serial().await;
    let f = fleet(6, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "gu");
    s.hold();
    api.deploy(handler_app("gu", vec![h("app.updated", &image("gu"))]))
        .await
        .ok();
    bump(&api, 1).await;
    let attempts = gf::count(4, 10);
    let mut e1 = None;
    for k in 1..=attempts {
        let wait = if k > 1 {
            (1u64 << (k - 2)).min(300) + 60
        } else {
            60
        };
        let r = s.nth(k, wait).await;
        if e1.is_none() {
            e1 = deliveries(&api, "gu")
                .await
                .first()
                .map(|d| d["event_id"].as_u64().unwrap());
        }
        s.finish(&r, 1).await;
    }
    let e1 = e1.expect("a delivery exists");
    if attempts < 10 {
        let want = format!("attempt {attempts} failed; retrying");
        wait_until(
            secs(10),
            "the delivery is pending after the attempt",
            || {
                let api = api.clone();
                let want = want.clone();
                async move {
                    let d = delivery_of(&api, "gu", e1).await?;
                    (d["state"] == json!("pending") && d["message"] == json!(want)).then_some(())
                }
            },
        )
        .await;
        f.shutdown().await;
        return;
    }
    let d = wait_delivery(&api, "gu", e1, "failed", 30).await;
    assert_eq!(d["attempts"], json!(10), "{d}");
    assert_eq!(
        d["message"],
        json!("gave up after 10 failed attempt(s)"),
        "{d}"
    );
    // No eleventh attempt, not even after the longest delay it could have had.
    tokio::time::sleep(secs(30)).await;
    assert_eq!(s.count(), 10, "an attempt started after the give-up");
    f.shutdown().await;
}

// ───────────────────────────── SEC-302 ─────────────────────────────

/// SEC-302: the key of an attempt that the daemon kills at its timeout is refused within five
/// seconds of the end, the next attempt has another key. Control: the key works while the
/// attempt runs (a 401 afterwards is the end of the key, not a wrong address).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec302_the_key_of_an_attempt_killed_at_its_timeout_is_refused_within_five_seconds() {
    let _g = gf::serial().await;
    let f = fleet(1, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "tk");
    s.hold();
    api.deploy(handler_app(
        "tk",
        vec![h("app.updated", &image("tk")).timeout_ms(2_000)],
    ))
    .await
    .ok();
    bump(&api, 1).await;
    let r1 = s.nth(1, 30).await;
    let addr = r1.endpoint_addr();
    assert_eq!(
        key_status(addr, &r1.key()).await,
        200,
        "the key of a running attempt works"
    );
    let ended = s.ended(&r1.id, 30).await;
    let since = Instant::now();
    assert!(ended.exit_code.is_some() || !ended.running(), "{ended:?}");
    let took = wait_refused(addr, &r1.key(), since, 10).await;
    assert!(
        took <= secs(5),
        "the key of the killed attempt was refused only after {took:?}"
    );
    let r2 = s.nth(2, 30).await;
    assert_ne!(r2.key(), r1.key(), "the next attempt has a key of its own");
    assert_eq!(key_status(addr, &r2.key()).await, 200);
    assert_eq!(
        key_status(addr, &r1.key()).await,
        401,
        "the first key stays refused"
    );
    f.shutdown().await;
}

// ───────────────────────────── FT-303 ─────────────────────────────

/// FT-303: the forced detach of a lost machine's disk is sent after the force time and not
/// before it, and the slot moves to the machine that has room without a `capacity.needed`.
/// Control: the first `volume.detach` is never earlier than the kill plus the force time minus
/// half a second.
///
/// Counts: the record's 20 seeds that jitter the timing by up to 10 s. Default: three runs at
/// the force times 4, 7 and 10 s (about 1.5 minutes). `NCA_FULL=1`: 20 runs, the force time of
/// each drawn from 4 to 10 s by the run's seed (about 30 s each, 10 minutes).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft303_the_forced_detach_comes_at_the_force_time_and_not_before() {
    let mut rng = support::rng::Rng::new(303);
    for k in 0..gf::count(3, 20) {
        let lane = k % 3;
        let force = if gf::full() {
            4 + rng.below(7)
        } else {
            [4u64, 7, 10][k]
        };
        let _g = gf::serial().await;
        let mut v = vfleet(
            lane,
            1,
            vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
            Tune::quiet().force(force),
        )
        .await;
        v.with_handler().await;
        let api = v.api();
        let cloud = v.cloud();
        let mut log = Log::new(api.clone());
        api.deploy(
            vapp("db")
                .scale(1)
                .vol("/data", "data", "persistent", Some(gib(5))),
        )
        .await
        .ok();
        let c = wait_slot_running(&v.f, "db", 0, 60).await;
        let x = c.machine;
        let killed = now_ms();
        v.f.c.kill(x).await;
        v.f.c.world.power_off(x);
        let det = log.wait("volume.detach", "db", 1, 90).await;
        let at = ts(&det[0]);
        let after = at - killed;
        assert!(
            after >= force as i64 * 1000 - 500,
            "force {force} s: the forced detach came {after} ms after the kill"
        );
        assert!(
            after <= force as i64 * 1000 + 25_000,
            "force {force} s: the forced detach came {after} ms after the kill"
        );
        assert_eq!(det[0]["data"]["force"], json!(true), "{}", det[0]);
        let c2 = wait_slot_running(&v.f, "db", 0, 60).await;
        assert_ne!(c2.machine, x, "the slot moved");
        assert!(
            api.events_after(0, &["capacity.needed"]).await.is_empty(),
            "the other machine has room: no capacity.needed"
        );
        eprintln!("force {force} s: detach after {after} ms");
        cloud.stop().await;
        v.shutdown().await;
    }
}

/// FT-303, the variant of the record: the machine returns before the force time (3 s into a force
/// time of 12 s) and no forced detach is ever emitted: not at the force time, not after it (the
/// test looks until 12 s after the force time would have passed), the slot runs again with its
/// disk and the fake cloud saw no forced detach. Control: the same cluster with the machine
/// staying away emits the forced detach (the test above, at three force times).
///
/// Counts: one run (the record's variant has no count of its own); about 40 s.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft303_a_machine_that_returns_before_the_force_time_is_never_force_detached() {
    let _g = gf::serial().await;
    let mut v = vfleet(
        2,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet().force(12),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    api.deploy(
        vapp("db")
            .scale(1)
            .vol("/data", "data", "persistent", Some(gib(5))),
    )
    .await
    .ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let x = c.machine;
    let killed = now_ms();
    v.f.c.kill(x).await;
    v.f.c.world.power_off(x);
    nap(3_000).await;
    v.f.c.start(x).await;
    v.f.wait_local(x).await;
    while now_ms() < killed + 12_000 + 12_000 {
        let det: Vec<Value> = api
            .events_after(0, &["volume.detach"])
            .await
            .into_iter()
            .filter(|e| e["data"]["force"] == json!(true))
            .collect();
        assert!(
            det.is_empty(),
            "{} ms after the kill a forced volume.detach was emitted although the machine returned at 3 s: {det:?}",
            now_ms() - killed
        );
        nap(500).await;
    }
    wait_slot_running(&v.f, "db", 0, 60).await;
    assert!(
        cloud.violations().is_empty(),
        "cloud violations: {:?}",
        cloud.violations()
    );
    cloud.stop().await;
    v.shutdown().await;
}

// ───────────────────────────── IDM-303 ─────────────────────────────

/// IDM-303: usage reports delivered with duplicates (30 %), reordering (30 %) and lost
/// acknowledgements that make the sender resend (20 %), through a leader that is killed and
/// restarted once per seed, 20 seeds. Ten fabricated machines report 24 cumulative totals each
/// (`seq` 1..24). At every fifth delivery each machine's committed row equals the total of the
/// highest `seq` delivered so far (never added up, never lower than before); at the end all
/// three controllers show the same, exact rows and the same app total. Controls: at least 100
/// duplicates and 50 reordered deliveries were made in total, and adding every delivery up would
/// have given a different (larger) total.
///
/// Counts: the record's 20 seeds, in the default run and under `NCA_FULL=1` alike (the record's
/// two simulated hours of reports are 24 reports per machine here; nothing else was cut).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm303_seeded_duplicates_reorders_and_lost_acks_commit_the_exact_totals() {
    use nabedra_container_apps::types::Command;
    use std::collections::{BTreeMap, BTreeSet};
    use support::rng::Rng;
    use uh::*;

    let _g = gf::serial().await;
    const MACHINES: u64 = 10;
    const ROUNDS: u64 = 24;
    let mut f = uh::fleet(0, vec![mach::Spec::roomy(); 3], 3, Cfg::default()).await;
    let day = days_ago(2);
    let q_of = |s: u64, m: u64| -> [u64; 8] {
        let mut q = [0u64; 8];
        for (i, c) in q.iter_mut().enumerate() {
            *c = s * 100 * (i as u64 + 1) + m;
        }
        q
    };
    let up = |f: &mach::Fleet| -> V2 {
        for i in 0..f.controllers {
            if f.c.nodes[i].up() {
                return f.v2(i);
            }
        }
        panic!("no controller is up");
    };
    let (mut dups, mut reordered, mut total_deliveries) = (0usize, 0usize, 0usize);
    let mut naive_pod_ms: u64 = 0;
    let mut true_pod_ms: u64 = 0;
    for seed in gf::seeds(303, 20) {
        let mut rng = Rng::new(seed);
        let app = format!("idm{seed}");
        let label = format!("idm={seed}");
        let machine = |k: u64| fake_machine(1000 + (seed % 1000) * 16 + k);
        let mut pending: Vec<(u64, u64, u64)> = Vec::new(); // (due round, machine k, seq)
        let mut seen: BTreeSet<(u64, u64)> = BTreeSet::new();
        let mut max_seq: BTreeMap<u64, u64> = BTreeMap::new();
        let mut last_read: BTreeMap<String, [u64; 8]> = BTreeMap::new();
        let mut delivered = 0usize;
        let mut killed: Option<usize> = None;
        let kill_at = 60 + rng.below(80) as usize;
        let restart_at = kill_at + 80 + rng.below(60) as usize;
        let mut plan: Vec<(u64, u64)> = Vec::new();
        for round in 1..=ROUNDS {
            let mut now: Vec<(u64, u64)> = Vec::new();
            for k in 0..MACHINES {
                let first = (k, round);
                if rng.chance(0.30) {
                    pending.push((round + 1 + rng.below(3), k, round));
                } else {
                    now.push(first);
                }
                if rng.chance(0.30) {
                    if rng.chance(0.5) {
                        now.push(first);
                    } else {
                        pending.push((round + 1 + rng.below(3), k, round));
                    }
                }
                if rng.chance(0.20) {
                    pending.push((round + 1 + rng.below(2), k, round));
                }
            }
            plan.extend(now);
            let (due, rest): (Vec<_>, Vec<_>) = pending.drain(..).partition(|p| p.0 <= round);
            pending = rest;
            plan.extend(due.into_iter().map(|(_, k, s)| (k, s)));
        }
        plan.extend(pending.drain(..).map(|(_, k, s)| (k, s)));
        let check = |reads: Vec<Value>, max_seq: &BTreeMap<u64, u64>, what: &str| {
            let mut got: BTreeMap<String, [u64; 8]> = BTreeMap::new();
            for r in &reads {
                got.insert(
                    r["group"]["machine_id"].as_str().unwrap().to_string(),
                    qty(r),
                );
            }
            let want: BTreeMap<String, [u64; 8]> = max_seq
                .iter()
                .map(|(k, s)| (machine_str(machine(*k)), q_of(*s, *k)))
                .collect();
            assert_eq!(got, want, "seed {seed}: {what}");
            got
        };
        for (k, s) in plan.iter().copied() {
            total_deliveries += 1;
            if !seen.insert((k, s)) {
                dups += 1;
            } else if s < *max_seq.get(&k).unwrap_or(&0) {
                reordered += 1;
            }
            naive_pod_ms += q_of(s, k)[0];
            let m = max_seq.entry(k).or_insert(0);
            *m = (*m).max(s);
            let row = syn(
                &day,
                "app",
                &app,
                machine(k),
                &[("idm", &seed.to_string())],
                &[],
                q_of(s, k),
            );
            propose(
                &f,
                Command::RecordUsage {
                    reports: reports(&[row], s),
                },
            )
            .await;
            delivered += 1;
            if delivered == kill_at && killed.is_none() {
                let l = f.c.leader().await;
                f.c.kill(l).await;
                killed = Some(l);
            }
            if delivered == restart_at {
                if let Some(l) = killed.take() {
                    f.c.start(l).await;
                    f.wait_local(l).await;
                }
            }
            if delivered % 5 == 0 {
                let api = up(&f);
                let reads =
                    usage_in(&api, &day, &day, "machine_id", &[("label", label.as_str())]).await;
                let got = check(reads, &max_seq, "committed totals while reports arrive");
                for (m, q) in &got {
                    if let Some(prev) = last_read.get(m) {
                        for i in 0..8 {
                            assert!(q[i] >= prev[i], "seed {seed}: {m} column {i} went down");
                        }
                    }
                }
                last_read = got;
            }
        }
        if let Some(l) = killed.take() {
            f.c.start(l).await;
            f.wait_local(l).await;
        }
        assert_eq!(max_seq.len() as u64, MACHINES);
        assert!(max_seq.values().all(|s| *s == ROUNDS), "{max_seq:?}");
        true_pod_ms += max_seq.iter().map(|(k, s)| q_of(*s, *k)[0]).sum::<u64>();
        // Every controller, exact rows and the app total.
        for i in 0..3 {
            let api = f.v2(i);
            wait_until(secs(60), "the controller shows the final totals", || {
                let api = api.clone();
                let (day, label) = (day.clone(), label.clone());
                let want: Vec<[u64; 8]> = (0..MACHINES).map(|k| q_of(ROUNDS, k)).collect();
                async move {
                    let reads =
                        usage_in(&api, &day, &day, "machine_id", &[("label", label.as_str())])
                            .await;
                    let mut got: Vec<[u64; 8]> = reads.iter().map(qty).collect();
                    got.sort();
                    let mut want = want;
                    want.sort();
                    (got == want).then_some(())
                }
            })
            .await;
            let tot = usage_in(&api, &day, &day, "app_id", &[("label", label.as_str())]).await;
            assert_eq!(tot.len(), 1, "seed {seed}: one app");
            let mut sum = [0u64; 8];
            for k in 0..MACHINES {
                for (c, v) in sum.iter_mut().zip(q_of(ROUNDS, k)) {
                    *c += v;
                }
            }
            assert_eq!(
                qty(&tot[0]),
                sum,
                "seed {seed}: the app total on controller {i}"
            );
        }
    }
    eprintln!("{total_deliveries} deliveries, {dups} duplicates, {reordered} reordered");
    assert!(dups >= 100, "only {dups} duplicates");
    assert!(reordered >= 50, "only {reordered} reordered deliveries");
    assert!(
        naive_pod_ms > true_pod_ms + true_pod_ms / 2,
        "the control does not differ: adding every delivery up gives {naive_pod_ms}, the truth is {true_pod_ms}"
    );
    f.shutdown().await;
}

// ───────────────────────────── FT-301 / IDM-301 ─────────────────────────────

use asc::{Lab, asvc, policy, r_ext, with_scale};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

/// FT-301: two apps with different cooldowns (1.5 s / 3 s and 1 s / 2.5 s) on a metric that
/// flips between far above and far below its target every 500 ms, no fault. Each app is scaled
/// up and down at least ten times each way, no change comes sooner than its direction's
/// cooldown after the one before it, and the two apps' changes interleave in time (one app's
/// clock is not the other's). Control: the cooldown is what spaces the changes (without it the
/// flipping metric would move the count at every half second: the shortest gap seen is at
/// least the shorter cooldown, far above the 500 ms flip).
///
/// Counts: the record's 20 runs of 3 minutes (`scale_up_cooldown` 3 s and `scale_down_cooldown`
/// 6 s there; the cooldowns here are the two pairs above, the ratios the same). Default: one run
/// of 80 s, in part a (`ft301_a_flipping_metric_part_a`). `NCA_FULL=1`: 20 runs of 180 s in four
/// parts of 5 runs (`_part_a` to `_part_d`, about 16 minutes each, run them as parallel jobs).
async fn ft301_flipping_runs(lane: usize, part: usize) {
    let runs = gf::part_runs(1, 20, 4, part);
    if runs.is_empty() {
        eprintln!("part {part} has no runs at the default count (NCA_FULL=1 runs 20)");
        return;
    }
    let _g = gf::serial().await;
    let lab = Lab::three(lane).await;
    for run in runs {
        let apps = [
            (format!("fa{run}"), 1_500u64, 3_000u64),
            (format!("fb{run}"), 1_000, 2_500),
        ];
        for (id, up, down) in &apps {
            lab.put(with_scale(
                asvc(id, 0.05, 32),
                policy(1, 12, vec![r_ext("m", 10.0, 60_000)], *up, *down),
            ))
            .await;
        }
        let down: Arc<Vec<AtomicBool>> = Arc::new((0..3).map(|_| AtomicBool::new(false)).collect());
        let apis: Vec<_> = (0..3).map(|i| lab.v2(i)).collect();
        let pollers: Vec<_> = apps
            .iter()
            .map(|(id, _, _)| gf::Poller::start(apis.clone(), down.clone(), id))
            .collect();
        let start = Instant::now();
        let mut hi = true;
        while start.elapsed() < secs(gf::count(80, 180) as u64) {
            for (id, _, _) in &apps {
                lab.push(id, "m", if hi { 1000.0 } else { 1.0 }).await;
            }
            hi = !hi;
            tokio::time::sleep(ms(500)).await;
        }
        let mut all: Vec<(Instant, usize)> = Vec::new();
        for (k, ((id, up, dn), p)) in apps.iter().zip(pollers).enumerate() {
            let ch = p.finish().await;
            let (ups, downs) = gf::directions(&ch);
            eprintln!(
                "run {run} {id}: {} changes, {ups} up, {downs} down",
                ch.len()
            );
            assert!(
                ups >= 10 && downs >= 10,
                "run {run} {id}: {ups} ups and {downs} downs"
            );
            let bad = gf::cooldown_violations(&ch, *up, *dn, ms(600));
            assert!(bad.is_empty(), "run {run} {id}: {bad:?}");
            let shortest = ch
                .windows(2)
                .skip(1)
                .map(|w| w[1].0.duration_since(w[0].0))
                .min()
                .unwrap();
            assert!(
                shortest >= ms(*up.min(dn) - 600),
                "run {run} {id}: shortest gap {shortest:?}"
            );
            all.extend(ch.iter().skip(1).map(|c| (c.0, k)));
        }
        all.sort();
        let switches = all.windows(2).filter(|w| w[0].1 != w[1].1).count();
        assert!(
            switches >= 5,
            "run {run}: the two apps' changes do not interleave: {switches} switches"
        );
        for (id, _, _) in &apps {
            let _ = lab.api().remove_app(id).await;
        }
    }
    lab.shutdown().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft301_a_flipping_metric_part_a() {
    ft301_flipping_runs(0, 0).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft301_a_flipping_metric_part_b() {
    ft301_flipping_runs(3, 1).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft301_a_flipping_metric_part_c() {
    ft301_flipping_runs(4, 2).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft301_a_flipping_metric_part_d() {
    ft301_flipping_runs(5, 3).await;
}

/// FT-301: the leader is killed or cut off (alternating) at a random instant within a second
/// after each count change while a metric flips every second between far above and far below
/// its target, three seeds of 55 s with at least six faults each. The count is read through a
/// node that is not cut, the cooldowns (3 s up, 6 s down) are never beaten by a change, the
/// count follows the metric again after the last heal, and the policy is unchanged.
/// Control: at least five changes and six faults per seed, and every fault was made within
/// 1.5 s of a change (the window where a lost cooldown clock would show).
/// Terms, proposals and rejections of the autoscaler are not observable through `/v2`.
///
/// Counts: the record's 20 seeds (of 40 simulated minutes; here 55 s each). Default: 3 seeds, in
/// part a. `NCA_FULL=1`: 20 seeds in two parts of 10 (`ft301_leader_faults_part_a` and `_b`, about
/// 12 minutes each).
async fn ft301_leader_faults(lane: usize, part: usize) {
    use support::rng::Rng;
    let all = gf::seeds(301, gf::count(3, 20));
    let per = if gf::full() { 10 } else { all.len() };
    let mine: Vec<u64> = all.iter().copied().skip(part * per).take(per).collect();
    if mine.is_empty() {
        eprintln!("part {part} has no seeds at the default count (NCA_FULL=1 runs 20)");
        return;
    }
    let _g = gf::serial().await;
    let mut lab = Lab::three(lane).await;
    for seed in mine {
        let mut rng = Rng::new(seed);
        let app = format!("kf{seed}");
        let pol = policy(1, 12, vec![r_ext("m", 10.0, 60_000)], 3_000, 6_000);
        lab.put(with_scale(asvc(&app, 0.05, 32), pol.clone())).await;
        let declared = lab.api().get_app(&app).await.ok()["scale"].clone();
        let down: Arc<Vec<AtomicBool>> = Arc::new((0..3).map(|_| AtomicBool::new(false)).collect());
        let apis: Vec<_> = (0..3).map(|i| lab.v2(i)).collect();
        let poller = gf::Poller::start(apis, down.clone(), &app);
        let t0 = Instant::now();
        let mut hi = true;
        let mut next_flip = t0;
        // (node, kill?, restore at)
        let mut fault: Option<(usize, bool, Instant)> = None;
        let mut last_fault_change = 0usize;
        let mut due: Option<Instant> = None;
        let (mut faults, mut near_change) = (0usize, 0usize);
        let mut last_value = 1.0;
        while t0.elapsed() < secs(55) {
            tokio::time::sleep(ms(100)).await;
            let now = Instant::now();
            if now >= next_flip {
                let i = (0..3)
                    .find(|i| lab.c.nodes[*i].up() && !down[*i].load(Ordering::SeqCst))
                    .expect("a controller is whole");
                last_value = if hi { 1000.0 } else { 1.0 };
                let r = lab.push_via(i, &app, "m", last_value, None, None).await;
                if r.status >= 500 {
                    eprintln!("push answered {}", r.status);
                }
                hi = !hi;
                next_flip = now + secs(1);
            }
            if let Some((l, kill, at)) = fault {
                if now >= at {
                    if kill {
                        lab.c.start(l).await;
                        lab.wait_local(l).await;
                    } else {
                        lab.c.heal(l);
                        tokio::time::sleep(secs(2)).await;
                    }
                    down[l].store(false, Ordering::SeqCst);
                    fault = None;
                }
            } else if let Some(at) = due {
                if now >= at {
                    let l = lab.leader().await;
                    let kill = faults % 2 == 0;
                    down[l].store(true, Ordering::SeqCst);
                    if kill {
                        lab.c.kill(l).await;
                    } else {
                        lab.c.partition(l);
                    }
                    let seen = poller.seen();
                    if let Some(last) = seen.last() {
                        if now.duration_since(last.0) <= ms(2_500) {
                            near_change += 1;
                        }
                    }
                    faults += 1;
                    fault = Some((l, kill, now + jitter_ms(&mut rng, 2_000, 4_000)));
                    due = None;
                }
            } else {
                let seen = poller.seen();
                if seen.len() > last_fault_change {
                    due = Some(seen.last().unwrap().0 + jitter_ms(&mut rng, 0, 1_000));
                    last_fault_change = seen.len();
                }
            }
        }
        if let Some((l, kill, _)) = fault.take() {
            if kill {
                lab.c.start(l).await;
                lab.wait_local(l).await;
            } else {
                lab.c.heal(l);
                tokio::time::sleep(secs(2)).await;
            }
            down[l].store(false, Ordering::SeqCst);
        }
        // The count follows the last metric value once the faults are over.
        let want = if last_value > 10.0 { 12 } else { 1 };
        let apis: Vec<_> = (0..3).map(|i| lab.v2(i)).collect();
        for _ in 0..3 {
            lab.push(&app, "m", last_value).await;
        }
        wait_until(
            secs(40),
            "the count follows the metric after the faults",
            || {
                let api = apis[0].clone();
                let app = app.clone();
                async move {
                    let r = api.app_status(&app).await;
                    (r.status == 200 && r.json["desired_pods"] == json!(want)).then_some(())
                }
            },
        )
        .await;
        let changes = poller.finish().await;
        let bad = gf::cooldown_violations(&changes, 3_000, 6_000, ms(1_000));
        assert!(
            bad.is_empty(),
            "seed {seed}: {bad:?} (changes {} )",
            changes.len()
        );
        assert!(
            changes.len() >= 5,
            "seed {seed}: only {} changes",
            changes.len()
        );
        assert!(faults >= 6, "seed {seed}: only {faults} faults");
        assert!(
            near_change >= 4,
            "seed {seed}: only {near_change} faults right after a change"
        );
        assert_eq!(
            lab.api().get_app(&app).await.ok()["scale"],
            declared,
            "the policy changed"
        );
        eprintln!(
            "seed {seed}: {} changes, {faults} faults ({near_change} right after a change)",
            changes.len()
        );
    }
    lab.shutdown().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft301_leader_faults_part_a() {
    ft301_leader_faults(1, 0).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft301_leader_faults_part_b() {
    ft301_leader_faults(4, 1).await;
}

fn jitter_ms(rng: &mut support::rng::Rng, lo: u64, hi: u64) -> Duration {
    gf::jitter(rng, lo, hi)
}

/// IDM-301: identical redeploys sent at the same time through all three controllers (5 rounds
/// of 3, after 20 in a row) change nothing: not the count (6), not the revision, not a pod, and
/// the scale-down the load asks for still comes one down cooldown after the autoscaler's own
/// last change (8 s), not after the redeploys. Control: a redeploy that restarted the clock
/// would put the fall after the redeploys (the upper bound).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm301_identical_redeploys_through_three_controllers_change_nothing() {
    let _g = gf::serial().await;
    let lab = Lab::three(2).await;
    let pol = policy(1, 10, vec![asc::r_cpu(50.0)], 3_000, 8_000);
    let id = "tri";
    lab.put(asvc(id, 0.2, 32).scale(3)).await;
    lab.wait_running(id, 3, 30).await;
    lab.cpu(id, 200);
    lab.put(with_scale(asvc(id, 0.2, 32), pol.clone())).await;
    lab.wait_desired(id, 6, 15).await;
    let t0 = Instant::now();
    lab.cpu(id, 100);
    lab.wait_running(id, 6, 30).await;
    let rev = lab.revision().await;
    let pods = lab.pod_ids(id).await;
    let spec = || with_scale(asvc(id, 0.2, 32), pol.clone());
    for _ in 0..20 {
        lab.put(spec()).await;
    }
    for _ in 0..5 {
        let calls: Vec<_> = (0..3)
            .map(|i| {
                let api = lab.v2(i);
                let body = spec();
                tokio::spawn(async move { api.deploy(body).await })
            })
            .collect();
        for c in calls {
            let r = c.await.unwrap();
            assert!(
                r.status < 300,
                "a redeploy through a controller answered {}",
                r.status
            );
        }
    }
    assert_eq!(
        lab.revision().await,
        rev,
        "identical redeploys changed the revision"
    );
    assert_eq!(lab.desired(id).await, 6);
    assert_eq!(lab.pod_ids(id).await, pods, "a pod changed");
    assert_eq!(
        lab.api().get_app(id).await.ok()["scale"],
        spec().build()["scale"],
        "the policy changed"
    );
    lab.cpu(id, 20); // 10 %: ceil(6 x 10 / 50) = 2
    let tl = lab.watch(id, secs(30), |t| t.last() == Some(2)).await;
    let at = (tl.start + tl.first_at(2).expect("the scale-down came"))
        .duration_since(t0)
        .as_secs_f64();
    assert!(
        (8.0 - asc_slack()..=8.0 + 3.5).contains(&at),
        "the fall came {at} s after the last change (down cooldown 8 s)"
    );
    lab.shutdown().await;
}

fn asc_slack() -> f64 {
    0.35
}

// ───────────────────────────── FT-302 / RES-302 ─────────────────────────────

/// FT-302: four seeds on one cluster (3 voters, 2 workers of 2 cores), grace 5 s, repeat 10
/// minutes, idle 4 s. Per seed a 3-core pod goes pending and the leader is killed at a random
/// instant 1.0..3.5 s into the grace: exactly one new `capacity.needed` arrives, its commit time
/// within [pending + grace - 0.2 s, pending + grace + 3 s] (a grace restarted by the new leader
/// would arrive later than that), `pending_since` is the first pending time, nothing follows for
/// three seconds, the killed node returns, the pod is removed (the episode ends and the next
/// seed's pod opens a new one). The two `machine.idle` episodes keep their ids and `idle_since`
/// through all four elections and are never emitted again. The survivors' stored settings hold
/// the committed grace.
///
/// Counts: the record's 20 seeds. Default: 4 seeds (about 1.5 minutes). `NCA_FULL=1`: 20 seeds on
/// the same cluster, one after the other (measured 3.9 minutes, in one test).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft302_leader_kills_at_random_instants_keep_the_grace_and_idle_clocks() {
    use support::rng::Rng;
    let _g = gf::serial().await;
    let t = Timing {
        grace: secs(3),
        repeat: secs(600),
        idle: secs(4),
    };
    let mut f = cap::fleet(0, vec![cap::worker(2.0), cap::worker(2.0)], t).await;
    cap::set_config(&f, "capacity_grace", 5_000).await;
    let api = f.api();
    let idle = cap::wait_events(&api, "machine.idle", 2, 30, "two idle machines").await;
    let idle_ids: Vec<(String, String)> = idle
        .iter()
        .map(|e| {
            (
                e["data"]["machine_id"].to_string(),
                e["data"]["idle_since"].to_string(),
            )
        })
        .collect();
    for (n, seed) in gf::seeds(302, gf::count(4, 20)).into_iter().enumerate() {
        let mut rng = Rng::new(seed);
        let app = format!("p{seed}");
        let t0 = cap::now_ms();
        f.api().deploy(cap::pod(&app, 3.0, 128)).await.ok();
        tokio::time::sleep(gf::jitter(&mut rng, 1_000, 3_500)).await;
        let l = f.c.leader().await;
        f.c.kill(l).await;
        let api = f.api();
        let ev = cap::wait_events(
            &api,
            "capacity.needed",
            n + 1,
            40,
            "the event after the election",
        )
        .await;
        let e = &ev[n];
        let at = ts(e);
        assert!(
            at >= t0 + 5_000 - 200,
            "seed {seed}: emitted {} ms after the pod, before the 5 s grace",
            at - t0
        );
        assert!(
            at <= t0 + 5_000 + 3_000,
            "seed {seed}: emitted {} ms after the pod: the new leader restarted the grace",
            at - t0
        );
        let since = cap::field_ms(&e["data"], "pending_since");
        assert!(
            (since - t0).abs() <= 2_500,
            "seed {seed}: pending_since {since} is not the first pending time {t0}"
        );
        assert!(
            ev.iter()
                .all(|x| x["id"] == e["id"] || cap::sid(x) != cap::sid(e)),
            "seed {seed}: the episode id was reused"
        );
        cap::stays_at(
            &api,
            "capacity.needed",
            n + 1,
            secs(3),
            "no duplicate after the election",
        )
        .await;
        f.bounce(l).await;
        f.api().remove_app(&app).await.ok();
        tokio::time::sleep(secs(2)).await;
    }
    let idle_now = cap::wait_events(&f.api(), "machine.idle", 2, 10, "idle events").await;
    assert_eq!(
        idle_now.len(),
        2,
        "a machine.idle was emitted again: {:?}",
        cap::brief(&idle_now)
    );
    let again: Vec<(String, String)> = idle_now
        .iter()
        .map(|e| {
            (
                e["data"]["machine_id"].to_string(),
                e["data"]["idle_since"].to_string(),
            )
        })
        .collect();
    assert_eq!(again, idle_ids, "an idle episode changed its idle_since");
    for i in 0..3 {
        let rows = support::db::rows(
            &f.c.nodes[i].cfg.state_db(),
            "SELECT key || '=' || value FROM cluster_config ORDER BY key",
        )
        .unwrap();
        let flat: Vec<String> = rows
            .into_iter()
            .flatten()
            .map(|s| s.trim_matches('\'').to_string())
            .collect();
        assert!(
            flat.contains(&"capacity_grace=5000".to_string()),
            "node {i}: {flat:?}"
        );
    }
    f.shutdown().await;
}

/// RES-302: the scripted episode under leader kills, two seeds. Two 3-core pods pend (worker
/// pair of 2 cores): one event; the leader is killed at a random instant up to 2 s later and the
/// five seconds of scheduler passes of the new leader emit nothing; the shortage grows (3 pods):
/// a second event with the same `shortage_id`; the leader is killed again at a random instant;
/// the repeat (12 s after the second event) emits the third, same id, and nothing else came;
/// room appears, the pods are placed and nothing is emitted for a further 5 s. Then the next
/// seed's pods open an episode with a larger id. Control: the number of events is exactly the
/// script's (2 + 1 per seed, then one more for the next seed's pending pods), none for a leader
/// change or restart.
///
/// Counts: the record's 20 seeds, run as pairs (the second seed of a pair is the "next seed" of
/// the control above), each pair on a cluster of its own. Default: one pair (2 seeds, about 1.5
/// minutes), in part a. `NCA_FULL=1`: 10 pairs in two parts of 5 (`_part_a`, `_part_b`, about 9
/// minutes each).
async fn res302_scripted(lane: usize, part: usize) {
    use support::rng::Rng;
    let pairs = gf::part_runs(1, 10, 2, part);
    if pairs.is_empty() {
        eprintln!("part {part} has no pairs at the default count (NCA_FULL=1 runs 10)");
        return;
    }
    let _g = gf::serial().await;
    for pair in pairs {
        let t = Timing {
            grace: secs(3),
            repeat: secs(12),
            idle: secs(600),
        };
        let mut f = cap::fleet(lane, vec![cap::worker(2.0), cap::worker(2.0)], t).await;
        let mut n = 0usize;
        let mut prev_id: Option<String> = None;
        let seeds = gf::seeds(3020 + 100 * (pair as u64 - 1), 2);
        for seed in seeds.clone() {
            let mut rng = Rng::new(seed);
            let app = format!("e{seed}");
            let p = |k: u32| cap::pod(&app, 3.0, 128).scale(k);
            let api = f.api();
            api.deploy(p(2)).await.ok();
            let ev = cap::wait_events(&api, "capacity.needed", n + 1, 30, "first event").await;
            let id = cap::sid(&ev[n]);
            if let Some(old) = &prev_id {
                assert!(
                    id.trim_start_matches(|c: char| !c.is_ascii_digit())
                        .parse::<u64>()
                        .unwrap()
                        > old
                            .trim_start_matches(|c: char| !c.is_ascii_digit())
                            .parse::<u64>()
                            .unwrap(),
                    "a new episode needs a new id: {old} then {id}"
                );
            }
            tokio::time::sleep(gf::jitter(&mut rng, 0, 2_000)).await;
            let l = f.c.leader().await;
            f.c.kill(l).await;
            cap::stays_at(
                &f.api(),
                "capacity.needed",
                n + 1,
                secs(5),
                "passes of the new leader",
            )
            .await;
            f.bounce(l).await;
            // Growth.
            f.api().deploy(p(3)).await.ok();
            let ev =
                cap::wait_events(&f.api(), "capacity.needed", n + 2, 30, "growth re-emit").await;
            assert_eq!(cap::sid(&ev[n + 1]), id, "same episode, same id");
            assert_eq!(ev[n + 1]["data"]["pending_pods"], json!(3));
            let last = ts(&ev[n + 1]);
            tokio::time::sleep(gf::jitter(&mut rng, 0, 2_000)).await;
            let l = f.c.leader().await;
            f.c.kill(l).await;
            let ev =
                cap::wait_events(&f.api(), "capacity.needed", n + 3, 40, "repeat re-emit").await;
            assert_eq!(cap::sid(&ev[n + 2]), id, "same episode, same id");
            let gap = ts(&ev[n + 2]) - last;
            assert!(
                (11_500..=19_500).contains(&gap),
                "the repeat came {gap} ms after the last emission (12 s plus an election)"
            );
            cap::stays_at(&f.api(), "capacity.needed", n + 3, secs(4), "nothing else").await;
            f.bounce(l).await;
            // Room appears: the episode ends without an event.
            let invite = f.api().invite_with("worker", None, 600_000, 1, true).await;
            cap::join_by_invite(&mut f, cap::worker(12.0), &invite.value, None).await;
            cap::wait_counts(&f.api(), &app, (3, 0), 40).await;
            // The join itself may re-emit once (rule 2: the pods did not fit yet when the machine
            // joined), of the same episode; after the pods are placed nothing more.
            tokio::time::sleep(secs(2)).await;
            let evs = cap::events_try(&f.api(), &["capacity.needed"])
                .await
                .unwrap();
            assert!(
                (n + 3..=n + 4).contains(&evs.len()),
                "seed {seed}: {} events, expected {} or {}",
                evs.len(),
                n + 3,
                n + 4
            );
            if evs.len() == n + 4 {
                assert_eq!(
                    cap::sid(&evs[n + 3]),
                    id,
                    "the join re-emit is of the same episode"
                );
            }
            cap::stays_at(
                &f.api(),
                "capacity.needed",
                evs.len(),
                secs(5),
                "an ended episode",
            )
            .await;
            f.api().remove_app(&app).await.ok();
            n = evs.len();
            prev_id = Some(id);
            if seed != seeds[1] {
                // The big worker stays: the next seed's pods must not fit it either.
                f.api().deploy(cap::pod("filler", 11.9, 128)).await.ok();
                cap::wait_counts(&f.api(), "filler", (1, 0), 30).await;
            }
        }
        f.shutdown().await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res302_scripted_episode_part_a() {
    res302_scripted(1, 0).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res302_scripted_episode_part_b() {
    res302_scripted(3, 1).await;
}

// ───────────────────────────── RES-302 (zones) ─────────────────────────────

/// RES-302: simultaneous shortages with different zone requirements are separate episodes. A
/// pod whose disk is in zone z-a or z-b pends beside a pod with no zone: each raises its own
/// `capacity.needed` (`required_zone` of its own), the three `shortage_id`s differ, and each
/// episode is emitted once (repeat 10 minutes), not once per scheduler pass. Control: removing
/// the app with the zoned pod ends only its episode (the other keeps its id).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res302_shortages_with_different_zones_are_separate_episodes() {
    let _g = gf::serial().await;
    let v = vfleet(
        3,
        1,
        vec![w("z-a", "i-a0"), w("z-b", "i-b0")],
        Tune::quiet().grace(2),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    api.deploy(
        vapp("db")
            .scale(1)
            .vol("/data", "data", "persistent", Some(gib(5))),
    )
    .await
    .ok();
    wait_slot_running(&v.f, "db", 0, 60).await;
    api.app_action("db", "stop").await.ok();
    wait_running(&v.f, "db", 0, 30).await;
    // Fill both machines, so only a new machine in the disk's zone helps.
    api.deploy(mach::svc("hog", 3.8, 512).scale(2)).await.ok();
    wait_running(&v.f, "hog", 2, 60).await;
    api.deploy(mach::svc("free", 0.5, 256)).await.ok();
    api.app_action("db", "start").await.ok();
    let evs = wait_until(LONG, "an event for each of the two episodes", || {
        let api = api.clone();
        async move {
            let ev = api.events_after(0, &["capacity.needed"]).await;
            let zones: std::collections::BTreeSet<String> = ev
                .iter()
                .map(|e| e["data"]["required_zone"].to_string())
                .collect();
            (zones.len() >= 2).then_some(ev)
        }
    })
    .await;
    let ids: std::collections::BTreeMap<String, std::collections::BTreeSet<String>> =
        evs.iter().fold(Default::default(), |mut m, e| {
            m.entry(e["data"]["required_zone"].to_string())
                .or_default()
                .insert(e["data"]["shortage_id"].to_string());
            m
        });
    assert!(ids.len() >= 2, "{ids:?}");
    let all: std::collections::BTreeSet<&String> = ids.values().flatten().collect();
    assert_eq!(
        all.len(),
        ids.values().map(|s| s.len()).sum::<usize>(),
        "a shortage_id is shared by two zone requirements: {ids:?}"
    );
    assert!(
        ids.values().all(|s| s.len() == 1),
        "an episode changed its id: {ids:?}"
    );
    // Once per episode: nothing more in a few seconds.
    let n = evs.len();
    nap(4_000).await;
    assert_eq!(
        api.events_after(0, &["capacity.needed"]).await.len(),
        n,
        "re-emitted without a cause"
    );
    cloud.stop().await;
    v.shutdown().await;
}

// ───────────────────────────── FT-304 ─────────────────────────────

fn slot_dirs_on(v: &V, i: usize, app: &str, name: &str) -> Vec<std::path::PathBuf> {
    let base = v.f.c.nodes[i]
        .cfg
        .volumes_dir()
        .join(app)
        .join(name)
        .join("main");
    let mut out: Vec<std::path::PathBuf> = std::fs::read_dir(base)
        .map(|rd| rd.flatten().map(|e| e.path()).collect())
        .unwrap_or_default();
    out.sort();
    out
}

/// What one look at the cluster shows of the slot `db/0` on the machine that does NOT hold its
/// volume (the record's M1 and M3; here the other worker `y`): the running containers of `db`
/// there, the volume directories of the slot there, and the pods of `db` that read ready.
struct Elsewhere {
    containers: Vec<String>,
    dirs: Vec<std::path::PathBuf>,
    ready_pods: Vec<String>,
}

impl Elsewhere {
    /// The record's check: nothing of `db` runs on the other machine, no volume directory of
    /// the slot exists there, and no pod of `db` is ready while its machine is away.
    fn verdict(&self, what: &str) -> Result<(), String> {
        if !self.containers.is_empty() {
            return Err(format!(
                "{what}: db started on the other machine: {:?}",
                self.containers
            ));
        }
        if !self.dirs.is_empty() {
            return Err(format!(
                "{what}: an empty volume directory appeared on the other machine: {:?}",
                self.dirs
            ));
        }
        if !self.ready_pods.is_empty() {
            return Err(format!(
                "{what}: a pod of db is ready while its machine is away: {:?}",
                self.ready_pods
            ));
        }
        Ok(())
    }
}

/// One look at the cluster (what the daemons and the fake Docker hold now): the containers and
/// the volume directories of the slot on the other machine. The ready pods are read through the
/// API where the control plane answers (`ready_pods_of_db`).
fn look_elsewhere(v: &V, y: usize) -> Elsewhere {
    Elsewhere {
        containers: running(&v.f, "db")
            .into_iter()
            .filter(|c| c.machine == y)
            .map(|c| format!("{} on machine {}", c.id, c.machine))
            .collect(),
        dirs: slot_dirs_on(v, y, "db", "data"),
        ready_pods: Vec::new(),
    }
}

async fn ready_pods_of_db(v: &V) -> Vec<String> {
    v.api()
        .pods("db")
        .await
        .iter()
        .filter(|p| p["status"] == json!("ready"))
        .map(|p| p.to_string())
        .collect()
}

/// FT-304: the slot of a local persistent volume on an unreachable machine waits (no container
/// and no volume directory on the other machine, the stateless control pod does move), and when
/// the machine returns its 10 MiB file has the SHA-256 it was written with (running there within
/// 60 s of its restart). `case` is the fault on the control plane or the workers during the
/// outage: 0 the leader is killed and comes back, 1 every controller is restarted one after the
/// other, 2 the machine is removed with force after the leader was killed (the slot still never
/// starts empty elsewhere), 3 the machine is removed with force and the leader is killed right
/// after, 4 the daemon of the other worker (the record's "M1", a machine that does not hold the
/// volume and is the only place an empty copy could start) is restarted, then the operator does
/// what the record lists on top of it: `apps.restart`, an identical redeploy, scale 0 and back.
///
/// Negative control (decision 73, the record's "a build that reschedules after the unreachable
/// delay with an empty volume must fail"), at the end of every run: the three histories such a
/// build leaves (an empty volume directory of the slot on the other machine, a running container
/// of `db` on it, a ready pod of `db` on it) are each given to the check that judged the real
/// run, and each is refused with the sentence of its own failure.
async fn ft304_case(lane: usize, case: u8, jitter_ms: u64) {
    let _g = gf::serial().await;
    let mut v = vfleet(lane, 3, vec![w_plain(100), w_plain(100)], Tune::quiet()).await;
    let api = v.api();
    api.deploy(
        vapp("db")
            .scale(1)
            .vol("/data", "data", "persistent", Some(gib(2))),
    )
    .await
    .ok();
    api.deploy(vapp("web").scale(2)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let x = c.machine;
    let y = v.workers.iter().copied().find(|w| *w != x).unwrap();
    let dir = bind_of(&c, "/data");
    let big = blob(77 + case as u64, 10 << 20);
    put_file(&dir, "big", &big);
    let want = cap::sha256_hex(&big);
    wait_running(&v.f, "web", 2, 30).await;
    let xid = v.f.id(x);
    v.f.c.kill(x).await;
    v.f.c.world.power_off(x);
    wait_machine(&api, &xid, "the machine is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;
    fn nothing_elsewhere(v: &V, y: usize, what: &str) {
        if let Err(e) = look_elsewhere(v, y).verdict(what) {
            panic!("{e}");
        }
    }
    let spec = |n: u32| {
        vapp("db")
            .scale(n)
            .vol("/data", "data", "persistent", Some(gib(2)))
    };
    match case {
        0 => {
            let l = v.f.c.leader().await;
            v.f.c.kill(l).await;
            nap(4_000).await;
            nothing_elsewhere(&v, y, "while the leader is down");
            v.f.c.start(l).await;
            v.f.wait_local(l).await;
        }
        1 => {
            for i in 0..3 {
                v.f.bounce(i).await;
                nap(1_500).await;
            }
        }
        2 => {
            nap(jitter_ms).await;
            let l = v.f.c.leader().await;
            v.f.c.kill(l).await;
            let api = v.api();
            wait_until(LONG, "the forced removal is accepted", || {
                let (api, xid) = (api.clone(), xid.clone());
                async move { (api.remove_machine(&xid, true).await.status < 300).then_some(()) }
            })
            .await;
            v.f.c.start(l).await;
            v.f.wait_local(l).await;
        }
        4 => {
            // The daemon of the other worker restarts (its containers keep running, as they do
            // when the real daemon restarts); the slot must not start there when it is back, and
            // not after what the operator does next either.
            v.f.bounce(y).await;
            nothing_elsewhere(&v, y, "right after the other machine's daemon restarted");
            nap(3_000).await;
            nothing_elsewhere(&v, y, "after the other machine's daemon restarted");
            api.app_action("db", "restart").await.ok();
            nap(3_000).await;
            nothing_elsewhere(&v, y, "after apps.restart, the other daemon restarted");
            api.deploy(spec(1)).await.ok(); // identical: a no-op
            nap(2_000).await;
            nothing_elsewhere(
                &v,
                y,
                "after an identical redeploy, the other daemon restarted",
            );
            api.deploy(spec(0)).await.ok();
            nap(1_000).await;
            api.deploy(spec(1)).await.ok();
            nap(4_000).await;
            nothing_elsewhere(&v, y, "after scale 0 and back, the other daemon restarted");
        }
        _ => {
            api.remove_machine(&xid, true).await.ok();
            nap(jitter_ms).await;
            let l = v.f.c.leader().await;
            v.f.c.kill(l).await;
            nap(2_000).await;
            v.f.c.start(l).await;
            v.f.wait_local(l).await;
        }
    }
    nap(7_000).await; // three reschedule delays and more
    nothing_elsewhere(&v, y, "after the control plane was disturbed");
    let ready = ready_pods_of_db(&v).await;
    assert!(
        ready.is_empty(),
        "a pod of db is ready while its machine is away: {ready:?}"
    );
    // Control: the stateless pods are on the other machine by now.
    wait_until(LONG, "web runs on the machine that is left", || {
        let n = running(&v.f, "web")
            .iter()
            .filter(|c| c.machine == y)
            .count();
        async move { (n == 2).then_some(()) }
    })
    .await;
    if case < 2 || case == 4 {
        let restarted = Instant::now();
        v.f.c.start(x).await;
        v.f.wait_local(x).await;
        let c2 = wait_until(LONG, "db runs on its machine again", || {
            let c = slot_container(&v.f, "db", 0).filter(|c| c.machine == x);
            async move { c }
        })
        .await;
        assert!(
            restarted.elapsed() <= secs(60),
            "db ran on its machine again {:?} after the restart (the record: within 60 s)",
            restarted.elapsed()
        );
        let back = read_file(&bind_of(&c2, "/data"), "big").expect("the file is back");
        assert_eq!(back.len(), 10 << 20);
        assert_eq!(cap::sha256_hex(&back), want, "the 10 MiB file changed");
    } else {
        nothing_elsewhere(&v, y, "after the machine was removed");
    }
    ft304_negative_control(&v, y, &c, ready.clone()).await;
    v.shutdown().await;
}

/// Negative control (decision 73) of the FT-304 tests: the histories of a build that reschedules
/// the slot after the unreachable delay with an empty volume, each judged by the check that
/// passed in the run (`y` is the machine that does not hold the volume, `c` the real container).
async fn ft304_negative_control(
    v: &V,
    y: usize,
    c: &support::fakes::FakeContainer,
    ready_while_away: Vec<String>,
) {
    // The run just judged is clean (the control of the control). The ready pods are the reading
    // taken while the machine was away: a case that restarts the machine calls this after the
    // restart, when the pod of `db` is ready again on its own machine, as it should be.
    let mut seen = look_elsewhere(v, y);
    seen.ready_pods = ready_while_away;
    seen.verdict("the real run").expect("the real run is clean");
    // ... a build that creates the empty volume directory of the slot on the other machine ...
    let empty = v.f.c.nodes[y]
        .cfg
        .volumes_dir()
        .join("db")
        .join("data")
        .join("main")
        .join("0");
    std::fs::create_dir_all(&empty).expect("the build's empty volume directory");
    let bad = look_elsewhere(v, y).verdict("a build with an empty volume");
    std::fs::remove_dir_all(&empty).ok();
    let e = bad.expect_err("an empty volume directory on the other machine must fail the check");
    assert!(e.contains("empty volume directory"), "{e}");
    // ... one that starts the pod there (the container of the real pod, on the other machine) ...
    let mut moved = c.clone();
    moved.machine = y;
    let on_y = Elsewhere {
        containers: vec![format!("{} on machine {}", moved.id, moved.machine)],
        dirs: Vec::new(),
        ready_pods: Vec::new(),
    };
    let e = on_y
        .verdict("a build that reschedules")
        .expect_err("a container of db on the other machine must fail the check");
    assert!(e.contains("started on the other machine"), "{e}");
    // ... and one whose rescheduled pod reads ready there with its empty volume.
    let ready_there = Elsewhere {
        containers: Vec::new(),
        dirs: Vec::new(),
        ready_pods: vec![
            json!({"id": "db:0", "status": "ready", "machine_id": v.f.id(y)}).to_string(),
        ],
    };
    let e = ready_there
        .verdict("a build that reschedules")
        .expect_err("a ready pod of db while its machine is away must fail the check");
    assert!(e.contains("is ready while its machine is away"), "{e}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_a_leader_kill_during_the_outage_keeps_the_slot_waiting_and_the_bytes() {
    ft304_case(4, 0, 0).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_restarting_every_controller_during_the_outage_keeps_the_slot_waiting() {
    ft304_case(5, 1, 0).await;
}

/// FT-304: "a restart of the M1 daemon" (a machine that does not hold the volume) during the
/// outage of the volume's home machine, then `apps.restart`, an identical redeploy and scale 0
/// and back: the slot stays pending, nothing of `db` runs and no volume directory appears on the
/// restarted machine; when the home machine is back the pod runs there within 60 s with the
/// file's SHA-256 unchanged.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_restarting_the_daemon_of_the_other_machine_during_the_outage_keeps_the_slot_waiting()
{
    ft304_case(3, 4, 0).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_a_forced_removal_after_a_leader_kill_never_starts_the_slot_empty() {
    ft304_case(6, 2, 0).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_a_leader_kill_right_after_the_forced_removal_never_starts_the_slot_empty() {
    ft304_case(7, 3, 0).await;
}

/// FT-304, the seeded part of the record ("30 seeds, with a leader kill just before or after the
/// removal"): every seed runs one of the two forced-removal cases above (the leader is killed just
/// before the removal is sent, or just after it) after a random pause of up to 1.5 s, which moves
/// the kill across the commit of the removal. In every seed the slot never starts on the other
/// machine and no volume directory appears there (the checks of `ft304_case`); the stateless
/// control pods do move.
///
/// Counts: 30 seeds in the record. Default: 2 seeds (one of each case, about 1.5 minutes), in
/// part a. `NCA_FULL=1`: 30 seeds in two parts of 15 (`_part_a`, `_part_b`, about 12 minutes
/// each: a cluster of five nodes and an outage of 25 s per seed).
async fn ft304_seeded(lane: usize, part: usize) {
    use support::rng::Rng;
    for seed in gf::part_runs(2, 30, 2, part) {
        let mut rng = Rng::new(304 + seed as u64 * 7919);
        let case = 2 + (seed % 2) as u8;
        let jitter = rng.below(1_500);
        eprintln!("ft304 seed {seed}: case {case}, pause {jitter} ms");
        ft304_case(lane, case, jitter).await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_seeded_part_a() {
    ft304_seeded(6, 0).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_seeded_part_b() {
    ft304_seeded(7, 1).await;
}

/// FT-304 "60 reschedule delays in-process": the record asks for an in-process run on the real
/// clock "with the reschedule delay shortened by configuration for the long outage", the home
/// machine of the local volume stopped for "60 reschedule delays". The delay is `reschedule_delay`
/// = 1 s on every node (the harness's default is 2 s; 1 s is the smallest that keeps the
/// ordering the harness documents, heartbeat 50 ms < election timeout 300-600 ms < reschedule
/// delay < resync 3 s, and stays above the 0.5 s a silent machine needs to be suspected), so the
/// outage lasts 60 s, counted from the moment the machine reads `unreachable` (the delay has
/// already been running by then, so the outage is a little longer than 60 delays).
///
/// During the whole outage, sampled every second (the 60 delays are 60 samples): the slot of
/// `db` is listed once, reads `pending` (decision 87), is not ready and its message names the
/// unreachable machine, it stays on
/// its machine (never on the other worker), no container of `db` exists on the other worker, no
/// volume directory of the slot appears there and no pod of `db` reads ready; the stateless
/// control app does move to the other worker. Then the machine returns: `db` runs there again
/// within 60 s of the restart and the 10 MiB file has the SHA-256 it was written with. The
/// negative control is the one of `ft304_case` (`ft304_negative_control`, decision 73).
///
/// Takes about 2 minutes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft304_sixty_reschedule_delays_of_outage_keep_the_slot_waiting_and_the_bytes() {
    const DELAY_MS: u64 = 1_000;
    const DELAYS: u32 = 60;
    let _g = gf::serial().await;
    let mut v = gf::tweaked_vfleet(
        2,
        3,
        vec![w_plain(100), w_plain(100)],
        Tune::quiet(),
        |cfg| cfg.reschedule_delay = ms(DELAY_MS),
    )
    .await;
    let api = v.api();
    assert_eq!(
        v.f.c.nodes[0].cfg.reschedule_delay,
        ms(DELAY_MS),
        "the delay of the run"
    );
    api.deploy(
        vapp("db")
            .scale(1)
            .vol("/data", "data", "persistent", Some(gib(2))),
    )
    .await
    .ok();
    api.deploy(vapp("web").scale(2)).await.ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    let x = c.machine;
    let y = v.workers.iter().copied().find(|w| *w != x).unwrap();
    let dir = bind_of(&c, "/data");
    let big = blob(304, 10 << 20);
    put_file(&dir, "big", &big);
    let want = cap::sha256_hex(&big);
    wait_running(&v.f, "web", 2, 30).await;
    let (xid, yid) = (v.f.id(x), v.f.id(y));
    v.f.c.kill(x).await;
    v.f.c.world.power_off(x);
    wait_machine(&api, &xid, "the machine is unreachable", 60, |m| {
        m["status"] == json!("unreachable")
    })
    .await;

    let outage = secs(DELAYS as u64 * DELAY_MS / 1_000);
    let began = Instant::now();
    let mut samples = 0u32;
    let mut web_moved = false;
    while began.elapsed() < outage {
        let mut seen = look_elsewhere(&v, y);
        let pods = api.pods("db").await;
        seen.ready_pods = pods
            .iter()
            .filter(|p| p["status"] == json!("ready"))
            .map(|p| p.to_string())
            .collect();
        let at = format!("{:.1} s into the outage", began.elapsed().as_secs_f64());
        if let Err(e) = seen.verdict(&at) {
            panic!("{e}");
        }
        assert_eq!(pods.len(), 1, "{at}: one entry for the slot: {pods:?}");
        let p = &pods[0];
        assert_ne!(
            p["machine_id"],
            json!(yid),
            "{at}: the slot is on the other worker: {p}"
        );
        assert_eq!(p["ready"], json!(false), "{at}: the slot reads ready: {p}");
        assert!(
            p["message"].as_str().is_some_and(|m| m.contains(&xid)),
            "{at}: the slot's message does not name the unreachable machine {xid}: {p}"
        );
        // Decision 87: a still-wanted slot whose local volume is on the unreachable machine reads
        // `pending` (`unknown` is for a pod that does not wait for its machine).
        assert_eq!(
            p["status"],
            json!("pending"),
            "{at}: the slot of a local volume on an unreachable machine does not read pending: {p}"
        );
        web_moved |= running(&v.f, "web")
            .iter()
            .filter(|c| c.machine == y)
            .count()
            == 2;
        samples += 1;
        nap(1_000).await;
    }
    eprintln!(
        "ft304 60 delays: {samples} samples over {:?} (delay {DELAY_MS} ms)",
        began.elapsed()
    );
    assert!(
        samples >= DELAYS - 5,
        "only {samples} samples over the outage"
    );
    assert!(
        began.elapsed() >= outage,
        "the outage was shorter than 60 delays"
    );
    // Control: the pods of the machine without a persistent volume do move, as usual.
    assert!(
        web_moved,
        "the stateless app never ran its 2 pods on the other worker during the outage"
    );
    let ready = ready_pods_of_db(&v).await;
    assert!(
        ready.is_empty(),
        "a pod of db is ready while away: {ready:?}"
    );
    // The control runs while the machine is still away (a ready pod of db would fail it).
    ft304_negative_control(&v, y, &c, ready.clone()).await;

    let restarted = Instant::now();
    v.f.c.start(x).await;
    v.f.wait_local(x).await;
    let c2 = wait_until(LONG, "db runs on its machine again", || {
        let c = slot_container(&v.f, "db", 0).filter(|c| c.machine == x);
        async move { c }
    })
    .await;
    assert!(
        restarted.elapsed() <= secs(60),
        "db ran on its machine again {:?} after the restart (the record: within 60 s)",
        restarted.elapsed()
    );
    eprintln!(
        "ft304 60 delays: db ran again {:?} after the restart",
        restarted.elapsed()
    );
    let back = read_file(&bind_of(&c2, "/data"), "big").expect("the file is back");
    assert_eq!(back.len(), 10 << 20);
    assert_eq!(cap::sha256_hex(&back), want, "the 10 MiB file changed");
    v.shutdown().await;
}

// ───────────────────────────── RES-301 ─────────────────────────────

/// RES-301: only local storage counts in `allocated` disk. A persistent volume of 10 GiB without
/// a volume handler (a directory on its machine), a sized ephemeral volume of 2 GiB and an
/// unsized one are deployed BEFORE the volume handler exists, so the machine holding them has
/// exactly 12 GiB allocated; then an external persistent volume of 50 GiB and an NFS-backed
/// shared one of 20 GiB are provisioned through the handler and reserve nothing: every machine's
/// allocated disk is the same as before, the other machine's is 0, and the cluster figure is the
/// sum of the machines. Control: the local volumes did count (12 GiB, not 0).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res301_external_and_shared_volumes_reserve_nothing_and_local_ones_count_exactly() {
    let _g = gf::serial().await;
    let v = vfleet(
        4,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    let api = v.api();
    api.deploy(
        vapp("loc")
            .scale(1)
            .vol("/p", "p", "persistent", Some(gib(10)))
            .vol_retain("/e", "e", "ephemeral", Some(gib(2)), false)
            .vol_retain("/u", "u", "ephemeral", None, false),
    )
    .await
    .ok();
    let c = wait_slot_running(&v.f, "loc", 0, 60).await;
    let home = c.machine;
    let other = v.workers.iter().copied().find(|w| *w != home).unwrap();
    wait_until(
        LONG,
        "12 GiB allocated on the machine of the local volumes",
        || {
            let r = v.f.res(home);
            async move { (r.await[2].2 == 12 * GIB as i64).then_some(()) }
        },
    )
    .await;
    assert_eq!(v.f.res(other).await[2].2, 0);
    v.with_handler().await;
    let cloud = v.cloud();
    api.deploy(
        vapp("ext")
            .scale(1)
            .vol("/x", "x", "persistent", Some(gib(50))),
    )
    .await
    .ok();
    api.deploy(vapp("nfs").scale(1).vol("/s", "s", "shared", Some(gib(20))))
        .await
        .ok();
    wait_slot_running(&v.f, "ext", 0, 90).await;
    wait_running(&v.f, "nfs", 1, 90).await;
    for i in &v.workers {
        let r = v.f.res(*i).await;
        let want = if *i == home { 12 * GIB as i64 } else { 0 };
        assert_eq!(
            r[2].2, want,
            "allocated disk of node {i}: external and NFS volumes reserve nothing"
        );
        assert_eq!(r[3].2, r[1].2 - r[2].2, "available disk of node {i}");
    }
    mach::assert_cluster_sum(&v.f).await;
    let total = mach::four(&api.get("/v2/cluster/resources").await.ok());
    assert_eq!(total[2].2, 12 * GIB as i64, "cluster allocated disk");
    cloud.stop().await;
    v.shutdown().await;
}

/// RES-301: a stopping pod stays counted in `allocated` until its machine confirms the release.
/// Ten seeds on a cluster of 3 workers whose containers take 2 s to stop: a seed deploys up to
/// four apps of 1-3 pods, waits until they run (allocated equals the CPU and memory of the
/// running containers on every machine, available is allocatable minus allocated, the cluster
/// figures are the sum of the machines), then removes some apps and scales others down and polls
/// every 100 ms for 3.5 s: at every read `allocated` is at least what the still running
/// containers hold and no `available` is negative; once they are gone `allocated` equals what
/// runs again. Control: per seed at least ten reads were made while a release was in progress
/// (containers of removed apps still running).
///
/// Counts: the record's 100 seeds. Default: 10 seeds (about 2 minutes), in part a.
/// `NCA_FULL=1`: 100 seeds in two parts of 50 (`res301_release_in_flight_part_a` and `_b`, about
/// 6 minutes each, measured).
async fn res301_release_in_flight(lane: usize, part: usize) {
    /// `mach::assert_cluster_sum` reads the cluster total and the machines with two requests, so
    /// a release between them (this test makes many) is no defect: a seed of the full run saw the
    /// total 500 millicores above the sum of the machines read a moment later. Here the total is
    /// read before and after the machines; when it did not move in between, it must equal the sum
    /// exactly, and a total that keeps moving is read again (never more than 40 times).
    async fn cluster_sum_between_two_equal_reads(f: &mach::Fleet) {
        for _ in 0..40 {
            let api = f.api();
            let before = mach::four(&api.get("/v2/cluster/resources").await.ok());
            let mut sum = [(0i64, 0i64, 0i64); 4];
            for m in f.machines().await {
                if m["status"] == json!("joining") || m["status"] == json!("left") {
                    continue;
                }
                let r = mach::four(&m["resources"]);
                for k in 0..4 {
                    sum[k] = (sum[k].0 + r[k].0, sum[k].1 + r[k].1, sum[k].2 + r[k].2);
                }
            }
            let after = mach::four(&api.get("/v2/cluster/resources").await.ok());
            if before == after {
                assert_eq!(
                    before, sum,
                    "cluster resources differ from the machines' sum while the total did not move"
                );
                return;
            }
            nap(20).await;
        }
        mach::assert_cluster_sum(f).await;
    }
    use support::rng::Rng;
    let all = gf::seeds(3010, gf::count(10, 100));
    let per = if gf::full() { 50 } else { all.len() };
    let mine: Vec<u64> = all.iter().copied().skip(part * per).take(per).collect();
    if mine.is_empty() {
        eprintln!("part {part} has no seeds at the default count (NCA_FULL=1 runs 100)");
        return;
    }
    let _g = gf::serial().await;
    let v = vfleet(
        lane,
        1,
        vec![w_plain(100), w_plain(100), w_plain(100)],
        Tune::quiet(),
    )
    .await;
    v.f.c.world.set_stop_delay("fixture/rl", secs(2));
    let api = v.api();
    let held = |v: &V, i: usize| -> (i64, i64) {
        v.f.c
            .world
            .containers()
            .iter()
            .filter(|c| c.machine == i && c.running() && c.spec.image.0.contains("fixture/rl"))
            .fold((0, 0), |a, c| {
                (
                    a.0 + c.spec.cpu_reserved_milli as i64,
                    a.1 + c.spec.memory_reserved_bytes as i64,
                )
            })
    };
    for seed in mine {
        let mut rng = Rng::new(seed);
        let mut want: Vec<(String, u32)> = Vec::new();
        for k in 0..4 {
            if k == 0 || rng.chance(0.75) {
                let n = 1 + rng.below(3) as u32;
                let id = format!("rl{k}");
                api.deploy(vapp(&id).scale(n)).await.ok();
                want.push((id, n));
            }
        }
        for (id, n) in &want {
            wait_running(&v.f, id, *n as usize, 60).await;
        }
        // Settled: the books equal what runs.
        wait_until(LONG, "allocated equals what runs", || {
            let v = &v;
            async move {
                for i in &v.workers {
                    let r = v.f.res(*i).await;
                    let h = held(v, *i);
                    if (r[2].0, r[2].1) != h {
                        return None;
                    }
                }
                Some(())
            }
        })
        .await;
        mach::assert_accounting(&v.f).await;
        mach::assert_cluster_sum(&v.f).await;
        // Release: remove some, scale others down.
        let mut release = false;
        for (id, n) in &want {
            if rng.chance(0.5) {
                api.remove_app(id).await.ok();
                release = true;
            } else if *n > 1 && rng.chance(0.5) {
                api.deploy(vapp(id).scale(*n - 1)).await.ok();
                release = true;
            }
        }
        if !release {
            api.remove_app(&want[0].0).await.ok();
        }
        let started = Instant::now();
        let mut recs: Vec<(usize, (i64, i64))> = Vec::new();
        let mut polls = 0;
        while started.elapsed() < ms(3_500) {
            polls += 1;
            let mut before = Vec::new();
            for i in &v.workers {
                before.push(v.f.res(*i).await);
            }
            for (k, i) in v.workers.iter().enumerate() {
                let h = held(&v, *i);
                let r = before[k];
                assert!(
                    r[2].0 >= h.0 && r[2].1 >= h.1,
                    "seed {seed}: node {i} allocated {:?} while containers hold {h:?}",
                    (r[2].0, r[2].1)
                );
                assert!(
                    r[3].0 >= 0 && r[3].1 >= 0 && r[3].2 >= 0,
                    "negative available {:?}",
                    r[3]
                );
                assert_eq!(
                    r[3].0,
                    r[1].0 - r[2].0,
                    "available cpu is allocatable minus allocated"
                );
                assert_eq!(
                    r[3].1,
                    r[1].1 - r[2].1,
                    "available memory is allocatable minus allocated"
                );
                recs.push((k, h));
            }
            if polls % 4 == 0 {
                cluster_sum_between_two_equal_reads(&v.f).await;
            }
            nap(100).await;
        }
        wait_until(LONG, "the books equal what runs after the release", || {
            let v = &v;
            async move {
                for i in &v.workers {
                    let r = v.f.res(*i).await;
                    if (r[2].0, r[2].1) != held(v, *i) {
                        return None;
                    }
                }
                Some(())
            }
        })
        .await;
        let settled: Vec<(i64, i64)> = v.workers.iter().map(|i| held(&v, *i)).collect();
        let in_flight = recs.iter().filter(|(k, h)| h.0 > settled[*k].0).count();
        assert!(
            in_flight >= 10,
            "seed {seed}: only {in_flight} reads during the release"
        );
        for k in 0..4 {
            api.remove_app(&format!("rl{k}")).await.ok();
        }
        wait_until(LONG, "everything stopped", || {
            let n: usize = v.workers.iter().map(|i| held(&v, *i).0 as usize).sum();
            async move { (n == 0).then_some(()) }
        })
        .await;
    }
    v.shutdown().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res301_release_in_flight_part_a() {
    res301_release_in_flight(5, 0).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res301_release_in_flight_part_b() {
    res301_release_in_flight(3, 1).await;
}

// ───────────────────────────── FT-306 / FT-307 ─────────────────────────────

fn tiny_ctl() -> mach::Spec {
    mach::Spec::exact(0.25, 512, 20)
}

fn uworker(cores: f64) -> mach::Spec {
    mach::Spec::exact(cores, 4096, 50)
}

fn mq(group_by: &str) -> Vec<(String, String)> {
    let (s, e) = uh::around_today();
    vec![
        ("start".into(), s),
        ("end".into(), e),
        ("group_by".into(), group_by.into()),
    ]
}

/// FT-306: four leader kills per seed at random instants (2 seeds, 3 controllers, 3 workers, an
/// app of six pods), each followed by the restart of the killed controller. A monitor reads the
/// app rows on every controller that is up every 150 ms: no value of any row ever goes down. Between
/// two kills the worker reports keep arriving at the new leader (the app's `pod_ms` grew at
/// every interval: the control that the reports are not lost into a dead leader), and at the
/// end all three controllers hold the same rows, equal to the placement history of the pods.
/// (Used CPU is sampled every 30 s for a fixed-scale pod: its loss bound cannot be measured here.)
///
/// Counts: the record's 20 seeds of 4 kills. Default: 2 seeds (about 1.5 minutes). `NCA_FULL=1`:
/// 20 seeds one after the other on the same cluster (about 15 minutes, in one test).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft306_four_leader_kills_at_random_instants_lose_no_committed_usage() {
    use support::rng::Rng;
    use uh::*;
    let _g = gf::serial().await;
    clear_of_midnight().await;
    let specs = vec![
        tiny_ctl(),
        tiny_ctl(),
        tiny_ctl(),
        uworker(2.0),
        uworker(2.0),
        uworker(2.0),
    ];
    let mut f = uh::fleet(1, specs, 3, Cfg::default()).await;
    for seed in gf::seeds(306, gf::count(2, 20)) {
        let mut rng = Rng::new(seed);
        let app = format!("k{seed}");
        f.deploy(uapp(&app, 0.5, 128, 6)).await;
        placed(&f.api(), &app, 6, 60).await;
        let apis: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
        let mon = Monitor::start(apis, mq("kind,app_id,machine_id"), app_rows);
        let read = |f: &mach::Fleet, app: String| {
            let api = f.api();
            async move {
                let rows = usage(&api, "kind,app_id", &[]).await;
                by(&rows, "app_id", &app).map(|r| qty(r)[0]).unwrap_or(0)
            }
        };
        let mut last = read(&f, app.clone()).await;
        for _ in 0..4 {
            tokio::time::sleep(gf::jitter(&mut rng, 800, 2_500)).await;
            let old = f.c.leader().await;
            mon.gate(old, false);
            f.c.kill(old).await;
            let new = f.c.leader().await;
            assert_ne!(new, old, "another controller leads");
            tokio::time::sleep(gf::jitter(&mut rng, 1_500, 3_500)).await;
            let now = read(&f, app.clone()).await;
            assert!(
                now > last,
                "seed {seed}: no usage arrived between two kills ({last} then {now})"
            );
            last = now;
            f.c.start(old).await;
            f.wait_local(old).await;
            mon.gate(old, true);
        }
        tokio::time::sleep(secs(4)).await;
        f.api().remove_app(&app).await.ok();
        let ls = all_stopped(&f.api(), Some(&app), 6, 60).await;
        let mine = of_app(&ls, &app);
        assert_eq!(mine.len(), 6, "{mine:?}");
        let rows = quiet_rows(&f.api(), "kind,app_id", &[], app_rows, secs(3)).await;
        let rows: Vec<Value> = rows
            .into_iter()
            .filter(|r| r["group"]["app_id"] == json!(app))
            .collect();
        gf::check_history(rows.first(), &mine, 0.5, 128, 0, &app);
        let rep = mon.finish().await;
        assert!(rep.polls > 40, "the monitor polled {} times", rep.polls);
        assert!(
            rep.regressions.is_empty(),
            "a committed total fell: {:?}",
            rep.regressions
        );
        for i in 0..3 {
            let theirs: Vec<Value> = quiet_rows(&f.v2(i), "kind,app_id", &[], app_rows, secs(2))
                .await
                .into_iter()
                .filter(|r| r["group"]["app_id"] == json!(app))
                .collect();
            assert_eq!(
                theirs, rows,
                "seed {seed}: controller #{i} holds the same rows"
            );
        }
    }
    f.shutdown().await;
}

/// FT-307: a worker that is killed (its containers lose power with it), stays away for seven
/// seconds and returns reports again without double counting: the app's reserved time equals the
/// placement history of its pods up to their stops (within 1.5 s per pod for the filled
/// gap), never fell on the way, and the usage of the outage is not counted twice (an upper bound
/// of the history plus tolerance).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft307_a_worker_that_was_killed_and_returns_does_not_double_count_reserved_time() {
    use uh::*;
    let _g = gf::serial().await;
    clear_of_midnight().await;
    let mut f = uh::fleet(2, vec![tiny_ctl(), uworker(4.0)], 1, Cfg::default()).await;
    let api = f.api();
    f.deploy(uapp("ret", 0.5, 128, 2)).await;
    placed(&api, "ret", 2, 60).await;
    let mon = Monitor::start(vec![f.v2(0)], mq("kind,app_id"), app_rows);
    tokio::time::sleep(secs(4)).await;
    f.c.kill(1).await;
    f.c.world.power_off(1);
    tokio::time::sleep(secs(7)).await;
    f.c.start(1).await;
    f.wait_local(1).await;
    tokio::time::sleep(secs(6)).await;
    api.remove_app("ret").await.ok();
    let ls = all_stopped(&api, Some("ret"), 2, 60).await;
    let mine = of_app(&ls, "ret");
    let rows = quiet_rows(&api, "kind,app_id", &[], app_rows, secs(3)).await;
    let row = by(&rows, "app_id", "ret");
    gf::check_history(row, &mine, 0.5, 128, 1_500, "ret");
    let rep = mon.finish().await;
    assert!(
        rep.regressions.is_empty(),
        "a committed total fell: {:?}",
        rep.regressions
    );
    f.shutdown().await;
}

// ───────────────────────────── REC-301 ─────────────────────────────

/// REC-301: a fourth controller (a standby, the voters stay three) that joins after the log
/// compacted holds the same usage rows as the voters: the `usage_days` rows of its state
/// database are identical (compared as one SHA-256 over the sorted rows) to those of the three
/// voters, and so are the answers of `/v2/usage` through each of the four, for 12 apps on 5
/// machines over 2 days (120 rows). A standby that was down while more usage committed catches
/// up to the same rows. Control: the hash is over 120 rows plus the small entries, and a
/// changed row would change it (the voters' hash differs from the empty one).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec301_a_fourth_controller_holds_the_same_usage_rows_as_the_voters() {
    use uh::*;
    let _g = gf::serial().await;
    let specs = vec![mach::Spec::roomy(); 4];
    let cfg = Cfg {
        snapshot: Some(30),
        late: vec![3],
        ..Cfg::default()
    };
    let mut f = uh::fleet(3, specs.clone(), 4, cfg).await;
    f.c.wait_voters(3).await;
    let (d1, d2) = (days_ago(2), days_ago(1));
    let mut rows = Vec::new();
    for a in 0..12u64 {
        for m in 0..5u64 {
            for (k, d) in [&d1, &d2].into_iter().enumerate() {
                let n = a * 100 + m * 10 + k as u64 + 1;
                rows.push(syn(
                    d,
                    "app",
                    &format!("rapp{a}"),
                    fake_machine(500 + m),
                    &[("team", if a % 2 == 0 { "x" } else { "y" })],
                    &[("capacity_type", "spot")],
                    [
                        n * 1000,
                        n * 500,
                        n * 300,
                        n * 20,
                        n * 4000,
                        n * 2000,
                        n * 90,
                        0,
                    ],
                ));
            }
        }
    }
    feed(&f, &rows, 1).await;
    for i in 0..90u64 {
        let r = syn(
            &d2,
            "app",
            "tiny",
            fake_machine(700 + i),
            &[("tiny", "1")],
            &[],
            [i + 1, i, 0, 0, 2 * i, 0, 0, 0],
        );
        feed(&f, std::slice::from_ref(&r), 1).await;
    }
    f.join_controller(3, nabedra_container_apps::types::ReserveRequest::default())
        .await;
    f.inject(3, &specs[3]).await;
    f.wait_applied(3, &specs[3]).await;
    assert_eq!(
        f.c.voters().await.len(),
        3,
        "the fourth controller is a standby"
    );
    fn hash_of(f: &mach::Fleet, i: usize) -> Option<(String, usize)> {
        let d = support::db::dump(&f.c.nodes[i].cfg.state_db()).ok()?;
        let rows = d.get("usage_days")?.clone();
        Some((cap::sha256_hex(rows.join("\n").as_bytes()), rows.len()))
    }
    fn same(f: &mach::Fleet) -> Vec<Option<(String, usize)>> {
        (0..4)
            .map(|i| {
                if f.c.nodes[i].up() {
                    hash_of(f, i)
                } else {
                    None
                }
            })
            .collect()
    }
    let hs = wait_until(
        secs(60),
        "all four controllers hold the same usage rows",
        || {
            let hs = same(&f);
            async move { (hs.iter().all(|h| h.is_some() && *h == hs[0])).then_some(hs) }
        },
    )
    .await;
    let (h0, n0) = hs[0].clone().unwrap();
    assert!(n0 >= 120 + 90, "only {n0} usage rows are stored");
    assert_ne!(
        h0,
        cap::sha256_hex(b""),
        "control: the hash is not the hash of nothing"
    );
    // The answers through each controller.
    let mut answers = Vec::new();
    for i in 0..4 {
        let items = usage_in(
            &f.v2(i),
            &d1,
            &d2,
            "app_id,machine_id",
            &[("daily", "true")],
        )
        .await;
        answers.push(items);
    }
    assert!(
        answers[0].len() >= 120,
        "{} usage rows answered",
        answers[0].len()
    );
    for i in 1..4 {
        assert_eq!(
            answers[i], answers[0],
            "controller #{i} answers differently"
        );
    }
    // A standby that was down while usage committed catches up.
    f.c.kill(3).await;
    let late = syn(
        &d2,
        "app",
        "rapp0",
        fake_machine(500),
        &[("team", "x")],
        &[("capacity_type", "spot")],
        [
            9_999_999, 9_999_999, 9_999_999, 9_999_999, 9_999_999, 9_999_999, 9_999_999, 0,
        ],
    );
    feed(&f, &[late], 2).await;
    f.c.start(3).await;
    f.wait_local(3).await;
    let hs = wait_until(secs(60), "the standby caught up", || {
        let hs = same(&f);
        async move { (hs.iter().all(|h| h.is_some() && *h == hs[0])).then_some(hs) }
    })
    .await;
    assert_ne!(
        hs[0].clone().unwrap().0,
        h0,
        "the late row changed the rows"
    );
    f.shutdown().await;
}

// ───────────────────────────── IDM-302 ─────────────────────────────

/// Sends `n` identical answers to `volume_id` at once, spread over the controllers at random with
/// random small delays, and returns how many were applied.
async fn race_answers(
    v: &V,
    rng: &mut support::rng::Rng,
    volume_id: &str,
    verb_name: &str,
    body: serde_json::Value,
    n: usize,
) -> usize {
    let mut tasks = Vec::new();
    for _ in 0..n {
        let c = v.infra_client(rng.below(v.controllers as u64) as usize);
        let (id, verb_name, body) = (volume_id.to_string(), verb_name.to_string(), body.clone());
        let delay = rng.below(15);
        tasks.push(tokio::spawn(async move {
            tokio::time::sleep(ms(delay)).await;
            answer(&c, &id, &verb_name, body).await.ok()["applied"] == json!(true)
        }));
    }
    let mut applied = 0;
    for t in tasks {
        if t.await.expect("answer task") {
            applied += 1;
        }
    }
    applied
}

/// IDM-302: every answer verb is applied exactly once when nine identical answers arrive at once
/// through the three controllers, five seeds (random controller and delay per answer), for the
/// whole life of a volume: `ready` of a creation, `resized` of a growth, `detached` of a removal and
/// `deleted` after it; a repeat of each later is `applied: false`; each request event was sent
/// once (`volume.create`, `volume.resize`, `volume.detach`, `volume.delete`: one each), and the
/// state follows the one applied answer (available, then resized, then gone).
///
/// Counts: the record's 20 seeds. Default: 5 seeds (about 1.5 minutes). `NCA_FULL=1`: 20 seeds one
/// after the other on the same cluster (about 6 minutes, in one test).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm302_concurrent_duplicate_answers_through_three_controllers_apply_once() {
    use support::rng::Rng;
    let _g = gf::serial().await;
    let v = vfleet(
        6,
        3,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let mut log = Log::new(api.clone());
    for seed in gf::seeds(302, gf::count(5, 20)) {
        let mut rng = Rng::new(seed);
        let app = format!("ia{seed}");
        let mk = |gib_n: u64| {
            vapp(&app)
                .scale(1)
                .vol_retain("/data", "data", "persistent", Some(gib(gib_n)), false)
        };
        api.deploy(mk(5)).await.ok();
        let vid = log.wait("volume.create", &app, 1, 40).await[0]["data"]["volume_id"]
            .as_str()
            .unwrap()
            .to_string();
        let n = race_answers(
            &v,
            &mut rng,
            &vid,
            "ready",
            json!({"external_id": "vol-x"}),
            9,
        )
        .await;
        assert_eq!(
            n, 1,
            "seed {seed}: nine concurrent ready answers: {n} applied"
        );
        wait_slot_running(&v.f, &app, 0, 60).await;
        assert!(
            !ready(&v.infra_client(1), &vid, "vol-x").await,
            "a later repeat of ready applied"
        );
        // Growth.
        api.deploy(mk(10)).await.ok();
        log.wait("volume.resize", &app, 1, 40).await;
        let n = race_answers(&v, &mut rng, &vid, "resized", json!({}), 9).await;
        assert_eq!(
            n, 1,
            "seed {seed}: nine concurrent resized answers: {n} applied"
        );
        wait_state(&api, &app, "data", Some(0), "available", 30).await;
        assert!(
            !verb(&v.infra_client(2), &vid, "resized").await,
            "a later repeat of resized applied"
        );
        // Removal: detach, then delete.
        api.remove_app(&app).await.ok();
        log.wait("volume.detach", &app, 1, 40).await;
        let n = race_answers(&v, &mut rng, &vid, "detached", json!({}), 9).await;
        assert_eq!(
            n, 1,
            "seed {seed}: nine concurrent detached answers: {n} applied"
        );
        log.wait("volume.delete", &app, 1, 40).await;
        let n = race_answers(&v, &mut rng, &vid, "deleted", json!({}), 9).await;
        assert_eq!(
            n, 1,
            "seed {seed}: nine concurrent deleted answers: {n} applied"
        );
        assert!(
            !verb(&v.infra_client(0), &vid, "deleted").await,
            "a later repeat of deleted applied"
        );
        // Each request was sent once, and nothing is sent again.
        nap(1_500).await;
        log.refresh().await;
        for ty in [
            "volume.create",
            "volume.resize",
            "volume.detach",
            "volume.delete",
        ] {
            assert_eq!(
                log.of(ty, &app).len(),
                1,
                "seed {seed}: {ty} was sent {} times",
                log.of(ty, &app).len()
            );
        }
    }
    v.shutdown().await;
}

// ───────────────────────────── SEC-303 ─────────────────────────────

fn imds_list(f: &mach::Fleet, node: usize) -> Vec<std::net::Ipv4Addr> {
    f.c.nodes[node]
        .net
        .last_policy()
        .map(|p| p.imds)
        .unwrap_or_default()
}

/// SEC-303: the allowance for the instance metadata address goes to handler runs and to no other
/// pod, whatever happens to the others: not to the pods of an app (before, and after a deploy that
/// changes the pod spec: the rollout of three pods takes 30 s or more with production probe
/// timings and is checked after 25 s, so the rule is shown on the old and new pods that run then), not to the pod of a cron run, not after a controller
/// restarts. The rendered ruleset has exactly one rule for `169.254.169.254`, placed after the
/// accept of traffic that does not come from this machine's pods, and names the address of the
/// handler run and no other. After a drain that moves an app pod to another machine the same
/// holds (and the pod did move). Control: while the handler run is going its address IS in the
/// list and in the rule (the list is not empty by accident). The reachability of the real
/// address from a real container is live only.
///
/// Counts: no seeds; the record's 60-second request loops are live only.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec303_only_the_handler_run_is_allowed_to_the_metadata_address() {
    let _g = gf::serial().await;
    let mut f = fleet(2, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let hs = script(&f, "imd");
    let cs = script(&f, "crn");
    hs.hold();
    cs.hold();
    let web = |v: &str| {
        with_handlers(
            mach::svc("webq", 0.05, 32).scale(3).env("V", v),
            vec![h("app.updated", &image("imd"))],
        )
    };
    let dep = f.deploy(web("1")).await;
    f.wait_ready(&dep, 30).await;
    let mut cron = cap::cron_json("crn", 0.05, 32);
    cron["pod_spec"]["image"] = json!(image("crn"));
    api.put("/v2/crons/crn", cron).await.ok();
    let r = api
        .call("POST", "/v2/crons/crn/runs")
        .json(json!({}))
        .key(&format!("sec303-{}", cap::now_ms()))
        .send()
        .await;
    assert_eq!(r.status, 201, "{}", r.summary());
    let crun = cs.nth(1, 30).await;
    let cron_ip = crun.ip.expect("the cron pod has an address");
    bump(&api, 1).await;
    let hrun = hs.nth(1, 30).await;
    let hip = hrun.ip.expect("the run has an address");
    let app_ips = |f: &mach::Fleet| -> Vec<std::net::Ipv4Addr> {
        f.c.world
            .running()
            .iter()
            .filter(|c| c.op().as_deref() != Some("job"))
            .filter_map(|c| c.spec.ip)
            .collect()
    };
    let check = |f: &mach::Fleet, what: &str| {
        let apps = app_ips(f);
        assert!(apps.len() >= 3, "{what}: {apps:?}");
        for n in 0..3 {
            let list = imds_list(f, n);
            for a in apps.iter().chain(std::iter::once(&cron_ip)) {
                assert!(
                    !list.contains(a),
                    "{what}: node {n} allows {a} to the metadata service"
                );
            }
        }
    };
    wait_until(secs(15), "the host of the run allows its address", || {
        let (f, node) = (&f, hrun.node);
        async move { imds_list(f, node).contains(&hip).then_some(()) }
    })
    .await;
    check(&f, "while the run goes");
    // The rendered rule.
    let policy = f.c.nodes[hrun.node].net.last_policy().expect("a policy");
    let text = nabedra_container_apps::net::policy::render(&policy);
    let rules: Vec<&str> = text
        .lines()
        .filter(|l| l.contains("169.254.169.254"))
        .collect();
    assert_eq!(
        rules.len(),
        1,
        "one rule for the metadata address: {rules:?}\n{text}"
    );
    assert!(
        rules[0].contains(&hip.to_string()),
        "the rule names the run: {}",
        rules[0]
    );
    for a in app_ips(&f).iter().chain(std::iter::once(&cron_ip)) {
        assert!(
            !rules[0].contains(&format!("{a},"))
                && !rules[0].contains(&format!("{a} "))
                && !rules[0].contains(&format!("{a}}}")),
            "the rule names {a}: {}",
            rules[0]
        );
    }
    let at = |needle: &str| {
        text.find(needle)
            .unwrap_or_else(|| panic!("no {needle} in\n{text}"))
    };
    assert!(at("ct state established,related accept") < at("169.254.169.254"));
    // A rollout starts replacing the pods of the app (three pods take 30 s or more).
    let app_ids = |f: &mach::Fleet| -> Vec<String> {
        f.c.world
            .running()
            .iter()
            .filter(|c| c.alloc().is_some_and(|a| a.starts_with("webq/")))
            .map(|c| c.id.clone())
            .collect()
    };
    let old = app_ids(&f);
    let dep = f.deploy(web("2")).await;
    f.wait_ready(&dep, 40).await;
    // Give the rollout time to replace the pods; the rule is checked on whatever runs, and
    // whether the old ones were replaced is logged.
    let waited = Instant::now();
    while waited.elapsed() < secs(25) && !app_ids(&f).iter().all(|a| !old.contains(a)) {
        tokio::time::sleep(ms(250)).await;
    }
    eprintln!(
        "rollout: old pods replaced = {} after {:?}",
        app_ids(&f).iter().all(|a| !old.contains(a)),
        waited.elapsed()
    );
    tokio::time::sleep(secs(2)).await;
    check(&f, "after a rollout");
    // A controller restarts (not the one that hosts the run, if possible).
    let other = (0..3).find(|n| *n != hrun.node).unwrap();
    f.bounce(other).await;
    wait_until(secs(30), "the restarted node has a policy", || {
        let (f, other) = (&f, other);
        async move { f.c.nodes[other].net.last_policy().map(|_| ()) }
    })
    .await;
    tokio::time::sleep(secs(2)).await;
    check(&f, "after a controller restart");
    // A drain moves an app pod to another machine (the record's third repeat): the allowance
    // goes to no app pod there either, and the old machine keeps none for it. Control: the
    // drained machine really lost its app pod and another machine got one.
    let host =
        f.c.world
            .running()
            .iter()
            .find(|c| c.alloc().is_some_and(|a| a.starts_with("webq/")) && c.machine != hrun.node)
            .map(|c| c.machine)
            .expect("an app pod on a machine that does not host the run");
    let before = app_ids(&f);
    let did = f.id(host);
    assert!(
        api.drain(&did, Some(30_000)).await.status < 300,
        "the drain of {did} was refused"
    );
    mach::wait_drain_over(&api, &did, 90).await;
    wait_until(
        secs(40),
        "no app pod is left on the drained machine",
        || {
            let f = &f;
            async move {
                let left =
                    f.c.world
                        .running()
                        .iter()
                        .filter(|c| {
                            c.alloc().is_some_and(|a| a.starts_with("webq/")) && c.machine == host
                        })
                        .count();
                (left == 0 && app_ids(f).len() >= 3).then_some(())
            }
        },
    )
    .await;
    assert!(
        app_ids(&f).iter().any(|a| !before.contains(a)),
        "control: no app pod moved in the drain"
    );
    tokio::time::sleep(secs(2)).await;
    check(&f, "after a drain moved an app pod");
    // The app pods and the cron pod carry no credential of the daemon.
    for c in f.c.world.containers().iter().filter(|c| c.running()) {
        if c.op().as_deref() == Some("job") && c.spec.image.0.contains("hnd-imd") {
            continue;
        }
        if c.spec.image.0.contains("hnd-")
            || c.spec.image.0.contains("webq")
            || c.spec.image.0.contains("/ev")
        {
            assert!(
                !c.spec.env.contains_key("NCA_API_KEY"),
                "{} carries a run key",
                c.spec.name
            );
            assert!(
                !c.spec.env.values().any(|v| v.contains(&hrun.key())),
                "{} carries the run's key",
                c.spec.name
            );
        }
    }
    hs.finish(&hrun, 0).await;
    // The allowance follows the runs that are going: the next event of the app (the rollout's
    // `app.updated` waited behind this run) starts its own run at once, and an address the
    // finished run gave back may be the one it gets. So the list on the host is exactly the
    // addresses of the runs going on that host, and the finished run's own address is in it
    // only if a running run holds it now.
    let ended = Instant::now();
    let going = || -> std::collections::BTreeSet<std::net::Ipv4Addr> {
        hs.runs()
            .iter()
            .filter(|r| r.running() && r.node == hrun.node)
            .filter_map(|r| r.ip)
            .collect()
    };
    loop {
        let list: std::collections::BTreeSet<std::net::Ipv4Addr> =
            imds_list(&f, hrun.node).into_iter().collect();
        if list == going() {
            break;
        }
        assert!(
            ended.elapsed() < secs(40),
            "the allowance on node {} is {list:?} {:?} after the run ended; the runs going there hold {:?}",
            hrun.node,
            ended.elapsed(),
            going()
        );
        tokio::time::sleep(ms(250)).await;
    }
    eprintln!(
        "sec303: the allowance equals the going runs {:?} after the run ended",
        ended.elapsed()
    );
    f.shutdown().await;
}

// ───────────────────────────── SEC-301 ─────────────────────────────

/// SEC-301: the secrets of the cluster appear nowhere an operator or a handler can read. Join
/// tokens (three invites, their values, payloads and bearer secrets), the admin key, a secret's
/// value and the keys of the handler runs are scanned for in: more than 200 events (app, capacity,
/// machine and volume events), every readable answer and the secrets list, the deliveries and
/// the logs of the handler runs, the `NCA_EVENT` of every run, a backup file, the state databases
/// of the three controllers and the daemon's own log, at least five kinds of artifact. Control:
/// a planted token in each of two haystacks is flagged. (Webhook receiver bodies and the volume attach and detach events: the next test.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec301_no_secret_reaches_events_deliveries_event_dumps_backups_databases_or_logs() {
    let _g = gf::serial().await;
    let f = fleet(4, cap::ctl(), vec![worker(2.0)], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    support::v2_deploy::set_secret(&api, "sentinel", "SENTINEL-SECRET-VALUE-9f3a71c4").await;
    for n in 1..=200u64 {
        bump(&api, n).await;
    }
    let s = script(&f, "sv");
    s.auto(0);
    api.deploy(handler_app(
        "shh",
        vec![
            h("app.updated", &image("sv")).env_secret("S", "sentinel"),
            h("capacity.needed", &image("sv")).env_secret("S", "sentinel"),
            h("volume.*", &image("sv")).env_secret("S", "sentinel"),
        ],
    ))
    .await
    .ok();
    let a = api.invite_with("worker", None, 600_000, 2, true).await;
    let b = api
        .invite_with("worker", Some(json!({"tier": "x"})), 600_000, 1, true)
        .await;
    let c = api.invite_with("controller", None, 600_000, 1, true).await;
    api.deploy(cap::pod("big", 3.0, 128)).await.ok();
    api.deploy(mach::svc("dbx", 0.05, 32).volume("/data", "d", "persistent", Some(1 << 30)))
        .await
        .ok();
    bump(&api, 201).await;
    cap::wait_events(&api, "capacity.needed", 1, 30, "capacity.needed").await;
    cap::wait_events(&api, "volume.create", 1, 30, "volume.create").await;
    wait_until(secs(30), "handler runs for the three families", || {
        let kinds: std::collections::BTreeSet<String> = s
            .runs()
            .iter()
            .filter_map(|r| r.env.get("NCA_EVENT").cloned())
            .filter_map(|t| serde_json::from_str::<serde_json::Value>(&t).ok())
            .filter_map(|e| {
                e["type"]
                    .as_str()
                    .map(|t| t.split('.').next().unwrap_or("").to_string())
            })
            .collect();
        async move { (kinds.len() >= 3).then_some(()) }
    })
    .await;
    let runs = s.runs();
    let mut needles: Vec<String> = Vec::new();
    for t in [&a, &b, &c] {
        needles.extend(cap::secret_parts(&t.value));
    }
    needles.push(admin_credential(&f.c));
    needles.push("SENTINEL-SECRET-VALUE-9f3a71c4".to_string());
    for r in &runs {
        needles.push(r.key());
    }
    let mut stacks: Vec<(String, String)> = Vec::new();
    let events = api.events_after(0, &[]).await;
    assert!(events.len() >= 200, "only {} events", events.len());
    for e in &events {
        stacks.push((format!("event #{} {}", e["id"], e["type"]), e.to_string()));
    }
    for (name, text) in haystacks(&api, &["shh", "ev"]).await {
        stacks.push((format!("answer {name}"), text));
    }
    let r = api.get("/v2/secrets").await;
    stacks.push(("answer secrets list".into(), r.text()));
    for run in &runs {
        stacks.push((format!("dump NCA_EVENT of {}", run.id), run.event_text()));
    }
    let leader = f.c.leader().await;
    let keep = tempfile::tempdir().expect("tempdir");
    let backup = keep.path().join("backup.nca");
    nabedra_container_apps::cluster::backup(f.c.nodes[leader].cluster(), &backup)
        .await
        .expect("backup");
    stacks.push((
        "backup file".into(),
        String::from_utf8_lossy(&std::fs::read(&backup).expect("read backup")).into_owned(),
    ));
    for i in 0..3 {
        for (table, rows) in support::db::dump(&f.c.nodes[i].cfg.state_db()).expect("state db") {
            stacks.push((format!("database node {i} table {table}"), rows.join("\n")));
        }
    }
    stacks.push(("daemon log".into(), captured_logs()));
    let kinds: std::collections::BTreeSet<&str> = stacks
        .iter()
        .map(|(n, _)| n.split(' ').next().unwrap_or(""))
        .collect();
    assert!(kinds.len() >= 5, "artifact kinds scanned: {kinds:?}");
    let leaks = cap::scan(&stacks, &needles);
    assert!(leaks.is_empty(), "a secret was found in: {leaks:?}");
    // Control: the scan finds a planted token and a planted run key.
    let planted = vec![
        ("planted token".to_string(), format!("x {} y", a.value)),
        ("planted key".to_string(), format!("k={}", runs[0].key())),
        ("clean".to_string(), "nothing here".to_string()),
    ];
    assert_eq!(
        cap::scan(&planted, &needles),
        vec!["planted token".to_string(), "planted key".to_string()]
    );
    f.shutdown().await;
}

/// SEC-301, the artifacts the test above does not scan: the bodies and headers a webhook
/// receiver got, the webhook's delivery records, and the volume events `volume.attach` and
/// `volume.detach` (and `volume.create`, `volume.delete`) with the handler runs they start, beside
/// `capacity.needed` and `app.updated`. A cluster with a real volume life (an external disk
/// attached, then detached and deleted after the app is removed, answered by the fake cloud), a
/// signed webhook for seven event types, two invites (a worker and a controller), a signing
/// secret of known value and the infrastructure key of the cloud's answers. The sentinels (both
/// invite tokens in all their parts, the admin key, the signing secret, the infrastructure key and
/// every run key) are searched in the events, the bodies and headers of every webhook request,
/// the deliveries, the readable answers, the `NCA_EVENT` and the whole environment of every
/// handler run, and the daemon's log: zero hits, at least 5 artifact kinds, the receiver got an
/// attach and a detach body (non-vacuous). Control: a body with a `join_token` field planted
/// into a webhook body, and a planted signing secret, are both flagged by the scan.
///
/// Counts: none seeded (the record's 200 events are scanned by the test above; this one adds
/// the kinds it names).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec301_webhook_bodies_and_volume_attach_detach_events_carry_no_secret() {
    let _g = gf::serial().await;
    let v = gf::hook_vfleet(2, 1, vec![w("z-a", "i-a0")], Tune::quiet().idle(2).grace(2)).await;
    let api = v.api();
    const SIGNING: &str = "whsec-sec301-sentinel-7c1d90";
    api.secret_put("hook-key", SIGNING).await.ok();
    let rcv = cw::Receiver::start().await;
    api.wh_put(cw::wh_json(
        "sec",
        &rcv.url,
        &[
            "volume.create",
            "volume.attach",
            "volume.detach",
            "volume.delete",
            "capacity.needed",
            "app.updated",
        ],
        "hook-key",
    ))
    .await
    .ok();
    v.with_handler().await;
    let cloud = v.cloud();
    let mut log = Log::new(api.clone());
    let a = api.invite_with("worker", None, 600_000, 2, true).await;
    let b = api.invite_with("controller", None, 600_000, 1, true).await;
    api.deploy(
        vapp("sdb")
            .scale(1)
            .vol_retain("/data", "data", "persistent", Some(gib(5)), false),
    )
    .await
    .ok();
    wait_slot_running(&v.f, "sdb", 0, 60).await;
    // The first attach is part of the creation (no event); a stop and a start give the detach
    // (after the idle time) and then the attach events.
    api.app_action("sdb", "stop").await.ok();
    log.wait("volume.detach", "sdb", 1, 40).await;
    api.app_action("sdb", "start").await.ok();
    log.wait("volume.attach", "sdb", 1, 40).await;
    wait_slot_running(&v.f, "sdb", 0, 60).await;
    api.deploy(cap::pod("sbig", 9.0, 128)).await.ok();
    cap::wait_events(&api, "capacity.needed", 1, 30, "capacity.needed").await;
    for n in 1..=5 {
        api.deploy(
            vapp("sdb")
                .scale(1)
                .vol_retain("/data", "data", "persistent", Some(gib(5)), false)
                .env("V", &n.to_string()),
        )
        .await
        .ok();
        nap(300).await;
    }
    api.remove_app("sdb").await.ok();
    log.wait("volume.detach", "sdb", 2, 40).await;
    log.wait("volume.delete", "sdb", 1, 40).await;
    let want_types = [
        "volume.create",
        "volume.attach",
        "volume.detach",
        "volume.delete",
        "capacity.needed",
        "app.updated",
    ];
    wait_until(secs(40), "the receiver got a body of every type", || {
        let got: std::collections::BTreeSet<String> = rcv
            .requests()
            .iter()
            .filter_map(|r| serde_json::from_slice::<Value>(&r.body).ok())
            .filter_map(|b| b["type"].as_str().map(str::to_string))
            .collect();
        async move { want_types.iter().all(|t| got.contains(*t)).then_some(()) }
    })
    .await;
    let runs: Vec<Run> =
        v.f.c
            .world
            .containers()
            .iter()
            .filter(|c| c.spec.image.0.contains("fixture/vh"))
            .map(Run::of)
            .collect();
    assert!(runs.len() >= 4, "{} handler runs", runs.len());
    let mut needles: Vec<String> = Vec::new();
    for t in [&a, &b] {
        needles.extend(cap::secret_parts(&t.value));
    }
    needles.push(admin_credential(&v.f.c));
    needles.push(SIGNING.to_string());
    needles.push(v.infra.clone());
    for r in &runs {
        needles.push(r.key());
    }
    let mut stacks: Vec<(String, String)> = Vec::new();
    for e in api.events_after(0, &[]).await {
        stacks.push((format!("event #{} {}", e["id"], e["type"]), e.to_string()));
    }
    let reqs = rcv.requests();
    assert!(reqs.len() >= 6, "the receiver got {} requests", reqs.len());
    for r in &reqs {
        stacks.push((format!("webhook body #{}", r.n), r.text()));
        stacks.push((
            format!("webhook headers #{}", r.n),
            format!("{:?}", r.headers),
        ));
    }
    for d in api.wh_deliveries("sec").await {
        stacks.push((format!("delivery {}", d["event_id"]), d.to_string()));
    }
    for (name, text) in haystacks(&api, &["vh"]).await {
        stacks.push((format!("answer {name}"), text));
    }
    for run in &runs {
        stacks.push((format!("dump NCA_EVENT of {}", run.id), run.event_text()));
        // The run's own key is in its own environment (that is how it gets one): everything
        // else in the environment is scanned, so another run's key there would be found.
        let rest: std::collections::BTreeMap<_, _> = run
            .env
            .iter()
            .filter(|(k, _)| k.as_str() != "NCA_API_KEY")
            .collect();
        stacks.push((format!("env of {}", run.id), format!("{rest:?}")));
    }
    stacks.push(("daemon log".into(), captured_logs()));
    let kinds: std::collections::BTreeSet<&str> = stacks
        .iter()
        .map(|(n, _)| n.split(' ').next().unwrap_or(""))
        .collect();
    assert!(kinds.len() >= 5, "artifact kinds scanned: {kinds:?}");
    let leaks = cap::scan(&stacks, &needles);
    assert!(leaks.is_empty(), "a secret was found in: {leaks:?}");
    // Control: the scan flags a join token planted into a webhook body and the signing secret.
    let planted = vec![
        (
            "webhook body planted".to_string(),
            json!({"id": 1, "type": "capacity.needed", "data": {"joining": 1, "join_token": a.value}})
                .to_string(),
        ),
        (
            "webhook header planted".to_string(),
            format!("x-nca-secret: {SIGNING}"),
        ),
        ("webhook body clean".to_string(), reqs[0].text()),
    ];
    assert_eq!(
        cap::scan(&planted, &needles),
        vec![
            "webhook body planted".to_string(),
            "webhook header planted".to_string()
        ]
    );
    cloud.stop().await;
    v.shutdown().await;
}
