//! (1.2.6) Automatic certificates (`plans/1.2.6/README.md`, section 2): the leader gets and renews
//! a certificate for every HTTPS domain that no uploaded one covers, without any setting.
//!
//! - [`client`]: the authority's protocol. [`order`]: one order from any point to its end.
//! - [`schedule`]: when a domain is tried again. [`look`]: its DNS, and who answers at an address.
//!   [`explain`]: why it has no certificate, in one sentence.
//! - [`internal`]: the cluster's own root, for `https="internal"`.
//! - [`handover`]: what an ingress machine gives to the cluster when it leaves Caddy.
//! - [`CertificateTask`] (here): what is due, how much of it at once.
//!
//! What has to outlive a leader is in the state (`state::automatic`): the account, each open order
//! before the authority is asked for anything, and when each check was asked for. The rest is the
//! leader's memory, and a new leader does well without it.
//!
//! A certificate reaches the ingress machines over their view, which names it, and
//! `machine::certificates`, which fetches it.

pub mod certificate;
pub mod client;
pub mod explain;
pub mod handover;
pub mod internal;
pub mod look;
pub(crate) mod machines;
pub(crate) mod order;
pub mod schedule;

use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use crate::state::DispatchWake;
use crate::state::automatic::{
    Cause, CertificateChange, CertificateState, DomainRow, MAX_CHECKS, Sealed, counts,
};
use crate::types::*;
use client::{AccountKey, Authority, Fault};
use handover::Issuer;
use order::{Done, Job, Seen};
use rand::RngExt;
use std::collections::{BTreeMap, BTreeSet, HashMap, VecDeque};
use std::net::IpAddr;
use std::sync::Arc;
use std::time::Duration;
use tokio::task::JoinSet;
use tokio::time::Instant;

/// Orders at once, for the whole cluster. The authority's client paces their requests.
const ORDERS: usize = 16;
/// Of them for domains that have failed before: the others are for renewals and for domains that
/// were never tried, which most likely succeed.
const RETRIES: usize = ORDERS * 3 / 4;
/// How many orders those may make in [`BUDGET_TIME`]. Let's Encrypt allows an account 300.
const RETRY_BUDGET: usize = 150;
const BUDGET_TIME: Duration = Duration::from_secs(3 * 3600);
/// The rows are read again after a change, and this often without one.
const REFRESH: Duration = Duration::from_secs(60);
/// While the cluster still moves from Caddy or runs an older daemon somewhere.
const NOT_YET: Duration = Duration::from_secs(2);
/// The authority's directory is read again after this long.
const DIRECTORY_KEPT: Duration = Duration::from_secs(12 * 3600);
/// How often a failing domain is looked at, and how many of them in a second.
const LOOK: Duration = Duration::from_secs(30);
const LOOKS: usize = 50;
/// Tries before the time, for each domain in a day. Whoever repairs a record needs one or two; a
/// name whose answers change all the time must not use up the failures the authority forgives.
const EARLY: usize = 3;
const DAY: Duration = Duration::from_secs(86_400);
/// Addresses of a failing domain that are remembered.
const ADDRESSES: usize = 64;
/// How often the authority may be asked when to renew one certificate.
const SUGGEST_MIN: Duration = Duration::from_secs(60);
const SUGGEST_MAX: Duration = Duration::from_secs(12 * 3600);
/// Such questions at once: they wait for the orders' requests.
const SUGGESTS: usize = 2;
/// Internal certificates signed and stored together.
const SIGNED: usize = 500;
/// How long a pass goes on with them. The next one follows at once if some are left.
const SIGNING: Duration = Duration::from_secs(1);

/// What all orders of a term use.
pub(crate) struct Shared {
    pub authority: Authority,
    pub data_key: crate::auth::DataKey,
    pub looker: Arc<look::Looker>,
    /// The authority as a person knows it.
    pub name: String,
}

/// A failing domain, since it fails and this node leads.
struct Watched {
    /// As it was when last looked at. `None`: never.
    seen: Option<Seen>,
    /// Every address it had, and every one that answered as this cluster.
    known: BTreeSet<IpAddr>,
    ours: BTreeSet<IpAddr>,
    next: Instant,
    /// The authority wants no try before.
    hold: Option<Instant>,
}

