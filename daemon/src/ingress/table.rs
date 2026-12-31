//! (1.2.6) What the daemon sent, as requests look it up, and the exchange of one table for the next.
//!
//! A request reads the table without waiting for anybody: each thread keeps the current one and
//! compares a number. A request in progress keeps what it found, so nothing ends with a table. What
//! has to outlive one hangs on a pod's address (kept connections, its last failure) or on a
//! domain or app (its count of requests) and is taken over by the next.

use super::clock;
use super::disk::{Certain, Disk};
use super::pool::Pod;
use super::protocol::TrialWave;
use super::protocol::{self, Certificate, CertificateId, Loaded, WhenEmpty};
use super::steps::{Share, Who};
use super::tls;
use super::trial::{Asked, Past, Trial, Trials};
use hyper::Request;
use hyper::header::HeaderValue;
use rustls::sign::CertifiedKey;
use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::net::SocketAddr;
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, RwLock};
use tokio::sync::{OwnedSemaphorePermit, watch};

/// The table in use. Read with [`domain`].
#[derive(Default)]
struct Live {
    domains: HashMap<Box<str>, Arc<Domain>>,
    fingerprint: Option<Arc<str>>,
}

/// A domain that did not change is the same one in the next table.
pub struct Domain {
    /// The longest path first, then in the daemon's order.
    http: Vec<Route>,
    https: Vec<Route>,
    pub automatic: bool,
    pub certificate: Option<Arc<Served>>,
    pub challenge: Option<Arc<Challenge>>,
    pub count: Arc<Count>,
}

pub struct Route {
    app: Arc<str>,
    count: Arc<Count>,
    /// Without a `/` at its end: `""` is everything.
    path: Box<str>,
    pods: Box<[Arc<Pod>]>,
    trial: Option<OnTrial>,
    past: Arc<Past>,
    when_empty: WhenEmpty,
    until: Option<u64>,
    /// Whose turn it is.
    turn: AtomicUsize,
}

/// The new version beside a route's pods.
struct OnTrial {
    trial: Arc<Trial>,
    pods: Box<[Arc<Pod>]>,
    of: u32,
    /// (1.2.12) Which visitors get it, in a rollout with steps.
    share: Option<Share>,
}

/// A certificate that can be served.
pub struct Served {
    id: CertificateId,
    pub key: Arc<CertifiedKey>,
}

/// The certificate that answers a check on port 443, and what it was made from.
pub struct Challenge {
    pub certificate: Arc<CertifiedKey>,
    token: String,
    fingerprint: Arc<str>,
}

/// The requests of one domain or one app.
#[derive(Default)]
pub struct Count {
    open: AtomicU64,
    /// When the last one began or ended ([`clock::now`]); zero for never.
    last: AtomicU64,
}

/// One request in progress, a held one and a WebSocket included. It ends when this is dropped.
pub struct Open {
    domain: Arc<Count>,
    app: Option<Arc<Count>>,
}

impl Count {
    fn begin(self: &Arc<Self>, now: u64) -> Arc<Self> {
        self.open.fetch_add(1, Ordering::Relaxed);
        self.last.fetch_max(now, Ordering::Relaxed);
        self.clone()
    }

    fn end(&self, now: u64) {
        self.last.fetch_max(now, Ordering::Relaxed);
        self.open.fetch_sub(1, Ordering::Release);
    }
}

impl Drop for Open {
    fn drop(&mut self) {
        let now = clock::now();
        self.domain.end(now);
        if let Some(app) = &self.app {
            app.end(now);
        }
    }
}

impl Domain {
    fn route(&self, https: bool, path: &str) -> Option<&Route> {
        let path = super::path::cleaned(path);
        let routes = if https { &self.https } else { &self.http };
        routes.iter().find(|r| super::path::covers(&r.path, &path))
    }

    /// Port 80 only sends visitors to port 443.
    pub fn only_https(&self) -> bool {
        self.http.is_empty() && !self.https.is_empty()
    }

