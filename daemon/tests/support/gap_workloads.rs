//! Helpers of `gap_workloads.rs` (the pass-criteria gap tests of COR-301 to COR-313, CON-301 and
//! CON-302). Included with `#[path = "support/gap_workloads.rs"] mod gap;` next to the helper
//! modules `asc` (autoscaling), `mach` (machines), `cap` (capacity) and `hh` (handlers) the
//! existing files use, so nothing shared is edited.
//!
//! # Two clocks
//!
//! - *Real time through `/v2`*: the harness evaluates every 250 ms; a round of the seeded
//!   decision tables sets the load of every app, waits for the committed count
//!   (`AppStatus.desired_pods`) and compares it with an oracle the test computes in integers.
//! - *Decision clock* ([`DecisionBench`]): the leader's autoscaler is a pure function of the
//!   committed snapshot, a metrics store and a clock (`scaling::autoscale`), as the jobs pass is in
//!   `review_job_clock.rs`. The bench deploys the apps through `/v2` on a real cluster, reads the
//!   leader's committed snapshot, and then asks the decision function at times of its own choosing
//!   with samples it scripts. It is the only way to hit a `max_age` boundary to the millisecond or
//!   to run sixty simulated minutes; the cluster's own autoscaler is held still (min = max in the
//!   deployed policy) so the two never race.

#![allow(dead_code)]

use crate::asc::*;
use crate::support::Rng;
use crate::support::v2::*;
use nabedra_container_apps::scaling::{self, AutoscaleMemory, Metrics};
use nabedra_container_apps::state::ClusterSnapshot;
use nabedra_container_apps::types::{
    Autoscaling, Command, InstanceId, Metric, ScaleAggregation, ScaleSource,
};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::{Duration, Instant};

// ───────────────────────────── NCA_FULL (decision 58c) ─────────────────────────────

/// Whether the final campaign's counts are asked for (`NCA_FULL=1`). Every seeded or repeated
/// test of this file runs the count of its record when this is true and a smaller one otherwise.
pub fn full() -> bool {
    std::env::var("NCA_FULL").is_ok_and(|v| v == "1")
}

/// `default` normally, `full_n` under `NCA_FULL=1`.
pub fn count(default: usize, full_n: usize) -> usize {
    if full() { full_n } else { default }
}

pub const CPU_REQUEST_MILLI: u64 = 100;
pub const MEM_REQUEST: u64 = 64 * MIB;

pub fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

pub fn now_ms_i64() -> i64 {
    nabedra_container_apps::types::now_ms()
}

// ───────────────────────────── seeded decision tables (real time) ─────────────────────────────

/// One rule of a case. Targets are integers so the oracle's arithmetic is exact.
#[derive(Clone, Debug)]
pub enum Rule {
    Cpu(u64),
    Mem(u64),
    /// `source: external`; `per_pod` samples carry a `pod_id`, the others are app-wide.
    Ext {
        name: String,
        target: u64,
        total: bool,
        per_pod: bool,
    },
    /// `source: app`, `total`: scraped from every pod's `metrics_port`.
    Scraped {
        name: String,
        target: u64,
    },
}

impl Rule {
    pub fn json(&self) -> Value {
        match self {
            Rule::Cpu(t) => r_cpu(*t as f64),
            Rule::Mem(t) => r_mem(*t as f64),
            Rule::Ext {
                name,
                target,
                total,
                ..
            } => r_custom(
                name,
                *target as f64,
                if *total { "total" } else { "mean" },
                "external",
                60_000,
            ),
            Rule::Scraped { name, target } => {
                r_custom(name, *target as f64, "total", "app", 60_000)
            }
        }
    }
}

/// One app of a table: its bounds and rules, and the count the oracle says it has now.
#[derive(Clone, Debug)]
pub struct Case {
    pub id: String,
    pub min: u32,
    pub max: u32,
    pub rules: Vec<Rule>,
    pub n: u32,
    pub scraped: bool,
}

