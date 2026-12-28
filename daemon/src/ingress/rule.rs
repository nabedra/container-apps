//! (1.2.12) When a new version has to go during a step of a rollout
//! (plans/1.2.12/gradual-rollouts.md, "The failure rule for hours").
//!
//! A step can last for days, and the question is asked at every request that breaks. So chance has
//! to explain what broke less than once in 10⁹ times, or it would get there by itself. The version
//! before runs beside the new one: both are compared over the same time, and a database that fails
//! under both of them stops nothing.
//!
//! The time is an argument, in milliseconds that never go back, so that a check can drive the rule
//! with a clock of its own.

use serde::{Deserialize, Serialize};

/// Fewer broken requests than this say nothing.
const ENOUGH: u64 = 3;
/// Chance explains what broke less often than this.
const CHANCE: f64 = 1e-9;
/// The share that may break at any version.
const NORMAL: f64 = 0.01;
/// The windows beside the whole step (ms). A version that breaks after a good hour shows in the
/// short one, one that breaks a little more than the version before in the long ones.
const WINDOWS: [u64; 2] = [10_000, 300_000];
/// The parts of a window. It moves on by one of them at a time.
const SLOTS: usize = 100;
/// With so many broken requests in the short window the next one changes little, and the question
/// is asked again only after a pause (ms): thousands may break each second.
const MANY: u64 = 100;
const PAUSE: u64 = 50;

/// The requests of one version, and how many of them broke.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Counts {
    pub asked: u64,
    pub broken: u64,
}

/// The two versions over the same time.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Both {
    pub new: Counts,
    pub old: Counts,
}

impl Both {
    fn count(&mut self, new: bool, broke: bool) {
        let version = if new { &mut self.new } else { &mut self.old };
        version.asked += 1;
        version.broken += u64::from(broke);
    }

    fn add(&mut self, other: &Both) {
        self.new.asked += other.new.asked;
        self.new.broken += other.new.broken;
        self.old.asked += other.old.asked;
        self.old.broken += other.old.broken;
    }

    fn remove(&mut self, other: &Both) {
        self.new.asked -= other.new.asked;
        self.new.broken -= other.new.broken;
        self.old.asked -= other.old.asked;
        self.old.broken -= other.old.broken;
    }

    /// Whether the new version clearly breaks more requests.
    fn clear(&self) -> bool {
        self.new.broken >= ENOUGH && self.more_than_normal() && self.more_than_before()
    }

    /// Binomial: as many or more would break where `NORMAL` does.
    fn more_than_normal(&self) -> bool {
        let (n, k) = (self.new.asked as f64, self.new.broken as f64);
        let first = ln_choose(n, k) + k * NORMAL.ln() + (n - k) * (1.0 - NORMAL).ln();
        let odds = NORMAL / (1.0 - NORMAL);
        rare(first, |i| (n - k - i) / (k + i + 1.0) * odds)
    }

    /// Fisher's exact test, one-sided: of the requests that broke at either version, as many or
    /// more would have gone to the new one if the version made no difference.
    fn more_than_before(&self) -> bool {
        let (n, k) = (self.new.asked as f64, self.new.broken as f64);
        let (m, j) = (self.old.asked as f64, self.old.broken as f64);
        let first = ln_choose(n, k) + ln_choose(m, j) - ln_choose(n + m, k + j);
        rare(first, |i| {
            (n - k - i) * (j - i) / ((k + i + 1.0) * (m - j + i + 1.0))
        })
    }
}

/// Whether the tail of a distribution adds up to less than [`CHANCE`]: its first term is
/// `e^first`, and the term after the `i`th is `ratio(i)` times that one. The ratios only fall, so
/// what is left is always less than a geometric series, and a few terms decide.
fn rare(first: f64, ratio: impl Fn(f64) -> f64) -> bool {
    let (mut term, mut sum, mut i) = (first.exp(), 0.0, 0.0);
    loop {
        let next = ratio(i);
        sum += term;
        // The terms still grow: the tail has the middle of the distribution in it.
        if next >= 1.0 || sum >= CHANCE {
            return false;
        }
        if sum + term * next / (1.0 - next) < CHANCE {
            return true;
        }
        term *= next;
        i += 1.0;
    }
}

