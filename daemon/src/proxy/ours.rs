//! The daemon's side of our ingress: the connections to its processes, the table they get and
//! what they count.

use super::{Checks, LoadedCertificate, units};
use crate::ingress::client::{self, Client, Waker};
use crate::ingress::protocol::{self, Activity, Certificate, Loaded, State, Table, WhenEmpty};
use crate::types::*;
use crate::{Error, Result};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::watch;

/// How long the serving process may take for a table. 10,000 certificates take seconds.
const LOAD: Duration = Duration::from_secs(60);
/// A process that only finishes holds nothing up.
const LOAD_FINISHING: Duration = Duration::from_secs(2);
const ACTIVITY: Duration = Duration::from_secs(5);
/// How long a process that was started has until it listens to the daemon.
const START: Duration = Duration::from_secs(10);
/// A process that serves says who it is at once, whatever it is doing.
const HELLO: Duration = Duration::from_secs(3);

/// What the ingress was given last, and what it is made of.
#[derive(Default)]
struct Given {
    routes: Vec<ResolvedRoute>,
    certificates: Vec<Certificate>,
    checks: Checks,
    unreachable: BTreeSet<Ipv4Net>,
    /// The table made of these; its number is that of the last one sent. `None`: it did not arrive.
    table: Option<Table>,
    /// Whether there was a first load.
    known: bool,
    loaded: Loaded,
}

#[derive(Default)]
pub(super) struct Ours {
    waker: Mutex<Option<Arc<dyn Waker>>>,
    /// Every process this daemon is connected to.
    clients: Mutex<BTreeMap<u64, Arc<Client>>>,
    /// Held while a table is on its way, so tables arrive in order.
    given: tokio::sync::Mutex<Given>,
    /// The highest table number seen or sent.
    number: AtomicU64,
    /// Goes up with each new connection to a process. It may have an old table from disk, so what
    /// was sent counts only for the connections there were.
    came: AtomicU64,
    /// `came` when the last table arrived.
    had: AtomicU64,
    /// How often the newest process ended: one that finishes its work is never the newest.
    ends: AtomicU64,
    trials: Arc<Trials>,
}

/// Before the machine's part of the daemon runs: a request waits as with no controller.
struct Nobody;

#[async_trait::async_trait]
impl Waker for Nobody {
    async fn wake(&self, _: &str) -> Option<WakeResult> {
        None
    }
}

/// (1.2.6) What the processes counted in the trials of new versions.
#[derive(Default)]
struct Trials {
    counted: Mutex<Counted>,
    /// The counts of this machine. Sent again each time a process says the same again: a
    /// controller may have missed them.
    sum: watch::Sender<Vec<TrialCount>>,
}

#[derive(Default)]
struct Counted {
    /// By process.
    said: BTreeMap<u64, Vec<TrialCount>>,
    /// The trials that failed, for as long as a route names them: a process that starts without
    /// its table must not try again.
    verdicts: BTreeMap<String, TrialCount>,
}

impl Trials {
    fn heard(&self, number: u64, trials: Vec<TrialCount>) {
        let mut counted = lock(&self.counted);
        for count in trials.iter().filter(|count| count.failed) {
            counted.verdicts.insert(count.id.clone(), count.clone());
        }
        counted.said.insert(number, trials);
        // Takeover drains admitted requests under the writer lock. The old
        // tally is a prefix of the successor's, even for late replies.
        let mut all: BTreeMap<&str, TrialCount> = BTreeMap::new();
        let said = counted.said.values().flatten();
        for count in said.chain(counted.verdicts.values()) {
            let sum = all.entry(&count.id).or_default();
            let failed = sum.failed || count.failed;
            if count.asked >= sum.asked {
                *sum = count.clone();
            }
            sum.failed = failed;
        }
        // The retiring process may still be waiting for a response. Every
        // live process must close its window before the machine reports success.
        for (id, count) in &mut all {
            if count.failed
                || !counted.said.values().all(|reports| {
                    reports
                        .iter()
                        .any(|c| c.id == *id && c.complete == count.complete)
                })
            {
                count.complete = None;
            }
        }
        self.sum.send_replace(all.into_values().collect());
    }

    /// Only these processes are left.
    fn keep(&self, there: &BTreeSet<u64>) {
        let mut counted = lock(&self.counted);
        counted.said.retain(|n, _| there.contains(n));
        for n in there {
            counted.said.entry(*n).or_default();
        }
    }