impl Watched {
    fn new() -> Watched {
        Watched {
            seen: None,
            known: BTreeSet::new(),
            ours: BTreeSet::new(),
            next: Instant::now() + LOOK,
            hold: None,
        }
    }

    /// Whether `seen` is a reason to try before the time.
    fn better(&self, seen: &Seen) -> bool {
        // The first look of a new leader: what was there when the domain failed isn't known. Its
        // own schedule goes on.
        let Some(before) = &self.seen else {
            return false;
        };
        seen.addresses.iter().any(|a| !self.known.contains(a))
            || seen.ours.iter().any(|a| !self.ours.contains(a))
            || seen.all_ours() && !before.all_ours()
            || before.taken.iter().any(|t| !seen.taken.contains(t))
    }

    fn saw(&mut self, seen: Option<Seen>) {
        self.next = Instant::now() + LOOK;
        let Some(seen) = seen else { return };
        if self.known.len() > ADDRESSES {
            self.known.clear();
            self.ours.clear();
        }
        self.known.extend(&seen.addresses);
        self.ours.extend(&seen.ours);
        self.seen = Some(seen);
    }
}

/// A limit of the authority that some domains share.
struct Shut {
    /// The registered domain; `None`: every order of the account.
    name: Option<String>,
    /// When the next of the domains may try, and how much later each one after it.
    next: Millis,
    every: Millis,
}

enum Finished {
    Order(Done),
    /// `None`: nobody could be asked.
    Look(String, Option<Seen>),
    /// When to ask about the certificate again.
    Suggest(String, Duration),
    Opened(std::result::Result<Arc<Shared>, Fault>),
}

#[derive(Default)]
pub struct CertificateTask {
    /// The rows of the domains that are to have a certificate now.
    rows: BTreeMap<String, DomainRow>,
    stale: bool,
    /// Its own look at what wakes it: a wake that comes together with the interval ends in an
    /// ordinary pass, which must read the rows again too.
    changes: Option<tokio::sync::watch::Receiver<()>>,
    refresh_at: Option<Instant>,
    /// Every daemon knows automatic certificates.
    known: bool,
    /// Domains without a certificate may get one of the authority; internal ones may be signed.
    may_order: bool,
    may_sign: bool,
    has_root: bool,
    /// After a failure to sign.
    sign_at: Option<Instant>,
    shared: Option<Arc<Shared>>,
    opened_at: Option<Instant>,
    opening: bool,
    looker: Arc<look::Looker>,
    work: JoinSet<Finished>,
    ordering: BTreeSet<String>,
    /// Those of them that failed before, and when the last of such orders were made.
    retrying: BTreeSet<String>,
    retried: VecDeque<Instant>,
    looking: BTreeSet<String>,
    suggesting: usize,
    watched: HashMap<String, Watched>,
    /// Domains that changed in a way that may help: they are tried before their time, on this port
    /// first.
    early: HashMap<String, u16>,
    /// When each domain was tried early in the last day.
    early_at: HashMap<String, Vec<Instant>>,
    suggest_at: HashMap<String, Instant>,
    limits: Vec<Shut>,
}

#[async_trait::async_trait]
impl LeaderTask for CertificateTask {
    fn name(&self) -> &'static str {
        "certificates"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(1)
    }

    fn wake_on_commit(&self) -> Option<DispatchWake> {
        Some(DispatchWake::Certificates)
    }

    async fn start_term(&mut self, ctx: &LeaderContext) -> Result<()> {
        self.changes = Some(ctx.state.dispatch_changes(DispatchWake::Certificates));
        Ok(())
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        self.collect(ctx).await?;
        if let Some(changes) = &mut self.changes
            && changes.has_changed().unwrap_or(true)
        {
            changes.borrow_and_update();
            self.stale = true;
        }
        let now = Instant::now();
        if self.stale || self.refresh_at.is_none_or(|at| at <= now) {
            self.refresh(ctx).await?;
            // A domain that is new gets its certificate in this pass, not in the next.
            if self.stale {
                self.refresh(ctx).await?;
            }
        }
        if self.may_sign && self.sign_at.is_none_or(|at| at <= now) {
            self.sign_at = None;
            // A root that can't sign is no reason to let the other certificates end.
            if let Err(e) = self.sign(ctx).await {
                tracing::warn!(error = %e, "no internal certificate could be signed; the next try is in a minute");
                self.sign_at = Some(now + REFRESH);
            }
        }
        if self.known {
            self.order(ctx).await?;
            self.look(ctx);
            self.suggest(ctx);
            self.warn(ctx).await?;
        }
        Ok(())
    }
}