fn ln_choose(n: f64, k: f64) -> f64 {
    ln_factorial(n) - ln_factorial(k) - ln_factorial(n - k)
}

/// ln(n!), by Stirling's series. With 10¹⁰ requests the error of a chance is still below a
/// thousandth of it.
pub(super) fn ln_factorial(n: f64) -> f64 {
    if n < 16.0 {
        return (2..=n as u32).map(|i| f64::from(i).ln()).sum();
    }
    n * n.ln() - n + 0.5 * (std::f64::consts::TAU * n).ln() + 1.0 / (12.0 * n)
}

/// What was counted in the last while.
struct Window {
    /// How long one slot is (ms).
    slot: u64,
    /// The number of the slot that fills: the time divided by `slot`.
    now: u64,
    slots: [Both; SLOTS],
    sum: Both,
}

impl Window {
    fn new(length: u64) -> Self {
        Window {
            slot: length / SLOTS as u64,
            now: 0,
            slots: [Both::default(); SLOTS],
            sum: Both::default(),
        }
    }

    /// Leaves out what is too old by now.
    fn go_to(&mut self, now: u64) {
        let to = now / self.slot;
        for at in (self.now + 1..=to).take(SLOTS) {
            let gone = std::mem::take(&mut self.slots[at as usize % SLOTS]);
            self.sum.remove(&gone);
        }
        self.now = self.now.max(to);
    }

    fn count(&mut self, new: bool, broke: bool) {
        self.slots[self.now as usize % SLOTS].count(new, broke);
        self.sum.count(new, broke);
    }

    /// How long ago each slot began, and what is in it.
    fn held(&self, now: u64) -> Vec<(u64, Both)> {
        (0..SLOTS as u64)
            .filter_map(|age| {
                let at = self.now.checked_sub(age)?;
                let both = self.slots[at as usize % SLOTS];
                (both != Both::default()).then(|| (now.saturating_sub(at * self.slot), both))
            })
            .collect()
    }

    fn resume(&mut self, held: &[(u64, Both)], now: u64) {
        self.go_to(now);
        for (age, both) in held {
            let at = now.saturating_sub(*age) / self.slot;
            if self.now - at < SLOTS as u64 {
                self.slots[at as usize % SLOTS].add(both);
                self.sum.add(both);
            }
        }
    }
}

/// The rule for one step. Another share begins with a new one: over a time with two shares, what
/// broke at both versions alike would not be spread alike.
pub struct Rule {
    whole: Both,
    windows: [Window; 2],
    /// When the question was asked last.
    asked: u64,
}

/// A [`Rule`] on its way to another process, with ages instead of times.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct Held {
    pub whole: Both,
    pub windows: Vec<Vec<(u64, Both)>>,
}

impl Default for Rule {
    fn default() -> Self {
        Rule {
            whole: Both::default(),
            windows: WINDOWS.map(Window::new),
            asked: 0,
        }
    }
}

impl Rule {
    /// Counts one request that has ended, at the new version or at the one before. Whether the new
    /// version has to go: that shows only when a request to it breaks.
    pub fn count(&mut self, new: bool, broke: bool, now: u64) -> bool {
        self.whole.count(new, broke);
        for window in &mut self.windows {
            window.go_to(now);
            window.count(new, broke);
        }
        if !new || !broke {
            return false;
        }
        if self.windows[0].sum.new.broken > MANY && now.saturating_sub(self.asked) < PAUSE {
            return false;
        }
        self.asked = now;
        self.whole.clear() || self.windows.iter().any(|w| w.sum.clear())
    }

    pub fn held(&self, now: u64) -> Held {
        Held {
            whole: self.whole,
            windows: self.windows.iter().map(|w| w.held(now)).collect(),
        }
    }

    pub fn resume(held: &Held, now: u64) -> Self {
        let mut rule = Rule {
            whole: held.whole,
            ..Rule::default()
        };
        for (window, held) in rule.windows.iter_mut().zip(&held.windows) {
            window.resume(held, now);
        }
        rule
    }
}
