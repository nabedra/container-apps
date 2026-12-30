//! (1.2.6) The trial of a new version, as one ingress process sees it (plans/1.2.6/rollouts.md).
//!
//! The pods of the version before are ready beside the new ones. The new version gets a tenth of
//! the requests, and all of them once two seconds have passed and it has answered one; never more
//! than the part of its pods that is ready. Each answer is counted. When clearly more requests
//! break than at the version before, this process sends it nothing more from the next request on,
//! and says so to the daemon. Nobody else is asked: it works without a controller.
//!
//! (1.2.12) During a rollout with steps [`steps`](super::steps) says who gets the new version, and
//! [`rule`](super::rule) judges it for as long as a step lasts. A slow request then counts and
//! goes on. Once everybody has the new version, the trial above judges it for its ten seconds.

use super::clock;
use super::pool::Pod;
use super::protocol::{History, TakenStep, TakenTrial, TrialCount, TrialWave};
use super::rule::{Rule, ln_factorial};
use super::steps::Split;
use hyper::StatusCode;
use std::collections::BTreeMap;
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering::Relaxed};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use tokio::sync::Notify;

/// So long the new version gets a tenth (ms).
const CAREFUL: u64 = 2_000;
/// No answer for so long is a broken request (ms), where the version before is quick.
const SILENT: u64 = 3_000;
const WINDOW: u64 = crate::state::rollout::HEALTHY_HOLD_MS as u64;
/// Quick is an answer within this time (ms).
const QUICK: u64 = 1_000;
/// Fewer broken requests than this say nothing.
const ENOUGH: u64 = 3;
/// Chance explains what broke less often than this.
const CHANCE: f64 = 1e-5;
/// The share that may break at any version.
const NORMAL: f64 = 0.01;
/// While fewer than [`ENOUGH`] broke at the version before, it counts as one with at least so many
/// answers, of which [`NORMAL`] would be [`ENOUGH`]. Otherwise a few good answers could never show
/// that the new version is worse.
const FEW: u64 = 300;
/// How long a trial that left the table is remembered (ms): its last counts are still told, and it
/// comes back when its only pod is ready again.
const REMEMBERED: u64 = 60_000;

/// One bucket of [`Past`] (ms). Together they are the minute before and the one that fills.
const BUCKET: u64 = 10_000;
/// One slot of [`Tally`] (ms). Together they are the last two seconds.
const SLOT: u64 = 100;
/// (1.2.12) In a step a way to break counts half after so long (ms): the reason is what breaks
/// now, not what always did.
const FADES: u64 = 60_000;

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

// ───────────────────────────── the version that serves ─────────────────────────────

/// Actual outcomes, including the last slow answer even in a bucket still filling.
/// Only completed observations are copied during handover. A cancellation is not a reply.
#[derive(Default)]
pub struct Past(Mutex<Replies>);

#[derive(Default)]
struct Replies {
    buckets: [(u64, u64, u64); 7],
    answer: u64,
    slow: u64,
}

impl Past {
    fn ended(&self, asked_at: u64, broke: Option<Broke>) {
        let mut r = lock(&self.0);
        let now = clock::now();
        let stamp = now / BUCKET;
        let bucket = &mut r.buckets[(stamp % 7) as usize];
        if bucket.0 != stamp {
            *bucket = (stamp, 0, 0);
        }
        bucket.1 += 1;
        bucket.2 += u64::from(broke.is_some());
        if matches!(broke, None | Some(Broke::Answer(_))) {
            r.answer = now;
        }
        if now.saturating_sub(asked_at) > QUICK || !matches!(broke, None | Some(Broke::Answer(_))) {
            r.slow = now;
        }
    }

    fn counts(&self, now: u64) -> (u64, u64) {
        lock(&self.0)
            .buckets
            .iter()
            .filter(|(at, ..)| (now / BUCKET).saturating_sub(*at) < 7)
            .fold((0, 0), |(a, b), (_, asked, broken)| (a + asked, b + broken))
    }

    fn quick(&self, now: u64) -> bool {
        let r = lock(&self.0);
        now.saturating_sub(r.answer) <= REMEMBERED && now.saturating_sub(r.slow) > REMEMBERED
    }