impl CertificateTask {
    /// Takes what finished since the last pass.
    async fn collect(&mut self, ctx: &LeaderContext) -> Result<()> {
        while let Some(finished) = self.work.try_join_next() {
            let finished = match finished {
                Ok(finished) => finished,
                Err(e) => {
                    // Which one is not known: all may be started again. An order that still runs
                    // is only asked for twice at the authority.
                    tracing::error!(error = %e, "an order for a certificate ended by itself");
                    self.work.abort_all();
                    self.ordering.clear();
                    self.retrying.clear();
                    self.looking.clear();
                    self.suggesting = 0;
                    self.opening = false;
                    self.stale = true;
                    continue;
                }
            };
            match finished {
                Finished::Order(done) => {
                    self.ordering.remove(&done.domain);
                    if self.retrying.remove(&done.domain) {
                        let now = Instant::now();
                        self.retried.extend((0..done.orders).map(|_| now));
                    }
                    self.stale = true;
                    if let Some(again) = done.suggest {
                        self.suggest_in(&done.domain, again);
                    }
                    if let Some((limit, next)) = done.limit {
                        self.limits.retain(|shut| shut.name != limit.name);
                        self.limits.push(Shut {
                            name: limit.name,
                            next,
                            every: limit.every.unwrap_or(60_000).max(1000),
                        });
                    }
                    if done.failed {
                        let watched = self.watched.entry(done.domain).or_insert_with(Watched::new);
                        watched.saw(done.seen);
                        watched.hold = done.hold.map(|hold| Instant::now() + hold);
                    }
                }
                Finished::Look(domain, seen) => {
                    self.looking.remove(&domain);
                    self.looked(domain, seen);
                }
                Finished::Suggest(domain, again) => {
                    self.suggesting = self.suggesting.saturating_sub(1);
                    self.suggest_in(&domain, again);
                    self.stale = true;
                }
                Finished::Opened(Ok(shared)) => {
                    self.opening = false;
                    self.opened_at = Some(Instant::now());
                    self.shared = Some(shared);
                }
                Finished::Opened(Err(fault)) => {
                    self.opening = false;
                    self.cannot_ask(ctx, fault).await?;
                }
            }
        }
        Ok(())
    }

