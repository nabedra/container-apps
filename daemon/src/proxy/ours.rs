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
    /// The newest process alone owns observation after handover. Older
    /// processes may drain for hours.
    newest: Option<u64>,
    /// The trials that failed, for as long as a route names them: a process that starts without
    /// its table must not try again.
    verdicts: BTreeMap<String, TrialCount>,
}

impl Trials {
    fn heard(&self, number: u64, mut trials: Vec<TrialCount>) {
        let mut counted = lock(&self.counted);
        let mut changed = false;
        for count in trials.iter().filter(|count| count.failed) {
            if counted
                .verdicts
                .get(&count.id)
                .is_none_or(|old| count.asked > old.asked)
            {
                counted.verdicts.insert(count.id.clone(), count.clone());
                changed = true;
            }
        }
        if Some(number) == counted.newest {
            trials.retain(|c| !counted.verdicts.contains_key(&c.id));
        } else if changed {
            // A finishing process cannot refresh a disconnected owner's vote.
            trials.clear();
        } else {
            return;
        }
        // Every process can veto. Only the owner can attest to an
        // uninterrupted window. A retiring process never casts that vote.
        trials.extend(counted.verdicts.values().cloned());
        self.sum.send_replace(trials);
    }

    /// A successor opens its socket only after receiving the snapshot.
    /// Wait for a fresh report whenever ownership changes, even on abort.
    fn keep(&self, there: &BTreeSet<u64>) {
        let mut counted = lock(&self.counted);
        let newest = there.last().copied();
        if counted.newest != newest {
            counted.newest = newest;
            self.sum
                .send_replace(counted.verdicts.values().cloned().collect());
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
    async fn sandbox(&self, id: uuid::Uuid) {
        self.waker.sandbox(id).await;
    }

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
    // A wildcard supplies TLS and names the sandbox namespace. It has no
    // app route, no HTTP challenge and no TLS-ALPN challenge.
    if let Some((name, certificate)) = &checks.wildcard {
        table.domains.entry(name.clone()).or_default().certificate = certificate.clone();
    }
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
                // (1.2.12) In a rollout with steps the version before has all its pods: nobody has
                // to try one that doesn't answer.
                pods: match trial.steps {
                    Some(_) => super::outside(pods, unreachable),
                    None => super::reachable(pods, unreachable),
                },
                of: trial.of,
                wave: trial.wave,
                steps: trial.steps.clone(),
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

/// (1.2.12) The table for a process that doesn't know steps. It would send the new version more
/// visitors than its share, so it doesn't hear of it before everybody has it. `None`: no route has
/// steps, and it gets the same table as the others.
fn without_steps(table: &Table) -> Option<Table> {
    let steps = |r: &protocol::Route| r.trial.as_ref().is_some_and(|t| t.steps.is_some());
    if !table.routes.iter().any(steps) {
        return None;
    }
    let mut table = table.clone();
    for route in table.routes.iter_mut().filter(|r| steps(r)) {
        route.trial = None;
    }
    Some(table)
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
        let older = without_steps(table);
        let of = |client: &Client| match &older {
            Some(older) if !client.hello().steps => older,
            _ => &*table,
        };
        let others = clients
            .into_iter()
            .filter(|c| c.hello().number != serving.hello().number)
            .map(|client| {
                let (table, given) = (of(&client), &*given);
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
            tokio::time::timeout(LOAD, serving.load(of(&serving), &given.certificates)),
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

    /// One report from each serving or draining process. During an upgrade a process
    /// may only know domains. In that case the caller can still ask for sleep times.
    pub(super) async fn activity(
        &self,
        by_app: bool,
    ) -> Result<Option<BTreeMap<String, Activity>>> {
        self.connect().await;
        let clients = self.clients();
        if !clients.iter().any(|c| c.hello().state == State::Serving) {
            return Err(Error::unavailable("no ingress process answers the daemon"));
        }
        let asked = clients.iter().map(|client| async move {
            let ask = async {
                if by_app {
                    client.app_activity().await
                } else {
                    client.activity().await.map(Some)
                }
            };
            tokio::time::timeout(ACTIVITY, ask)
                .await
                .map_err(|_| Error::unavailable("an ingress process does not answer"))?
        });
        let mut all: Option<BTreeMap<String, Activity>> = None;
        for counted in futures_util::future::join_all(asked).await {
            let Some(counted) = counted? else {
                return Ok(None);
            };
            let Some(all) = &mut all else {
                all = Some(counted);
                continue;
            };
            // A process without this app's route hasn't reported a zero.
            if by_app {
                all.retain(|app, _| counted.contains_key(app));
            }
            for (key, one) in counted {
                if by_app && !all.contains_key(&key) {
                    continue;
                }
                let sum = all.entry(key).or_default();
                sum.open = sum.open.saturating_add(one.open);
                sum.idle_ms = match (sum.idle_ms, one.idle_ms) {
                    (Some(a), Some(b)) => Some(a.min(b)),
                    (a, b) => a.or(b),
                };
            }
        }
        // connect() also tolerates sockets left behind by a killed process. A
        // live process absent from our snapshot makes the whole sample unsafe.
        let seen: BTreeSet<_> = clients.iter().map(|c| c.hello().number).collect();
        for &number in client::processes()
            .map_err(Error::internal)?
            .difference(&seen)
        {
            if let Err(e) = tokio::net::UnixStream::connect(protocol::control_socket(number)).await
                && matches!(
                    e.kind(),
                    std::io::ErrorKind::ConnectionRefused | std::io::ErrorKind::NotFound
                )
            {
                continue;
            }
            return Err(Error::unavailable("missing ingress activity"));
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
