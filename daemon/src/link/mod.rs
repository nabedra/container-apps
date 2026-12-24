//! (1.2.5) Cluster links: the website of a platform controls this cluster through the admin API
//! (v3.md "Cluster links", `plans/1.2.5/README.md`).
//!
//! - [`token`]: the token `nca setup` takes, and the one `check` call it is good for before a
//!   link exists.
//! - [`LinkTask`] (here): the leader calls each link's website, takes the requests of its answers
//!   and brings the results back. [`request`] carries out one request on this daemon's own API.
//! - The link itself is replicated state (`state::links`), its routes are `api::admin::links`, and
//!   what it may call is decided in `api::admin` (`LinkCaller`).
//!
//! What a leader knows of the requests is memory only. A new leader starts with none of it: the
//! website gives every request without an answer again, and the receipt of the first try, kept
//! under the request's idempotency key, answers a write that was already made
//! (`request::carry_out`).
//!
//! The code, the key and the bodies in either direction never reach a log line, an event or the
//! reason a link shows.

pub(crate) mod clock;
mod request;
pub mod token;

use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use crate::state::links::LinkRow;
use crate::types::*;
use base64::Engine;
use clock::{WebsiteClock, boot_ms};
use request::{Answer, Request};
use serde_json::value::RawValue;
use std::collections::{HashMap, VecDeque};
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::task::{Id, JoinSet};

/// How long the website may hold a call that waits for requests.
const HOLD: Duration = Duration::from_secs(30);
/// The longest a whole call may take, the hold included.
const CALL_TIMEOUT: Duration = Duration::from_secs(40);
/// The same for a call the website is to answer at once, and which brings few answers
/// ([`AT_ONCE_BYTES`]).
const AT_ONCE_TIMEOUT: Duration = Duration::from_secs(25);
/// How long the website's clock counts as known. After that, and until it is known, a call that
/// waits for requests asks to be answered at once: at most [`CLOCK_CALLS`] in a row.
const CLOCK_KNOWN: Duration = Duration::from_secs(3600);
const CLOCK_CALLS: u32 = 3;
/// From the start of a call that brought nothing new to the start of the next one that waits.
const IDLE_PACE: Duration = Duration::from_secs(2);
/// The pause after a failed call doubles from the first to the second.
const PAUSE_MIN: Duration = Duration::from_secs(1);
const PAUSE_MAX: Duration = Duration::from_secs(25);
/// From the start of a failed call to the start of the next one, at most, but never less than
/// [`PAUSE_MIN`] after it failed: a website that accepts calls and answers none is noticed as soon
/// after its return as one that can't be reached. No call to one that can't be reached is made
/// earlier for it: that takes 5 s to fail at most.
const RETRY_WITHIN: Duration = Duration::from_secs(30);
/// Requests of one link carried out at once.
const PARALLEL: usize = 32;
/// What a link holds of requests without a delivered answer. The website keeps what is above it
/// and gives it again.
const HELD_REQUESTS: usize = 1_000;
const HELD_BYTES: usize = 64 << 20;
/// No request is started while answers of this size wait for the website.
const WAITING_BYTES: usize = 32 << 20;
/// The answers one call brings (one answer may be larger).
const BATCH_BYTES: usize = 8 << 20;
/// The same for a call the website is to answer at once.
const AT_ONCE_BYTES: usize = 1 << 20;
/// After a `413` a call brings at most half as much for this long; then twice that is tried. So a
/// website with a limit refuses at most one call in this time, once the size that fits is found.
const BATCH_KEPT: Duration = Duration::from_secs(600);
/// Delivered answers kept to repeat them.
const KEPT_ANSWERS: usize = 10_000;
const KEPT_BYTES: usize = 16 << 20;
/// `last_answer_at` alone is committed at most this often.
const SAVE_EVERY: Duration = Duration::from_secs(60);
/// Between two commits of a link's state, and after one that was refused.
const SAVE_PACE: Duration = Duration::from_secs(1);
const SAVE_RETRY: Duration = Duration::from_secs(5);
/// How often a leader without its quorum looks again whether it may call.
const QUORUM_CHECK: Duration = Duration::from_millis(250);
/// The longest reason kept.
const REASON_CHARS: usize = 300;

// ───────────────────────────── the leader task ─────────────────────────────