    /// Reads the rows again, and brings them in line with the routes.
    async fn refresh(&mut self, ctx: &LeaderContext) -> Result<()> {
        let state = ctx.state.clone();
        let read = tokio::task::spawn_blocking(move || -> Result<_> {
            if !state.knows_126() {
                return Ok(None);
            }
            let settled = state.ingress_settled()?;
            let handed_over = settled || state.ingress_handed_over()?;
            let (wanted, rows) = state.read(|c| {
                Ok((
                    crate::state::automatic::wanted(c)?,
                    crate::state::automatic::rows(c)?,
                ))
            })?;
            let has_root = state.internal_root()?.is_some();
            Ok(Some((settled, handed_over, has_root, wanted, rows)))
        })
        .await
        .map_err(crate::Error::internal)??;
        self.stale = false;
        let Some((settled, handed_over, has_root, wanted, rows)) = read else {
            self.known = false;
            self.may_order = false;
            self.may_sign = false;
            self.refresh_at = Some(Instant::now() + NOT_YET);
            return Ok(());
        };
        self.known = true;
        self.may_order = settled;
        self.may_sign = handed_over;
        self.has_root = has_root;
        self.refresh_at = Some(Instant::now() + if settled { REFRESH } else { NOT_YET });
        let now = now_ms();
        let mut changes = Vec::new();
        let mut known = BTreeMap::new();
        let mut others = BTreeSet::new();
        for row in rows {
            match wanted.get(&row.domain) {
                Some(issuer) if *issuer == row.issuer => {
                    known.insert(row.domain.clone(), row);
                }
                Some(issuer) => {
                    others.insert(row.domain.clone());
                    changes.push((row.domain, CertificateChange::Track { issuer: *issuer }))
                }
                None => {
                    // Kept while it may be wanted again: its certificate until that ends, its
                    // ledger until it says nothing any more.
                    let checked = row.checks.iter().any(|at| counts(*at, now));
                    let good = row.valid(now) || row.kept_until.is_some_and(|end| end > now);
                    if !good && !checked && !self.ordering.contains(&row.domain) {
                        changes.push((row.domain, CertificateChange::Forget));
                    }
                }
            }
        }
        for (domain, issuer) in &wanted {
            if !known.contains_key(domain) && !others.contains(domain) {
                changes.push((domain.clone(), CertificateChange::Track { issuer: *issuer }));
            }
        }
        self.rows = known;
        let rows = &self.rows;
        let failing = |domain: &String| {
            rows.get(domain)
                .is_some_and(|r| r.state == CertificateState::Failing)
        };
        self.watched.retain(|domain, _| failing(domain));
        self.early.retain(|domain, _| failing(domain));
        self.early_at.retain(|_, tries| {
            tries.retain(|at| at.elapsed() < DAY);
            !tries.is_empty()
        });
        self.suggest_at
            .retain(|domain, _| rows.contains_key(domain));
        if !changes.is_empty() {
            propose(ctx, changes).await?;
            self.stale = true;
        }
        Ok(())
    }

    // ───────────────────────────── orders ─────────────────────────────

    /// When `row` is due, by its schedule, the ledger and what was seen since.
    fn due(&self, row: &DomainRow, now: Millis) -> Millis {
        let at = match row.state {
            // An order that is open was begun by a leader that is gone.
            CertificateState::Ready if !row.ordered => schedule::renewal(row, now),
            CertificateState::Ready | CertificateState::Issuing | CertificateState::Waiting => now,
            CertificateState::Failing if self.early.contains_key(&row.domain) => now,
            CertificateState::Failing => schedule::retry(row, now),
        };
        at.max(row.ledger_free(now))
    }

    /// Whether the authority may be asked for `row` now. While an ingress machine still moves from
    /// Caddy its certificate may be on its way, so a first order waits. A renewal does not, nor
    /// does an order that is open: no machine may hold those back.
    fn may_ask(&self, row: &DomainRow) -> bool {
        row.issuer == Issuer::Acme
            && (self.may_order || row.id.is_some() || row.ordered)
            && !self.ordering.contains(&row.domain)
    }