    fn same(&self, other: &Domain) -> bool {
        let routes = |a: &[Route], b: &[Route]| {
            a.len() == b.len() && a.iter().zip(b).all(|(a, b)| a.same(b))
        };
        let certificate = |d: &Domain| d.certificate.as_ref().map(Arc::as_ptr);
        let challenge = |d: &Domain| d.challenge.as_ref().map(Arc::as_ptr);
        routes(&self.http, &other.http)
            && routes(&self.https, &other.https)
            && self.automatic == other.automatic
            && certificate(self) == certificate(other)
            && challenge(self) == challenge(other)
            && Arc::ptr_eq(&self.count, &other.count)
    }
}

impl Route {
    fn new(
        route: &protocol::Route,
        count: Arc<Count>,
        trials: &Trials,
        mut pods: impl FnMut(&[SocketAddr]) -> Box<[Arc<Pod>]>,
    ) -> Self {
        let past = trials.past(&route.app);
        let trial = route.trial.as_ref().map(|t| {
            let share = (t.steps.as_ref()).map(|s| Share::new(s, &t.id, t.pods.len(), t.of));
            OnTrial {
                trial: trials.trial(
                    &route.app,
                    &t.id,
                    TrialWave {
                        ready: t.pods.len() as u64,
                        ..t.wave
                    },
                    share.as_ref().map(Share::split),
                    t.verdict.as_ref(),
                    !route.pods.is_empty(),
                ),
                pods: pods(&t.pods),
                of: t.of,
                share,
            }
        });
        Route {
            app: route.app.as_str().into(),
            count,
            path: path(&route.path).into(),
            pods: pods(&route.pods),
            trial,
            past,
            when_empty: route.when_empty,
            until: route.until,
            turn: AtomicUsize::new(rand::random::<u16>().into()),
        }
    }

    /// What a request finds here now.
    fn when_empty(&self) -> WhenEmpty {
        if self.over() {
            WhenEmpty::Stopped
        } else {
            self.when_empty
        }
    }

    /// The app's time is up: no request goes to a pod, whether or not the daemon has said so.
    fn over(&self) -> bool {
        self.until
            .is_some_and(|until| clock::time_of_day() >= until)
    }

    fn same(&self, other: &Route) -> bool {
        let pods = |a: &[Arc<Pod>], b: &[Arc<Pod>]| {
            a.len() == b.len() && a.iter().zip(b).all(|(a, b)| Arc::ptr_eq(a, b))
        };
        let trial = match (&self.trial, &other.trial) {
            (Some(a), Some(b)) => {
                Arc::ptr_eq(&a.trial, &b.trial)
                    && a.of == b.of
                    && a.share == b.share
                    && pods(&a.pods, &b.pods)
            }
            (a, b) => a.is_none() && b.is_none(),
        };
        self.app == other.app
            && self.path == other.path
            && self.when_empty == other.when_empty
            && self.until == other.until
            && pods(&self.pods, &other.pods)
            && trial
            && Arc::ptr_eq(&self.past, &other.past)
    }

    /// The pod whose turn it is, of the new version if `new`. `again`: the request broke there.
    fn pod(&self, new: Option<&OnTrial>, again: bool, now: u64) -> Way {
        let trial = self.trial.as_ref().map(|t| &t.trial);
        let split = self.trial.as_ref().and_then(|t| t.share.as_ref());
        let split = split.map(Share::split);
        let reserve = !self.pods.is_empty();
        let asked = Asked::new(&self.past, trial, split, new.is_some(), reserve, now);
        let pods = new
            .filter(|_| asked.is_new())
            .map_or(&self.pods, |t| &t.pods);
        self.next(pods, if again { asked.again() } else { asked }, now)
    }

    fn next(&self, pods: &[Arc<Pod>], asked: Asked, now: u64) -> Way {
        let count = pods.len();
        // In turn, past the ones that failed; if all did, in turn among all.
        let turn = self.turn.fetch_add(1, Ordering::Relaxed);
        let pod = (0..count)
            .map(|i| &pods[turn.wrapping_add(i) % count])
            .find(|pod| !pod.failed_since(now - PASSED_OVER))
            .unwrap_or(&pods[turn % count]);
        Way::Pod {
            pod: pod.clone(),
            tries: if count > 1 { 5 } else { 3 },
            asked: asked.at(pod),
        }
    }
}