    fn snapshot(&self, now: u64) -> History {
        let r = lock(&self.0);
        let age = |at| (at != 0).then(|| now.saturating_sub(at));
        History {
            buckets: r
                .buckets
                .iter()
                .filter(|(_, n, _)| *n > 0)
                .map(|(at, n, b)| (now.saturating_sub(*at * BUCKET), *n, *b))
                .collect(),
            answer: age(r.answer),
            slow: age(r.slow),
        }
    }

    fn restore(&self, now: u64, history: History) {
        let mut r = lock(&self.0);
        let time = |age| now.saturating_sub(age);
        for (age, n, b) in history.buckets {
            let at = time(age) / BUCKET;
            r.buckets[(at % 7) as usize] = (at, n, b);
        }
        r.answer = history.answer.map_or(0, time);
        r.slow = history.slow.map_or(0, time);
    }
}

// ───────────────────────────── the new version ─────────────────────────────

/// How a request broke.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Broke {
    NoConnection,
    /// It ended before the answer.
    Closed,
    Silent,
    Answer(StatusCode),
}

impl std::fmt::Display for Broke {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Broke::NoConnection => f.write_str("no connection"),
            Broke::Closed => f.write_str("connection closed without an answer"),
            Broke::Silent => f.write_str("no answer within 3 s"),
            Broke::Answer(status) => f.write_str(status.as_str()),
        }
    }
}

/// One trial. All routes to the pod share it, and each next table finds it again by its name.
pub struct Trial {
    id: Box<str>,
    /// When this process, or the one before it, first saw a pod of the new version.
    began: u64,
    turn: AtomicU64,
    /// The new version has answered a request well.
    answered: AtomicBool,
    /// It gets nothing more.
    failed: AtomicBool,
    /// Wakes the requests that still wait for an answer of a version that failed.
    stopped: Notify,
    /// At the version before, since the rollout began.
    old_asked: AtomicU64,
    old_broken: AtomicU64,
    /// Wakes a handover waiting for the last admitted reply.
    drained: Notify,
    tally: Mutex<Tally>,
    replies: Arc<Past>,
    /// There is something to tell the daemon.
    news: Arc<Notify>,
}

/// What became of the requests to the new version.
#[derive(Default)]
struct Tally {
    wave: TrialWave,
    /// Admission cutoff of the current wave. Zero until it starts.
    until: u64,
    paused: bool,
    closed: bool,
    pending: u64,
    asked: u64,
    broken: u64,
    /// (1.2.12) What of these the trial of ten seconds doesn't judge: they came during the steps,
    /// or when it had ended.
    skipped: (u64, u64),
    /// At the version before in the minute before the trial, and what of `old_asked` and
    /// `old_broken` was counted until then.
    before: (u64, u64),
    old_skipped: (u64, u64),
    /// The last two seconds: which slot, and what was counted in it.
    slots: [(u64, u64, u64); (CAREFUL / SLOT) as usize],
    /// How often requests broke in each way, and when one last did.
    ways: Vec<(Broke, f64)>,
    last_way: u64,
    /// As an earlier process or the daemon said it.
    said: String,
    /// (1.2.12) How the visitors are split, and the rule while they are.
    split: Option<Split>,
    rule: Option<Box<Rule>>,
}

impl Tally {
    fn close(&mut self, now: u64) {
        if !self.paused && self.until != 0 && now >= self.until {
            self.closed = true;
        }
    }

    fn why(&self) -> String {
        let mut ways = self.ways.clone();
        ways.sort_by(|(_, a), (_, b)| b.total_cmp(a));
        let ways: Vec<String> = ways
            .iter()
            .take(2)
            .map(|(way, _)| way.to_string())
            .collect();
        if ways.is_empty() {
            self.said.clone()
        } else {
            ways.join(", ")
        }
    }

    fn broke(&mut self, how: Broke) {
        if let Some((_, times)) = self.ways.iter_mut().find(|(way, _)| *way == how) {
            *times += 1.0;
        } else if self.ways.len() < 16 {
            // There are not many status codes, but a pod may make them up.
            self.ways.push((how, 1.0));
        }
    }

    /// Another split begins without what was counted under the one before.
    fn split(&mut self, split: Split, before: (u64, u64), old: (u64, u64)) {
        // While no pod of the new version is ready there is nothing to compare, and what was
        // compared until then stays. A table from disk may be older than what is known.
        if self.split.is_some_and(|known| split.at < known.at) || (split.below == 0 && !split.over)
        {
            return;
        }
        let over = |split: &Split| split.over;
        if self.split != Some(split) && !(split.over && self.split.as_ref().is_some_and(over)) {
            self.ways.clear();
            self.slots = Default::default();
            self.skipped = (self.asked, self.broken);
            (self.before, self.old_skipped) = (before, old);
            self.rule = (!split.over).then(Box::default);
        }
        self.split = Some(split);
    }
}