/// Keeps one loop per row of `link` ([`Link::run`]) for as long as the row is there and this
/// node leads the term. Dropping a loop drops its calls and the requests it carries out.
#[derive(Default)]
pub struct LinkTask {
    loops: JoinSet<()>,
    links: HashMap<String, tokio::task::AbortHandle>,
    /// Loops that ended by themselves (the key can't be opened, or a panic) start again then.
    again: HashMap<String, Instant>,
}

#[async_trait::async_trait]
impl LeaderTask for LinkTask {
    fn name(&self) -> &'static str {
        "links"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_millis(200)
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        while let Some(ended) = self.loops.try_join_next() {
            if let Err(e) = ended
                && e.is_panic()
            {
                tracing::error!("the loop of a cluster link panicked");
            }
        }
        // The API server comes up after the leader tasks.
        let Some(api) = ctx.api.get() else {
            return Ok(());
        };
        let rows = ctx.state.links()?;
        let gone = |id: &String| !rows.iter().any(|row| row.id == *id);
        self.again.retain(|id, _| !gone(id));
        let now = Instant::now();
        self.links.retain(|id, handle| {
            if gone(id) {
                handle.abort();
                return false;
            }
            if handle.is_finished() {
                self.again.insert(id.clone(), now + PAUSE_MAX);
                return false;
            }
            true
        });
        for row in rows {
            if self.links.contains_key(&row.id)
                || self.again.get(&row.id).is_some_and(|at| *at > now)
            {
                continue;
            }
            let id = row.id.clone();
            let handle = self.loops.spawn(run(ctx.clone(), api.clone(), row));
            self.links.insert(id, handle);
        }
        Ok(())
    }
}

async fn run(ctx: LeaderContext, api: axum::Router, row: LinkRow) {
    let id = row.id.clone();
    match Link::open(ctx.clone(), api, row) {
        Ok(mut link) => link.run().await,
        Err(e) => {
            tracing::error!(link = %id, error = %e.message, "a cluster link cannot be used");
            let _ = ctx
                .propose(Command::SetLinkState {
                    id,
                    state: LinkState::Failing,
                    reason: Some(short(&format!(
                        "this controller cannot open the link's key ({}); remove the link and add \
                         it again with a new token",
                        e.message
                    ))),
                    last_answer_at: None,
                    connected: false,
                })
                .await;
        }
    }
}

// ───────────────────────────── one link ─────────────────────────────

/// Where a request without a delivered answer is.
enum Stage {
    Queued,
    Running,
    /// Its answer goes with the next call that waits, or from `due` on with one of its own.
    Ready {
        answer: Arc<Answer>,
        due: Instant,
    },
    /// Its answer is in a call that has not ended.
    Sent(Arc<Answer>),
}

/// A call in flight.
struct Call {
    /// It waits for requests; the other kind only brings answers.
    waits: bool,
    /// The website is to answer it at once, within [`AT_ONCE_TIMEOUT`].
    at_once: bool,
    started: Instant,
    /// The same moment for [`WebsiteClock`].
    asked: Millis,
    /// The answers it brings.
    sent: Vec<Arc<Answer>>,
}

/// What `SetLinkState` commits.
#[derive(Clone, PartialEq, Eq)]
struct Shown {
    state: LinkState,
    reason: Option<String>,
    last_answer_at: Option<Millis>,
    /// The website has taken the link's key: the code is not needed any more.
    connected: bool,
}

type Saving = Pin<Box<dyn Future<Output = Result<Response>> + Send>>;

struct Link {
    ctx: LeaderContext,
    api: axum::Router,
    cluster_id: String,
    id: String,
    url: String,
    host: String,
    key: String,
    /// The token's code; gone for good once the website has answered the key.
    code: Option<String>,

    calls: JoinSet<Result<crate::webhooks::JsonAnswer>>,
    in_flight: HashMap<Id, Call>,
    /// The next call that waits starts then, at the earliest.
    next_wait: Instant,
    /// Failed calls since the last good one, when the last one failed, and until when no call
    /// is made for it.
    failures: u32,
    failed_at: Option<Instant>,
    paused_until: Instant,
    /// A call was answered in this term. Until then nothing is held, so that the answer to
    /// whether the link works does not wait for the first request.
    answered: bool,
    /// The website's clock, until when it counts as known, and how many calls in a row that were
    /// to be answered at once did not tell it.
    clock: WebsiteClock,
    clock_until: Instant,
    clock_calls: u32,
    /// The most a call brings, and when more is tried after a `413`.
    batch: usize,
    batch_until: Instant,