/// Where a request goes now.
pub enum Way {
    Pod {
        pod: Arc<Pod>,
        /// How often a request that failed is sent in all.
        tries: usize,
        asked: Asked,
    },
    /// No pod: what the request finds instead, and the app to wake.
    Empty(WhenEmpty, Arc<str>),
    /// (1.2.12) It opens the link of a rollout: the cookie to keep.
    Link(Option<HeaderValue>),
    /// (1.2.12) It has the link open, and no pod of the new version is ready.
    NoPreview,
    /// The domain has no such path.
    Nowhere,
}

/// (1.3.1) A place in a line. It ends with the request's turn.
pub type Line = Pin<Box<dyn Future<Output = Option<OwnedSemaphorePermit>> + Send>>;

impl Way {
    /// (1.3.1) For a request that stood in line.
    pub fn in_turn(mut self, turn: Option<OwnedSemaphorePermit>) -> Way {
        if let (Way::Pod { asked, .. }, Some(turn)) = (&mut self, turn) {
            asked.has_turn(turn);
        }
        self
    }
}

/// A pod that failed is passed over for so long (ms).
const PASSED_OVER: u64 = 10_000;

impl Route {
    /// `old`: not to a version on trial, because the request failed there. `who`: in a rollout
    /// with steps. `again`: the request can be sent again.
    fn way(&self, who: Option<&Who>, old: bool, again: bool, now: u64) -> Way {
        if who.is_some()
            && let Some(t) = &self.trial
            && t.share.as_ref().is_some_and(|share| share.is_open_to(who))
            && !t.trial.has_failed()
            && !self.over()
        {
            if t.pods.is_empty() {
                return Way::NoPreview;
            }
            return self.next(&t.pods, Asked::preview(&self.past, now), now);
        }
        let new = self.trial.as_ref().filter(|t| !t.pods.is_empty());
        let new = new.filter(|t| {
            let takes = || match &t.share {
                Some(share) => !t.trial.has_failed() && share.covers(who),
                None => (t.trial).takes(t.pods.len() as u64, t.of.into(), again, now),
            };
            !old && (self.pods.is_empty() || takes())
        });
        if new.is_none() && self.pods.is_empty() || self.over() {
            return Way::Empty(self.when_empty(), self.app.clone());
        }
        self.pod(new, old, now)
    }
}

impl Domain {
    /// Count once on the selected route, before waiting for a pod. Retries reuse this guard.
    /// The last is for the retries: who asks, in a rollout with steps.
    pub fn begin(
        &self,
        https: bool,
        request: &Request<()>,
        again: bool,
    ) -> (Open, Way, Option<Who>) {
        let route = self.route(https, request.uri().path());
        let now = clock::now();
        let open = Open {
            domain: self.count.begin(now),
            app: route.map(|r| r.count.begin(now)),
        };
        let Some(route) = route else {
            return (open, Way::Nowhere, None);
        };
        let Some(share) = route.trial.as_ref().and_then(|t| t.share.as_ref()) else {
            return (open, route.way(None, false, again, now), None);
        };
        if share.opens(request.uri().query()) {
            return (open, Way::Link(share.pass(&route.path, https)), None);
        }
        let who = share.who(request.headers());
        let way = route.way(Some(&who), false, again, now);
        (open, way, Some(who))
    }

    pub fn way(&self, https: bool, path: &str, who: Option<&Who>, old: bool, again: bool) -> Way {
        self.route(https, path)
            .map_or(Way::Nowhere, |r| r.way(who, old, again, clock::now()))
    }

    /// (1.3.1) A place in the line of the requests that wait for the next pod, see [`Past::line`].
    pub fn line(&self, https: bool, path: &str) -> Option<Line> {
        let all = self.route(https, path)?.past.line();
        Some(Box::pin(async move { all.acquire_owned().await.ok() }))
    }