    async fn order(&mut self, ctx: &LeaderContext) -> Result<()> {
        const FAILED: u8 = 2;
        let now = now_ms();
        let mut due: Vec<(u8, Millis, String)> = self
            .rows
            .values()
            .filter(|row| self.may_ask(row))
            .map(|row| (row, self.due(row, now)))
            .filter(|(_, at)| *at <= now)
            .map(|(row, at)| {
                // Renewals first, the one that ends first before the others. Then what was never
                // tried, then what failed: with a certificate, seen to be repaired, all others.
                let end = row.not_after.filter(|_| row.id.is_some());
                let (class, at) = match (end, row.tries) {
                    (Some(end), 0) => (0, end),
                    (None, 0) => (1, at),
                    (Some(end), _) => (FAILED, end),
                    (None, _) if self.early.contains_key(&row.domain) => (FAILED + 1, at),
                    (None, _) => (FAILED + 2, at),
                };
                (class, at, row.domain.clone())
            })
            .collect();
        if due.is_empty() {
            return Ok(());
        }
        due.sort();
        self.limits.retain(|shut| shut.next > now);
        self.retried.retain(|at| at.elapsed() < BUDGET_TIME);
        let mut later = Vec::new();
        for (class, _, domain) in due {
            if self.ordering.len() >= ORDERS {
                break;
            }
            let retries = self.retrying.len();
            // All that come after it failed before too.
            if class >= FAILED
                && (retries >= RETRIES || self.retried.len() + retries >= RETRY_BUDGET)
            {
                break;
            }
            let Some(row) = self.rows.get(&domain) else {
                continue;
            };
            if let Some(change) = shut(&mut self.limits, row, now) {
                self.early.remove(&domain);
                later.push((domain, change));
                continue;
            }
            let Some(shared) = self.shared.clone().filter(|_| {
                self.opened_at
                    .is_some_and(|at| at.elapsed() < DIRECTORY_KEPT)
            }) else {
                self.open(ctx);
                break;
            };
            let recent = row.checks.iter().filter(|at| counts(**at, now));
            let room = MAX_CHECKS.saturating_sub(recent.count()) >= 2;
            let early = self.early.remove(&domain);
            let port = match (early, row.port) {
                (Some(port), _) => port,
                (None, None) => 80,
                // The port that worked, or after a failure the other one.
                (None, Some(port)) if row.state == CertificateState::Failing => order::other(port),
                (None, Some(port)) => port,
            };
            let job = Job {
                both: room && (row.tries == 0 || early.is_some()),
                port,
                row: row.clone(),
            };
            if class >= FAILED {
                self.retrying.insert(domain.clone());
            }
            self.ordering.insert(domain);
            let ctx = ctx.clone();
            self.work
                .spawn(async move { Finished::Order(order::run(ctx, shared, job).await) });
        }
        if !later.is_empty() {
            propose(ctx, later).await?;
            self.stale = true;
        }
        Ok(())
    }

    /// Makes the account and reads the authority's directory, beside the pass.
    fn open(&mut self, ctx: &LeaderContext) {
        if self.opening {
            return;
        }
        self.opening = true;
        let (ctx, looker) = (ctx.clone(), self.looker.clone());
        self.work.spawn(async move {
            Finished::Opened(
                open(&ctx, looker)
                    .await
                    .unwrap_or_else(|e| Err(Fault::Unreachable(e.message))),
            )
        });
    }

    /// Without the authority every domain that is due has failed, for the same reason.
    async fn cannot_ask(&mut self, ctx: &LeaderContext, fault: Fault) -> Result<()> {
        tracing::warn!(directory = %ctx.cfg.acme_directory, ?fault, "the certificate authority can't be asked");
        let now = now_ms();
        let changes: Vec<_> = self
            .rows
            .values()
            .filter(|row| self.may_ask(row) && self.due(row, now) <= now)
            .map(|row| {
                let findings = explain::Findings {
                    domain: row.domain.clone(),
                    authority: explain::authority_name(&ctx.cfg.acme_directory),
                    caa_name: None,
                    addresses: look::Addresses::Unknown,
                    visits: Vec::new(),
                    checks: Vec::new(),
                    fault: Some(fault.clone()),
                    taken: Vec::new(),
                    machines: Vec::new(),
                };
                let explained = explain::explain(&findings, now);
                let next = schedule::next_try(
                    row.tries.saturating_add(1),
                    now,
                    row.not_after.filter(|_| row.id.is_some()),
                    explained.not_before,
                    explained.cause == Cause::Limit,
                );
                (
                    row.domain.clone(),
                    CertificateChange::Failed {
                        cause: explained.cause,
                        reason: explained.reason,
                        next_try: next,
                        over: false,
                    },
                )
            })
            .collect();
        if !changes.is_empty() {
            propose(ctx, changes).await?;
            self.stale = true;
        }
        Ok(())
    }

    // ───────────────────────────── failing domains ─────────────────────────────

