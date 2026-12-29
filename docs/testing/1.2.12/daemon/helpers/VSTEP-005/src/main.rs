//! VSTEP-005: drives the daemon's own rule for a step of a rollout
//! (`nabedra_container_apps::ingress::rule::Rule`) with simulated requests and a simulated clock.
//!
//!     vstep-005 rules SEED THREADS RUNS PART OUT    criteria (1) to (4) and the negative control
//!     vstep-005 cost                                criterion (5), with nothing else on the machine
//!     vstep-005 control                             the text of the rule of 1.2.6 that runs here
//!
//! The record has 100 RUNS and all of the time, which is PART 1. Less is for trying the program.

mod control;
mod cost;
mod requests;

use nabedra_container_apps::ingress::rule::Rule;
use requests::Requests;
use std::fmt::Write;
use std::sync::Mutex;
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};

/// The daemon's clock does not start at zero either (`ingress/clock.rs`).
const START: u64 = 1 << 40;
const MINUTE: f64 = 60.0;
const HOUR: f64 = 60.0 * MINUTE;

/// From a second of the rollout on: which part of the requests breaks, at each version.
#[derive(Clone, Copy)]
struct Phase {
    from: f64,
    new: f64,
    old: f64,
}

struct Rollout {
    criterion: &'static str,
    /// The rule of 1.2.6 instead of the new one.
    control: bool,
    rate: f64,
    share: f64,
    seconds: f64,
    phases: Vec<Phase>,
    seed: u64,
    run: u64,
}

struct Ended {
    /// Second of the rollout.
    stopped: Option<f64>,
    /// As the rule itself counted them: new asked, new broken, old asked, old broken.
    counts: [u64; 4],
}

enum Judge {
    Hours(Box<Rule>),
    TenSeconds(Box<control::Trial>),
}

impl Rollout {
    fn run(&self) -> Ended {
        let mut requests = Requests::new(self.seed);
        let mut judge = if self.control {
            // It compares with the minute before the rollout as well. These requests are others
            // than those of the rollout, which stay the same for both rules.
            let mut earlier = Requests::new(!self.seed);
            let (mut asked, mut broken) = (0, 0);
            while earlier.wait(self.rate) < MINUTE {
                asked += 1;
                broken += u64::from(earlier.one_in(self.phases[0].old));
            }
            Judge::TenSeconds(Box::new(control::Trial::new((asked, broken))))
        } else {
            Judge::Hours(Box::default())
        };
        let mut stopped = None;
        'rollout: for (i, phase) in self.phases.iter().enumerate() {
            let end = self
                .phases
                .get(i + 1)
                .map_or(self.seconds, |next| next.from);
            loop {
                // Nothing remembers when the last request came, so a phase may begin between two.
                let at = requests.wait_until(self.rate, end);
                let Some(at) = at else { break };
                let new = requests.one_in(self.share);
                let broke = requests.one_in(if new { phase.new } else { phase.old });
                let now = START + (at * 1000.0) as u64;
                let stops = match &mut judge {
                    Judge::Hours(rule) => rule.count(new, broke, now),
                    Judge::TenSeconds(trial) => trial.count(new, broke, now),
                };
                if stops {
                    stopped = Some(at);
                    break 'rollout;
                }
            }
        }
        let counts = match judge {
            Judge::Hours(rule) => {
                let whole = rule.held(START + (self.seconds * 1000.0) as u64).whole;
                [
                    whole.new.asked,
                    whole.new.broken,
                    whole.old.asked,
                    whole.old.broken,
                ]
            }
            Judge::TenSeconds(trial) => trial.counts(),
        };
        Ended { stopped, counts }
    }

    fn line(&self, ended: &Ended) -> String {
        let phases: Vec<String> = self
            .phases
            .iter()
            .map(|p| format!("{:.3}:{}/{}", p.from, p.new, p.old))
            .collect();
        let stopped = ended.stopped.map_or("-".into(), |at| format!("{at:.3}"));
        let [a, b, c, d] = ended.counts;
        format!(
            "{}\t{}\t{}\t{}\t{}\t{:016x}\t{stopped}\t{a}\t{b}\t{c}\t{d}\n",
            self.criterion,
            self.rate,
            self.share,
            phases.join(" "),
            self.run,
            self.seed,
        )
    }
}