    open: HashMap<String, Stage>,
    queue: VecDeque<Request>,
    queued_bytes: usize,
    work: JoinSet<Answer>,
    working: HashMap<Id, String>,
    delivered: HashMap<String, (Arc<Answer>, Instant)>,
    delivered_order: VecDeque<String>,
    delivered_bytes: usize,

    shown: Shown,
    /// What the cluster's state says. `None` when that is not certain: from the first call of a
    /// term on, because this node may not have had all of the last term when it read the link,
    /// and after a commit that failed, which may have been made all the same.
    saved: Option<Shown>,
    /// A call has ended in this term.
    called_before: bool,
    saved_at: Option<Instant>,
    save_after: Instant,
    saving: Option<(Shown, Saving)>,
}

impl Link {
    fn open(ctx: LeaderContext, api: axum::Router, row: LinkRow) -> Result<Link> {
        let data_key = crate::webhooks::local_data_key(&ctx.local)?;
        let key = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(data_key.open(&row.key)?);
        let code = row
            .code
            .as_deref()
            .map(|sealed| {
                String::from_utf8(data_key.open(sealed)?)
                    .map_err(|_| crate::Error::internal("the code is not text"))
            })
            .transpose()?;
        let cluster_id = ctx
            .local
            .get(crate::cluster::keys::CLUSTER_ID)?
            .and_then(|id| String::from_utf8(id).ok())
            .ok_or_else(|| crate::Error::internal("this machine knows no cluster ID"))?;
        let now = Instant::now();
        let saved = Shown {
            state: row.state,
            reason: row.reason,
            last_answer_at: row.last_answer_at,
            connected: code.is_none(),
        };
        Ok(Link {
            ctx,
            api,
            cluster_id,
            id: row.id,
            host: token::host_of(&row.url).to_string(),
            url: row.url,
            key,
            code,
            calls: JoinSet::new(),
            in_flight: HashMap::new(),
            next_wait: now,
            failures: 0,
            failed_at: None,
            paused_until: now,
            answered: false,
            clock: WebsiteClock::default(),
            clock_until: now,
            clock_calls: 0,
            batch: BATCH_BYTES,
            batch_until: now,
            open: HashMap::new(),
            queue: VecDeque::new(),
            queued_bytes: 0,
            work: JoinSet::new(),
            working: HashMap::new(),
            delivered: HashMap::new(),
            delivered_order: VecDeque::new(),
            delivered_bytes: 0,
            shown: saved.clone(),
            saved: Some(saved),
            called_before: false,
            saved_at: None,
            save_after: now,
            saving: None,
        })
    }

    async fn run(&mut self) {
        loop {
            self.start_requests();
            let look_again = self.start_calls();
            let save_at = self.save();
            let wake = [look_again, save_at]
                .into_iter()
                .flatten()
                .min()
                .unwrap_or_else(|| Instant::now() + SAVE_EVERY);
            let Link {
                calls,
                work,
                saving,
                ..
            } = &mut *self;
            enum Next {
                Called(std::result::Result<(Id, Result<crate::webhooks::JsonAnswer>), Id>),
                Worked(std::result::Result<(Id, Answer), Id>),
                Saved(Result<Response>),
                Woken,
            }
            let next = tokio::select! {
                Some(done) = calls.join_next_with_id(), if !calls.is_empty() => {
                    Next::Called(done.map_err(|e| e.id()))
                }
                Some(done) = work.join_next_with_id(), if !work.is_empty() => {
                    Next::Worked(done.map_err(|e| e.id()))
                }
                done = async {
                    match saving {
                        Some((_, future)) => future.await,
                        None => std::future::pending().await,
                    }
                } => Next::Saved(done),
                () = tokio::time::sleep_until(wake.into()) => Next::Woken,
            };
            match next {
                Next::Called(done) => {
                    let (id, result) = match done {
                        Ok(done) => done,
                        Err(id) => (
                            id,
                            Err(crate::Error::unavailable("the call was interrupted")),
                        ),
                    };
                    if let Some(call) = self.in_flight.remove(&id) {
                        self.called(call, result);
                    }
                }
                Next::Worked(done) => {
                    self.worked(done);
                    // Answers that are ready together go together.
                    while let Some(done) = self.work.try_join_next_with_id() {
                        self.worked(done.map_err(|e| e.id()));
                    }
                }
                Next::Saved(done) => self.save_ended(done),
                Next::Woken => {}
            }
        }
    }