    fn look(&mut self, ctx: &LeaderContext) {
        let Some(shared) = &self.shared else { return };
        let now = Instant::now();
        let mut failing: Vec<(Option<Instant>, &String)> = self
            .rows
            .values()
            .filter(|row| self.may_ask(row) && row.state == CertificateState::Failing)
            // Nothing that is seen at the domain changes what the authority allows, or whether it
            // can be reached.
            .filter(|row| !matches!(row.cause, Some(Cause::Limit | Cause::Unreachable)))
            .map(|row| &row.domain)
            .filter(|domain| !self.looking.contains(*domain) && !self.early.contains_key(*domain))
            .map(|domain| (self.watched.get(domain).map(|w| w.next), domain))
            .filter(|(next, _)| next.is_none_or(|next| next <= now))
            .collect();
        if failing.is_empty() {
            return;
        }
        // The one that waits longest first, so that each gets its turn however many there are.
        failing.sort();
        let failing: Vec<String> = failing
            .into_iter()
            .take(LOOKS.saturating_sub(self.looking.len()))
            .map(|(_, domain)| domain.clone())
            .collect();
        let own: Arc<Vec<IpAddr>> = Arc::new(
            machines::addresses(ctx)
                .into_iter()
                .flat_map(|(_, addresses)| addresses)
                .collect(),
        );
        // The same for all of them.
        let taken = {
            let ctx = ctx.clone();
            futures_util::future::FutureExt::shared(async move { machines::taken(&ctx).await })
        };
        for domain in failing {
            self.looking.insert(domain.clone());
            let (shared, taken, own) = (shared.clone(), taken.clone(), own.clone());
            self.work.spawn(async move {
                let addresses = shared.looker.addresses(&domain).await;
                let visits = order::visits(&shared, &domain, &addresses, &own).await;
                let seen = Seen::of(addresses, &visits, taken.await);
                Finished::Look(domain, seen)
            });
        }
    }

    /// Takes what was seen now. A domain that looks repaired is tried before its time.
    fn looked(&mut self, domain: String, seen: Option<Seen>) {
        let watched = self
            .watched
            .entry(domain.clone())
            .or_insert_with(Watched::new);
        let better = seen.as_ref().is_some_and(|seen| watched.better(seen));
        watched.saw(seen);
        let held = watched.hold.is_some_and(|until| until > Instant::now());
        if !better || held {
            return;
        }
        let tries = self.early_at.entry(domain.clone()).or_default();
        tries.retain(|at| at.elapsed() < DAY);
        if tries.len() < EARLY {
            tries.push(Instant::now());
            // The one that is known to answer. 443 is tried after it.
            self.early.insert(domain, 80);
        }
    }

    /// Tells once more about the domains whose certificate is about to end: those that fail, and
    /// those that were not renewed in time for whatever reason.
    async fn warn(&mut self, ctx: &LeaderContext) -> Result<()> {
        let now = now_ms();
        let changes: Vec<_> = self
            .rows
            .values()
            .filter(|row| row.state == CertificateState::Failing || row.overdue(now))
            .filter_map(|row| {
                let days = crate::state::automatic::warn_day(row, now)?;
                row.told(now)
                    .is_none_or(|told| days < told)
                    .then(|| (row.domain.clone(), CertificateChange::Warn { days }))
            })
            .collect();
        if !changes.is_empty() {
            propose(ctx, changes).await?;
            self.stale = true;
        }
        Ok(())
    }

    // ───────────────────────────── when to renew ─────────────────────────────

    fn suggest_in(&mut self, domain: &str, again: Duration) {
        self.suggest_at.insert(
            domain.to_string(),
            Instant::now() + again.clamp(SUGGEST_MIN, SUGGEST_MAX),
        );
    }