/// The normal parts of broken requests in (1). (2) takes them in turn outside of its 20 s.
const NORMAL: [f64; 3] = [0.001, 0.01, 0.1];
/// In (3) and (4) the version before is well: 0.1%, as the record says for one of the cases.
const WELL: f64 = 0.001;

/// The cases of (3) and (4): name, requests a second, second at which the version breaks, the part
/// that breaks from then on, and the seconds within which it has to be stopped.
const BAD: [(&str, f64, f64, f64, f64); 5] = [
    ("3 all", 100.0, 0.0, 1.0, 5.0),
    ("3 30%", 100.0, 0.0, 0.3, 30.0),
    ("3 5%", 100.0, 0.0, 0.05, 6.0 * MINUTE),
    ("3 later", 100.0, HOUR, 1.0, 6.0),
    ("4 slow", 1.0, 0.0, 1.0, 10.0 * MINUTE),
];

fn rollouts(seed: u64, runs: u64, part: f64) -> Vec<Rollout> {
    let same = |from: f64, broken: f64| Phase {
        from,
        new: broken,
        old: broken,
    };
    let mut all = Vec::new();
    // Each rollout has its own seed, made of the written one, its criterion, case and run.
    let own = |criterion: u64, case: usize, run: u64| {
        requests::mixed(requests::mixed(requests::mixed(seed) ^ criterion) ^ case as u64) ^ run
    };
    for control in [false, true] {
        for (case, (share, normal)) in [0.05, 0.5]
            .into_iter()
            .flat_map(|share| NORMAL.map(|normal| (share, normal)))
            .enumerate()
        {
            all.extend((0..runs).map(|run| Rollout {
                criterion: if control { "control" } else { "1" },
                control,
                rate: 200.0,
                share,
                seconds: 24.0 * HOUR * part,
                phases: vec![same(0.0, normal)],
                seed: own(1, case, run),
                run,
            }));
        }
    }
    all.extend((0..runs).map(|run| {
        let seed = own(2, 0, run);
        let seconds = 2.0 * HOUR * part;
        // Any 20 s of the two hours.
        let from = Requests::new(!seed).uniform() * (seconds - 20.0);
        let normal = NORMAL[run as usize % 3];
        Rollout {
            criterion: "2",
            control: false,
            rate: 100.0,
            share: 0.05,
            seconds,
            phases: vec![
                same(0.0, normal),
                same(from, 1.0),
                same(from + 20.0, normal),
            ],
            seed,
            run,
        }
    }));
    for (case, (criterion, rate, from, breaks, _)) in BAD.into_iter().enumerate() {
        all.extend((0..runs).map(|run| {
            let from = from * part;
            let mut phases = vec![same(0.0, WELL)];
            if from == 0.0 {
                phases.clear();
            }
            phases.push(Phase {
                from,
                new: breaks,
                old: WELL,
            });
            Rollout {
                criterion,
                control: false,
                rate,
                share: 0.05,
                // Long enough to see by how much one is late.
                seconds: from + HOUR,
                phases,
                seed: own(3, case, run),
                run,
            }
        }));
    }
    all
}

fn verdict(ok: bool) -> &'static str {
    if ok { "PASS" } else { "FAIL" }
}

