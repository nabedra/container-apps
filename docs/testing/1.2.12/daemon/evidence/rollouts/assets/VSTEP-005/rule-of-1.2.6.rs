// from trial.rs
const CAREFUL: u64 = 2_000;
// from trial.rs
const ENOUGH: u64 = 3;
// from trial.rs
const CHANCE: f64 = 1e-5;
// from trial.rs
const NORMAL: f64 = 0.01;
// from trial.rs
const SLOT: u64 = 100;
// from trial.rs
fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}
// from trial.rs
fn by_chance(asked: u64, broken: u64, share: f64) -> f64 {
    let (n, k) = (asked as f64, broken as f64);
    if share >= 1.0 || k <= n * share {
        return 1.0;
    }
    let mut term = (ln_factorial(n) - ln_factorial(k) - ln_factorial(n - k)
        + k * share.ln()
        + (n - k) * (1.0 - share).ln())
    .exp();
    let (mut sum, mut at) = (0.0, k);
    let odds = share / (1.0 - share);
    // Above the mean each term is smaller than the one before.
    while term > sum * 1e-6 && sum < CHANCE {
        sum += term;
        term *= (n - at) / (at + 1.0) * odds;
        at += 1.0;
    }
    sum
}
// from rule.rs
pub(super) fn ln_factorial(n: f64) -> f64 {
    if n < 16.0 {
        return (2..=n as u32).map(|i| f64::from(i).ln()).sum();
    }
    n * n.ln() - n + 0.5 * (std::f64::consts::TAU * n).ln() + 1.0 / (12.0 * n)
}
// around it
impl Trial {
// from trial.rs
    fn old(&self) -> (u64, u64) {
        (self.old_asked.load(Relaxed), self.old_broken.load(Relaxed))
    }
// from trial.rs
    fn compared(&self, tally: &Tally) -> (u64, u64) {
        let old = self.old();
        (
            tally.before.0 + old.0.saturating_sub(tally.old_skipped.0),
            tally.before.1 + old.1.saturating_sub(tally.old_skipped.1),
        )
    }
// from trial.rs
    fn counted(&self, broke: Option<Broke>) {
        let mut tally = lock(&self.tally);
        let now = clock::now();
        let broken = u64::from(broke.is_some());
        tally.asked += 1;
        tally.broken += broken;
        let stamp = now / SLOT;
        let slots = tally.slots.len() as u64;
        let slot = &mut tally.slots[(stamp % slots) as usize];
        if slot.0 != stamp {
            *slot = (stamp, 0, 0);
        }
        slot.1 += 1;
        slot.2 += broken;
        let Some(broke) = broke else {
            drop(tally);
            self.answered.store(true, Relaxed);
            return;
        };
        tally.broke(broke);
        let whole = (
            tally.asked.saturating_sub(tally.skipped.0),
            tally.broken.saturating_sub(tally.skipped.1),
        );
        let last = tally
            .slots
            .iter()
            .filter(|(at, ..)| stamp.saturating_sub(*at) < slots)
            .fold((0, 0), |sum, (_, asked, broken)| {
                (sum.0 + asked, sum.1 + broken)
            });
        let old = self.compared(&tally);
        let share = (old.1 as f64 / old.0.max(1) as f64).max(NORMAL);
        let clear = |(asked, broken): (u64, u64)| {
            broken >= ENOUGH && by_chance(asked, broken, share) < CHANCE
        };
        if clear(whole) || clear(last) {
            self.fail(&tally);
        }
        drop(tally);
        self.news.notify_one();
    }
// around it
}