    /// Asks the authority when to renew what it issued. Its answer can change: before it revokes
    /// certificates it moves their window to now.
    fn suggest(&mut self, ctx: &LeaderContext) {
        let Some(shared) = self.shared.clone() else {
            // The authority is asked without an order too, or a cluster whose certificates are all
            // good would never ask.
            let asks = |row: &DomainRow| {
                row.issuer == Issuer::Acme
                    && row.directory.as_deref() == Some(ctx.cfg.acme_directory.as_str())
            };
            if self.opened_at.is_none() && self.rows.values().any(asks) {
                self.open(ctx);
                self.opened_at = Some(Instant::now());
            }
            return;
        };
        let now = Instant::now();
        for row in self.rows.values() {
            if self.suggesting >= SUGGESTS {
                break;
            }
            if row.directory.as_deref() != Some(shared.authority.address.as_str())
                || row.state != CertificateState::Ready
                || self.ordering.contains(&row.domain)
            {
                continue;
            }
            // A new leader doesn't know when it was asked last, and doesn't ask for all at once.
            let at = *self
                .suggest_at
                .entry(row.domain.clone())
                .or_insert_with(|| {
                    let left = (row.renew_at.unwrap_or(0) - now_ms()).max(2000) / 2;
                    let most = SUGGEST_MAX / 2;
                    let within = Duration::from_millis(left as u64).min(most);
                    now + within.mul_f64(rand::rng().random_range(0.0..1.0))
                });
            if at > now {
                continue;
            }
            self.suggesting += 1;
            self.suggest_at
                .insert(row.domain.clone(), now + SUGGEST_MAX);
            let (ctx, shared, row) = (ctx.clone(), shared.clone(), row.clone());
            self.work.spawn(async move {
                let again = suggest(&ctx, &shared, &row).await;
                Finished::Suggest(row.domain, again)
            });
        }
    }

    // ───────────────────────────── internal certificates ─────────────────────────────

    async fn sign(&mut self, ctx: &LeaderContext) -> Result<()> {
        let now = now_ms();
        // Made as soon as every machine has given what it had, also when nothing is to be signed
        // yet: until there is one, a machine that still moves could bring its own.
        if !self.has_root {
            let root = internal::root(now, &crate::webhooks::local_data_key(&ctx.local)?)?;
            ctx.propose(Command::AdoptCertificates {
                machine: None,
                certificates: Vec::new(),
                root: Some(root),
            })
            .await??;
            self.has_root = true;
        }
        let due: Vec<String> = self
            .rows
            .values()
            .filter(|row| row.issuer == Issuer::Internal && self.due(row, now) <= now)
            .map(|row| row.domain.clone())
            .collect();
        if due.is_empty() {
            return Ok(());
        }
        let data_key = crate::webhooks::local_data_key(&ctx.local)?;
        let root = ctx
            .state
            .internal_root()?
            .ok_or_else(|| crate::Error::internal("the internal root was not stored"))?;
        let signer = Arc::new(internal::Signer::open(&root, &data_key)?);
        self.stale = true;
        let began = Instant::now();
        for domains in due.chunks(SIGNED) {
            if began.elapsed() >= SIGNING {
                break;
            }
            let (signer, data_key, domains) = (signer.clone(), data_key.clone(), domains.to_vec());
            let signed = tokio::task::spawn_blocking(move || -> Result<Vec<_>> {
                domains
                    .into_iter()
                    .map(|domain| {
                        let (certificate, renewal) = signer.sign(&domain, now, &data_key)?;
                        let change = CertificateChange::Issued {
                            order_url: None,
                            directory: None,
                            certificate: Box::new(certificate),
                            renewal,
                        };
                        Ok((domain, change))
                    })
                    .collect()
            })
            .await
            .map_err(crate::Error::internal)??;
            propose(ctx, signed).await?;
        }
        Ok(())
    }
}

/// Whether a limit that another domain ran into holds for `row` too. Then it isn't asked for: it
/// gets its turn in the order in which the authority will allow them. Renewals are not limited.
fn shut(limits: &mut [Shut], row: &DomainRow, now: Millis) -> Option<CertificateChange> {
    if row.id.is_some() || row.ordered {
        return None;
    }
    let shut = limits.iter_mut().find(|shut| match &shut.name {
        Some(name) => {
            row.domain == *name
                || row
                    .domain
                    .strip_suffix(name.as_str())
                    .is_some_and(|rest| rest.ends_with('.'))
        }
        None => true,
    })?;
    // Its turn has come: the authority decides.
    if row.cause == Some(Cause::Limit) {
        return None;
    }
    shut.next = shut.next.max(now) + shut.every;
    // With very many the last ones would wait for months. They ask after a week, but not all at once.
    let last = now + schedule::LONGEST_LIMIT;
    if shut.next > last {
        shut.next = last - rand::rng().random_range(0..86_400_000);
    }
    let next = explain::time(shut.next);
    let reason = match &shut.name {
        Some(name) => format!(
            "other domains of {name} have used up what the certificate authority allows for now. \
             Next try: {next}. A wildcard certificate of your own avoids this"
        ),
        None => format!(
            "this cluster has used up the orders that the certificate authority allows for now. \
             Next try: {next}"
        ),
    };
    Some(CertificateChange::Failed {
        cause: Cause::Limit,
        reason,
        next_try: shut.next,
        over: false,
    })
}