fn summary(all: &[(Rollout, Ended)], runs: u64) -> String {
    let mut out = String::new();
    let of = |criterion: &str| {
        let criterion = criterion.to_string();
        all.iter().filter(move |(r, _)| r.criterion == criterion)
    };
    for (criterion, what, limit) in [
        ("1", "the rule of the product", "at most 1"),
        (
            "control",
            "the rule of 1.2.6, the same requests",
            "at least 60",
        ),
    ] {
        writeln!(out, "({criterion}) good versions, {what}").unwrap();
        for share in [0.05, 0.5] {
            for normal in NORMAL {
                let these: Vec<_> = of(criterion)
                    .filter(|(r, _)| r.share == share && r.phases[0].new == normal)
                    .collect();
                let stopped = these.iter().filter(|(_, e)| e.stopped.is_some()).count();
                let sum = |i: usize| these.iter().map(|(_, e)| e.counts[i]).sum::<u64>();
                writeln!(
                    out,
                    "  share {:>2}%, {:>4}% break: {stopped:>3} of {} stopped. {:>13} requests counted, {:.3}% to the new version, broken {:.4}% new and {:.4}% old",
                    share * 100.0,
                    normal * 100.0,
                    these.len(),
                    sum(0) + sum(2),
                    100.0 * sum(0) as f64 / (sum(0) + sum(2)) as f64,
                    100.0 * sum(1) as f64 / sum(0) as f64,
                    100.0 * sum(3) as f64 / sum(2) as f64,
                )
                .unwrap();
            }
        }
        let total: u64 = of(criterion)
            .flat_map(|(_, e)| e.counts.iter().step_by(2))
            .sum();
        let stopped = of(criterion).filter(|(_, e)| e.stopped.is_some()).count();
        let ok = if criterion == "1" {
            stopped <= 1
        } else {
            stopped >= 60
        };
        writeln!(
            out,
            "  {stopped} of {} stopped ({limit}), {total} requests: {}",
            of(criterion).count(),
            verdict(ok)
        )
        .unwrap();
    }
    let stopped = of("2").filter(|(_, e)| e.stopped.is_some()).count();
    let broken: Vec<u64> = of("2").map(|(_, e)| e.counts[1] + e.counts[3]).collect();
    writeln!(
        out,
        "(2) everything breaks at both versions for 20 s: {stopped} of {} stopped (none), {} to {} broken requests in one: {}",
        broken.len(),
        broken.iter().min().unwrap(),
        broken.iter().max().unwrap(),
        verdict(stopped == 0)
    )
    .unwrap();
    for (criterion, .., within) in BAD {
        let mut took: Vec<f64> = of(criterion)
            .filter_map(|(r, e)| Some(e.stopped? - r.phases.last()?.from))
            .collect();
        took.sort_by(f64::total_cmp);
        let early = took.iter().filter(|t| **t < 0.0).count();
        let good = took.iter().filter(|t| (0.0..=within).contains(*t)).count();
        writeln!(
            out,
            "({criterion}) {good} of {runs} stopped within {within} s, {early} before it broke. Median {:.3} s, longest {:.3} s: {}",
            took.get(took.len() / 2).unwrap_or(&f64::NAN),
            took.last().unwrap_or(&f64::NAN),
            verdict(good as u64 == runs)
        )
        .unwrap();
    }
    out
}

fn rules(seed: u64, threads: usize, runs: u64, part: f64, out: &str) {
    let all = rollouts(seed, runs, part);
    let (next, ended) = (AtomicUsize::new(0), Mutex::new(Vec::new()));
    std::thread::scope(|scope| {
        for _ in 0..threads {
            scope.spawn(|| {
                loop {
                    let at = next.fetch_add(1, Relaxed);
                    let Some(rollout) = all.get(at) else { break };
                    let one = rollout.run();
                    ended.lock().unwrap().push((at, one));
                }
            });
        }
    });
    let mut ended = ended.into_inner().unwrap();
    ended.sort_by_key(|(at, _)| *at);
    let all: Vec<_> = all
        .into_iter()
        .zip(ended.into_iter().map(|(_, e)| e))
        .collect();
    let mut table = String::from(
        "criterion\trate\tshare\tfrom:new/old\trun\tseed\tstopped\tnew\tnew_broken\told\told_broken\n",
    );
    for (rollout, ended) in &all {
        table += &rollout.line(ended);
    }
    std::fs::write(format!("{out}/rollouts.tsv"), table).unwrap();
    let text = format!(
        "seed {seed}, {runs} runs of each case, {part} of the time, {threads} threads\n{}",
        summary(&all, runs)
    );
    std::fs::write(format!("{out}/summary.txt"), &text).unwrap();
    print!("{text}");
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    match args[..] {
        ["rules", seed, threads, runs, part, out] => rules(
            seed.parse().unwrap(),
            threads.parse().unwrap(),
            runs.parse().unwrap(),
            part.parse().unwrap(),
            out,
        ),
        ["cost"] => cost::run(),
        ["control"] => print!("{}", control::TEXT),
        _ => {
            eprintln!("usage: vstep-005 rules SEED THREADS RUNS PART OUT | cost | control");
            std::process::exit(2);
        }
    }
}