    // ───────────────────────────── calls ─────────────────────────────

    /// Starts the calls that are due: at most one that waits for requests and one that brings
    /// answers. When to look again, if nothing else happens before.
    fn start_calls(&mut self) -> Option<Instant> {
        let now = Instant::now();
        let waiting = self.in_flight.values().any(|c| c.waits);
        let bringing = self.in_flight.values().any(|c| !c.waits);
        // One call at a time until the website has taken the key (no call then carries the code
        // after the one that was answered) and after a failure (each attempt has its pause).
        let trying = self.code.is_some() || self.failures > 0;
        let tried = self.in_flight.values().any(|c| {
            self.code.is_some() || self.failed_at.is_some_and(|failed| c.started >= failed)
        });
        if (waiting && bringing) || (trying && tried) {
            return None;
        }
        if now < self.paused_until {
            return Some(self.paused_until);
        }
        // A leader that lost its quorum can carry out nothing, and another controller may lead:
        // it asks for no request.
        let leads = self.ctx.raft.quorum_lease(self.ctx.term);
        if !leads.is_some_and(|lease| lease.holds) {
            return Some(now + QUORUM_CHECK);
        }
        if !waiting && now >= self.next_wait {
            let hold = if self.answered && !trying && now < self.clock_until {
                HOLD
            } else {
                Duration::ZERO
            };
            self.call(now, true, hold);
            if trying {
                return None;
            }
        }
        let mut again = (!waiting && now < self.next_wait).then_some(self.next_wait);
        if !bringing {
            let due = self
                .open
                .values()
                .filter_map(|stage| match stage {
                    Stage::Ready { due, .. } => Some(*due),
                    _ => None,
                })
                .min();
            match due {
                Some(due) if due <= now => self.call(now, false, Duration::ZERO),
                Some(due) => again = Some(again.map_or(due, |at| at.min(due))),
                None => {}
            }
        }
        again
    }