    /// Re-resolution may narrow the destination of a request, never change its owner.
    /// A fallback must still be a live member of the original reserve, including
    /// after a second deploy, a stale pooled connection or an address withdrawal.
    /// (1.3.1) A new version that has passed counts by itself. A request that has waited since
    /// before it was ready has gone nowhere yet, and goes there.
    pub fn permits(&self, current: &Domain, https: bool, path: &str, reserve: bool) -> bool {
        let (Some(from), Some(to)) = (self.route(https, path), current.route(https, path)) else {
            return false;
        };
        from.app == to.app
            && from.path == to.path
            && (from.pods.is_empty() || Arc::ptr_eq(&from.past, &to.past))
            && !to.over()
            && (!reserve
                || !to.pods.is_empty()
                    && to
                        .pods
                        .iter()
                        .all(|p| from.pods.iter().any(|old| Arc::ptr_eq(old, p))))
    }
}

/// As `covers` wants it.
fn path(declared: &str) -> String {
    let path = declared.trim().trim_end_matches('/');
    if path.is_empty() || path.starts_with('/') {
        path.to_string()
    } else {
        format!("/{path}")
    }
}

/// In small letters, without a final dot.
pub fn name(domain: &str) -> String {
    domain
        .strip_suffix('.')
        .unwrap_or(domain)
        .to_ascii_lowercase()
}

// ───────────────────────────── what requests read ─────────────────────────────

static CURRENT: RwLock<Option<Arc<Live>>> = RwLock::new(None);
/// One more for each table.
static CHANGES: AtomicU64 = AtomicU64::new(0);
thread_local! {
    static MINE: RefCell<(u64, Option<Arc<Live>>)> = const { RefCell::new((0, None)) };
}

fn with_current<R>(read: impl FnOnce(&Live) -> R) -> Option<R> {
    MINE.with_borrow_mut(|mine| {
        let changes = CHANGES.load(Ordering::Acquire);
        if mine.0 != changes {
            *mine = (
                changes,
                CURRENT.read().unwrap_or_else(|e| e.into_inner()).clone(),
            );
        }
        mine.1.as_deref().map(read)
    })
}

/// Match the domain as supplied by HTTP or TLS, preserving any final dot.
pub fn domain(host: &str) -> Option<Arc<Domain>> {
    let host = without_port(host);
    let find = |name: &str| with_current(|live| live.domains.get(name).cloned())?;
    if host.bytes().any(|b| b.is_ascii_uppercase()) {
        find(&host.to_ascii_lowercase())
    } else {
        find(host)
    }
}

/// Certificate selection only. An exact route keeps its own TLS policy, and a
/// wildcard matches precisely one DNS label. Neither HTTP nor ACME uses this fallback.
pub fn by_sni(host: &str) -> Option<Arc<Domain>> {
    domain(host).or_else(|| {
        let (label, suffix) = host.split_once('.')?;
        if !crate::contract::validate::is_dns_label(&label.to_ascii_lowercase()) {
            return None;
        }
        domain(&format!("*.{suffix}"))
    })
}

/// `example.com:8080` is `example.com`; `[::1]` stays.
pub fn without_port(host: &str) -> &str {
    match host.rsplit_once(':') {
        Some((name, port))
            if (!name.contains(':') || name.ends_with(']'))
                && port.bytes().all(|b| b.is_ascii_digit()) =>
        {
            name
        }
        _ => host,
    }
}

/// The fingerprint of the cluster's account at the certificate authority.
pub fn fingerprint() -> Option<Arc<str>> {
    with_current(|live| live.fingerprint.clone())?
}

// ───────────────────────────── what the daemon writes ─────────────────────────────

/// The one of this process.
pub struct Tables {
    now: Mutex<Now>,
    /// The number of the table in use, once there is one.
    number: watch::Sender<Option<u64>>,
    disk: Disk,
    /// Locked after `now`, never before.
    pub trials: Trials,
}