impl Case {
    pub fn app(&self) -> AppJson {
        let mut a = asvc(&self.id, 0.1, 64);
        if self.scraped {
            a.0["pod_spec"]["metrics_port"] = json!(9100);
        }
        a
    }
    /// Whether a rule reads one sample per pod (a round's inputs then arrive in many pushes).
    pub fn per_pod(&self) -> bool {
        self.rules
            .iter()
            .any(|r| matches!(r, Rule::Scraped { .. } | Rule::Ext { per_pod: true, .. }))
    }
    /// The policy with its count held at `n` (min = max).
    pub fn held(&self, cooldown_ms: u64) -> Value {
        policy(
            self.n,
            self.n,
            self.rules.iter().map(Rule::json).collect(),
            cooldown_ms,
            cooldown_ms,
        )
    }
    pub fn policy(&self, cooldown_ms: u64) -> Value {
        policy(
            self.min,
            self.max,
            self.rules.iter().map(Rule::json).collect(),
            cooldown_ms,
            cooldown_ms,
        )
    }
}

/// What a round sets: per slot usage and the custom values.
#[derive(Clone, Debug, Default)]
pub struct Inputs {
    pub cpu: Vec<u64>,
    pub mem: Vec<u64>,
    /// Per rule index: the app-wide value (one entry) or one per slot.
    pub vals: BTreeMap<usize, Vec<i64>>,
}

/// Counters a table reports (a table that decided nothing proved nothing).
#[derive(Clone, Debug, Default)]
pub struct Stats {
    pub decisions: u64,
    pub changes: u64,
    pub unchanged: u64,
    pub at_min: u64,
    pub at_max: u64,
    /// Decisions where the winning rule's exact quotient is not an integer: a build that
    /// floors, or rounds to nearest, commits another count there.
    pub ceil_differs_from_floor: u64,
}

impl Stats {
    pub fn add(&mut self, o: &Stats) {
        self.decisions += o.decisions;
        self.changes += o.changes;
        self.unchanged += o.unchanged;
        self.at_min += o.at_min;
        self.at_max += o.at_max;
        self.ceil_differs_from_floor += o.ceil_differs_from_floor;
    }
}

fn div_ceil_i(a: i64, b: u64) -> u64 {
    if a <= 0 { 0 } else { (a as u64).div_ceil(b) }
}

/// The count a rule recommends for `n` pods (oracle; spec COR-301/302 in integers). Returns the
/// recommendation and whether its exact quotient was a whole number.
pub fn recommend(rule: &Rule, n: u32, inp: &Inputs, idx: usize) -> (u64, bool) {
    let n = n as usize;
    match rule {
        Rule::Cpu(t) => {
            let used: u64 = inp.cpu[..n].iter().sum();
            let num = used * 100;
            let den = CPU_REQUEST_MILLI * t;
            (num.div_ceil(den), num % den == 0)
        }
        Rule::Mem(t) => {
            let used: u64 = inp.mem[..n].iter().sum();
            let num = used as u128 * 100;
            let den = MEM_REQUEST as u128 * *t as u128;
            (num.div_ceil(den) as u64, num % den == 0)
        }
        Rule::Ext {
            target,
            total,
            per_pod,
            ..
        } => {
            let v = &inp.vals[&idx];
            if *per_pod {
                // All `n` pods report: the mean of n samples times n is their sum.
                let sum: i64 = v[..n].iter().sum();
                (
                    div_ceil_i(sum, *target),
                    sum >= 0 && sum as u64 % target == 0,
                )
            } else if *total {
                (
                    div_ceil_i(v[0], *target),
                    v[0] >= 0 && v[0] as u64 % target == 0,
                )
            } else {
                let num = n as i64 * v[0];
                (
                    div_ceil_i(num, *target),
                    num >= 0 && num as u64 % target == 0,
                )
            }
        }
        Rule::Scraped { target, .. } => {
            let sum: i64 = inp.vals[&idx][..n].iter().sum();
            (
                div_ceil_i(sum, *target),
                sum >= 0 && sum as u64 % target == 0,
            )
        }
    }
}

/// `clamp(max over rules, min, max)`.
pub fn oracle(case: &Case, n: u32, inp: &Inputs, stats: Option<&mut Stats>) -> u32 {
    let mut best = 0u64;
    let mut whole = true;
    for (i, r) in case.rules.iter().enumerate() {
        let (rec, w) = recommend(r, n, inp, i);
        if rec > best {
            best = rec;
            whole = w;
        } else if rec == best {
            whole &= w;
        }
    }
    let want = clamp(best, case.min as u64, case.max as u64) as u32;
    if let Some(s) = stats {
        s.decisions += 1;
        if want == n {
            s.unchanged += 1;
        } else {
            s.changes += 1;
        }
        if want == case.min {
            s.at_min += 1;
        }
        if want == case.max {
            s.at_max += 1;
        }
        if !whole && best as u32 == want {
            s.ceil_differs_from_floor += 1;
        }
    }
    want
}