async fn propose(ctx: &LeaderContext, changes: Vec<(String, CertificateChange)>) -> Result<()> {
    let commands = changes
        .into_iter()
        .map(|(domain, change)| Command::AutomaticCertificate { domain, change })
        .collect();
    for response in ctx.propose_all(commands).await? {
        response?;
    }
    Ok(())
}

async fn open(
    ctx: &LeaderContext,
    looker: Arc<look::Looker>,
) -> Result<std::result::Result<Arc<Shared>, Fault>> {
    let data_key = crate::webhooks::local_data_key(&ctx.local)?;
    let address = ctx.cfg.acme_directory.clone();
    let stored = |ctx: &LeaderContext| ctx.state.read(crate::state::automatic::account_key);
    let account = |key: &Sealed, fingerprint: &str, url: Option<String>| Command::PutAcmeAccount {
        directory: address.clone(),
        key: key.clone(),
        fingerprint: fingerprint.to_string(),
        url,
    };
    // Stored before the authority hears of it: whoever leads next has the same account.
    if stored(ctx)?.is_none() {
        let key = AccountKey::generate()?;
        let fingerprint = AccountKey::open(&key)?.fingerprint;
        ctx.propose(account(&Sealed(data_key.seal(&key)?), &fingerprint, None))
            .await??;
    }
    let (sealed, _) =
        stored(ctx)?.ok_or_else(|| crate::Error::internal("the account's key was not stored"))?;
    let key = AccountKey::open(&sealed.open_bytes(&data_key)?)?;
    let fingerprint = key.fingerprint.clone();
    let known = ctx.state.acme_account(&address)?.and_then(|a| a.url);
    let opened = async {
        let authority = Authority::open(
            &address,
            &ctx.cfg.acme_profile,
            &ctx.cfg.extra_acme_roots,
            key,
            known.clone(),
        )
        .await?;
        if known.is_none() {
            authority.register().await?;
        }
        Ok::<_, Fault>(authority)
    };
    let authority = match opened.await {
        Ok(authority) => authority,
        Err(fault) => return Ok(Err(fault)),
    };
    if known.is_none() {
        ctx.propose(account(&sealed, &fingerprint, authority.account()))
            .await??;
    }
    Ok(Ok(Arc::new(Shared {
        name: explain::authority_name(&address),
        authority,
        data_key,
        looker,
    })))
}

/// Asks when to renew `row`'s certificate and stores another time than the one that is there.
/// Answers when to ask again.
async fn suggest(ctx: &LeaderContext, shared: &Shared, row: &DomainRow) -> Duration {
    const FAILED: Duration = Duration::from_secs(3600);
    let (Some(id), Some(not_before), Some(not_after)) = (&row.id, row.not_before, row.not_after)
    else {
        return FAILED;
    };
    let Ok(Some(chain)) = ctx.state.automatic_chain(id) else {
        return FAILED;
    };
    let Some(suggested) = order::suggestion(&shared.authority, &chain).await else {
        return FAILED;
    };
    if row.window != Some(suggested.window) {
        let renewal = certificate::in_window(suggested.window, not_before, not_after, row.renew_at);
        let change = CertificateChange::Renew {
            id: id.clone(),
            renewal,
        };
        if let Err(e) = propose(ctx, vec![(row.domain.clone(), change)]).await {
            tracing::debug!(domain = %row.domain, error = %e, "the time to renew was not stored");
        }
    }
    suggested.again
}