#[derive(Default)]
struct Now {
    table: Arc<protocol::Table>,
    /// Or why it can't be used.
    certificates: HashMap<CertificateId, Result<Arc<Served>, String>>,
    /// By domain. One that left the table stays while it has open requests: it may come back.
    counts: HashMap<Box<str>, Arc<Count>>,
    /// Shared by every route of an app, including while its pods change.
    apps: HashMap<Box<str>, Arc<Count>>,
    pods: HashMap<SocketAddr, Arc<Pod>>,
    /// The pods of each version on trial.
    trials: HashMap<String, Vec<SocketAddr>>,
    live: Arc<Live>,
    missing: BTreeSet<CertificateId>,
}

/// The certificates that the table needs, for what is kept of them in memory and on disk.
#[derive(Default)]
pub struct Keep {
    /// By name in the table, or served in the place of one that is.
    needed: BTreeSet<CertificateId>,
    /// By domain: the one served while the one it names is not here.
    pub instead: BTreeMap<String, CertificateId>,
}

impl Keep {
    pub fn names(&self, id: &str) -> bool {
        self.needed.contains(id)
    }

    pub fn ids(&self) -> impl Iterator<Item = &CertificateId> {
        self.needed.iter()
    }
}

fn usable(certificates: &[Certificate]) -> Vec<(CertificateId, Result<Arc<Served>, String>)> {
    let read = |c: &Certificate| {
        let key = tls::certified(&c.chain, &c.key)?;
        let id = c.id.clone();
        Ok(Arc::new(Served { id, key }))
    };
    certificates
        .iter()
        .map(|c| (c.id.clone(), read(c)))
        .collect()
}

impl Tables {
    pub fn new(disk: Disk) -> Self {
        Tables {
            now: Mutex::default(),
            number: watch::Sender::new(None),
            disk,
            trials: Trials::default(),
        }
    }

    fn now(&self) -> MutexGuard<'_, Now> {
        self.now.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Changes with each table.
    pub fn number(&self) -> watch::Receiver<Option<u64>> {
        self.number.subscribe()
    }

    pub fn certificates(&self) -> BTreeSet<CertificateId> {
        self.now().certificates.keys().cloned().collect()
    }

    /// Takes certificates; what the table in use was missing is served at once, and then the
    /// answer is not `None`. Reads keys: not for a thread that serves.
    pub fn hold(&self, certificates: Vec<Certificate>) -> Option<Loaded> {
        let read = usable(&certificates);
        let mut now = self.now();
        let wanted = read.iter().any(|(id, _)| now.missing.contains(id));
        now.certificates.extend(read);
        self.disk.certificates(certificates);
        wanted.then(|| {
            let (loaded, keep) = self.replace(&mut now);
            self.disk.table(now.table.clone(), keep, Certain::No);
            loaded
        })
    }

    /// Uses the table from now on, and forgets the certificates that it doesn't name. Not for a
    /// thread that serves either.
    pub fn load(&self, table: protocol::Table) -> Loaded {
        let mut now = self.now();
        now.table = Arc::new(table);
        let (loaded, keep) = self.replace(&mut now);
        self.note_verdicts(&mut now);
        now.certificates.retain(|id, _| keep.names(id));
        self.disk.table(now.table.clone(), keep, Certain::Yes);
        loaded
    }

    /// Writes a verdict of this process on disk, for the one after it.
    pub fn keep_verdicts(&self) {
        let mut now = self.now();
        if self.note_verdicts(&mut now) {
            let (_, keep) = self.replace(&mut now);
            self.disk.table(now.table.clone(), keep, Certain::No);
        }
    }

    /// Puts the verdicts that the daemon did not know yet into the table in use.
    fn note_verdicts(&self, now: &mut Now) -> bool {
        let on_trial = |r: &protocol::Route| r.trial.as_ref().is_some_and(|t| t.verdict.is_none());
        if !now.table.routes.iter().any(on_trial) {
            return false;
        }
        let failed: HashMap<String, protocol::TrialCount> = self
            .trials
            .counts()
            .into_iter()
            .filter(|c| c.failed)
            .map(|c| (c.id.clone(), c))
            .collect();
        if failed.is_empty() {
            return false;
        }
        let mut noted = false;
        for route in &mut Arc::make_mut(&mut now.table).routes {
            if let Some(trial) = &mut route.trial
                && trial.verdict.is_none()
                && let Some(count) = failed.get(&trial.id)
            {
                trial.verdict = Some(count.clone());
                noted = true;
            }
        }
        noted
    }