/// A random round of inputs for `n` pods (`max` slots are set so later pods start with values).
pub fn gen_inputs(rng: &mut Rng, case: &Case, n: u32, exact: bool) -> Inputs {
    let slots = case.max as usize;
    let mut inp = Inputs::default();
    inp.cpu = vec![0; slots];
    inp.mem = vec![0; slots];
    for s in 0..slots {
        inp.cpu[s] = rng.below(2 * CPU_REQUEST_MILLI + 1);
        inp.mem[s] = rng.below(MEM_REQUEST * 3 / 2 + 1);
    }
    for (i, r) in case.rules.iter().enumerate() {
        match r {
            Rule::Cpu(t) => {
                if exact {
                    // Exactly at the target: every pod uses `t` percent of its request.
                    inp.cpu = vec![CPU_REQUEST_MILLI * t / 100; slots];
                }
            }
            Rule::Mem(t) => {
                if exact {
                    inp.mem = vec![MEM_REQUEST * t / 100; slots];
                }
            }
            Rule::Ext {
                target,
                total,
                per_pod,
                ..
            } => {
                let span = target * (case.max as u64 + 3);
                let mut v = Vec::new();
                if *per_pod {
                    for _ in 0..slots {
                        v.push(rng.below(span / n.max(1) as u64 + 1) as i64);
                    }
                } else if exact {
                    v.push(if *total {
                        (*target * n as u64) as i64
                    } else {
                        *target as i64
                    });
                } else {
                    let mut x = rng.below(span + 1) as i64;
                    // A negative sample is a legal value that recommends nothing.
                    if rng.chance(0.04) {
                        x = -(rng.below(500) as i64) - 1;
                    }
                    v.push(x);
                }
                inp.vals.insert(i, v);
            }
            Rule::Scraped { target, .. } => {
                let span = target * (case.max as u64 + 3);
                let v = (0..slots)
                    .map(|_| rng.below(span / n.max(1) as u64 + 1) as i64)
                    .collect();
                inp.vals.insert(i, v);
            }
        }
    }
    inp
}