impl Trial {
    fn new(id: &str, began: u64, old: (u64, u64), trials: &Trials) -> Self {
        Trial {
            id: id.into(),
            began,
            turn: AtomicU64::new(0),
            answered: AtomicBool::new(false),
            failed: AtomicBool::new(false),
            stopped: Notify::new(),
            old_asked: AtomicU64::new(0),
            old_broken: AtomicU64::new(0),
            tally: Mutex::new(Tally {
                before: old,
                ..Tally::default()
            }),
            replies: Arc::default(),
            news: trials.news.clone(),
            drained: Notify::new(),
        }
    }

    pub fn has_failed(&self) -> bool {
        self.failed.load(Relaxed)
    }

    fn old(&self) -> (u64, u64) {
        (self.old_asked.load(Relaxed), self.old_broken.load(Relaxed))
    }

    /// The version before, as the trial of ten seconds compares with it.
    fn compared(&self, tally: &Tally) -> (u64, u64) {
        let old = self.old();
        (
            tally.before.0 + old.0.saturating_sub(tally.old_skipped.0),
            tally.before.1 + old.1.saturating_sub(tally.old_skipped.1),
        )
    }

    /// Whether the next request goes to the new version, of which `ready` pods of `of` are there.
    pub fn takes(&self, ready: u64, of: u64, now: u64) -> bool {
        if self.failed.load(Relaxed) || ready == 0 {
            return false;
        }
        let careful = now.saturating_sub(self.began) < CAREFUL || !self.answered.load(Relaxed);
        if !careful && ready >= of {
            return true;
        }
        let (part, whole) = if careful && ready.saturating_mul(10) >= of {
            (1, 10)
        } else {
            (ready, of)
        };
        let turn = self.turn.fetch_add(1, Relaxed);
        turn.wrapping_mul(part) % whole < part
    }

    /// The cutoff and admissions use one lock. Everything admitted before
    /// the cutoff must finish before this process can report a pass.
    /// Return the original deadline so later waves cannot extend a request.
    fn admit(&self, new: &mut bool, reserve: bool, steps: bool) -> u64 {
        let mut tally = lock(&self.tally);
        let closed = tally.paused || tally.until == 0;
        if self.failed.load(Relaxed) || closed && !steps {
            // A transfer in progress or a verdict since route selection.
            // Never send a request to an empty reserve.
            *new = !reserve;
            return 0;
        }
        if closed {
            // In a rollout with steps a visitor keeps the version through both.
            return 0;
        }
        tally.close(clock::now());
        if tally.closed {
            return 0;
        }
        tally.pending += 1;
        tally.until
    }