    /// What an earlier process has left on disk.
    pub fn restore(&self, table: protocol::Table, certificates: Vec<Certificate>) -> Loaded {
        let mut now = self.now();
        now.certificates.extend(usable(&certificates));
        now.table = Arc::new(table);
        self.replace(&mut now).0
    }

    fn replace(&self, now: &mut Now) -> (Loaded, Keep) {
        let table = now.table.clone();
        let apps: HashSet<&str> = table.routes.iter().map(|r| r.app.as_str()).collect();
        let on_trial = || table.routes.iter().filter_map(|r| r.trial.as_ref());
        let trials: HashSet<&str> = on_trial().map(|t| t.id.as_str()).collect();
        let serves: HashSet<SocketAddr> = (table.routes.iter())
            .flat_map(|r| r.pods.iter().copied())
            .collect();
        let before = std::mem::replace(
            &mut now.trials,
            (on_trial().map(|t| (t.id.clone(), t.pods.clone()))).collect(),
        );
        self.trials.keep(
            |app| apps.contains(app),
            |id| trials.contains(id),
            |id| (before.get(id)).is_some_and(|pods| pods.iter().any(|p| serves.contains(p))),
        );
        let mut routes: HashMap<String, [Vec<&protocol::Route>; 2]> = HashMap::new();
        for route in &table.routes {
            routes.entry(name(&route.domain)).or_default()[usize::from(route.https)].push(route);
        }
        let mut wants: HashMap<String, &protocol::Domain> = HashMap::new();
        for (domain, want) in &table.domains {
            let domain = name(domain);
            routes.entry(domain.clone()).or_default();
            wants.insert(domain, want);
        }
        let fingerprint: Option<Arc<str>> = table.account_fingerprint.as_deref().map(Into::into);
        let nothing = protocol::Domain::default();
        let mut loaded = Loaded {
            number: table.number,
            ..Loaded::default()
        };
        let mut keep = Keep::default();
        let mut pods: HashMap<SocketAddr, Arc<Pod>> = HashMap::new();
        let mut domains = HashMap::with_capacity(routes.len());
        for (domain, [http, https]) in routes {
            let want = wants.get(&domain).copied().unwrap_or(&nothing);
            let old = now.live.domains.get(domain.as_str());
            let mut build = |routes: Vec<&protocol::Route>, old: Option<&Vec<Route>>| {
                let mut built: Vec<Route> = routes
                    .into_iter()
                    .map(|route| {
                        let mut pod = |address: &SocketAddr| {
                            pods.entry(*address)
                                .or_insert_with(|| {
                                    let old = now.pods.get(address).cloned();
                                    old.unwrap_or_else(|| Arc::new(Pod::new(*address)))
                                })
                                .clone()
                        };
                        let count = now.apps.entry(route.app.as_str().into()).or_default();
                        Route::new(route, count.clone(), &self.trials, |addresses| {
                            addresses.iter().map(&mut pod).collect()
                        })
                    })
                    .collect();
                built.sort_by_key(|r| std::cmp::Reverse(r.path.len()));
                for (new, old) in built.iter_mut().zip(old.into_iter().flatten()) {
                    if new.path == old.path {
                        new.turn = AtomicUsize::new(old.turn.load(Ordering::Relaxed));
                    }
                }
                built
            };
            let certificate = want.certificate.as_ref().and_then(|id| {
                keep.needed.insert(id.clone());
                match now.certificates.get(id) {
                    Some(Ok(served)) => return Some(served.clone()),
                    Some(Err(reason)) => {
                        loaded.unusable.insert(id.clone(), reason.clone());
                    }
                    None => {
                        loaded.missing.insert(id.clone());
                    }
                }
                // The one before goes on until the new one is here.
                let before = old?.certificate.clone()?;
                keep.needed.insert(before.id.clone());
                keep.instead.insert(domain.clone(), before.id.clone());
                Some(before)
            });
            let challenge = want.tls_alpn_token.as_ref().and_then(|token| {
                let fingerprint = fingerprint.as_ref()?;
                if let Some(old) = old.and_then(|d| d.challenge.as_ref())
                    && old.token == *token
                    && old.fingerprint == *fingerprint
                {
                    return Some(old.clone());
                }
                match tls::challenge(&domain, token, fingerprint) {
                    Ok(certificate) => Some(Arc::new(Challenge {
                        certificate,
                        token: token.clone(),
                        fingerprint: fingerprint.clone(),
                    })),
                    Err(e) => {
                        tracing::warn!(domain, error = %e, "cannot answer the check on port 443");
                        None
                    }
                }
            });
            let count = now
                .counts
                .entry(domain.as_str().into())
                .or_default()
                .clone();
            let new = Domain {
                http: build(http, old.map(|d| &d.http)),
                https: build(https, old.map(|d| &d.https)),
                automatic: want.automatic,
                certificate,
                challenge,
                count,
            };
            let domain = domain.into_boxed_str();
            match old {
                Some(old) if old.same(&new) => domains.insert(domain, old.clone()),
                _ => domains.insert(domain, Arc::new(new)),
            };
        }
        let live = Arc::new(Live {
            domains,
            fingerprint,
        });
        *CURRENT.write().unwrap_or_else(|e| e.into_inner()) = Some(live.clone());
        CHANGES.fetch_add(1, Ordering::Release);
        self.trials.installed(false);
        for (address, pod) in &now.pods {
            if !pods.contains_key(address) {
                pod.retire();
            }
        }
        now.counts.retain(|domain, count| {
            live.domains.contains_key(domain) || count.open.load(Ordering::Relaxed) > 0
        });
        now.apps.retain(|app, count| {
            apps.contains(app.as_ref()) || count.open.load(Ordering::Relaxed) > 0
        });
        now.pods = pods;
        now.live = live;
        now.missing = loaded.missing.clone();
        self.number.send_replace(Some(loaded.number));
        (loaded, keep)
    }