/// Sets what pods report and what producers push for this round. `noisy`: per-pod pushes go
/// through random controllers, are repeated and interleaved with older samples that must lose.
pub async fn apply_inputs(lab: &Lab, case: &Case, inp: &Inputs, rng: &mut Rng, noisy: bool) {
    for s in 0..case.max as usize {
        lab.cpu_of(&case.id, s as u32, inp.cpu[s]);
        lab.mem_of(&case.id, s as u32, inp.mem[s]);
    }
    // A pod that the last scale-down stopped is still listed for a moment and is refused as a
    // target of a push once gone: wait for exactly the committed count.
    let mut ids = lab.pod_ids(&case.id).await;
    for _ in 0..100 {
        if ids.len() == case.n as usize {
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
        ids = lab.pod_ids(&case.id).await;
    }
    for (i, r) in case.rules.iter().enumerate() {
        match r {
            Rule::Ext { name, per_pod, .. } => {
                let v = &inp.vals[&i];
                if !*per_pod {
                    let node = rng.below(lab.controllers.max(1) as u64) as usize;
                    lab.push_via(node, &case.id, name, v[0] as f64, None, None)
                        .await
                        .ok();
                    continue;
                }
                let ts = now_ms_i64();
                let mut sends: Vec<(usize, f64, i64)> = Vec::new();
                for (slot, id) in ids.iter().enumerate() {
                    let _ = id;
                    sends.push((slot, v[slot] as f64, ts));
                    if noisy {
                        for _ in 0..rng.below(3) {
                            sends.push((slot, v[slot] as f64, ts)); // a retry of the same sample
                        }
                        for _ in 0..rng.below(3) {
                            // Older than the final sample, other value: must never win.
                            let older = ts - 500 - rng.below(5_000) as i64;
                            sends.push((slot, rng.below(100_000) as f64, older));
                        }
                    }
                }
                // Random order.
                for k in (1..sends.len()).rev() {
                    let j = rng.below(k as u64 + 1) as usize;
                    sends.swap(k, j);
                }
                for (slot, value, at) in sends {
                    let node = rng.below(lab.controllers.max(1) as u64) as usize;
                    lab.push_via(node, &case.id, name, value, Some(&ids[slot]), Some(at))
                        .await
                        .ok();
                }
            }
            Rule::Scraped { name, .. } => {
                for s in 0..case.max as usize {
                    let text = format!("# TYPE {name} gauge\n{name} {}\n", inp.vals[&i][s]);
                    lab.c
                        .world
                        .set_metrics(&format!("{}/main/{s}", case.id), Some(&text));
                }
            }
            _ => {}
        }
    }
}

/// Runs `rounds` rounds over `cases` (all apps at once). The apps are deployed at `n` pods with
/// no policy, round 0 is set, then the policy is deployed, so the first decision is made on round
/// 0. Each round: the oracle's count is computed from the committed count and the inputs, the
/// inputs are applied, and every app must reach its oracle count (and stay there when no change
/// is due) with `min <= count <= max` at every sample.
pub async fn run_table(
    lab: &Lab,
    cases: &mut [Case],
    rounds: usize,
    cooldown_ms: u64,
    seed: u64,
    noisy: bool,
) -> Stats {
    let mut rng = Rng::new(seed);
    let mut stats = Stats::default();
    // Fixed counts first, so every app starts at its own n.
    // Every app rests between rounds under its own rules with min = max = its count (`held`):
    // pods then report usage and scraped samples from the start, and a round's inputs, which
    // reach the leader one push at a time, meet no decision. A round makes exactly one: the real
    // policy is deployed, the app moves from n to the oracle's count, and the app is held there
    // before its new pods' own values can start a second decision.
    let fixed: Vec<Value> = cases
        .iter()
        .map(|c| with_scale(c.app(), c.held(cooldown_ms)).build())
        .collect();
    lab.api().deploy_batch(fixed).await.ok();
    for c in cases.iter() {
        lab.wait_running(&c.id, c.n as u64, 120).await;
    }
    for round in 0..rounds {
        let mut want = Vec::new();
        for c in cases.iter() {
            let exact = rng.chance(0.2);
            let inp = gen_inputs(&mut rng, c, c.n, exact);
            want.push(oracle(c, c.n, &inp, Some(&mut stats)));
            apply_inputs(lab, c, &inp, &mut rng, noisy).await;
        }
        // Every pod reports the new values (usage is sampled every 250 ms).
        tokio::time::sleep(Duration::from_millis(1_500)).await;
        let pols: Vec<Value> = cases
            .iter()
            .map(|c| with_scale(c.app(), c.policy(cooldown_ms)).build())
            .collect();
        lab.api().deploy_batch(pols).await.ok();
        let start = Instant::now();
        let mut pending: Vec<usize> = (0..cases.len()).collect();
        let mut held_at_want: Vec<usize> = Vec::new();
        loop {
            let mut still = Vec::new();
            let mut hold_now: Vec<Value> = Vec::new();
            for &i in &pending {
                let c = &cases[i];
                let got = lab.try_desired(&c.id).await;
                if let Some(g) = got {
                    assert!(
                        (c.min..=c.max).contains(&(g as u32)),
                        "{}: count {g} left [{}, {}]",
                        c.id,
                        c.min,
                        c.max
                    );
                }
                if got != Some(want[i] as u64) {
                    still.push(i);
                } else if want[i] != c.n {
                    let mut moved = c.clone();
                    moved.n = want[i];
                    hold_now.push(with_scale(moved.app(), moved.held(cooldown_ms)).build());
                    held_at_want.push(i);
                }
            }
            if !hold_now.is_empty() {
                lab.api().deploy_batch(hold_now).await.ok();
            }
            // An app due no change stays on its real policy for the window below.
            pending = still;
            if pending.is_empty() {
                break;
            }
            if start.elapsed() > secs(60) {
                let mut rows: Vec<String> = Vec::new();
                for &i in &pending {
                    rows.push(format!(
                        "{} (n {}, [{}, {}], {:?}): want {}, has {:?}",
                        cases[i].id,
                        cases[i].n,
                        cases[i].min,
                        cases[i].max,
                        cases[i].rules,
                        want[i],
                        lab.try_desired(&cases[i].id).await
                    ));
                }
                panic!(
                    "round {round}: {} apps off the oracle:\n{}",
                    rows.len(),
                    rows.join("\n")
                );
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        // Apps that were due no change: look again after a few evaluations (a spurious decision
        // shows within them).
        tokio::time::sleep(Duration::from_millis(1_200)).await;
        for (i, c) in cases.iter_mut().enumerate() {
            let got = lab.try_desired(&c.id).await;
            assert_eq!(
                got,
                Some(want[i] as u64),
                "round {round}: {} left its oracle count {} ({:?}, n {})",
                c.id,
                want[i],
                c.rules,
                c.n
            );
            c.n = want[i];
        }
        let _ = held_at_want;
        let rest: Vec<Value> = cases
            .iter()
            .map(|c| with_scale(c.app(), c.held(cooldown_ms)).build())
            .collect();
        lab.api().deploy_batch(rest).await.ok();
        for c in cases.iter() {
            lab.wait_running(&c.id, c.n as u64, 120).await;
        }
        // Let every pod of the new count report once before the next load is set.
        tokio::time::sleep(Duration::from_millis(600)).await;
    }
    stats
}

// ───────────────────────────── the decision clock ─────────────────────────────

/// The leader's committed snapshot of a real cluster plus a hand-built metrics store: asks
/// `scaling::autoscale` what it would commit at a time of the test's choosing.
pub struct DecisionBench {
    pub snap: ClusterSnapshot,
    pub metrics: Metrics,
    pub memory: AutoscaleMemory,
}

/// The committed snapshot of the leader of `lab`.
pub async fn leader_snapshot(lab: &Lab) -> ClusterSnapshot {
    let leader = lab.leader().await;
    lab.c.nodes[leader]
        .cluster()
        .group_state()
        .expect("the leader is a voter")
        .snapshot()
        .expect("snapshot")
}

impl DecisionBench {
    pub async fn new(lab: &Lab) -> DecisionBench {
        DecisionBench {
            snap: leader_snapshot(lab).await,
            metrics: Metrics::default(),
            memory: AutoscaleMemory::default(),
        }
    }

    /// The same snapshot with an empty metrics store and no cooldown memory.
    pub fn fresh(&self) -> DecisionBench {
        DecisionBench {
            snap: self.snap.clone(),
            metrics: Metrics::default(),
            memory: AutoscaleMemory::default(),
        }
    }

    /// Replaces the policy of `app` (and its current count).
    pub fn set_policy(&mut self, app: &str, pol: Autoscaling, replicas: u32) {
        let pod = self
            .snap
            .pods
            .iter_mut()
            .find(|(a, _, _)| a == app)
            .expect("the app is in the snapshot");
        pod.1.autoscaling = Some(pol);
        pod.1.replicas = replicas;
    }

    pub fn replicas(&self, app: &str) -> u32 {
        self.snap
            .pods
            .iter()
            .find(|(a, _, _)| a == app)
            .map(|p| p.1.replicas)
            .expect("app")
    }

    /// The active pod ids of `app` by slot.
    pub fn pod_ids(&self, app: &str) -> Vec<String> {
        let mut v: Vec<(u32, String)> = self
            .snap
            .allocations
            .iter()
            .filter(|a| a.instance.app == app)
            .map(|a| (a.instance.ordinal, scaling::pod_id(a)))
            .collect();
        v.sort();
        v.into_iter().map(|p| p.1).collect()
    }

    /// An app-wide sample of `name` taken at `at`.
    pub fn push_global(&mut self, app: &str, name: &str, value: f64, at: i64) {
        self.metrics.custom.insert(
            (
                app.to_string(),
                scaling::MAIN_POD.to_string(),
                name.to_string(),
            ),
            (value, at),
        );
    }

    /// A sample of one pod.
    pub fn push_pod(&mut self, app: &str, pod_id: &str, name: &str, value: f64, at: i64) {
        self.metrics.custom.insert(
            (app.to_string(), pod_id.to_string(), name.to_string()),
            (value, at),
        );
    }

    /// Usage of every active instance of `app` (millicores of CPU) taken at `at`.
    pub fn usage_all(&mut self, app: &str, cpu_milli: u64, at: i64) {
        self.usage_slots(app, None, cpu_milli, at);
    }

    /// Usage of the instances of `app` whose slot is below `below` (all when `None`).
    pub fn usage_slots(&mut self, app: &str, below: Option<u32>, cpu_milli: u64, at: i64) {
        let ids: Vec<InstanceId> = self
            .snap
            .allocations
            .iter()
            .filter(|a| a.instance.app == app && below.is_none_or(|b| a.instance.ordinal < b))
            .map(|a| a.instance.clone())
            .collect();
        for i in ids {
            self.metrics.usage.insert(
                i,
                nabedra_container_apps::types::Usage {
                    at,
                    cpu_milli,
                    ..Default::default()
                },
            );
        }
    }

    /// What the autoscaler commits for `app` at `now` (`None`: no change). Updates the cooldown
    /// memory and the snapshot's count as a commit would.
    pub fn decide(&mut self, app: &str, now: i64) -> Option<u32> {
        let cmds = scaling::autoscale(&self.snap, &self.metrics, &mut self.memory, now);
        let mut out = None;
        for c in cmds {
            if let Command::ScalePod {
                app: a, replicas, ..
            } = c
            {
                if a == app {
                    out = Some(replicas);
                    if let Some(p) = self.snap.pods.iter_mut().find(|(x, _, _)| *x == a) {
                        p.1.replicas = replicas;
                    }
                }
            }
        }
        out
    }
}

/// An `Autoscaling` as `/v2` would store it.
pub fn pol(min: u32, max: u32, rules: Vec<Metric>, up: &str, down: &str) -> Autoscaling {
    Autoscaling {
        min_replicas: min,
        max_replicas: max,
        metrics: rules,
        cooldown: down.to_string(),
        scale_up_cooldown: Some(up.to_string()),
        ..Default::default()
    }
}

pub fn ext_total(name: &str, target: f64, max_age_ms: i64) -> Metric {
    Metric::Custom {
        name: name.into(),
        target,
        aggregation: ScaleAggregation::Total,
        source: ScaleSource::External,
        max_age: Some(max_age_ms),
    }
}

// ───────────────────────────── capacity fleets ─────────────────────────────

/// The three timings of the plan at their documented defaults (grace 30 s), with the repeat and
/// the idle clock out of the way (a test that wants the idle clock sets its own).
pub const DEFAULT_GRACE: crate::cap::Timing = crate::cap::Timing {
    grace: Duration::from_secs(30),
    repeat: Duration::from_secs(600),
    idle: Duration::from_secs(600),
};

/// A fleet like `hh::fleet` (a roomy controller for the handler pods) whose daemons also trust
/// the test CA and may deliver webhooks to the loopback receivers of the test (`cw::hooks`).
pub async fn hook_fleet(
    lane_no: usize,
    ctl: crate::mach::Spec,
    workers: Vec<crate::mach::Spec>,
    t: crate::cap::Timing,
) -> crate::mach::Fleet {
    use nabedra_container_apps::types::ReserveRequest;
    crate::mach::set_first_id(crate::hh::FIRST_ID);
    let mut specs = vec![ctl; 3];
    specs.extend(workers);
    let mut f = crate::mach::Fleet::empty(lane_no, specs.len(), true).await;
    for n in f.c.nodes.iter_mut() {
        n.cfg.capacity_grace = t.grace;
        n.cfg.capacity_repeat = t.repeat;
        n.cfg.idle_after = t.idle;
        crate::cw::hooks(&mut n.cfg);
    }
    f.init0(ReserveRequest::default()).await;
    f.join_controller(1, ReserveRequest::default()).await;
    f.join_controller(2, ReserveRequest::default()).await;
    f.c.wait_voters(3).await;
    crate::cap::set_config(&f, "idle_after", 600_000).await;
    for i in 3..specs.len() {
        f.join_worker(i, ReserveRequest::default()).await;
    }
    f.inject_all(&specs, 0).await;
    crate::cap::apply_timing(&f, t).await;
    f
}

/// Asserts that no `capacity.needed` exists until `until` has passed since `from`.
pub async fn no_needed_until(api: &V2, from: Instant, until: Duration, what: &str) {
    while from.elapsed() < until {
        let e = crate::cap::events_try(api, &["capacity.needed"])
            .await
            .unwrap_or_default();
        assert!(
            e.is_empty(),
            "{what}: capacity.needed after {:?}: {:?}",
            from.elapsed(),
            crate::cap::brief(&e)
        );
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

/// Commit time (Unix ms) of an event.
pub fn ev_ts(e: &Value) -> i64 {
    e["timestamp"].as_i64().expect("event timestamp")
}

/// Removes the apps of `cases` and waits until none of their containers runs (the pod addresses
/// of a machine are 254; a table of many apps hands them back before the next one starts).
pub async fn remove_cases(lab: &Lab, cases: &[Case]) {
    for c in cases {
        let _ = lab.api().remove_app(&c.id).await;
    }
    for c in cases {
        let prefix = format!("{}/", c.id);
        crate::support::wait_until(secs(90), &format!("the pods of {} are gone", c.id), || {
            let gone = lab.c.world.running_of(&prefix).is_empty();
            async move { gone.then_some(()) }
        })
        .await;
    }
}