    fn call(&mut self, now: Instant, waits: bool, hold: Duration) {
        #[derive(serde::Serialize)]
        struct Body<'a> {
            #[serde(skip_serializing_if = "Option::is_none")]
            code: Option<&'a str>,
            cluster_id: &'a str,
            version: &'a str,
            wait: u64,
            running: Vec<&'a str>,
            answers: Vec<&'a RawValue>,
        }
        let asked = boot_ms();
        // Not a call that only brings answers, however large, while the link works.
        let at_once = hold.is_zero() && (waits || self.failures > 0);
        let (timeout, batch) = if at_once {
            (AT_ONCE_TIMEOUT, self.batch.min(AT_ONCE_BYTES))
        } else {
            (CALL_TIMEOUT, self.batch)
        };
        let sent = self.take_answers(batch);
        // Everything the website need not give again: also an answer that goes with the other
        // call, or that did not fit in this one.
        let running = self
            .open
            .keys()
            .map(String::as_str)
            .filter(|id| !sent.iter().any(|a| a.id == *id))
            .collect();
        let body = serde_json::to_vec(&Body {
            code: self.code.as_deref(),
            cluster_id: &self.cluster_id,
            version: crate::VERSION,
            wait: u64::try_from(hold.as_millis()).unwrap_or(0),
            running,
            answers: sent.iter().map(|a| &*a.json).collect(),
        });
        let ctx = self.ctx.clone();
        let (url, key) = (self.url.clone(), self.key.clone());
        let handle = self.calls.spawn(async move {
            let body = body.map_err(crate::Error::internal)?;
            let targets = crate::webhooks::target::policy(&ctx.cfg, &ctx.state)?;
            crate::webhooks::post_json(&ctx.cfg, &targets, &url, Some(&key), body, timeout).await
        });
        self.in_flight.insert(
            handle.id(),
            Call {
                waits,
                at_once,
                started: now,
                asked,
                sent,
            },
        );
    }

    /// The answers of the next call, the ones that waited longest first: up to `batch` bytes, or
    /// one larger answer.
    fn take_answers(&mut self, batch: usize) -> Vec<Arc<Answer>> {
        let mut ready: Vec<(Instant, Arc<Answer>)> = self
            .open
            .values()
            .filter_map(|stage| match stage {
                Stage::Ready { answer, due } => Some((*due, answer.clone())),
                _ => None,
            })
            .collect();
        ready.sort_by_key(|(due, _)| *due);
        let mut bytes = 0;
        let mut taken = Vec::new();
        for (_, answer) in ready {
            bytes += answer.size();
            if !taken.is_empty() && bytes > batch {
                break;
            }
            self.open
                .insert(answer.id.clone(), Stage::Sent(answer.clone()));
            taken.push(answer);
        }
        taken
    }

    fn called(&mut self, mut call: Call, result: Result<crate::webhooks::JsonAnswer>) {
        let now = Instant::now();
        if !std::mem::replace(&mut self.called_before, true) {
            self.saved = None;
        }
        let reason = match result {
            Ok(answer) if answer.status == 200 => match Given::read(&answer.body) {
                Some(given) => return self.took(call, now, answer.at, given),
                // A proxy, a login page: not the website, so nothing was delivered.
                None => format!(
                    "{} answered 200, but not with the JSON object a link's website answers",
                    self.host
                ),
            },
            // Smaller now, and sent again at once.
            Ok(answer) if answer.status == 413 && self.shrink(&mut call, now) => {
                return self.put_back(call.sent, now);
            }
            Ok(answer) => self.refused(answer.status),
            Err(e) => format!("cannot call {}: {}", self.host, e.message),
        };
        self.put_back(call.sent, now);
        self.failed(now, call.started, reason);
    }

    /// The website answered as it should.
    fn took(&mut self, call: Call, now: Instant, arrived: Millis, given: Given) {
        self.answered = true;
        self.learn_clock(&call, now, arrived, given.now);
        self.code = None;
        self.failures = 0;
        self.paused_until = now;
        self.shown.state = LinkState::Connected;
        self.shown.reason = None;
        self.shown.last_answer_at = Some(now_ms());
        self.shown.connected = true;
        if self.batch < BATCH_BYTES && now >= self.batch_until {
            self.batch = (self.batch * 2).min(BATCH_BYTES);
            self.batch_until = now + BATCH_KEPT;
        }
        for answer in call.sent {
            self.open.remove(&answer.id);
            self.keep(answer, now);
        }
        let mut new = false;
        for value in given.requests {
            new |= self.take(value, given.now, arrived, call.started, now);
        }
        if new {
            // There may be more where these came from.
            self.next_wait = now;
        } else if call.waits {
            self.next_wait = call.started + IDLE_PACE;
        }
    }

    /// Before the requests of the answer are read: their time is counted on this clock.
    fn learn_clock(&mut self, call: &Call, now: Instant, arrived: Millis, said: Option<Millis>) {
        let heard = said.map(|said| self.clock.heard(said, call.asked, arrived));
        if heard.as_ref().is_some_and(|h| h.close) {
            self.clock_until = now + CLOCK_KNOWN;
            self.clock_calls = 0;
            return;
        }
        if heard.is_some_and(|h| h.anew) {
            self.clock_until = now;
            self.clock_calls = 0;
        }
        if call.waits && call.at_once {
            self.clock_calls += 1;
            if self.clock_calls >= CLOCK_CALLS {
                // This website answers slowly, or without `now`: it is not asked in vain.
                self.clock_until = now + CLOCK_KNOWN;
                self.clock_calls = 0;
            }
        }
    }

    fn put_back(&mut self, sent: Vec<Arc<Answer>>, now: Instant) {
        for answer in sent {
            self.open
                .insert(answer.id.clone(), Stage::Ready { answer, due: now });
        }
    }

    /// After a `413`: half as much in the next call or, when it was one answer alone, the error
    /// that says to ask for less in its place. `false` when nothing can be made smaller.
    fn shrink(&mut self, call: &mut Call, now: Instant) -> bool {
        let refused: usize = call.sent.iter().map(|a| a.size()).sum();
        match call.sent.as_mut_slice() {
            [] => return false,
            [answer] if answer.replaced => return false,
            [answer] => {
                let host = &self.host;
                *answer = Arc::new(Answer::too_large(
                    &answer.id,
                    &format!("{host} does not take an answer of this size (413)"),
                ));
            }
            _ => {}
        }
        // The other call may have been refused too, with more or less in it.
        self.batch = self.batch.min(refused / 2).max(1);
        self.batch_until = now + BATCH_KEPT;
        true
    }

    fn failed(&mut self, now: Instant, started: Instant, reason: String) {
        self.shown.state = LinkState::Failing;
        self.shown.reason = Some(short(&reason));
        // Two calls that one failure ended count once.
        if self.failed_at.is_some_and(|at| started < at) && self.failures > 0 {
            return;
        }
        self.failures = self.failures.saturating_add(1);
        self.failed_at = Some(now);
        let pause = PAUSE_MIN
            .saturating_mul(1 << (self.failures - 1).min(16))
            .min(PAUSE_MAX)
            .min(RETRY_WITHIN.saturating_sub(now.saturating_duration_since(started)))
            .max(PAUSE_MIN);
        self.paused_until = now + pause;
        self.next_wait = self.paused_until;
    }

    /// Why a link fails when its website answers `status`.
    fn refused(&self, status: u16) -> String {
        let host = &self.host;
        match status {
            401 if self.code.is_some() => format!(
                "{host} refused the token (401): it expired, was revoked, or another cluster used \
                 it. Remove this link (`nca link remove {}`) and run `nca setup` with a new token",
                self.id
            ),
            401 => format!(
                "{host} refused this cluster's key (401). The cluster keeps trying, and the link \
                 works again once {host} accepts the key. If the link was ended there for good, \
                 remove it here (`nca link remove {}`)",
                self.id
            ),
            300..=399 => format!(
                "{host} answered {} (redirects are not followed)",
                crate::webhooks::status_text(status)
            ),
            _ => format!("{host} answered {}", crate::webhooks::status_text(status)),
        }
    }

    // ───────────────────────────── requests ─────────────────────────────

    /// Takes one request of a website's answer; whether it is a new one. `asked` is when the call
    /// that brought it started.
    fn take(
        &mut self,
        value: serde_json::Value,
        website_now: Option<Millis>,
        arrived: Millis,
        asked: Instant,
        now: Instant,
    ) -> bool {
        let Some(id) = Request::id_of(&value) else {
            tracing::warn!(link = %self.id, "the website gave a request without a usable id; left out");
            return false;
        };
        if self.open.contains_key(&id) || self.open.len() >= HELD_REQUESTS {
            return false;
        }
        if let Some((_, at)) = self.delivered.get(&id) {
            // The two calls crossed: this one was asked before the answer was there.
            if asked < *at {
                return false;
            }
            if let Some((answer, _)) = self.delivered.remove(&id) {
                self.delivered_bytes = self.delivered_bytes.saturating_sub(answer.size());
                // At the pace of an idle link: a website that never keeps an answer gets it
                // again and again, but not as fast as the network allows.
                let due = now + IDLE_PACE;
                self.open.insert(id, Stage::Ready { answer, due });
            }
            return false;
        }
        match Request::read(&self.id, id.clone(), value, website_now, arrived) {
            Ok(request) => {
                let size = request.size();
                if self.queued_bytes + size > HELD_BYTES {
                    return false;
                }
                self.queued_bytes += size;
                self.queue.push_back(request);
                self.open.insert(id, Stage::Queued);
            }
            Err(e) => {
                let answer = Arc::new(Answer::error(&id, &e, None));
                self.open.insert(id, Stage::Ready { answer, due: now });
            }
        }
        true
    }

    fn start_requests(&mut self) {
        let waiting: usize = self
            .open
            .values()
            .map(|stage| match stage {
                Stage::Ready { answer, .. } | Stage::Sent(answer) => answer.size(),
                _ => 0,
            })
            .sum();
        if waiting >= WAITING_BYTES {
            return;
        }
        while self.work.len() < PARALLEL
            && let Some(request) = self.queue.pop_front()
        {
            self.queued_bytes = self.queued_bytes.saturating_sub(request.size());
            let id = request.id.clone();
            self.open.insert(id.clone(), Stage::Running);
            let handle = self.work.spawn(request::carry_out(
                self.ctx.clone(),
                self.api.clone(),
                self.clock.clone(),
                self.id.clone(),
                request,
            ));
            self.working.insert(handle.id(), id);
        }
    }

    fn worked(&mut self, done: std::result::Result<(Id, Answer), Id>) {
        let (task, answer) = match done {
            Ok((task, answer)) => (task, Some(answer)),
            Err(task) => (task, None),
        };
        let Some(id) = self.working.remove(&task) else {
            return;
        };
        let answer = answer.unwrap_or_else(|| {
            let e = crate::Error::unknown_outcome(
                "the request was interrupted: it may or may not have taken effect",
            );
            Answer::error(&id, &e, None)
        });
        self.open.insert(
            id,
            Stage::Ready {
                answer: Arc::new(answer),
                due: Instant::now(),
            },
        );
    }

    fn keep(&mut self, answer: Arc<Answer>, now: Instant) {
        self.delivered_bytes += answer.size();
        self.delivered_order.push_back(answer.id.clone());
        self.delivered.insert(answer.id.clone(), (answer, now));
        while self.delivered_order.len() > KEPT_ANSWERS || self.delivered_bytes > KEPT_BYTES {
            let Some(oldest) = self.delivered_order.pop_front() else {
                break;
            };
            if let Some((answer, _)) = self.delivered.remove(&oldest) {
                self.delivered_bytes = self.delivered_bytes.saturating_sub(answer.size());
            }
        }
    }

    // ───────────────────────────── the link's state ─────────────────────────────

    /// Commits what `GET /v3/links` shows when it changed, and the time of the last answer once a
    /// minute. The leader refuses it while a machine may run a version without links, and without
    /// a quorum: nothing waits for it, and what is wanted then is tried again. When to look again.
    fn save(&mut self) -> Option<Instant> {
        if self.saving.is_some() || self.saved.as_ref() == Some(&self.shown) {
            return None;
        }
        let only_the_time = self.saved.as_ref().is_some_and(|saved| {
            *saved
                == Shown {
                    last_answer_at: saved.last_answer_at,
                    ..self.shown.clone()
                }
        });
        let mut at = self.save_after;
        if only_the_time && let Some(saved_at) = self.saved_at {
            at = at.max(saved_at + SAVE_EVERY);
        }
        if Instant::now() < at {
            return Some(at);
        }
        let shown = self.shown.clone();
        let command = Command::SetLinkState {
            id: self.id.clone(),
            state: shown.state,
            reason: shown.reason.clone(),
            last_answer_at: shown.last_answer_at,
            connected: shown.connected,
        };
        let ctx = self.ctx.clone();
        let saving = Box::pin(async move { ctx.propose(command).await });
        self.saving = Some((shown, saving));
        None
    }

    fn save_ended(&mut self, done: Result<Response>) {
        let Some((shown, _)) = self.saving.take() else {
            return;
        };
        let now = Instant::now();
        match done.and_then(|response| response) {
            Ok(_) => {
                self.saved = Some(shown);
                self.saved_at = Some(now);
                self.save_after = now + SAVE_PACE;
            }
            Err(e) => {
                tracing::debug!(link = %self.id, error = %e.message, "a link's state was not saved yet");
                self.saved = None;
                self.save_after = now + SAVE_RETRY;
            }
        }
    }
}

/// The fields of a website's answer the loop reads; any other is ignored.
struct Given {
    now: Option<Millis>,
    requests: Vec<serde_json::Value>,
}

impl Given {
    /// `None` when the body is not a JSON object with a list of requests, or none.
    fn read(body: &[u8]) -> Option<Given> {
        let mut object: serde_json::Map<String, serde_json::Value> =
            serde_json::from_slice(body).ok()?;
        let requests = match object.remove("requests") {
            None | Some(serde_json::Value::Null) => Vec::new(),
            Some(serde_json::Value::Array(requests)) => requests,
            Some(_) => return None,
        };
        Some(Given {
            now: object.get("now").and_then(request::millis),
            requests,
        })
    }
}

fn short(s: &str) -> String {
    s.chars().take(REASON_CHARS).collect()
}