    fn verdicts(&self) -> BTreeMap<String, TrialCount> {
        lock(&self.counted).verdicts.clone()
    }

    /// Forgets the verdicts of trials that no route has any more.
    fn forget(&self, routes: &[ResolvedRoute]) {
        let on_trial = || routes.iter().filter_map(|r| r.trial.as_ref());
        let named = |id: &str| on_trial().any(|(trial, _)| trial.id == id);
        lock(&self.counted).verdicts.retain(|id, _| named(id));
    }
}

/// Hears one process.
struct Ear {
    number: u64,
    waker: Arc<dyn Waker>,
    trials: Arc<Trials>,
}

#[async_trait::async_trait]
impl Waker for Ear {
    async fn wake(&self, app: &str) -> Option<WakeResult> {
        self.waker.wake(app).await
    }

    fn counted(&self, trials: Vec<TrialCount>) {
        self.trials.heard(self.number, trials);
    }
}

/// The table for `routes`, without a number.
fn table(
    routes: &[ResolvedRoute],
    checks: &Checks,
    unreachable: &BTreeSet<Ipv4Net>,
    verdicts: &BTreeMap<String, TrialCount>,
) -> Table {
    let mut table = Table {
        account_fingerprint: checks.fingerprint.clone(),
        ..Table::default()
    };
    for r in routes.iter().filter(|r| !r.domain.is_empty()) {
        let https = r.https != Https::Bool(false);
        if https {
            let domain = table.domains.entry(r.domain.clone()).or_default();
            // A domain with an `internal` route and one with `true` gets the public one.
            if domain.certificate.is_none() || r.https == Https::Bool(true) {
                domain.certificate = r.certificate.clone().or(domain.certificate.take());
            }
            if let Some(token) = checks.domains.get(&r.domain) {
                domain.automatic = true;
                domain.tls_alpn_token = token.clone();
            }
        }
        table.routes.push(protocol::Route {
            app: r.app.clone(),
            domain: r.domain.clone(),
            path: r.path.clone(),
            https,
            pods: super::reachable(&r.upstreams, unreachable),
            trial: r.trial.as_ref().map(|(trial, pods)| protocol::Trial {
                id: trial.id.clone(),
                pods: super::reachable(pods, unreachable),
                of: trial.of,
                wave: trial.wave,
                verdict: verdicts.get(&trial.id).cloned().or_else(|| {
                    trial.failed.then(|| TrialCount {
                        id: trial.id.clone(),
                        failed: true,
                        ..TrialCount::default()
                    })
                }),
            }),
            when_empty: WhenEmpty::Ask,
            until: r.until.and_then(|at| u64::try_from(at).ok()),
        });
    }
    table
}

impl Ours {
    pub(super) fn answer_wakes(&self, waker: Option<Arc<dyn Waker>>) {
        *lock(&self.waker) = waker;
        // The processes know the waker of the connection.
        lock(&self.clients).clear();
    }

    fn clients(&self) -> Vec<Arc<Client>> {
        lock(&self.clients).values().cloned().collect()
    }

    /// The process that takes the new connections.
    pub(super) fn serving(&self) -> Option<Arc<Client>> {
        lock(&self.clients)
            .values()
            .rev()
            .find(|c| c.hello().state == State::Serving)
            .cloned()
    }

    /// Connects to each process there is and forgets those that ended.
    async fn connect(&self) {
        let there = client::processes().unwrap_or_default();
        {
            let mut clients = lock(&self.clients);
            let newest = clients.keys().next_back().copied();
            clients.retain(|number, client| there.contains(number) && !client.has_closed());
            if newest.is_some_and(|number| !clients.contains_key(&number)) {
                self.ends.fetch_add(1, Ordering::Relaxed);
                // The others may finish by now: they say so to a new connection.
                clients.clear();
            }
            self.trials.keep(&there);
        }
        for number in there {
            if lock(&self.clients).contains_key(&number) {
                continue;
            }
            let waker = Arc::new(Ear {
                number,
                waker: lock(&self.waker).clone().unwrap_or(Arc::new(Nobody)),
                trials: self.trials.clone(),
            });
            match Client::connect(number, waker).await {
                Ok(client) => {
                    let table = client.hello().table.unwrap_or(0);
                    self.number.fetch_max(table, Ordering::AcqRel);
                    let mut clients = lock(&self.clients);
                    clients.insert(number, Arc::new(client));
                    self.came.fetch_add(1, Ordering::AcqRel);
                }
                Err(e) => tracing::debug!(number, error = %e, "no ingress process there"),
            }
        }
    }