    /// What the trial of ten seconds judges.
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
        // That share is a sample too, and can be low by chance. So the difference between the two
        // versions has to be as rare.
        let few = if old.1 < ENOUGH { FEW } else { 0 };
        let before = (old.0.max(few), old.1);
        let clear = |new: (u64, u64)| {
            new.1 >= ENOUGH
                && by_chance(new.0, new.1, share) < CHANCE
                && if_alike(new, before) < CHANCE
        };
        if clear(whole) || clear(last) {
            self.fail(&tally);
        }
        drop(tally);
        self.news.notify_one();
    }

    /// (1.2.12) One of the requests of a rollout with steps that the trial of ten seconds doesn't
    /// judge. `split`: the rule does. `held`: a handover waits for it.
    fn passed_by(&self, new: bool, broke: Option<Broke>, split: Option<Split>, held: bool) {
        let mut tally = lock(&self.tally);
        let broken = u64::from(broke.is_some());
        // The next process goes on from the numbers it was given. What is counted here after that
        // would be missing there, and the sum would go down.
        if !tally.paused || held {
            if new {
                tally.asked += 1;
                tally.broken += broken;
                tally.skipped.0 += 1;
                tally.skipped.1 += broken;
            } else {
                self.old_asked.fetch_add(1, Relaxed);
                self.old_broken.fetch_add(broken, Relaxed);
            }
        }
        if let Some(split) = split {
            self.judge(tally, new, broke, split);
        }
    }

    /// (1.2.12) By the rule for hours.
    fn judge(&self, tally: MutexGuard<Tally>, new: bool, broke: Option<Broke>, split: Split) {
        let mut tally = tally;
        let now = clock::now();
        if tally.split != Some(split) {
            return;
        }
        if tally.rule.is_some()
            && new
            && let Some(broke) = broke
        {
            let since = now.saturating_sub(tally.last_way);
            let faded = 0.5_f64.powf(since as f64 / FADES as f64);
            tally.last_way = now;
            tally.ways.retain_mut(|(_, times)| {
                *times *= faded;
                *times > 0.01
            });
            tally.broke(broke);
        }
        // Each second is soon enough for the daemon, as long as it is no verdict.
        if let Some(rule) = &mut tally.rule
            && rule.count(new, broke.is_some(), now)
            && self.fail(&tally)
        {
            self.news.notify_one();
        }
    }

    /// From now on it gets nothing. Whether that is new.
    fn fail(&self, tally: &Tally) -> bool {
        if self.failed.swap(true, Relaxed) {
            return false;
        }
        tracing::warn!(
            trial = %self.id,
            asked = tally.asked,
            broken = tally.broken,
            why = %tally.why(),
            "a new version breaks requests: they all go to the version before again"
        );
        self.stopped.notify_waiters();
        true
    }

    /// Returns once the version has failed.
    async fn has_stopped(&self) {
        loop {
            let stopped = self.stopped.notified();
            if self.has_failed() {
                return;
            }
            stopped.await;
        }
    }

    fn count(&self) -> TrialCount {
        let mut tally = lock(&self.tally);
        tally.close(clock::now());
        TrialCount {
            complete: (tally.closed && tally.pending == 0 && !self.failed.load(Relaxed))
                .then_some(tally.wave),
            id: self.id.to_string(),
            asked: tally.asked,
            broken: tally.broken,
            failed: self.failed.load(Relaxed),
            why: tally.why(),
            old_asked: self.old_asked.load(Relaxed),
            old_broken: self.old_broken.load(Relaxed),
        }
    }

    /// What another process or the daemon knows already.
    fn learn(&self, known: &TrialCount) {
        let mut tally = lock(&self.tally);
        if known.asked > tally.asked {
            tally.asked = known.asked;
            tally.broken = known.broken;
        }
        let old = self.old();
        if known.old_asked > old.0 {
            // These are no news for the trial of ten seconds: it has them in `before`, or not at all.
            tally.old_skipped.0 += known.old_asked - old.0;
            tally.old_skipped.1 += known.old_broken.saturating_sub(old.1);
            self.old_asked.store(known.old_asked, Relaxed);
            self.old_broken.store(known.old_broken, Relaxed);
        }
        if tally.said.is_empty() {
            tally.said = known.why.clone();
        }
        if known.failed {
            self.failed.store(true, Relaxed);
            self.stopped.notify_waiters();
        }
    }
}

/// How likely `broken` or more of `asked` requests break when each does with `share`.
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

/// How likely as many or more of all the broken requests would have been the new version's if the
/// two were alike (Fisher's exact test, one-sided). Of each: asked, broken.
fn if_alike(new: (u64, u64), old: (u64, u64)) -> f64 {
    let (n, k, m, j) = (new.0 as f64, new.1 as f64, old.0 as f64, old.1 as f64);
    if k * m <= n * j {
        return 1.0;
    }
    let ln_choose = |n, k| ln_factorial(n) - ln_factorial(k) - ln_factorial(n - k);
    let mut term = (ln_choose(n, k) + ln_choose(m, j) - ln_choose(n + m, k + j)).exp();
    let (mut sum, mut at) = (0.0, 0.0);
    // Each term is smaller than the one before, as above.
    while term > sum * 1e-6 && sum < CHANCE {
        sum += term;
        term *= (n - k - at) * (j - at) / ((k + at + 1.0) * (m - j + at + 1.0));
        at += 1.0;
    }
    sum
}

// ───────────────────────────── one request ─────────────────────────────