    /// Every pod of the table, for the care of kept connections.
    pub fn pods(&self) -> Vec<Arc<Pod>> {
        self.now().pods.values().cloned().collect()
    }

    pub fn activity(&self, by_app: bool) -> BTreeMap<String, protocol::Activity> {
        let now = self.now();
        let at = clock::now();
        let of = |count: &Count| protocol::Activity {
            // `last` after `open`: a request that ends in between is then seen as just ended.
            open: count.open.load(Ordering::Acquire),
            idle_ms: match count.last.load(Ordering::Acquire) {
                0 => None,
                last => Some(at.saturating_sub(last)),
            },
        };
        if by_app {
            return now
                .apps
                .iter()
                .map(|(app, count)| (app.to_string(), of(count)))
                .collect();
        }
        now.live
            .domains
            .iter()
            .map(|(domain, d)| (domain.to_string(), of(&d.count)))
            .collect()
    }

    /// What the process before this one had seen. Its open requests it still counts itself.
    pub fn take_over(
        &self,
        activity: BTreeMap<String, protocol::Activity>,
        apps: BTreeMap<String, protocol::Activity>,
    ) {
        let mut now = self.now();
        let at = clock::now();
        let resume = |count: &Count, seen: protocol::Activity| {
            let idle = if seen.open > 0 { Some(0) } else { seen.idle_ms };
            if let Some(idle) = idle {
                count
                    .last
                    .fetch_max(at.saturating_sub(idle).max(1), Ordering::Relaxed);
            }
        };
        for (domain, seen) in activity {
            resume(now.counts.entry(name(&domain).into()).or_default(), seen);
        }
        for (app, seen) in apps {
            resume(now.apps.entry(app.into()).or_default(), seen);
        }
    }

    /// Writes nothing to disk any more.
    pub fn stop_writing(&self) {
        self.disk.stop();
    }
}