    /// Whether the process that serves answers now, on a connection of its own: what is under way
    /// on the other one doesn't hold it up.
    pub(super) async fn answers(&self) -> bool {
        let Some(client) = self.serving() else {
            return false;
        };
        let hello = client::hello(client.hello().number);
        matches!(tokio::time::timeout(HELLO, hello).await, Ok(Ok(_)))
    }

    pub(super) fn ends(&self) -> u64 {
        self.ends.load(Ordering::Relaxed)
    }

    /// Connects until a process serves, for as long as one may take to start.
    pub(super) async fn await_serving(&self) -> Result<Arc<Client>> {
        let end = tokio::time::Instant::now() + START;
        loop {
            self.connect().await;
            if let Some(client) = self.serving() {
                return Ok(client);
            }
            if tokio::time::Instant::now() >= end {
                return Err(Error::unavailable("no ingress process answers the daemon"));
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    /// Makes every process serve `routes`. Returns once every new request sees them.
    pub(super) async fn load(
        &self,
        routes: &[ResolvedRoute],
        certificates: &[LoadedCertificate],
        checks: Checks,
    ) -> Result<Loaded> {
        let mut given = self.given.lock().await;
        given.known = true;
        given.routes = routes.to_vec();
        self.trials.forget(routes);
        given.checks = checks;
        let same = given.certificates.len() == certificates.len()
            && given
                .certificates
                .iter()
                .zip(certificates)
                .all(|(a, b)| a.id == b.id && a.chain == b.chain_pem && a.key == b.key_pem);
        if !same {
            given.certificates = certificates
                .iter()
                .map(|c| Certificate {
                    id: c.id.clone(),
                    chain: c.chain_pem.clone(),
                    key: c.key_pem.clone(),
                })
                .collect();
        }
        self.send(&mut given, !same).await
    }

    /// (1.2.2) From now on without the pods in `unreachable`.
    pub(super) async fn leave_out(&self, unreachable: &BTreeSet<Ipv4Net>) -> Result<()> {
        let mut given = self.given.lock().await;
        given.unreachable = unreachable.clone();
        if given.known {
            self.send(&mut given, false).await?;
        }
        Ok(())
    }

    /// Whether there is a process that may not have the last table.
    fn behind(&self) -> bool {
        self.came.load(Ordering::Acquire) != self.had.load(Ordering::Acquire)
    }

    /// Makes every process have the table of `given`, one that comes meanwhile too.
    async fn send(&self, given: &mut Given, certificates: bool) -> Result<Loaded> {
        self.connect().await;
        let verdicts = self.trials.verdicts();
        let mut table = table(&given.routes, &given.checks, &given.unreachable, &verdicts);
        if let Some(old) = &given.table {
            table.number = old.number;
        }
        let complete = given.loaded.missing.is_empty();
        if given.table.as_ref() == Some(&table)
            && self.serving().is_some()
            && !self.behind()
            && !certificates
            && complete
        {
            return Ok(given.loaded.clone());
        }
        // More than one or two come only when they end as fast.
        for _ in 0..5 {
            self.await_serving().await?;
            // Before the processes are listed: one that comes after this counts as new.
            let came = self.came.load(Ordering::Acquire);
            let loaded = self.give(given, &mut table).await?;
            self.had.store(came, Ordering::Release);
            self.connect().await;
            if !self.behind() {
                return Ok(loaded);
            }
        }
        Err(Error::unavailable(
            "the ingress processes end faster than they take the routes",
        ))
    }

    /// Sends `table` to every process there is now. It counts when the one that serves has it.
    async fn give(&self, given: &mut Given, table: &mut Table) -> Result<Loaded> {
        table.number = self.number.fetch_add(1, Ordering::AcqRel) + 1;
        given.table = None;
        let clients = self.clients();
        let serving = clients
            .iter()
            .rev()
            .find(|c| c.hello().state == State::Serving)
            .cloned()
            .ok_or_else(|| Error::unavailable("no ingress process answers the daemon"))?;
        let others = clients
            .into_iter()
            .filter(|c| c.hello().number != serving.hello().number)
            .map(|client| {
                let (table, given) = (&*table, &*given);
                async move {
                    let load = client.load(table, &given.certificates);
                    if !matches!(tokio::time::timeout(LOAD_FINISHING, load).await, Ok(Ok(_))) {
                        tracing::debug!(
                            number = client.hello().number,
                            "a finishing ingress process did not take the table"
                        );
                    }
                }
            });
        let (loaded, _) = tokio::join!(
            tokio::time::timeout(LOAD, serving.load(table, &given.certificates)),
            futures_util::future::join_all(others),
        );
        let loaded = loaded
            .map_err(|_| Error::unavailable("the ingress did not take the routes in time"))??;
        for (id, why) in &loaded.unusable {
            if !given.loaded.unusable.contains_key(id) {
                tracing::warn!(certificate = %id, %why, "the ingress can't use a certificate");
            }
        }
        given.loaded = loaded.clone();
        given.table = Some(table.clone());
        Ok(loaded)
    }

    /// Finds processes that came or went, and gives a new one the table.
    pub(super) async fn refresh(&self) -> Result<()> {
        self.connect().await;
        let mut given = self.given.lock().await;
        // A verdict that not every process has yet.
        let unsaid = given.table.as_ref().is_some_and(|table| {
            let verdicts = self.trials.verdicts();
            let mut trials = table.routes.iter().filter_map(|r| r.trial.as_ref());
            trials.any(|t| t.verdict.is_none() && verdicts.contains_key(&t.id))
        });
        if (self.behind() || unsaid) && given.known && self.serving().is_some() {
            self.send(&mut given, false).await?;
        }
        Ok(())
    }

    /// (1.2.6) What this machine counted in the trials of new versions.
    pub(super) fn trials(&self) -> watch::Receiver<Vec<TrialCount>> {
        self.trials.sum.subscribe()
    }

    /// Of every domain, all processes together. An error when one that lives doesn't answer: an
    /// app could be put to sleep under a request.
    pub(super) async fn activity(&self) -> Result<BTreeMap<String, Activity>> {
        self.connect().await;
        if self.serving().is_none() {
            return Err(Error::unavailable("no ingress process answers the daemon"));
        }
        let asked = self.clients().into_iter().map(|client| async move {
            match tokio::time::timeout(ACTIVITY, client.activity()).await {
                Ok(Ok(activity)) => Ok(activity),
                // It ended meanwhile: it had nothing open any more.
                _ if client.has_closed() => Ok(BTreeMap::new()),
                Ok(Err(e)) => Err(e),
                Err(_) => Err(Error::unavailable("an ingress process does not answer")),
            }
        });
        let mut all: BTreeMap<String, Activity> = BTreeMap::new();
        for counted in futures_util::future::join_all(asked).await {
            for (domain, one) in counted? {
                let sum = all.entry(domain).or_default();
                sum.open += one.open;
                sum.idle_ms = match (sum.idle_ms, one.idle_ms) {
                    (Some(a), Some(b)) => Some(a.min(b)),
                    (a, b) => a.or(b),
                };
            }
        }
        Ok(all)
    }

    /// Makes the process that serves one of this daemon's version, on its units. An error leaves
    /// the one that served.
    pub(super) async fn become_current(&self) -> Result<()> {
        self.connect().await;
        let version = self.serving().map(|c| c.hello().version.clone());
        tokio::task::spawn_blocking(units::write)
            .await
            .map_err(Error::internal)??;
        if version.as_deref() == Some(crate::VERSION) {
            return Ok(());
        }
        tracing::info!(
            from = version.as_deref().unwrap_or("none"),
            to = crate::VERSION,
            "starting the ingress of this version"
        );
        self.restart().await?;
        let serving = self.await_serving().await?;
        match serving.hello().version.as_str() {
            crate::VERSION => Ok(()),
            other => Err(Error::unavailable(format!(
                "the ingress is still nca {other} after it was started again"
            ))),
        }
    }

    /// Starts the next process with the ports that are open now. When this returns it has the last
    /// table: it gets it while the one before still serves.
    pub(super) async fn restart(&self) -> Result<()> {
        let mut switch = tokio::task::spawn_blocking(units::restart);
        loop {
            tokio::select! {
                done = &mut switch => break done.map_err(Error::internal)??,
                () = tokio::time::sleep(Duration::from_millis(50)) => {
                    if let Err(e) = self.refresh().await {
                        tracing::debug!(error = %e, "the new ingress process has no table yet");
                    }
                }
            }
        }
        self.refresh().await
    }

    /// Forgets the processes and what they were given.
    pub(super) async fn forget(&self) {
        lock(&self.clients).clear();
        *self.given.lock().await = Given::default();
    }
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}