/// A request on its way to a pod. One that is dropped without a word counts for nothing: the
/// visitor left, or it never went out.
pub struct Asked {
    past: Arc<Past>,
    trial: Option<Arc<Trial>>,
    /// It goes to the new version.
    new: bool,
    /// (1.2.12) How the visitors were split when it was sent, in a rollout with steps.
    split: Option<Split>,
    /// Either version could have got it. A second try at the version before is no comparison:
    /// only what broke at the new one comes there.
    fair: bool,
    at: u64,
    told: bool,
    /// (1.2.12) It has counted as broken after 3 s, and goes on.
    late: bool,
    /// (1.2.12) Where it goes, in a step.
    pod: Option<Arc<Pod>>,
    /// The cutoff at admission, independent of later waves. Zero once released.
    until: u64,
}

impl Asked {
    pub fn new(
        past: &Arc<Past>,
        trial: Option<&Arc<Trial>>,
        split: Option<Split>,
        new: bool,
        reserve: bool,
        now: u64,
    ) -> Self {
        let mut new = new;
        let until = match trial {
            Some(t) if new => t.admit(&mut new, reserve, split.is_some()),
            _ => 0,
        };
        Asked {
            past: past.clone(),
            trial: trial.cloned(),
            new,
            split,
            fair: true,
            at: now,
            told: false,
            late: false,
            pod: None,
            until,
        }
    }

    pub fn at(mut self, pod: &Arc<Pod>) -> Self {
        let in_a_step = self.split.is_some_and(|split| !split.over);
        self.pod = in_a_step.then(|| pod.clone());
        self
    }

    /// The same request broke at the new version.
    pub fn again(mut self) -> Self {
        self.fair = false;
        self
    }

    /// (1.2.12) From who has opened the link of a rollout: it gets the new version's own answer,
    /// and counts for nothing.
    pub fn preview(past: &Arc<Past>, now: u64) -> Self {
        let mut asked = Asked::new(past, None, None, false, true, now);
        asked.told = true;
        asked
    }

    pub fn is_new(&self) -> bool {
        self.new
    }

    fn tell(&mut self, broke: Option<Broke>) {
        if std::mem::replace(&mut self.told, true) {
            return;
        }
        match &self.trial {
            Some(trial) if self.new => trial.replies.ended(self.at, broke),
            _ => self.past.ended(self.at, broke),
        }
        if !self.late {
            self.count(broke);
        }
    }

    fn count(&self, broke: Option<Broke>) {
        let Some(trial) = &self.trial else { return };
        // A head can win the race with a late timer poll. Silence
        // is dated by the end of the upload in silence() below.
        let votes = self.new
            && self.until != 0
            && self.split.is_none_or(|split| split.over)
            && (broke == Some(Broke::Silent) || clock::now() <= self.until + SILENT);
        if votes {
            trial.counted(broke);
        } else if let Some(split) = self.split {
            self.count_in_step(trial, broke, split);
        } else if !self.new {
            trial.old_asked.fetch_add(1, Relaxed);
            trial
                .old_broken
                .fetch_add(u64::from(broke.is_some()), Relaxed);
        }
    }

    /// (1.2.12) A machine that goes down breaks what its pods had, and that says nothing about
    /// their version. So the rule never counts that there was no connection, and a closed one or
    /// silence only at a pod that takes a new one. Visitors of a pod that takes none are served by
    /// the version before, and its ready check holds the rollout.
    fn count_in_step(&self, trial: &Arc<Trial>, broke: Option<Broke>, split: Split) {
        let (judged, unsure) = match broke {
            None | Some(Broke::Answer(_)) => (self.fair, None),
            Some(Broke::NoConnection) => (false, None),
            Some(Broke::Closed | Broke::Silent) => (false, self.pod.clone()),
        };
        trial.passed_by(self.new, broke, judged.then_some(split), self.until != 0);
        if let Some(pod) = unsure.filter(|_| self.fair) {
            let (trial, new) = (trial.clone(), self.new);
            tokio::spawn(async move {
                if pod.takes_connections().await {
                    trial.judge(lock(&trial.tally), new, broke, split);
                }
            });
        }
    }

    pub fn broke(&mut self, how: Broke) {
        self.tell(Some(how));
    }

    /// The head of the answer is here. Whether the request broke at a new version.
    pub fn answered(&mut self, status: StatusCode) -> bool {
        let broke = status.is_server_error();
        self.tell(broke.then_some(Broke::Answer(status)));
        broke && self.new
    }

