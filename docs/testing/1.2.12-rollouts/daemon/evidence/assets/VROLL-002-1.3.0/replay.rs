//! Sends recorded answers through daemon/src/ingress/trial.rs itself, as it is in two commits. Only the clock, the
//! pool and the types around it are stand-ins. replay.sh builds and runs it.
//!
//! Input: `== TITLE` begins with nothing known, `trial NAME T` puts a new version on trial, and `T NEW STATUS`
//! is an answer, in ms. NEW is 1 for the version on trial. STATUS 0 is a connection closed without an answer.
//! `end` marks the last answer within the ten seconds of the trial.
#![allow(dead_code, unused)]

mod clock {
    use std::sync::atomic::{AtomicU64, Ordering::Relaxed};
    static NOW: AtomicU64 = AtomicU64::new(0);
    pub fn now() -> u64 {
        NOW.load(Relaxed)
    }
    pub fn set(ms: u64) {
        NOW.store((1 << 40) + ms, Relaxed);
    }
}
mod pool {
    pub struct Pod;
    impl Pod {
        pub async fn takes_connections(&self) -> bool {
            true
        }
        pub async fn has_gone(&self) {}
    }
}
mod state {
    pub mod rollout {
        pub const HEALTHY_HOLD_MS: i64 = 10_000;
    }
}
mod types;

macro_rules! version {
    ($name:ident, $rule:literal, $trial:literal) => {
        mod $name {
            use crate::{clock, pool};
            mod steps {
                #[derive(Clone, Copy, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
                pub struct Split {
                    pub at: u64,
                    pub below: u32,
                    pub over: bool,
                }
            }
            #[path = "../protocol.rs"]
            mod protocol;
            #[path = $rule]
            mod rule;
            #[path = $trial]
            mod trial;
            use trial::{Asked, Broke, Trials};

            pub fn run(lines: &[String]) {
                const APP: &str = "app";
                let trials = Trials::default();
                trials.installed(true);
                let (mut on, mut name, mut asked_of, mut broken) = (None, "", 0, 0);
                for line in lines {
                    let word: Vec<&str> = line.split(' ').collect();
                    if word[0] == "trial" {
                        clock::set(word[2].parse().unwrap());
                        // The version before serves now: its trial leaves the table.
                        trials.keep(|_| true, |_| false, |_| true);
                        (name, asked_of, broken) = (word[1], 0, 0);
                        on = Some(trials.trial(APP, name, Default::default(), None, None));
                        trials.installed(false);
                        continue;
                    }
                    clock::set(word[0].parse().unwrap());
                    let (new, status): (bool, u16) = (word[1] == "1", word[2].parse().unwrap());
                    let failed = || on.as_ref().is_some_and(|t| t.has_failed());
                    let was = failed();
                    let mut asked = Asked::new(&trials.past(APP), on.as_ref(), None, new, true, clock::now());
                    if status == 0 {
                        asked.broke(Broke::Closed);
                    } else {
                        asked.answered(hyper::StatusCode::from_u16(status).unwrap());
                    }
                    drop(asked);
                    if new && !was {
                        asked_of += 1;
                        broken += (status == 0 || status >= 500) as u32;
                    }
                    if failed() && !was {
                        let old = trials.hand_over().into_iter().find(|t| t.count.id == name).unwrap();
                        println!("    {name}: STOPPED at {broken} of {asked_of}, old {} of {}", old.old_broken, old.old_asked);
                    } else if word.len() > 3 && !failed() {
                        println!("    {name}: passes, {broken} of {asked_of} broke");
                    }
                }
            }
        }
    };
}
version!(before, "../rule_before.rs", "../trial_before.rs");
version!(after, "../rule_after.rs", "../trial_after.rs");

fn main() {
    let names: Vec<String> = std::env::args().skip(1).collect();
    let input = std::io::read_to_string(std::io::stdin()).unwrap();
    for part in input.split("== ").skip(1) {
        let lines: Vec<String> = part.lines().map(String::from).collect();
        println!("{}", lines[0]);
        println!("  {}", names[0]);
        before::run(&lines[1..]);
        println!("  {}", names[1]);
        after::run(&lines[1..]);
    }
}