    /// Observe through the last possible 3 s silence for a request sent
    /// in this window. A visitor still uploading or waiting for a normally
    /// slow app can keep going after observation ends. Only an eligible
    /// silence ends the request. A reserve retry has no vote of its own.
    /// `again`: the request can be sent again.
    pub async fn silence(&mut self, again: bool, ended: impl Fn() -> Option<u64>) {
        if self.split.is_some_and(|split| !split.over) && !self.told {
            return self.slow(again, ended).await;
        }
        if !self.new || self.told {
            return std::future::pending().await;
        }
        let mut slow = false;
        loop {
            let now = clock::now();
            let sent = ended();
            let left = SILENT.saturating_sub(now.saturating_sub(sent.unwrap_or(now)));
            if !slow && left == 0 {
                if self.past.quick(now) {
                    // A late poll can see both deadlines at once. Only
                    // sends completed in the window can vote for silence.
                    if sent.is_some_and(|at| at > self.until) {
                        self.release();
                    }
                    return;
                }
                slow = true;
            }
            // Neither a pause nor a table change can shorten the vote.
            // A late upload cannot extend it, or be cut off by its expiry.
            let mut wait = if slow { u64::MAX } else { left };
            if self.until != 0 {
                let end = self.until + SILENT;
                if now >= end {
                    self.release();
                } else {
                    wait = wait.min(end - now);
                }
            }
            if wait == u64::MAX {
                return std::future::pending().await;
            }
            tokio::time::sleep(Duration::from_millis(wait)).await;
        }
    }

    /// (1.2.12) In a step a request without an answer after 3 s counts as broken, at both versions
    /// alike, and goes on: a report that takes long has to survive a rollout of a day. This returns
    /// only for a request that the version before can still answer, when the new version has failed
    /// or its pod takes no connection any more.
    async fn slow(&mut self, again: bool, ended: impl Fn() -> Option<u64>) {
        loop {
            let now = clock::now();
            let left = SILENT.saturating_sub(now.saturating_sub(ended().unwrap_or(now)));
            if left == 0 {
                break;
            }
            let mut wait = left;
            if self.until != 0 {
                // An upload can go on after the observation has ended.
                let end = self.until + SILENT;
                if now >= end {
                    self.release();
                } else {
                    wait = wait.min(end - now);
                }
            }
            tokio::time::sleep(Duration::from_millis(wait)).await;
        }
        self.late = true;
        self.count(Some(Broke::Silent));
        self.release();
        let (true, Some(trial), Some(pod)) = (again && self.new, &self.trial, &self.pod) else {
            return std::future::pending().await;
        };
        tokio::select! {
            () = trial.has_stopped() => {}
            () = pod.has_gone() => {}
        }
    }

    fn release(&mut self) {
        if std::mem::take(&mut self.until) != 0
            && let Some(t) = &self.trial
        {
            let mut tally = lock(&t.tally);
            tally.pending -= 1;
            if tally.pending == 0 {
                if tally.closed {
                    t.news.notify_one();
                }
                if tally.paused {
                    t.drained.notify_one();
                }
            }
        }
    }
}

impl Drop for Asked {
    fn drop(&mut self) {
        self.release();
    }
}

// ───────────────────────────── from table to table ─────────────────────────────

/// What has to outlive a table.
#[derive(Default)]
pub struct Trials {
    known: Mutex<Known>,
    pub news: Arc<Notify>,
}

/// Owned by the successor's control connection, including while it waits
/// for in-flight observations. Cancelling startup drops it at either stage.
pub struct Handover<'a>(&'a Trials);

impl Drop for Handover<'_> {
    fn drop(&mut self) {
        let mut known = lock(&self.0.known);
        known.handing_over = false;
        if !known.retired {
            let now = clock::now();
            for kept in known.trials.values() {
                let mut tally = lock(&kept.trial.tally);
                tally.paused = false;
                if known.serving && kept.published && !tally.closed {
                    tally.until = now + WINDOW;
                }
            }
        }
    }
}

#[derive(Default)]
struct Known {
    /// By app.
    past: HashMap<Box<str>, Arc<Past>>,
    trials: HashMap<Box<str>, Kept>,
    serving: bool,
    handing_over: bool,
    retired: bool,
}

impl Known {
    /// Stop admission under the same lock as requests, retaining only
    /// windows that actually reached the cutoff. The admitted replies
    /// still count and must settle before a snapshot or a positive vote.
    fn pause(&self) {
        let now = clock::now();
        for kept in self.trials.values() {
            let mut tally = lock(&kept.trial.tally);
            tally.close(now);
            tally.paused = true;
        }
    }
}

struct Kept {
    app: Box<str>,
    trial: Arc<Trial>,
    /// Set only after the table containing this wave becomes visible.
    published: bool,
    /// When it left the table.
    left: Option<u64>,
}

impl Trials {
    /// Keep observing through the last window open when the successor
    /// asked. Fix this deadline once: unrelated deploys cannot starve the
    /// switch. Any overlapping, incomplete window starts afresh afterwards.
    pub async fn handover(&self) -> Option<Handover<'_>> {
        let end = lock(&self.known)
            .trials
            .values()
            .filter(|k| k.left.is_none() && !k.trial.failed.load(Relaxed))
            .map(|k| {
                let t = lock(&k.trial.tally);
                if t.closed { 0 } else { t.until }
            })
            .max()
            .unwrap_or(0);
        if end > clock::now() {
            tokio::time::sleep(Duration::from_millis(end.saturating_sub(clock::now()))).await;
        }
        let pending: Vec<_> = {
            let mut known = lock(&self.known);
            if known.handing_over {
                return None;
            }
            known.handing_over = true;
            known.pause();
            known
                .trials
                .values()
                .filter(|k| lock(&k.trial.tally).pending > 0)
                .map(|k| k.trial.clone())
                .collect()
        };
        let guard = Handover(self);
        for trial in pending {
            while lock(&trial.tally).pending > 0 {
                trial.drained.notified().await;
            }
        }
        Some(guard)
    }

    /// The successor may itself finish before our last connection ends.
    pub fn retire(&self) {
        let mut known = lock(&self.known);
        known.retired = true;
        known.pause();
    }

    pub fn past(&self, app: &str) -> Arc<Past> {
        lock(&self.known)
            .past
            .entry(app.into())
            .or_default()
            .clone()
    }

    /// The trial of this name, with what the daemon knows of it.
    pub fn trial(
        &self,
        app: &str,
        id: &str,
        wave: TrialWave,
        split: Option<Split>,
        verdict: Option<&TrialCount>,
    ) -> Arc<Trial> {
        let mut known = lock(&self.known);
        let now = clock::now();
        let old = known.past.get(app).map_or((0, 0), |past| past.counts(now));
        let paused = known.handing_over || known.retired;
        let kept = known.trials.entry(id.into()).or_insert_with(|| Kept {
            app: app.into(),
            trial: Arc::new(Trial::new(id, now, old, self)),
            published: false,
            left: None,
        });
        {
            let mut tally = lock(&kept.trial.tally);
            if tally.wave != wave {
                kept.published = false;
                tally.wave = wave;
                tally.until = 0;
                tally.closed = false;
            }
            tally.paused = paused;
            // An app that takes back its steps in the middle of them has them behind it.
            let over = |known: Split| Split {
                over: true,
                ..known
            };
            if let Some(split) = split.or_else(|| tally.split.map(over)) {
                tally.split(split, old, kept.trial.old());
            }
        }
        kept.left = None;
        kept.app = app.into();
        if let Some(verdict) = verdict {
            kept.trial.learn(verdict);
        }
        kept.trial.clone()
    }

    /// Start a new window only once the route is visible to requests.
    /// Building the table or waiting for the daemon earns no observation.
    pub fn installed(&self, listeners_open: bool) {
        let mut known = lock(&self.known);
        known.serving |= listeners_open;
        let serving = known.serving && !known.handing_over && !known.retired;
        let now = clock::now();
        for kept in known.trials.values_mut().filter(|k| k.left.is_none()) {
            // Opening listeners may race a build. Only publication by
            // the table writer makes that wave eligible, even if paused.
            if !listeners_open {
                kept.published = true;
            }
            if serving && kept.published {
                let mut tally = lock(&kept.trial.tally);
                if tally.until == 0 {
                    tally.until = now + WINDOW;
                }
            }
        }
    }

    /// A table is in use with these apps and trials. `serves`: whether the version of a trial that
    /// it does not have any more is the one that serves now.
    pub fn keep(
        &self,
        apps: impl Fn(&str) -> bool,
        trials: impl Fn(&str) -> bool,
        passed: impl Fn(&str) -> bool,
    ) {
        let mut known = lock(&self.known);
        let now = clock::now();
        let Known {
            past, trials: all, ..
        } = &mut *known;
        past.retain(|app, _| apps(app));
        all.retain(|id, kept| {
            if trials(id) {
                return true;
            }
            let left = *kept.left.get_or_insert_with(|| {
                kept.published = false;
                let count = kept.trial.count();
                {
                    let mut tally = lock(&kept.trial.tally);
                    tally.until = 0;
                    tally.closed = false;
                }
                if !count.failed && passed(id) && apps(&kept.app) {
                    // New requests and late heads from the promoted generation
                    // share the same history. A late reserve answer stays separate.
                    past.insert(kept.app.clone(), kept.trial.replies.clone());
                }
                self.news.notify_one();
                now
            });
            now.saturating_sub(left) < REMEMBERED
        });
    }

    /// What this process counted, for the daemon.
    pub fn counts(&self) -> Vec<TrialCount> {
        let known = lock(&self.known);
        let now = clock::now();
        let told = |kept: &&Kept| kept.left.is_none_or(|left| now - left < BUCKET);
        let mut all: Vec<_> = known
            .trials
            .values()
            .filter(told)
            .map(|kept| {
                let mut count = kept.trial.count();
                if !kept.published || known.handing_over || known.retired {
                    count.complete = None;
                }
                count
            })
            .collect();
        all.sort_by(|a, b| a.id.cmp(&b.id));
        all
    }

    pub fn history(&self) -> BTreeMap<String, History> {
        let known = lock(&self.known);
        let now = clock::now();
        known
            .past
            .iter()
            .map(|(app, past)| (app.to_string(), past.snapshot(now)))
            .collect()
    }

    /// For the next process.
    pub fn hand_over(&self) -> Vec<TakenTrial> {
        let known = lock(&self.known);
        let now = clock::now();
        let of = |kept: &Kept| {
            let trial = &kept.trial;
            let mut count = trial.count();
            if !kept.published {
                count.complete = None;
            }
            let tally = lock(&trial.tally);
            let (old_asked, old_broken) = trial.compared(&tally);
            TakenTrial {
                observed: count.complete.is_some(),
                count,
                history: trial.replies.snapshot(now),
                wave: tally.wave,
                recent: tally
                    .slots
                    .iter()
                    .filter(|(_, n, _)| *n > 0)
                    .map(|(at, n, b)| (now.saturating_sub(*at * SLOT), *n, *b))
                    .collect(),
                began_ms: now.saturating_sub(trial.began),
                answered: trial.answered.load(Relaxed),
                old_asked,
                old_broken,
                skipped: tally.skipped,
                step: tally.split.map(|split| TakenStep {
                    split,
                    rule: tally.rule.as_ref().map(|rule| rule.held(now)),
                }),
            }
        };
        known.trials.values().map(of).collect()
    }

    pub fn take_over(&self, trials: Vec<TakenTrial>, history: BTreeMap<String, History>) {
        let mut known = lock(&self.known);
        let now = clock::now();
        for (app, h) in history {
            known.past.entry(app.into()).or_default().restore(now, h);
        }
        for taken in trials {
            let began = now.saturating_sub(taken.began_ms);
            let old = (taken.old_asked, taken.old_broken);
            let trial = Trial::new(&taken.count.id, began, old, self);
            trial.learn(&taken.count);
            trial.replies.restore(now, taken.history);
            {
                let mut tally = lock(&trial.tally);
                tally.skipped = taken.skipped;
                if let Some(step) = taken.step {
                    tally.split = Some(step.split);
                    tally.rule = step.rule.map(|held| Box::new(Rule::resume(&held, now)));
                }
                tally.wave = taken.wave;
                // Start partial windows when their routes are installed,
                // never while waiting for the table or certificates.
                tally.closed = taken.observed && taken.count.complete == Some(taken.wave);
                for (age, n, b) in taken.recent {
                    let at = now.saturating_sub(age) / SLOT;
                    let slot = (at % tally.slots.len() as u64) as usize;
                    tally.slots[slot] = (at, n, b);
                }
            }
            trial.answered.store(taken.answered, Relaxed);
            let kept = Kept {
                app: Box::default(),
                trial: Arc::new(trial),
                published: false,
                left: Some(now),
            };
            known.trials.insert(taken.count.id.into(), kept);
        }
    }
}
