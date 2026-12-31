//! Owner: D. Plan: Architecture ("long-polls any voter for its view"), Contracts
//! (`GET /peer/v1/view?machine=&cursor=&base=&sections=&reach=`), Protocol rules ("Boot
//! fencing").
//!
//! Both sides of the view: [`build_delta_with`] runs on a voter (the API calls it), and
//! [`ViewCache`] / [`sync`] run on every machine, caching the view in `local.db` so
//! workloads keep running while voters are unreachable.
//!
//! A view has two parts. Its sections (the machine's record and allocations, secrets,
//! connections, routes, peers, settings) follow what the machine runs. Its
//! endpoint section lists every instance of every app the machine reaches, so it follows the
//! size of the cluster. A poll names what the machine holds: `cursor` (the view's index),
//! `base` (the index its endpoint section is exact at), `sections` and `reach` (the hashes
//! the voter sent with them). The voter answers
//! - a `full` view to a machine without a view (cursor or base 0) or whose base is older than
//!   what the voter remembers;
//! - otherwise a delta: the sections whole if their hash changed; the endpoints added,
//!   changed or removed since `base` (the whole endpoint section if the set of reached apps
//!   changed); and the digest the endpoint section has afterwards.
//!
//! What changed in the endpoints between two indexes is kept once per voter, in its endpoint
//! book, and shared by every machine asking from the same base. A machine accepts a view only
//! if it is not older than the one it holds (`ViewNeverRunsReleasedAllocation`), applies a
//! delta only on top of the view it polled with, and drops a delta whose digest differs from
//! its own result and asks for a full view: a released address is always an explicit removal
//! or absent from a full view, never left behind.

use crate::state::steps::Stage;
use crate::state::trial::Part;
use crate::types::*;
use crate::{Error, ErrorCode, Result};
use std::cmp::Ordering as Cmp;
use std::collections::{BTreeMap, BTreeSet, HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, OnceLock, Weak};
use std::time::Duration;
use tokio::sync::watch;

// ───────────────────────────── voter side ─────────────────────────────

/// Ordinary time between two answers to one machine while the cluster changes, so a burst of
/// commits is served as one delta instead of one per commit. It is the staleness bound of a
/// long-poll: a stop intent reaches its machine at most this long (plus one build and the
/// book's refresh interval) after it commits. A delta costs what changed for the machine, not
/// the size of its view, so the bound no longer grows with the cluster. What a machine must
/// learn sooner (its own allocations, the readiness of a pod it reaches, a stop gate, a
/// deployed route on an ingress machine) wakes its poll (`state::dispatch::ViewWake`).
pub const VIEW_COALESCE: Duration = Duration::from_secs(1);
/// Least time between two refreshes of a voter's endpoint book (one read of the active
/// allocations, shared by every machine's poll): four times what the last one took, at most
/// this.
const BOOK_REFRESH: Duration = Duration::from_millis(250);
/// Most endpoint changes a book remembers (a constant, not a function of the cluster); a
/// machine whose base is older gets a full view.
const JOURNAL_MAX: usize = 65_536;
/// Diffs a book keeps, one per base asked for since its last refresh.
const DIFF_CACHE: usize = 32;

/// View `extra` key: the stop gates of this machine's pods ([`ViewStopGate`], decision 55).
pub(crate) const STOP_GATES_KEY: &str = "stop_gates";
/// View `extra` key: the withdrawal index of the newest stop gate that waits for other
/// machines. A machine whose resolver and proxy loaded a view at or past it reports so.
pub(crate) const STOP_GATE_AT_KEY: &str = "stop_gate_at";
const APP_RUNTIMES_KEY: &str = "app_runtimes";
/// (1.2.12) View `extra` key: the rollouts with steps, by `app/pod`, for the ingress machines. An
/// endpoint says it only of a pod that is ready, and the ingress has to know the rollout before
/// there is one.
const ROLLOUTS_KEY: &str = "rollouts";

/// (1.2.12) The rollout with steps of a pod.
pub(crate) fn rollout_of(view: &View, app: &str, pod: &str) -> Option<OnTrial> {
    let value = view.extra.get(ROLLOUTS_KEY)?.get(format!("{app}/{pod}"))?;
    serde_json::from_value(value.clone()).ok()
}

pub(crate) fn app_runtime(view: &View, app: &str) -> Option<ViewRuntime> {
    let value = view.extra.get(APP_RUNTIMES_KEY)?.get(app)?;
    serde_json::from_value(value.clone()).ok()
}

/// Withdraw services at the last observed deadline even without a new voter
/// response. Never modify the cached endpoints: a later extension or explicit
/// clear must restore the voters' ready set even without an endpoint delta.
/// For a given view the elapsed deadlines form a prefix, so its length can
/// invalidate the installed network feed without hashing the entire view.
pub(super) fn service_view(mut view: Arc<View>, now: Millis) -> (Arc<View>, usize, Option<Millis>) {
    let Some(runs) = view.extra.get(APP_RUNTIMES_KEY).and_then(|v| v.as_object()) else {
        return (view, 0, None);
    };
    let mut next = None;
    let mut elapsed = BTreeSet::new();
    for (app, run) in runs {
        if let Some(end) = run.get("expires_at").and_then(|v| v.as_i64()) {
            if end <= now {
                elapsed.insert(app.clone());
            } else {
                next = Some(next.map_or(end, |t: Millis| t.min(end)));
            }
        }
    }
    if !elapsed.is_empty() {
        for endpoint in &mut Arc::make_mut(&mut view).endpoints {
            if elapsed.contains(&endpoint.instance.app) {
                endpoint.ready = false;
                endpoint.trial = None;
            }
        }
    }
    (view, elapsed.len(), next)
}

pub(super) fn expired(view: &View, a: &ViewAllocation, now: Millis) -> bool {
    a.job.is_none()
        && app_runtime(view, &a.record.instance.app)
            .and_then(|run| run.expires_at)
            .is_some_and(|end| now >= end)
}

/// One stop gate of a pod on this machine: withdrawn from every view at `withdrawn_at`; its
/// container is stopped once `passed` (every other reachable machine dropped it, or 5 s) and
/// this machine's own resolver and proxy are past `withdrawn_at`.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub(crate) struct ViewStopGate {
    pub instance: InstanceId,
    pub generation: u64,
    pub allocated_at: LogIndex,
    pub withdrawn_at: LogIndex,
    /// The withdrawing entry's time (the leader's clock).
    pub withdrawn_ms: Millis,
    pub passed: bool,
}

/// The stop gates a view lists.
pub(crate) fn stop_gates(view: &View) -> Vec<ViewStopGate> {
    view.extra
        .get(STOP_GATES_KEY)
        .and_then(|v| serde_json::from_value(v.clone()).ok())
        .unwrap_or_default()
}

/// The stop gate index a view carries (0: none).
pub(crate) fn stop_gate_at(view: &View) -> LogIndex {
    view.extra
        .get(STOP_GATE_AT_KEY)
        .and_then(|v| v.as_u64())
        .unwrap_or(0)
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

fn fnv(bytes: &[u8]) -> u64 {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for b in bytes {
        h ^= u64::from(*b);
        h = h.wrapping_mul(0x0100_0000_01b3);
    }
    h
}

/// Endpoint order of a view (the order of [`EndpointKey`]), without building keys.
fn cmp_ep(a: &Endpoint, b: &Endpoint) -> Cmp {
    (&a.instance, a.machine, a.ip).cmp(&(&b.instance, b.machine, b.ip))
}

fn cmp_key(a: &Endpoint, k: &EndpointKey) -> Cmp {
    (&a.instance, a.machine, a.ip).cmp(&(&k.instance, k.machine, k.ip))
}

/// Digest of an endpoint list (see [`View::endpoints_digest`]).
pub fn endpoints_digest(eps: &[Endpoint]) -> u64 {
    eps.iter().fold(0u64, |s, e| s.wrapping_add(e.digest()))
}

/// The endpoints of one app at the book's index.
#[derive(Default)]
struct AppBook {
    eps: BTreeMap<EndpointKey, Endpoint>,
    digest: u64,
    /// Machines hosting these endpoints, with how many each (the view's peers).
    machines: HashMap<MachineId, u32>,
}

impl AppBook {
    fn put(&mut self, e: Endpoint) {
        let key = e.key();
        self.drop_key(&key);
        self.digest = self.digest.wrapping_add(e.digest());
        *self.machines.entry(e.machine).or_insert(0) += 1;
        self.eps.insert(key, e);
    }

    fn drop_key(&mut self, key: &EndpointKey) {
        if let Some(old) = self.eps.remove(key) {
            self.digest = self.digest.wrapping_sub(old.digest());
            if let Some(n) = self.machines.get_mut(&old.machine) {
                *n = n.saturating_sub(1);
                if *n == 0 {
                    self.machines.remove(&old.machine);
                }
            }
        }
    }
}

/// What changed in one app's endpoints from a base to the book's index, one entry per key.
#[derive(Default)]
struct AppDiff {
    upserts: Vec<Endpoint>,
    removed: Vec<EndpointKey>,
}

/// One voter's endpoint book: every active allocation's endpoint, exact at `at`, the machines
/// of the stopping ones, and the endpoint changes after `floor`, in order.
#[derive(Default)]
struct Book {
    ready: bool,
    at: LogIndex,
    floor: LogIndex,
    apps: HashMap<String, AppBook>,
    journal: VecDeque<(LogIndex, String, EndpointKey, Option<Endpoint>)>,
    /// Ports of each pod, at the resource version they were read at (versions are never
    /// reused, so an unchanged version is an unchanged spec).
    ports: HashMap<String, HashMap<String, (u64, Vec<u16>)>>,
    /// Every machine's overlay route, read at the last refresh.
    routes: Arc<HashMap<MachineId, PeerRoute>>,
    /// (1.2.6) The secret behind the keys between the machines, read with them.
    pairs: Option<Arc<crate::state::pairs::PairSecret>>,
    /// The machines that still run a withdrawn pod (a stopping allocation) of each app, at
    /// `at`. A withdrawn pod has no endpoint, but it is a peer of every machine that reaches
    /// its app until its allocation is gone: a proxy or a pod may send it a request until it
    /// loads the withdrawal, and the stop gate keeps the pod serving until then (decision 55),
    /// so its overlay route must outlive the withdrawal, not end with it.
    draining: HashMap<String, BTreeSet<MachineId>>,
    diffs: VecDeque<(LogIndex, Arc<HashMap<String, AppDiff>>)>,
    refreshed: Option<tokio::time::Instant>,
    refresh_took: Duration,
}

impl Book {
    /// The earliest time of the next refresh that no machine is owed at once.
    fn next_refresh(&self) -> Option<tokio::time::Instant> {
        self.refreshed
            .map(|at| at + (self.refresh_took * 4).min(BOOK_REFRESH))
    }

    /// The endpoint changes after `base` (`None`: not remembered, the machine needs a full
    /// view). Computed once per base and shared.
    fn diff(&mut self, base: LogIndex) -> Option<Arc<HashMap<String, AppDiff>>> {
        if !self.ready || base < self.floor || base > self.at {
            return None;
        }
        if let Some((_, d)) = self.diffs.iter().find(|(b, _)| *b == base) {
            return Some(d.clone());
        }
        let start = self.journal.partition_point(|e| e.0 <= base);
        let mut fold: HashMap<String, BTreeMap<EndpointKey, Option<Endpoint>>> = HashMap::new();
        for (_, app, key, e) in self.journal.range(start..) {
            fold.entry(app.clone())
                .or_default()
                .insert(key.clone(), e.clone());
        }
        let out: HashMap<String, AppDiff> = fold
            .into_iter()
            .map(|(app, m)| {
                let mut d = AppDiff::default();
                for (k, e) in m {
                    match e {
                        Some(e) => d.upserts.push(e),
                        None => d.removed.push(k),
                    }
                }
                (app, d)
            })
            .collect();
        let out = Arc::new(out);
        self.diffs.push_back((base, out.clone()));
        if self.diffs.len() > DIFF_CACHE {
            self.diffs.pop_front();
        }
        Some(out)
    }

    /// Journal entries after `base` (how far behind a machine at `base` is).
    fn behind(&self, base: LogIndex) -> usize {
        self.journal.len() - self.journal.partition_point(|e| e.0 <= base)
    }
}

/// The endpoint book of the voter whose state reader is `conn` (one per state machine; the
/// test harness runs several voters in one process).
struct Voter {
    conn: Weak<Mutex<rusqlite::Connection>>,
    book: Mutex<Book>,
    /// Held while the book is refreshed: one refresh at a time, and a poll that needs a
    /// newer book waits for the running one instead of answering from an older book.
    refreshing: Mutex<()>,
}

fn voter_of(state: &crate::state::StateReader) -> Arc<Voter> {
    static VOTERS: OnceLock<Mutex<HashMap<usize, Arc<Voter>>>> = OnceLock::new();
    let key = Arc::as_ptr(&state.conn) as usize;
    let mut all = lock(VOTERS.get_or_init(Default::default));
    if let Some(v) = all.get(&key) {
        // The same allocation, not a new reader at a reused address.
        if v.conn.upgrade().is_some() {
            return v.clone();
        }
    }
    all.retain(|_, v| v.conn.upgrade().is_some());
    let v = Arc::new(Voter {
        conn: Arc::downgrade(&state.conn),
        book: Mutex::new(Book::default()),
        refreshing: Mutex::new(()),
    });
    all.insert(key, v.clone());
    v
}

/// (1.2.6) The pods that have a new version on trial, by (app, pod).
struct Trials(HashMap<(String, String), OneTrial>);

struct OneTrial {
    of: crate::state::read::PodTrial,
    /// What the ingress machines hear of the version on trial.
    shown: OnTrial,
    stage: Stage,
    /// Slots whose pod of the version before serves.
    kept: BTreeSet<u32>,
    /// Some copy serves that is not of a version that failed.
    sound: bool,
}

impl Trials {
    fn of(
        trials: Vec<crate::state::read::PodTrial>,
        allocs: &[AllocationRecord],
        ready: &dyn Fn(&AllocationRecord) -> bool,
    ) -> Trials {
        let mut all: HashMap<(String, String), OneTrial> = trials
            .into_iter()
            .map(|of| {
                let v = &of.versions;
                let with_steps = v.on_trial(&of.app, &of.pod, of.current, of.replicas);
                let one = OneTrial {
                    shown: with_steps.unwrap_or_else(|| OnTrial {
                        id: v.trial.id(&of.app, &of.pod),
                        of: of.replicas,
                        wave: TrialWave::default(),
                        failed: v.trial.exited.is_some(),
                        steps: None,
                        in_place: false,
                    }),
                    stage: v.stage(of.current),
                    kept: BTreeSet::new(),
                    sound: false,
                    of,
                };
                ((one.of.app.clone(), one.of.pod.clone()), one)
            })
            .collect();
        if all.is_empty() {
            return Trials(all);
        }
        for rec in allocs {
            if rec.state != AllocationState::Active || !ready(rec) {
                continue;
            }
            let key = (rec.instance.app.clone(), rec.instance.pod.clone());
            let Some(one) = all.get_mut(&key) else {
                continue;
            };
            let part = one.part(rec);
            one.sound |= matches!(part, Part::New | Part::Reserve);
            if part == Part::New && rec.generation == one.of.versions.trial.generation {
                one.shown.wave.include(rec);
            }
            if part == Part::Reserve {
                one.kept.insert(rec.instance.ordinal);
            }
        }
        Trials(all)
    }

    fn get(&self, rec: &AllocationRecord) -> Option<&OneTrial> {
        if self.0.is_empty() {
            return None;
        }
        self.0
            .get(&(rec.instance.app.clone(), rec.instance.pod.clone()))
    }

    /// Whether `rec` gets nothing: its version failed, or the slot still has the pod of the
    /// version before and another deploy cut the trial of its version short. During the steps of a
    /// rollout the apps that call this one stay with the version before, in whatever slot. Once
    /// everybody has the new version, only a rollback brings the one before back.
    fn is_out(&self, rec: &AllocationRecord) -> bool {
        self.get(rec).is_some_and(|one| match one.part(rec) {
            Part::Failed => one.sound,
            Part::CutShort => one.sound,
            Part::Reserve => one.stage == Stage::Kept,
            Part::New => one.stage == Stage::Steps && !one.kept.is_empty(),
        })
    }

    /// What the ingress machines have to know of `rec`, a ready copy of a version on trial.
    /// Without a pod of the version before that serves there is nothing to judge it by. A rollout
    /// with steps goes on all the same, and gives the new version to everybody meanwhile.
    fn on_trial(&self, rec: &AllocationRecord) -> Option<OnTrial> {
        let one = self
            .get(rec)
            .filter(|one| !one.kept.is_empty() || one.shown.steps.is_some())
            .filter(|one| one.stage != Stage::Kept)?;
        let trial = &one.of.versions.trial;
        let part = one.part(rec);
        let shown = part == Part::New
            || (part == Part::Failed && one.shown.failed && trial.failed < rec.generation);
        (shown && rec.generation == trial.generation && rec.generation == one.of.current)
            .then(|| one.shown.clone())
    }
}

impl OneTrial {
    fn part(&self, rec: &AllocationRecord) -> Part {
        self.of.versions.trial.part(rec.generation, self.of.current)
    }
}

impl Voter {
    /// Brings the book up to the voter's applied state: at most once per [`BOOK_REFRESH`],
    /// or now when the book is older than `need` (a machine holds a newer base than the book,
    /// or waits for a change the book does not have). Polls that need the same change share
    /// one refresh.
    fn refresh(&self, state: &crate::state::StateReader, need: LogIndex) -> Result<()> {
        // One refresh at a time. A poll that can answer from the current book (it is loaded
        // and the poll's base is not newer) does not queue behind a running refresh.
        let _one = match self.refreshing.try_lock() {
            Ok(g) => g,
            Err(std::sync::TryLockError::Poisoned(e)) => e.into_inner(),
            Err(std::sync::TryLockError::WouldBlock) => {
                let b = lock(&self.book);
                if b.ready && need <= b.at {
                    return Ok(());
                }
                drop(b);
                lock(&self.refreshing)
            }
        };
        let began = tokio::time::Instant::now();
        let known: HashMap<(String, String), u64> = {
            let b = lock(&self.book);
            if b.ready && state.applied() <= b.at {
                return Ok(());
            }
            if b.ready && need <= b.at && b.next_refresh().is_some_and(|at| began < at) {
                return Ok(());
            }
            b.ports
                .iter()
                .flat_map(|(app, pods)| {
                    pods.iter()
                        .map(move |(pod, (v, _))| ((app.clone(), pod.clone()), *v))
                })
                .collect()
        };
        let (at, allocs, unreachable, mut published, pods, trials, tries) =
            state.endpoint_source(&|a: &str, p: &str| {
                known.get(&(a.to_string(), p.to_string())).copied()
            })?;
        let routes = state.overlay_routes()?;
        let pairs = state.pair_secret()?.map(Arc::new);

        let mut guard = lock(&self.book);
        let b = &mut *guard;
        b.refreshed = Some(tokio::time::Instant::now());
        b.refresh_took = began.elapsed();
        b.routes = Arc::new(routes);
        b.pairs = pairs;
        if b.ready && at == b.at {
            return Ok(());
        }
        if b.ready && at < b.at {
            // A state machine behind the book (restored from an older snapshot): start over.
            let ports = std::mem::take(&mut b.ports);
            let (routes, pairs) = (b.routes.clone(), b.pairs.clone());
            *b = Book::default();
            b.ports = ports;
            b.routes = routes;
            b.pairs = pairs;
            b.refreshed = Some(tokio::time::Instant::now());
        }
        let mut ports: HashMap<String, HashMap<String, (u64, Vec<u16>)>> = HashMap::new();
        for (app, pod, version, spec) in pods {
            let p = match spec {
                Some(s) => serde_json::from_value::<Pod>(s)
                    .map(|p| p.ports)
                    .unwrap_or_default(),
                None => b
                    .ports
                    .get(&app)
                    .and_then(|m| m.get(&pod))
                    .map(|(_, p)| p.clone())
                    .unwrap_or_default(),
            };
            ports.entry(app).or_default().insert(pod, (version, p));
        }
        b.ports = ports;

        let ready = |rec: &AllocationRecord| {
            rec.status == CommittedStatus::Ready && !unreachable.contains(&rec.machine)
        };
        let trials = Trials::of(trials, &allocs, &ready);
        let tries: Vec<_> = (tries.into_iter())
            .map(|t| t.with(allocs.iter().filter(|a| ready(a))))
            .collect();
        let on_trial = |rec: &AllocationRecord| {
            let in_place = || tries.iter().find(|t| t.has(rec)).map(|t| t.trial.clone());
            trials.on_trial(rec).or_else(in_place)
        };
        // A healthy old copy serves its slot until the roll-out commits its retirement.
        // That commit (after the continuous readiness hold) withdraws the old endpoint
        // and admits the new one in the same view. If the old copy is unavailable, only
        // an eligible ready generation can serve this slot. Of a pod on trial (1.2.6) the
        // copies of a version that is out serve only when no other does.
        let mut serving_generation: HashMap<&InstanceId, (u64, u64)> = HashMap::new();
        for rec in allocs
            .iter()
            .filter(|rec| rec.state == AllocationState::Active && ready(rec) && !trials.is_out(rec))
        {
            serving_generation
                .entry(&rec.instance)
                .and_modify(|g| *g = (*g).min((rec.generation, rec.allocated_at)))
                .or_insert((rec.generation, rec.allocated_at));
        }

        let mut fresh: HashMap<String, BTreeMap<EndpointKey, Endpoint>> = HashMap::new();
        let mut draining: HashMap<String, BTreeSet<MachineId>> = HashMap::new();
        for rec in &allocs {
            if rec.state != AllocationState::Active {
                draining
                    .entry(crate::net::network_owner(&rec.instance).into_owned())
                    .or_default()
                    .insert(rec.machine);
                continue;
            }
            // Keep the old public port during a surge. The successor may have
            // repurposed the same number for private metrics.
            let p = published
                .remove(&crate::state::rollout::detail_key(rec))
                .unwrap_or_else(|| {
                    if trials
                        .get(rec)
                        .is_some_and(|t| t.part(rec) == Part::Reserve)
                    {
                        return Vec::new();
                    }
                    b.ports
                        .get(&rec.instance.app)
                        .and_then(|m| m.get(&rec.instance.pod))
                        .map(|(_, p)| p.clone())
                        .unwrap_or_default()
                });
            // Only eligible ready pods on reachable machines get traffic and DNS.
            let e = Endpoint {
                trial: ready(rec).then(|| on_trial(rec)).flatten(),
                ready: ready(rec)
                    && serving_generation.get(&rec.instance)
                        == Some(&(rec.generation, rec.allocated_at)),
                instance: rec.instance.clone(),
                machine: rec.machine,
                ip: rec.ip,
                ports: p,
            };
            fresh
                .entry(crate::net::network_owner(&e.instance).into_owned())
                .or_default()
                .insert(e.key(), e);
        }
        b.draining = draining;

        if !b.ready {
            for (app, eps) in fresh {
                let book = b.apps.entry(app).or_default();
                for (_, e) in eps {
                    book.put(e);
                }
            }
            b.ready = true;
            b.at = at;
            b.floor = at;
            b.journal.clear();
            b.diffs.clear();
            return Ok(());
        }

        let mut changes: Vec<(String, EndpointKey, Option<Endpoint>)> = Vec::new();
        for (app, book) in b.apps.iter_mut() {
            let now = fresh.get(app);
            let gone: Vec<EndpointKey> = book
                .eps
                .keys()
                .filter(|k| now.is_none_or(|n| !n.contains_key(*k)))
                .cloned()
                .collect();
            for k in gone {
                book.drop_key(&k);
                changes.push((app.clone(), k, None));
            }
        }
        for (app, eps) in fresh {
            let book = b.apps.entry(app.clone()).or_default();
            for (k, e) in eps {
                if book.eps.get(&k) != Some(&e) {
                    book.put(e.clone());
                    changes.push((app.clone(), k, Some(e)));
                }
            }
        }
        b.apps.retain(|_, a| !a.eps.is_empty());
        for (app, k, e) in changes {
            b.journal.push_back((at, app, k, e));
        }
        if b.journal.len() > JOURNAL_MAX {
            let cut = b.journal.len() - JOURNAL_MAX;
            if let Some(e) = b.journal.get(cut - 1) {
                b.floor = b.floor.max(e.0);
            }
            // The journal holds every change after `floor`: drop the whole index it cut into.
            let floor = b.floor;
            while b.journal.front().is_some_and(|e| e.0 <= floor) {
                b.journal.pop_front();
            }
        }
        b.at = at;
        b.diffs.clear();
        Ok(())
    }
}

/// What a polling machine holds (query `cursor`, `base`, `sections`, `reach`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Poll {
    pub cursor: LogIndex,
    pub base: LogIndex,
    pub sections: u64,
    pub reach: u64,
}

fn empty_delta(from: LogIndex, to: LogIndex) -> ViewDelta {
    ViewDelta {
        from,
        to,
        full: None,
        upsert_allocations: vec![],
        removed_allocations: vec![],
        upsert_secrets: vec![],
        record: None,
        endpoints: None,
        connections: None,
        routes: None,
        peers: None,
        sections: None,
        endpoints_at: 0,
        upsert_endpoints: vec![],
        removed_endpoints: vec![],
        endpoints_digest: None,
    }
}

/// True for the answer "nothing changed since your cursor" (also the boot confirmation).
pub fn is_empty(d: &ViewDelta) -> bool {
    d.full.is_none()
        && d.from == d.to
        && d.sections.is_none()
        && d.endpoints.is_none()
        && d.upsert_endpoints.is_empty()
        && d.removed_endpoints.is_empty()
        && d.upsert_allocations.is_empty()
        && d.removed_allocations.is_empty()
        && d.upsert_secrets.is_empty()
        && d.record.is_none()
        && d.connections.is_none()
        && d.routes.is_none()
        && d.peers.is_none()
}

fn sections_hash(view: &View) -> Result<u64> {
    // Hash the sections before attaching endpoints and filling in the indexes and digests.
    let bytes = serde_json::to_vec(view)?;
    crate::probe::VIEW_BYTES.add(bytes.len() as u64);
    Ok(fnv(&bytes))
}

fn reach_hash(reach: &BTreeSet<String>) -> u64 {
    let mut bytes = Vec::new();
    for a in reach {
        bytes.extend_from_slice(a.as_bytes());
        bytes.push(0);
    }
    fnv(&bytes)
}

/// One answer to `poll` for `machine`, or `None` when nothing changed for it, the index its
/// sections were read at, and whether the endpoint book it was built from was behind the
/// applied state (the refresh was skipped: another poll's refresh was running, or the last one
/// was less than [`BOOK_REFRESH`] ago). The book is brought up to `need` first, waiting for a
/// running refresh.
fn answer(
    state: &crate::state::StateReader,
    machine: MachineId,
    poll: Poll,
    extra: &BTreeMap<String, serde_json::Value>,
    data_key: Option<&crate::auth::DataKey>,
    need: LogIndex,
) -> Result<(Option<ViewDelta>, LogIndex, bool)> {
    let voter = voter_of(state);
    let (mut sec, reach, mut peer_set) = build_sections(state, machine)?;
    // Out of the sections: their hash must not change with every commit.
    let applied = std::mem::take(&mut sec.cursor);
    // A view that names a stop gate lists endpoints from at least that withdrawal: the
    // machine that loads it reports it no longer sends to the withdrawn pods (decision 55).
    // So does a view that names a stop gate of a pod on this machine: the machine stops
    // the pod once its own resolver and proxy are past the withdrawal.
    let gate_at = stop_gates(&sec)
        .iter()
        .map(|g| g.withdrawn_at)
        .fold(stop_gate_at(&sec), LogIndex::max);
    let reach_hash = reach_hash(&reach);
    // Before the book is read: a change after this wakes the machine's next poll.
    state.view_reaches(machine, is_ingress(&sec.record), reach_hash, &reach);
    voter.refresh(state, need.max(poll.base).max(gate_at))?;
    sec.extra.extend(extra.clone());

    let mut b = lock(&voter.book);
    if !b.ready {
        return Err(Error::unavailable("the endpoint book is not loaded yet"));
    }
    let at = b.at;
    let behind = at < applied;
    // Peers: the machines hosting the reached apps' pods, a withdrawn pod's machine included
    // until the pod is gone (`Book::draining`).
    for app in &reach {
        if let Some(a) = b.apps.get(app) {
            peer_set.extend(a.machines.keys().copied().filter(|m| *m != machine));
        }
        if let Some(hosts) = b.draining.get(app) {
            peer_set.extend(hosts.iter().copied().filter(|m| *m != machine));
        }
    }
    // An ingress machine reaches every withdrawn pod: the pod's route, and with it its app in
    // `reach`, may be gone while the proxy waits for the pod's last answers.
    if is_ingress(&sec.record) {
        for (_, hosts) in b.draining.iter().filter(|(app, _)| !app.starts_with('_')) {
            peer_set.extend(hosts.iter().copied().filter(|m| *m != machine));
        }
    }
    sec.peers = peer_set
        .iter()
        .filter_map(|m| b.routes.get(m).cloned())
        .collect();
    let pairs = b.pairs.clone();
    // The index of the pods, also when the endpoints are newer: a view that claims a later index
    // than its pods have lets a voter that is behind take the newest pods away again.
    let to = applied;
    let digest = reach
        .iter()
        .filter_map(|a| b.apps.get(a))
        .fold(0u64, |s, a| s.wrapping_add(a.digest));

    let all_endpoints = |b: &Book| -> Vec<Endpoint> {
        let mut eps = Vec::new();
        for app in &reach {
            if let Some(a) = b.apps.get(app) {
                eps.extend(a.eps.values().cloned());
            }
        }
        eps
    };

    let diff = if poll.cursor == 0 || poll.base == 0 {
        None
    } else {
        b.diff(poll.base)
    };
    let mut d = empty_delta(poll.cursor, to);
    d.endpoints_at = at;
    d.endpoints_digest = Some(digest);
    let mut full = None;
    match diff {
        None => full = Some(all_endpoints(&b)),
        Some(_) if reach_hash != poll.reach => d.endpoints = Some(all_endpoints(&b)),
        Some(diff) => {
            for app in &reach {
                if let Some(x) = diff.get(app) {
                    d.upsert_endpoints.extend(x.upserts.iter().cloned());
                    d.removed_endpoints.extend(x.removed.iter().cloned());
                }
            }
        }
    }
    let advance = b.behind(poll.base) >= JOURNAL_MAX / 4;
    drop(b);
    // Offline inspection omits the data key. A live response always requires it.
    if let Some(data_key) = data_key {
        let pairs = pairs.ok_or_else(|| Error::unavailable("missing cluster pair secret"))?;
        pairs.fill(machine, &mut sec, data_key)?;
    }

    // These sections and endpoints belong to this answer. Hash and sort them off the book lock.
    sec.sections_hash = sections_hash(&sec)?;
    sec.cursor = to;
    sec.endpoints_at = at;
    sec.endpoints_digest = digest;
    sec.reach_hash = reach_hash;
    if let Some(mut endpoints) = full {
        endpoints.sort_by(cmp_ep);
        sec.endpoints = endpoints;
        d.full = Some(Box::new(sec));
    } else if sec.sections_hash != poll.sections {
        d.sections = Some(Box::new(sec));
    }
    if let Some(endpoints) = &mut d.endpoints {
        endpoints.sort_by(cmp_ep);
    }
    // A machine nothing changed for still moves its base forward before the book forgets it,
    // so a quiet machine in a busy cluster is not sent full views.
    let changed = advance
        || d.full.is_some()
        || d.sections.is_some()
        || d.endpoints.is_some()
        || !d.upsert_endpoints.is_empty()
        || !d.removed_endpoints.is_empty();
    Ok((changed.then_some(d), applied, behind))
}

/// When `machine` was last answered (or its view last built) by the voter whose state
/// reader is the first key, and the earliest time its view is built again (coalescing).
fn last_answer() -> &'static Mutex<HashMap<(usize, MachineId), tokio::time::Instant>> {
    static LAST: OnceLock<Mutex<HashMap<(usize, MachineId), tokio::time::Instant>>> =
        OnceLock::new();
    LAST.get_or_init(|| Mutex::new(HashMap::new()))
}

/// Produces the response on the same bounded blocking worker that builds the view.
pub(crate) async fn build_delta_with<T: Send + 'static>(
    state: &crate::state::StateReader,
    machine: MachineId,
    poll: Poll,
    timeout: std::time::Duration,
    extra: BTreeMap<String, serde_json::Value>,
    data_key: crate::auth::DataKey,
    respond: impl Fn(ViewDelta) -> T + Copy + Send + 'static,
) -> Result<T> {
    let deadline = tokio::time::Instant::now() + timeout;
    let mut changes = state.changes();
    // Coalescing: a machine whose view was built waits out `VIEW_COALESCE` before it is
    // built again, so a voter builds at most one view per machine per interval while the
    // cluster commits, unless a change the machine must learn sooner wakes it (`ViewWake`).
    // A first poll (cursor 0) and a boot confirmation (no hold) are never
    // delayed.
    let coalesce_key = (Arc::as_ptr(&state.conn) as usize, machine);
    let wake = (poll.cursor != 0 && !timeout.is_zero()).then(|| state.view_wake(machine));
    let mut need = 0;
    if let Some(wake) = &wake {
        let next = lock(last_answer()).get(&coalesce_key).copied();
        let at = next.map_or_else(tokio::time::Instant::now, |at| at.min(deadline));
        need = wake.wait(poll.cursor, poll.base, at).await;
    }
    let extra = Arc::new((extra, data_key));
    loop {
        if need > 0 {
            // However fast the pods of a large cluster change, reading its endpoints takes a
            // fifth of the voter's time: the machines that wait share the next refresh.
            let at = {
                let voter = voter_of(state);
                let b = lock(&voter.book);
                b.next_refresh().filter(|_| b.at < need)
            };
            if let Some(at) = at {
                tokio::time::sleep_until(at.min(deadline)).await;
            }
        }
        changes.borrow_and_update();
        // Built on the blocking pool (reads and a serialisation): a busy read connection
        // never stalls a runtime worker and its Raft heartbeats.
        let st = state.clone();
        let ex = extra.clone();
        let (out, sections, behind, took) =
            crate::api::http::blocking_read(&crate::api::http::PEER_VIEW_READS, move || {
                let t = std::time::Instant::now();
                let out = answer(&st, machine, poll, &ex.0, Some(&ex.1), need);
                crate::probe::VIEW_BUILD.since(t);
                out.map(|(delta, at, behind)| (delta.map(respond), at, behind, t.elapsed()))
            })
            .await?;
        if let Some(wake) = &wake {
            wake.built(took, sections);
        }
        let next_build = tokio::time::Instant::now() + VIEW_COALESCE;
        lock(last_answer()).insert(coalesce_key, next_build);
        if let Some(d) = out {
            return Ok(d);
        }
        // An answer built from a book behind the applied state can miss an endpoint change
        // that is already committed (a pod that became ready), and the commit that would wake
        // this poll is already past: in an idle cluster no other commit may come before the
        // long poll's timeout. Such a poll is built again once its coalescing interval is
        // over, from a book brought up to the applied state, instead of waiting for the next
        // commit.
        need = if behind { state.applied() } else { 0 };
        let wait = if behind {
            next_build.min(deadline)
        } else {
            deadline
        };
        match tokio::time::timeout_at(wait, changes.changed()).await {
            Err(_) if wait < deadline => {}
            Ok(Ok(())) => {
                // Let a burst of commits settle: at least 20 ms, and until this machine's
                // coalescing interval is over.
                let next = lock(last_answer()).get(&coalesce_key).copied();
                let soon = tokio::time::Instant::now() + Duration::from_millis(20);
                let at = next.map_or(soon, |n| n.max(soon));
                if let Some(wake) = &wake {
                    need = need.max(wake.wait(poll.cursor, poll.base, at).await);
                } else {
                    tokio::time::sleep_until(at).await;
                }
            }
            Ok(Err(_)) => return Err(Error::unavailable("state machine closed")),
            Err(_) => break,
        }
    }
    Ok(respond(empty_delta(poll.cursor, poll.cursor)))
}

/// The full view for `machine`, without the keys between the machines: those take the data key
/// (used by tests).
pub fn build_view(state: &crate::state::StateReader, machine: MachineId) -> Result<View> {
    match answer(state, machine, Poll::default(), &BTreeMap::new(), None, 0)?.0 {
        Some(ViewDelta {
            full: Some(view), ..
        }) => Ok(*view),
        _ => Err(Error::internal("a first poll is answered with a full view")),
    }
}

fn all_rows(
    state: &crate::state::StateReader,
    kind: Kind,
    app: Option<&str>,
) -> Result<Vec<crate::state::ResourceRow>> {
    let mut out = Vec::new();
    let mut page = PageRequest {
        limit: Some(1000),
        page_token: None,
    };
    loop {
        let p = state.resources(kind, app, &page)?;
        out.extend(p.items);
        match p.next_page_token {
            Some(t) => page.page_token = Some(t),
            None => return Ok(out),
        }
    }
}

fn row_spec<T: serde::de::DeserializeOwned>(row: &crate::state::ResourceRow) -> Option<T> {
    serde_json::from_value(row.spec.clone()).ok()
}

fn view_specs<K: Ord, T: serde::de::DeserializeOwned>(
    source: BTreeMap<K, String>,
) -> Result<BTreeMap<K, T>> {
    let mut specs = BTreeMap::new();
    for (key, raw) in source {
        let value = serde_json::from_str(&raw)
            .map_err(|e| Error::internal(format!("bad resource spec in state.db: {e}")))?;
        if let Ok(spec) = serde_json::from_value(value) {
            specs.insert(key, spec);
        }
    }
    Ok(specs)
}

/// The app a connection side (`"app"` or `"app/pod"`) names.
fn side_app(side: &str) -> &str {
    side.split('/').next().unwrap_or(side)
}

pub(crate) fn is_ingress(record: &MachineRecord) -> bool {
    record.info.ingress || record.info.labels.get("ingress").map(String::as_str) == Some("true")
}

/// A job attempt's allocation is described by its job.
fn job_workload(
    state: &crate::state::StateReader,
    instance: &InstanceId,
) -> Result<Option<(Pod, Option<ViewJob>)>> {
    // A job attempt's instance is `app/<job>.<run>/<attempt>` (`state::alloc::job_instance`):
    // the job spec is found by the job's name, and the run and attempt come from the instance
    // itself (two runs of one job may be placed at once).
    let Some((job_name, run)) = instance.pod.split_once('.') else {
        return Ok(None);
    };
    // COR-217: a cron run's attempt runs the spec the run pinned at its creation.
    let Some(mut job) = state.attempt_job(&instance.app, job_name, run)? else {
        return Ok(None);
    };
    // (1.2.2) A worker learns how to authorize the pull from `ViewAllocation::image_auth`.
    job.image_credentials = None;
    let pod = Pod {
        name: job.name.clone(),
        image: job.image.clone(),
        replicas: 1,
        resources: job.resources.clone(),
        command: job.command.clone(),
        args: job.args.clone(),
        env: job.env.clone(),
        mounts: job.mounts.clone(),
        files: job.files.clone(),
        lifecycle: Some(Lifecycle {
            grace_period: format!("{}ms", job.stop_timeout),
            ..Default::default()
        }),
        ..Pod::default()
    };
    let view_job = ViewJob {
        job: job.clone(),
        run: JobRunId(run.to_string()),
        attempt: instance.ordinal,
    };
    Ok(Some((pod, Some(view_job))))
}

/// Every section of `machine`'s view but the endpoints and the peers that host them: the
/// view (endpoints empty, peers to be filled), the apps whose endpoints it lists, and the
/// machines it peers with whatever the endpoints (ingress machines routing to it).
fn build_sections(
    state: &crate::state::StateReader,
    machine: MachineId,
) -> Result<(View, BTreeSet<String>, BTreeSet<MachineId>)> {
    let mut source = state.view_core_source(machine)?;
    let apps = view_specs::<_, App>(source.apps)?;
    let pods = view_specs::<_, Pod>(source.pods)?;
    let default_app = App::default();
    let mut own = BTreeSet::new();
    let mut allocations = Vec::new();
    let mut volume_versions = BTreeMap::new();
    let disks = state.read(|c| crate::state::volumes::disks_on(c, machine))?;

    for rec in source.allocations {
        let app_name = rec.instance.app.clone();
        own.insert(crate::net::network_owner(&rec.instance).into_owned());
        let pod_key = (app_name.clone(), rec.instance.pod.clone());
        let retired = source
            .retired_pods
            .get(&pod_key)
            .is_some_and(|&generation| rec.generation <= generation);
        // A stop intent for a deleted pod needs only its old allocation identity. It
        // must never borrow a replacement pod's spec, volume bindings or app environment.
        // (1.2.12) A pod of an older version runs what that version was declared with.
        let version = (pod_key.0.clone(), pod_key.1.clone(), rec.generation);
        let app_of_version;
        let (app, spec) = if retired {
            (&default_app, None)
        } else if let Some(t) = source.templates.get(&version) {
            app_of_version = App {
                env: t.env.clone(),
                secrets: t.secrets.clone(),
                ..App::default()
            };
            (&app_of_version, Some((t.pod.clone(), None)))
        } else {
            let app = apps.get(&app_name).unwrap_or(&default_app);
            let spec = match pods.get(&pod_key) {
                Some(pod) => Some((pod.clone(), None)),
                None => job_workload(state, &rec.instance)?,
            };
            (app, spec)
        };
        let (mut pod, job) = spec.unwrap_or_else(|| {
            (
                Pod {
                    name: rec.instance.pod.clone(),
                    ..Pod::default()
                },
                None,
            )
        });
        let (volumes, mounts) = if job.is_some() {
            // Only the committed configuration grants a job access to its volumes.
            // The allocation may have been released while this view was built.
            let Some(configured) = state.job_mounts(&rec)? else {
                continue;
            };
            pod.mounts = configured.mounts;
            let (bindings, volumes) = configured
                .volumes
                .into_values()
                .unzip::<_, _, Vec<_>, Vec<_>>();
            let mounts = bindings
                .into_iter()
                .map(|binding| (binding.volume.clone(), binding))
                .collect();
            (volumes, mounts)
        } else {
            let (mut volumes, mounts) = workload_volumes(state, &app_name, &pod.mounts)?;
            for v in &mut volumes {
                if v.kind == VolumeType::Persistent
                    && v.driver.name == "local"
                    && let Some(disk) = disks
                        .iter()
                        .find(|d| d.instance == rec.instance && d.name == v.name)
                {
                    v.driver
                        .config
                        .insert("local_disk_id".into(), disk.id.clone());
                }
            }
            (volumes, mounts)
        };
        if !mounts.is_empty() {
            volume_versions.insert(
                super::status::volume_allocation_key(
                    &rec.instance,
                    rec.generation,
                    rec.allocated_at,
                ),
                mounts,
            );
        }
        // The current pod row may already describe a later rollout. Even an empty
        // file set belongs to this allocation and must not inherit newer bindings.
        pod.files.clear();
        // A withdrawn pod keeps the ports it was placed with: its policy lets the requests
        // its routes sent it finish, also once the routes went with its app.
        if let Some(ports) = source
            .withdrawn_ports
            .remove(&crate::state::rollout::detail_key(&rec))
        {
            pod.ports = ports;
        }
        // (1.2.2) The pull credentials name secrets and keys: the worker gets only their
        // kind, recorded on the allocation at placement.
        pod.image_credentials = None;
        let pins = source
            .secret_pins
            .get(&(rec.instance.to_string(), rec.generation));
        let secret_versions = pins
            .map(|spec| crate::state::secrets::pin_versions(spec, &mut pod))
            .transpose()?
            .unwrap_or_default();
        let image_auth = pins
            .map(|spec| crate::state::secrets::image_auth(spec))
            .transpose()?
            .flatten();
        allocations.push(ViewAllocation {
            record: rec,
            app_env: app.env.clone(),
            app_secrets: app.secrets.clone(),
            pod,
            volumes,
            secret_versions,
            job,
            image_auth,
        });
    }

    // Connections that touch this machine's apps, from the top level and from every app.
    let mut connections: Vec<Connection> = Vec::new();
    let mut reach: BTreeSet<String> = own.clone();
    // Unscoped reads already include all app-scoped rows, in the order used by views.
    let connection_rows = if own.is_empty() {
        Vec::new()
    } else {
        all_rows(state, Kind::Connection, None)?
    };
    for c in connection_rows.iter().filter_map(row_spec::<Connection>) {
        let (s, t) = (side_app(&c.source), side_app(&c.target));
        if own.contains(s) || own.contains(t) {
            reach.insert(s.to_string());
            reach.insert(t.to_string());
            if !connections.contains(&c) {
                connections.push(c);
            }
        }
    }

    // Routes on ingress machines: every route, and the endpoints of their apps.
    let mut routes = Vec::new();
    // What is in `routes`: a cluster has tens of thousands, too many to compare each with all.
    let mut listed = std::collections::HashSet::new();
    let ingress = is_ingress(&source.record);
    let route_rows = if ingress || !own.is_empty() {
        all_rows(state, Kind::Route, None)?
    } else {
        Vec::new()
    };
    let route_specs: Vec<_> = route_rows
        .iter()
        .filter_map(|row| row_spec::<Route>(row).map(|route| (row.app.as_deref(), route)))
        .collect();
    if ingress {
        for (_, r) in &route_specs {
            // Top-level routes carry their app; a route nested in an app is added (with its
            // app set) by the loop below, so a row without one is not listed twice.
            let Some(a) = r.app.clone().filter(|a| !a.is_empty()) else {
                continue;
            };
            reach.insert(a);
            if listed.insert(r.clone()) {
                routes.push(r.clone());
            }
        }
        let mut nested = BTreeMap::<_, Vec<_>>::new();
        for (app, route) in &route_specs {
            if let Some(app) = app {
                nested.entry(*app).or_default().push(route);
            }
        }
        // Keep the original app-then-name order when assigning a nested route its app.
        if !nested.is_empty() {
            for app in all_rows(state, Kind::App, None)? {
                let a = app.name;
                for r in nested.remove(a.as_str()).into_iter().flatten() {
                    let mut r = (*r).clone();
                    r.app = Some(a.clone());
                    reach.insert(a.clone());
                    if listed.insert(r.clone()) {
                        routes.push(r);
                    }
                }
            }
        }
    } else {
        // Elsewhere the routes of this machine's apps: its policy admits the ingress proxies
        // to their pods (`net::policy_from_view`).
        for (app, r) in &route_specs {
            let Some(a) = r.app.as_deref().filter(|a| !a.is_empty()).or(*app) else {
                continue;
            };
            if own.contains(a) {
                let mut r = r.clone();
                r.app = Some(a.to_string());
                if listed.insert(r.clone()) {
                    routes.push(r);
                }
            }
        }
    }

    // Ingress machines proxying to this machine's pods need a route back: if a route
    // targets one of this machine's apps, every ingress machine is a peer. So it is while a
    // withdrawn pod with a port runs here: its route may be gone (its app was removed), and
    // an ingress still waits for the requests it sent the pod.
    let mut peer_machines: BTreeSet<MachineId> = BTreeSet::new();
    let routed_here = route_rows
        .iter()
        .any(|row| row.app.as_ref().is_some_and(|app| own.contains(app)))
        || route_specs
            .iter()
            .any(|(_, route)| route.app.as_ref().is_some_and(|app| own.contains(app)))
        || allocations
            .iter()
            .any(|a| a.record.state != AllocationState::Active && !a.pod.ports.is_empty());
    if routed_here {
        let mut page = PageRequest {
            limit: Some(1000),
            page_token: None,
        };
        loop {
            let p = state.machines(&page)?;
            for m in &p.items {
                if m.id != machine && is_ingress(m) {
                    peer_machines.insert(m.id);
                }
            }
            match p.next_page_token {
                Some(t) => page.page_token = Some(t),
                None => break,
            }
        }
    }

    let mut extra = BTreeMap::new();
    crate::state::sandboxes::network::project(
        state,
        machine,
        &own,
        &mut reach,
        &mut peer_machines,
        &mut extra,
    )?;
    let services = state.private_services(&connections)?;
    if !services.is_empty() {
        extra.insert(
            crate::net::service::KEY.into(),
            serde_json::to_value(services)?,
        );
    }
    let cleanup: Vec<_> = disks.into_iter().filter(|d| d.cleanup).collect();
    if !cleanup.is_empty() {
        extra.insert(
            super::volumes::LOCAL_CLEANUP_KEY.into(),
            serde_json::to_value(cleanup)?,
        );
    }
    // A resolver or ingress need not host a replica. Include remote service
    // deadlines for the apps this machine reaches, via the sparse expiry index.
    let mut runtimes = source.runtimes;
    if reach.len() > own.len() {
        state.add_remote_runtimes(&reach, &own, &mut runtimes)?;
    }
    if !runtimes.is_empty() {
        extra.insert(APP_RUNTIMES_KEY.into(), serde_json::json!(runtimes));
    }
    // Every committed volume by name, on every machine: a machine deletes the local data of
    // a volume it saw here once the volume is gone (deleted with `retain = false`, or an
    // explicit delete), also on machines that no longer host the app.
    let volume_names: Vec<String> = all_rows(state, Kind::Volume, None)?
        .into_iter()
        .map(|row| format!("{}/{}", row.app.unwrap_or_default(), row.name))
        .collect();
    extra.insert(
        super::volumes::VOLUME_NAMES_KEY.into(),
        serde_json::json!(volume_names),
    );
    if !volume_versions.is_empty() {
        extra.insert(
            super::status::VOLUME_VERSIONS_KEY.into(),
            serde_json::json!(volume_versions),
        );
    }
    // The stop gates of the pods here and the newest gate any machine waits on (decision 55).
    if !source.stop_gates.is_empty() {
        let gates: Vec<ViewStopGate> = source
            .stop_gates
            .iter()
            .map(|g| ViewStopGate {
                instance: g.allocation.instance.clone(),
                generation: g.allocation.generation,
                allocated_at: g.allocation.allocated_at,
                withdrawn_at: g.withdrawn_at,
                withdrawn_ms: g.withdrawn_ms,
                passed: g.passed,
            })
            .collect();
        extra.insert(STOP_GATES_KEY.into(), serde_json::json!(gates));
    }
    if source.stop_gate_at > 0 {
        extra.insert(
            STOP_GATE_AT_KEY.into(),
            serde_json::json!(source.stop_gate_at),
        );
    }
    // (1.1.0, P10) How the usage of each pod here is attributed (kind, resource, labels now).
    crate::machine::usage::view_section(state, &allocations, &mut extra)?;
    crate::state::sandboxes::worker::view_section(state, machine, &mut extra)?;
    crate::state::update::view_section(state, machine, &mut extra)?;
    crate::state::disk_slots::view_section(state, machine, &mut extra)?;
    if ingress {
        crate::state::ingress::view_section(state, machine, &mut extra)?;
        let rollouts = state.rollouts_with_steps()?;
        if !rollouts.is_empty() {
            let rollouts: BTreeMap<String, OnTrial> = rollouts
                .into_iter()
                .map(|((app, pod), shown)| (format!("{app}/{pod}"), shown))
                .collect();
            extra.insert(ROLLOUTS_KEY.into(), serde_json::to_value(rollouts)?);
        }
    }
    if ingress && !route_rows.is_empty() {
        let versions: BTreeMap<_, _> = route_rows
            .iter()
            .filter_map(|row| Some((format!("{}/{}", row.app.as_deref()?, row.name), row.version)))
            .collect();
        extra.insert(
            super::status::ROUTE_VERSIONS_KEY.into(),
            serde_json::json!(versions),
        );
    }
    let certificates = if ingress {
        let (automatic, certificates) = state.read(|c| {
            let automatic = crate::state::automatic::view(c)?;
            let uploaded = automatic
                .as_ref()
                .and_then(|a| a.wildcard.as_ref())
                .and_then(|w| w.uploaded.as_deref());
            let certificates = certificates_section(c, &routes, uploaded)?;
            Ok((automatic, certificates))
        })?;
        if let Some(automatic) = automatic {
            extra.insert(
                crate::state::automatic::VIEW_KEY.into(),
                serde_json::to_value(automatic)?,
            );
        }
        certificates
    } else {
        Vec::new()
    };
    let view = View {
        machine,
        cursor: source.at,
        settings: source.settings,
        record: source.record,
        allocations,
        secrets: Vec::new(),
        endpoints: Vec::new(),
        connections,
        routes,
        peers: Vec::new(),
        prepull: prepull_section(state, machine)?,
        provisioned_volumes: provisioned_volumes_section(state, machine)?,
        certificates,
        extra,
        endpoints_at: 0,
        endpoints_digest: 0,
        sections_hash: 0,
        reach_hash: 0,
    };
    Ok((view, reach, peer_machines))
}

/// (1.2.1) View section `certificates`, ingress machines only: the public parts of the
/// stored certificates `select` picks for an `https=true` route of this view, by ID.
fn certificates_section(
    c: &rusqlite::Connection,
    routes: &[Route],
    wildcard: Option<&str>,
) -> Result<Vec<ViewCertificate>> {
    if wildcard.is_none() && !routes.iter().any(|r| r.https == Https::Bool(true)) {
        return Ok(Vec::new());
    }
    let rows = crate::state::certificates::rows(c)?;
    if rows.is_empty() {
        return Ok(Vec::new());
    }
    let metas: Vec<_> = rows.iter().map(CertificateRow::meta).collect();
    let selected: BTreeSet<&str> = routes
        .iter()
        .filter(|r| r.https == Https::Bool(true))
        .filter_map(|r| crate::certificates::select::select(&r.domain, &metas))
        .map(|m| m.id.as_str())
        .chain(wildcard)
        .collect();
    Ok(rows
        .iter()
        .filter(|row| selected.contains(row.id.as_str()))
        .map(|row| ViewCertificate {
            id: row.id.clone(),
            domains: row.domains.clone(),
            not_after: row.not_after,
            chain: row.chain.clone(),
        })
        .collect())
}

/// (1.1.0) View section `prepull`: handler images a controller pulls ahead of any run.
/// extend here: P8
fn prepull_section(state: &crate::state::StateReader, machine: MachineId) -> Result<Vec<ImageRef>> {
    state.handler_images(machine)
}

/// (1.1.0) View section `provisioned_volumes`: provisioned volume slots this machine mounts.
/// extend here: P7: the external disks and shared exports of the slots with an allocation
/// here, and the disks attached here (`state::volumes::view_section`).
fn provisioned_volumes_section(
    state: &crate::state::StateReader,
    machine: MachineId,
) -> Result<Vec<ViewVolume>> {
    state.volume_view(machine)
}

fn workload_volumes(
    state: &crate::state::StateReader,
    app: &str,
    mounts: &[Mount],
) -> Result<(Vec<Volume>, BTreeMap<String, VolumeBindingReceipt>)> {
    let mut volumes = Vec::new();
    let mut bindings = BTreeMap::new();
    for mount in mounts {
        let resource = match state.resource(Kind::Volume, Some(app), &mount.volume)? {
            Some(row) => Some(row),
            None => state.resource(Kind::Volume, None, &mount.volume)?,
        };
        if let Some((resource, volume)) = resource
            .as_ref()
            .and_then(|row| row_spec::<Volume>(row).map(|volume| (row, volume)))
            .filter(|(row, volume)| {
                row.app.is_some() || volume.app.as_deref().is_none_or(|owner| owner == app)
            })
        {
            if !volumes.iter().any(|v: &Volume| v.name == volume.name) {
                bindings.insert(
                    mount.volume.clone(),
                    VolumeBindingReceipt {
                        resource_app: resource.app.clone().unwrap_or_default(),
                        volume: mount.volume.clone(),
                        version: resource.version,
                    },
                );
                volumes.push(volume);
            }
        }
    }
    Ok((volumes, bindings))
}

// ───────────────────────────── machine side ─────────────────────────────

/// Applies `upserts` and `removed` to a sorted endpoint list in one pass, keeping the
/// digest current. Returns the new list.
fn patch_endpoints(
    old: Vec<Endpoint>,
    digest: &mut u64,
    mut upserts: Vec<Endpoint>,
    mut removed: Vec<EndpointKey>,
) -> Vec<Endpoint> {
    let mut old = old;
    if !old.windows(2).all(|w| cmp_ep(&w[0], &w[1]) != Cmp::Greater) {
        old.sort_by(cmp_ep);
    }
    upserts.sort_by(cmp_ep);
    removed.sort();
    let mut out = Vec::with_capacity(old.len() + upserts.len());
    let mut up = upserts.into_iter().peekable();
    let mut ri = 0;
    for e in old {
        while let Some(u) = up.next_if(|u| cmp_ep(u, &e) == Cmp::Less) {
            *digest = digest.wrapping_add(u.digest());
            out.push(u);
        }
        while ri < removed.len() && cmp_key(&e, &removed[ri]) == Cmp::Greater {
            ri += 1;
        }
        let gone = ri < removed.len() && cmp_key(&e, &removed[ri]) == Cmp::Equal;
        match up.next_if(|u| cmp_ep(u, &e) == Cmp::Equal) {
            Some(u) => {
                *digest = digest.wrapping_sub(e.digest()).wrapping_add(u.digest());
                out.push(u);
            }
            None if gone => *digest = digest.wrapping_sub(e.digest()),
            None => out.push(e),
        }
    }
    for u in up {
        *digest = digest.wrapping_add(u.digest());
        out.push(u);
    }
    out
}

/// Applies a delta to a cached view. A `full` view replaces it; a delta applies only on top
/// of the cursor it was cut from (anything else is ignored). Never moves the view backwards.
pub fn merge(view: &mut View, delta: ViewDelta) -> Merged {
    if let Some(full) = delta.full {
        if full.cursor >= view.cursor {
            *view = *full;
            return Merged::Applied;
        }
        return Merged::Ignored;
    }
    if delta.to < view.cursor || delta.from != view.cursor {
        return Merged::Ignored;
    }
    if let Some(sec) = delta.sections {
        let endpoints = std::mem::take(&mut view.endpoints);
        let (at, digest) = (view.endpoints_at, view.endpoints_digest);
        *view = *sec;
        view.endpoints = endpoints;
        view.endpoints_at = at;
        view.endpoints_digest = digest;
    }
    // An allocation is named by instance, generation and `allocated_at` (A16); two
    // generations of one instance may be listed at once. (Voters send the sections whole,
    // so these per-allocation fields are not produced.)
    for a in delta.upsert_allocations {
        match view.allocations.iter_mut().find(|x| {
            x.record.instance == a.record.instance
                && x.record.generation == a.record.generation
                && x.record.allocated_at == a.record.allocated_at
        }) {
            Some(x) => *x = a,
            None => view.allocations.push(a),
        }
    }
    view.allocations
        .retain(|a| !delta.removed_allocations.contains(&a.record.instance));
    for s in delta.upsert_secrets {
        match view.secrets.iter_mut().find(|x| x.name == s.name) {
            Some(x) => *x = s,
            None => view.secrets.push(s),
        }
    }
    if let Some(r) = delta.record {
        view.record = r;
    }
    if let Some(mut e) = delta.endpoints {
        e.sort_by(cmp_ep);
        view.endpoints_digest = endpoints_digest(&e);
        view.endpoints = e;
    } else if !delta.upsert_endpoints.is_empty() || !delta.removed_endpoints.is_empty() {
        let old = std::mem::take(&mut view.endpoints);
        let mut digest = view.endpoints_digest;
        view.endpoints = patch_endpoints(
            old,
            &mut digest,
            delta.upsert_endpoints,
            delta.removed_endpoints,
        );
        view.endpoints_digest = digest;
    }
    if let Some(c) = delta.connections {
        view.connections = c;
    }
    if let Some(r) = delta.routes {
        view.routes = r;
    }
    if let Some(p) = delta.peers {
        view.peers = p;
    }
    if delta.endpoints_at != 0 {
        view.endpoints_at = delta.endpoints_at;
    }
    view.cursor = delta.to;
    if delta
        .endpoints_digest
        .is_none_or(|d| d == view.endpoints_digest)
    {
        Merged::Applied
    } else {
        Merged::Drifted
    }
}

/// What [`merge`] did.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Merged {
    Applied,
    /// Older than the view held, or not cut from it: the view is unchanged.
    Ignored,
    /// The endpoint section it results in does not have the voter's digest: the caller
    /// drops the result and asks for a full view.
    Drifted,
}

fn endpoint_row_key(k: &EndpointKey) -> String {
    format!("{}|{}|{}", k.instance, k.machine, k.ip)
}

/// What a store writes of the endpoint section.
enum EndpointWrite {
    /// Every row (a full view, or a section sent whole).
    All,
    /// Only these rows.
    Patch {
        upserts: Vec<Endpoint>,
        removed: Vec<EndpointKey>,
    },
}

/// Writes `view` to `local.db` in one transaction, with the endpoint rows `eps` names; the
/// sealed secrets the view no longer authorizes go in the same transaction.
fn persist(
    local: &crate::local::LocalHandle,
    view: &mut View,
    eps: &EndpointWrite,
    pod_cidr: bool,
) -> Result<()> {
    let endpoints = std::mem::take(&mut view.endpoints);
    let body = serde_json::to_string(&*view);
    view.endpoints = endpoints;
    let body = body?;
    let view = &*view;
    let conn = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let tx = conn.unchecked_transaction()?;
    super::secrets::prune(&tx, view)?;
    tx.execute(
        "INSERT INTO view (id, cursor, body, confirmed_at) VALUES (1, ?1, ?2, ?3)
         ON CONFLICT (id) DO UPDATE SET cursor = ?1, body = ?2, confirmed_at = ?3",
        rusqlite::params![view.cursor as i64, body, now_ms()],
    )?;
    if pod_cidr {
        tx.execute(
            "INSERT INTO identity (key, value) VALUES (?1, ?2)
             ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            rusqlite::params![POD_CIDR_KEY, view.settings.pod_cidr.to_string().as_bytes()],
        )?;
    }
    let (upserts, removed): (&[Endpoint], &[EndpointKey]) = match eps {
        EndpointWrite::All => {
            tx.execute("DELETE FROM view_endpoint", [])?;
            (&view.endpoints, &[])
        }
        EndpointWrite::Patch { upserts, removed } => (upserts, removed),
    };
    {
        let mut del = tx.prepare_cached("DELETE FROM view_endpoint WHERE key = ?1")?;
        for k in removed {
            del.execute([endpoint_row_key(k)])?;
        }
        let mut put = tx.prepare_cached(
            "INSERT INTO view_endpoint (key, body) VALUES (?1, ?2)
             ON CONFLICT (key) DO UPDATE SET body = ?2",
        )?;
        for e in upserts {
            put.execute(rusqlite::params![
                endpoint_row_key(&e.key()),
                serde_json::to_string(e)?
            ])?;
        }
    }
    tx.commit()?;
    Ok(())
}

/// The voters `view` names (empty when it names none).
pub(super) fn listed_voters(view: &View) -> Vec<std::net::SocketAddr> {
    view.extra
        .get(super::VOTERS_KEY)
        .and_then(|v| serde_json::from_value(v.clone()).ok())
        .unwrap_or_default()
}

/// The current view, shared by the machine reconciler, DNS, policy and proxy feeders.
#[derive(Clone)]
pub struct ViewCache {
    rx: watch::Receiver<Option<Arc<View>>>,
    tx: Arc<watch::Sender<Option<Arc<View>>>>,
    confirmed: Arc<AtomicBool>,
    /// When a voter last answered this machine's view poll (Unix ms, 0: never known);
    /// local status reports the cached view's age from it (FT-036).
    answered_at: Arc<AtomicI64>,
    /// (1.2.2) When a voter last answered this machine's view poll in this run, on the
    /// monotonic clock: image collection acts only on a recently answered view.
    answered_mono: Arc<Mutex<Option<std::time::Instant>>>,
    /// The voter that gave that answer: it lived a moment ago, so a start asks it first.
    answered_by: Arc<Mutex<Option<std::net::SocketAddr>>>,
    /// The last leader this machine knew of (FT-036): local status answers with it while
    /// no leader is known now. Kept in `local.db` (identity key [`LAST_LEADER_KEY`]).
    last_leader: Arc<Mutex<Option<KnownLeader>>>,
    /// (1.2.2) When the last store of the view in `local.db` failed (a full disk), while the
    /// copy there is behind the view published: `None` once a store worked again.
    unstored: Arc<Mutex<Option<std::time::Instant>>>,
}

/// (1.2.2) How often a view that could not be stored is tried again.
const STORE_RETRY: Duration = Duration::from_secs(5);

/// How often a waiting view poll looks whether its voter still counts as one that lives.
const VOTER_CHECK: Duration = Duration::from_secs(1);

/// `local.db` identity key holding the last known leader (JSON [`KnownLeader`]).
pub const LAST_LEADER_KEY: &str = "last_leader";

/// View `extra` key: the leader the answering voter knows (JSON [`KnownLeader`], id and
/// address), which local status names on a machine outside the group (FT-036).
pub const LEADER_KEY: &str = "leader";

/// Kept independently of endpoint rows so the boot guard also covers a damaged view.
const POD_CIDR_KEY: &str = "view_pod_cidr";

pub(crate) fn saved_pod_cidr(local: &crate::local::LocalHandle) -> Result<Option<Ipv4Net>> {
    local
        .get(POD_CIDR_KEY)?
        .map(|cidr| {
            std::str::from_utf8(&cidr)
                .map_err(Error::internal)?
                .parse()
                .map_err(Error::internal)
        })
        .transpose()
}

/// A leader this machine knew of: its address, and its id when known.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct KnownLeader {
    pub id: Option<MachineId>,
    pub addr: serde_json::Value,
}

impl ViewCache {
    /// Loads the cached view from `local.db` (may be `None` on first boot).
    pub fn load(local: &crate::local::LocalHandle) -> Result<ViewCache> {
        let (body, stored_at, rows): (Option<String>, Option<i64>, Vec<String>) = {
            let conn = local
                .conn
                .lock()
                .map_err(|_| Error::internal("local.db lock poisoned"))?;
            let mut stmt = conn.prepare("SELECT body, confirmed_at FROM view WHERE id = 1")?;
            let mut q = stmt.query([])?;
            let (body, stored_at) = match q.next()? {
                Some(row) => (Some(row.get(0)?), row.get(1)?),
                None => (None, None),
            };
            let mut stmt = conn.prepare("SELECT body FROM view_endpoint")?;
            let rows = stmt
                .query_map([], |r| r.get::<_, String>(0))?
                .collect::<rusqlite::Result<Vec<String>>>()?;
            (body, stored_at, rows)
        };
        let view = match body {
            Some(b) => match serde_json::from_str::<View>(&b) {
                Ok(mut v) => {
                    // A view stored by endpoint rows lists none in its body.
                    let mut unreadable = None;
                    for r in &rows {
                        match serde_json::from_str::<Endpoint>(r) {
                            Ok(e) => v.endpoints.push(e),
                            Err(e) => unreadable = Some(e),
                        }
                    }
                    v.endpoints.sort_by(cmp_ep);
                    match unreadable {
                        None => {
                            let digest = endpoints_digest(&v.endpoints);
                            if digest == v.endpoints_digest {
                                Some(Arc::new(v))
                            } else {
                                tracing::warn!(
                                    "cached endpoints do not match their digest, waiting for a full view"
                                );
                                None
                            }
                        }
                        Some(e) => {
                            tracing::warn!("cached view unreadable, waiting for a voter: {e}");
                            None
                        }
                    }
                }
                Err(e) => {
                    tracing::warn!("cached view unreadable, waiting for a voter: {e}");
                    None
                }
            },
            None => None,
        };
        if let Some(held) = &view
            && local.get(POD_CIDR_KEY)?.is_none()
        {
            local.put(POD_CIDR_KEY, held.settings.pod_cidr.to_string().as_bytes())?;
        }
        let cache = Self::new(view);
        // The last known leader: as last recorded, else the one the stored view names.
        let recorded = local
            .get(LAST_LEADER_KEY)
            .ok()
            .flatten()
            .and_then(|b| serde_json::from_slice::<KnownLeader>(&b).ok());
        let named = cache.current().and_then(|v| view_leader(&v));
        if let Ok(mut l) = cache.last_leader.lock() {
            *l = recorded.or(named);
        }
        if cache.current().is_some()
            && let Some(at) = stored_at
        {
            cache.answered_at.store(at, Ordering::SeqCst);
        }
        Ok(cache)
    }

    /// A cache holding `view` (tests and `load`).
    pub fn new(view: Option<Arc<View>>) -> ViewCache {
        let (tx, rx) = watch::channel(view);
        ViewCache {
            rx,
            tx: Arc::new(tx),
            confirmed: Arc::new(AtomicBool::new(false)),
            answered_at: Arc::new(AtomicI64::new(0)),
            answered_mono: Arc::new(Mutex::new(None)),
            answered_by: Arc::new(Mutex::new(None)),
            last_leader: Arc::new(Mutex::new(None)),
            unstored: Arc::new(Mutex::new(None)),
        }
    }

    /// The voter that last answered a view poll in this run.
    pub(crate) fn answered_by(&self) -> Option<std::net::SocketAddr> {
        *lock(&self.answered_by)
    }

    /// Records that `voter` answered a view poll now.
    fn answered(&self, voter: std::net::SocketAddr) {
        *lock(&self.answered_by) = Some(voter);
        self.answered_at.store(now_ms(), Ordering::SeqCst);
        if let Ok(mut at) = self.answered_mono.lock() {
            *at = Some(std::time::Instant::now());
        }
    }

    /// (1.2.2) Whether the view is fresh: a voter confirmed it in this run of the daemon and
    /// answered this machine's view poll at most `within` ago, by the monotonic clock (a wall
    /// clock that jumps never makes an old answer look recent). False after a daemon start
    /// until the first confirmation, and while a worker is cut off from the voters (a
    /// controller cut off from the others answers its own polls and stays fresh).
    pub fn fresh(&self, within: Duration) -> bool {
        self.confirmed()
            && self
                .answered_mono
                .lock()
                .ok()
                .and_then(|at| *at)
                .is_some_and(|at| at.elapsed() <= within)
    }

    /// Milliseconds since a voter last answered this machine's view poll (FT-036), or
    /// since the cached view was last stored when no voter answered since this boot.
    /// `None` when neither is known.
    pub fn age_ms(&self) -> Option<Millis> {
        let at = self.answered_at.load(Ordering::SeqCst);
        (at > 0).then(|| now_ms().saturating_sub(at).max(0))
    }

    /// The last leader this machine knew of (FT-036).
    pub fn last_leader(&self) -> Option<KnownLeader> {
        self.last_leader.lock().ok().and_then(|l| l.clone())
    }

    /// Records `leader` as the last known leader (kept in `local.db` when it changed). An
    /// address without an id keeps the id already known for that address.
    pub fn note_leader(&self, local: &crate::local::LocalHandle, mut leader: KnownLeader) {
        if leader.addr.is_null() {
            return;
        }
        let Ok(mut last) = self.last_leader.lock() else {
            return;
        };
        if leader.id.is_none()
            && let Some(old) = last.as_ref().filter(|old| old.addr == leader.addr)
        {
            leader.id = old.id;
        }
        if last.as_ref() == Some(&leader) {
            return;
        }
        *last = Some(leader.clone());
        drop(last);
        if let Ok(body) = serde_json::to_vec(&leader)
            && let Err(e) = local.put(LAST_LEADER_KEY, &body)
        {
            tracing::debug!("recording the last known leader failed: {e}");
        }
    }

    pub fn current(&self) -> Option<Arc<View>> {
        self.rx.borrow().clone()
    }
    pub fn subscribe(&self) -> watch::Receiver<Option<Arc<View>>> {
        self.rx.clone()
    }
    /// True once a voter answered since this boot (stateful starts wait for it).
    pub fn confirmed(&self) -> bool {
        self.confirmed.load(Ordering::SeqCst)
    }

    /// The current view, and whether it is a voter's answer of this run: the cached view of
    /// `local.db` never counts as confirmed. The flag is read first, because it is set only
    /// after the voter's view was published; read after the view, it could speak for a newer
    /// view than the one returned.
    pub fn current_confirmed(&self) -> Option<(Arc<View>, bool)> {
        let confirmed = self.confirmed();
        self.current().map(|view| (view, confirmed))
    }

    /// (1.2.2) True while the copy of the view in `local.db` is behind the view published.
    pub fn unstored(&self) -> bool {
        lock(&self.unstored).is_some()
    }

    /// Persists `view` in one `local.db` transaction, writing the endpoint rows `eps` names
    /// (the view row is small: its body lists no endpoints), then publishes it. The stored
    /// view is always one a voter produced, whole: after a restart, stateless instances
    /// start from exactly the view held before, or from an older one if storing failed.
    /// A view that cannot be stored (a full disk) is published all the same and used from
    /// memory; the copy in `local.db` stays the last one stored ([`ViewCache::keep`]).
    fn write(&self, local: &crate::local::LocalHandle, mut view: View, eps: EndpointWrite) {
        let pod_cidr_changed = self
            .rx
            .borrow()
            .as_ref()
            .is_none_or(|held| held.settings.pod_cidr != view.settings.pod_cidr);
        self.keep(local, &mut view, eps, pod_cidr_changed);
        let leader = view_leader(&view);
        self.tx.send_replace(Some(Arc::new(view)));
        if let Some(leader) = leader {
            self.note_leader(local, leader);
        }
    }

    /// (1.2.2) Stores the view published again while the copy in `local.db` is behind it.
    fn store_again(&self, local: &crate::local::LocalHandle) {
        if let Some(view) = self.current()
            && self.unstored()
        {
            self.keep(local, &mut (*view).clone(), EndpointWrite::All, true);
        }
    }

    /// Stores `view` and the voter list it names, unless a store failed less than
    /// [`STORE_RETRY`] ago. After a failed store the next one writes every endpoint row and
    /// the pod cidr: the patches in between were never stored. Logs once when storing starts
    /// to fail and once when it works again.
    fn keep(
        &self,
        local: &crate::local::LocalHandle,
        view: &mut View,
        eps: EndpointWrite,
        pod_cidr_changed: bool,
    ) {
        let failed = *lock(&self.unstored);
        if failed.is_some_and(|at| at.elapsed() < STORE_RETRY) {
            return;
        }
        let behind = failed.is_some();
        let eps = if behind { EndpointWrite::All } else { eps };
        match persist(local, view, &eps, behind || pod_cidr_changed) {
            Ok(()) => {
                if lock(&self.unstored).take().is_some() {
                    tracing::info!(cursor = view.cursor, "the view is stored in local.db again");
                }
                let voters = listed_voters(view);
                // Keep the voter list current on every machine (sync, status, relays).
                if !voters.is_empty()
                    && let Err(e) = crate::cluster::store_voters(local, &voters)
                {
                    tracing::warn!("storing the voter list failed: {e}");
                }
            }
            Err(e) => {
                if lock(&self.unstored)
                    .replace(std::time::Instant::now())
                    .is_none()
                {
                    tracing::warn!(
                        cursor = view.cursor,
                        "storing the view in local.db failed, using it from memory until it can be stored: {e}"
                    );
                }
            }
        }
    }

    fn confirm(&self) {
        if !self.confirmed.swap(true, Ordering::SeqCst) {
            self.tx.send_modify(|_| {});
        }
    }

    fn clear(&self, local: &crate::local::LocalHandle) {
        if let Ok(conn) = local.conn.lock() {
            let _ = conn.execute("DELETE FROM view", []);
            let _ = conn.execute("DELETE FROM view_endpoint", []);
            let _ = conn.execute("DELETE FROM worker_secret_cache", []);
        }
        self.tx.send_replace(None);
    }
}

/// Rule "Boot fencing": a removed machine removes all its `nca` containers and stops.
/// (DECISIONS 36) It first records that it left (`cluster::mark_left`): from then on no start
/// of this daemon acts as a member again (the next start forgets the old identity), and the
/// daemon, once stopped, comes back answering only its Unix socket (`nca status`, `nca join`).
pub async fn fence(ctx: &super::MachineContext) {
    super::sandboxes::fence(ctx).await;
    tracing::warn!("this machine was removed from the cluster: removing all nca containers");
    while let Err(e) = crate::cluster::mark_left(&ctx.local) {
        tracing::warn!("recording that this machine left failed: {e}");
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    loop {
        match ctx.runtime.list().await {
            Ok(list) => {
                let mut failed = false;
                for c in list {
                    if let Err(e) = ctx.runtime.remove(&c.id).await {
                        tracing::warn!(container = %c.name, "remove failed: {e}");
                        failed = true;
                    }
                }
                if !failed {
                    break;
                }
            }
            Err(e) => tracing::warn!("listing containers failed: {e}"),
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    ctx.view.clear(&ctx.local);
    ctx.gone.send_replace(true);
}

/// Long-poll loop against the voters listed in `local.db`, rotating on errors or idle polls.
/// Persists each merged view, then publishes it; a view that cannot be stored is published
/// all the same and stored again every [`STORE_RETRY`] while a poll waits. On `gone`:
/// removes every `nca` container and stops the daemon (rule "Boot fencing").
pub async fn sync(ctx: super::MachineContext, mut shutdown: watch::Receiver<bool>) {
    let mut next = 0usize;
    let mut failures = 0u32;
    let joining = super::Joining::new(&ctx);
    #[cfg(feature = "integration-faults")]
    let spread = std::env::var_os("NCA_FIXTURE_SPREAD_VIEW_POLLS").is_some();
    // Set when a delta did not reproduce the voter's endpoint digest: the next poll asks
    // for a full view (cursor 0), and the view held meanwhile stays the last good one.
    let mut need_full = false;
    loop {
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        let voters = super::voters(&ctx);
        if voters.is_empty() {
            tracing::warn!("no voter address known; view sync waits");
            tokio::select! {
                _ = tokio::time::sleep(Duration::from_secs(5)) => {}
                _ = shutdown.changed() => {}
            }
            continue;
        }
        let position = next % voters.len();
        #[cfg(feature = "integration-faults")]
        let position = if spread {
            let offset = (ctx.me.0 % voters.len() as u64) as usize;
            (position + offset) % voters.len()
        } else {
            position
        };
        let addr = voters[position];
        let held = ctx.view.current();
        let poll = match (&held, need_full) {
            (Some(v), false) => Poll {
                cursor: v.cursor,
                base: v.endpoints_at,
                sections: v.sections_hash,
                reach: v.reach_hash,
            },
            _ => Poll::default(),
        };
        let cursor = held.as_ref().map(|v| v.cursor).unwrap_or(0);
        let query = format!(
            "machine={}&cursor={}&base={}&sections={}&reach={}",
            ctx.me, poll.cursor, poll.base, poll.sections, poll.reach
        );
        // G07_NoConcurrentStatefulWriter: until the view has been confirmed once in this run,
        // every poll asks for confirmation; the voter answers it only after a read barrier.
        let confirmed = ctx.view.confirmed();
        let path = if confirmed {
            format!("/peer/v1/view?{query}")
        } else {
            format!("/peer/v1/view?{query}&confirm=1")
        };
        let client = super::peer_client(&ctx, addr);
        #[cfg(feature = "integration-faults")]
        crate::probe::view_voter(addr, false);
        let call = client.request_view(&path);
        let limit = ctx.cfg.view_poll_timeout + Duration::from_secs(15);
        let mut call = std::pin::pin!(tokio::time::timeout(limit, call));
        let after = |period| tokio::time::interval_at(tokio::time::Instant::now() + period, period);
        let mut store = after(STORE_RETRY);
        let mut listed = after(VOTER_CHECK);
        let result = loop {
            tokio::select! {
                r = &mut call => break r
                    .unwrap_or_else(|_| Err(Error::unavailable("view poll timed out"))),
                // The copy in `local.db` is behind (a full disk): it becomes the current view
                // soon after space is back, without waiting for a change.
                _ = store.tick(), if ctx.view.unstored() => {
                    let cache = ctx.view.clone();
                    let local = ctx.local.clone();
                    let _ = crate::probe::blocking(move || cache.store_again(&local)).await;
                }
                // The voter is gone by now, or no voter any more: another one is asked at once.
                _ = listed.tick() => {
                    if !super::voters(&ctx).contains(&addr) {
                        break Err(Error::unavailable("the polled voter is gone"));
                    }
                }
                _ = shutdown.changed() => return,
            }
        };
        match result {
            Ok(delta) => {
                failures = 0;
                ctx.view.answered(addr);
                let endpoints_at = held.as_ref().map_or(0, |v| v.endpoints_at);
                if delta.to < cursor || (1..endpoints_at).contains(&delta.endpoints_at) {
                    // A lagging voter: its pods or its endpoints are older than what we hold.
                    next += 1;
                    continue;
                }
                // G07_NoConcurrentStatefulWriter: after ANY start of the daemon (host boot or
                // daemon restart), stateful instances start only once a voter has answered
                // in this run and the view we hold is that answer. `confirmed` lives in
                // memory only and starts false on every `ViewCache::load`, so the cached view
                // from `local.db` never starts a stateful instance by itself. Confirm only
                // after the voter's view is the one published, also when it could not be
                // stored (a full disk): it is used from memory.
                if is_empty(&delta) && delta.to == cursor && poll.cursor == cursor {
                    if held.is_some() {
                        ctx.view.confirm();
                    }
                    // A reachable voter can stay at this cursor after losing contact with
                    // its Raft quorum. Try another voter after an idle long poll without
                    // overwriting the held view or shortening the ordinary polling interval.
                    if confirmed && voters.len() > 1 && !ctx.cfg.view_poll_timeout.is_zero() {
                        next = next.wrapping_add(1);
                    }
                    continue;
                }
                // Merging, serialising and the `local.db` write run on the blocking pool: a
                // large first view must not hold a runtime worker that this daemon's Raft and
                // SWIM tasks need.
                let cache = ctx.view.clone();
                let local = ctx.local.clone();
                let applied = crate::probe::blocking(move || -> bool {
                    let t = std::time::Instant::now();
                    let whole = delta.full.is_some() || delta.endpoints.is_some();
                    let patch = if whole {
                        EndpointWrite::All
                    } else {
                        EndpointWrite::Patch {
                            upserts: delta.upsert_endpoints.clone(),
                            removed: delta.removed_endpoints.clone(),
                        }
                    };
                    let view = if let Some(full) = delta.full {
                        *full
                    } else if let Some(held) = held {
                        let mut view = (*held).clone();
                        match merge(&mut view, delta) {
                            Merged::Applied => view,
                            Merged::Ignored => return true,
                            Merged::Drifted => return false,
                        }
                    } else {
                        return true;
                    };
                    let (cursor, endpoints_at) = (view.cursor, view.endpoints_at);
                    cache.write(&local, view, patch);
                    crate::probe::VIEW_STORE.since(t);
                    tracing::debug!(cursor, endpoints_at, took = ?t.elapsed(), "view stored");
                    cache.confirm();
                    true
                })
                .await;
                match applied {
                    Ok(true) => need_full = false,
                    Ok(false) => {
                        tracing::info!(
                            "view delta did not match the voter's digest; asking for a full view"
                        );
                        need_full = true;
                    }
                    Err(e) => tracing::warn!("applying the view failed: {e}"),
                }
            }
            Err(e) if e.code == ErrorCode::Gone => {
                fence(&ctx).await;
                return;
            }
            Err(e) => {
                next += 1;
                tracing::debug!(voter = %addr, "view poll failed: {e}");
                let backoff = if joining.refused(&e) {
                    super::JOIN_RETRY
                } else {
                    failures = failures.saturating_add(1);
                    Duration::from_millis(250u64 << failures.min(5))
                };
                tokio::select! {
                    _ = tokio::time::sleep(backoff) => {}
                    _ = shutdown.changed() => {}
                }
            }
        }
    }
}

/// The leader a voter reported in the view, by id and address.
fn view_leader(view: &View) -> Option<KnownLeader> {
    view.extra
        .get(LEADER_KEY)
        .and_then(|v| serde_json::from_value::<KnownLeader>(v.clone()).ok())
        .filter(|l| !l.addr.is_null())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn endpoint(ordinal: u32) -> Endpoint {
        Endpoint {
            instance: InstanceId::new("web", "main", ordinal),
            machine: MachineId(1),
            ip: std::net::Ipv4Addr::new(10, 44, 1, 10 + ordinal as u8),
            ready: true,
            trial: None,
            ports: vec![80],
        }
    }

    fn view(cursor: LogIndex, endpoints: Vec<Endpoint>) -> View {
        View {
            machine: MachineId(1),
            cursor,
            settings: ClusterSettings {
                id: uuid::Uuid::nil(),
                name: "view".into(),
                pod_cidr: "10.44.0.0/16".parse().unwrap(),
                machine_prefix: 24,
            },
            record: MachineRecord {
                id: MachineId(1),
                install_id: uuid::Uuid::nil(),
                info: MachineInfo {
                    hostname: "m1".into(),
                    addresses: vec![],
                    advertise: "127.0.0.1:7400".parse().unwrap(),
                    architecture: "x86_64".into(),
                    operating_system: "linux".into(),
                    daemon_version: "test".into(),
                    capacity: Default::default(),
                    allocatable: Default::default(),
                    labels: Default::default(),
                    cell: None,
                    ingress: false,
                    facts: Default::default(),
                    reserve: Default::default(),
                },
                state: OperationalState::Active,
                reachable: true,
                joined: true,
                token: None,
                block: "10.44.1.0/24".parse().unwrap(),
                changed_at: 1,
            },
            allocations: vec![],
            secrets: vec![],
            endpoints_digest: endpoints_digest(&endpoints),
            endpoints,
            connections: vec![],
            routes: vec![],
            peers: vec![],
            prepull: vec![],
            provisioned_volumes: vec![],
            certificates: vec![],
            extra: BTreeMap::new(),
            endpoints_at: cursor,
            sections_hash: 0,
            reach_hash: 0,
        }
    }

    fn stored(local: &crate::local::LocalHandle) -> Arc<View> {
        ViewCache::load(local).unwrap().current().unwrap()
    }

    /// A view `local.db` refuses is published from memory, the stored one stays whole, and
    /// once storing works the next store writes every endpoint row, also for a patch.
    #[test]
    fn a_view_that_cannot_be_stored_is_used_and_stored_whole_later() {
        let dir = tempfile::tempdir().unwrap();
        let local = crate::local::LocalHandle::open(&dir.path().join("local.db")).unwrap();
        let cache = ViewCache::new(None);
        cache.write(
            &local,
            view(1, vec![endpoint(0), endpoint(1)]),
            EndpointWrite::All,
        );
        let read_only = |on: bool| {
            let conn = local.conn.lock().unwrap();
            conn.pragma_update(None, "query_only", on).unwrap();
        };
        let patch = |upserts, removed| EndpointWrite::Patch { upserts, removed };

        read_only(true);
        cache.write(
            &local,
            view(2, vec![endpoint(0), endpoint(2)]),
            patch(vec![endpoint(2)], vec![endpoint(1).key()]),
        );
        assert_eq!(cache.current().unwrap().cursor, 2);
        assert!(cache.unstored());
        assert_eq!(stored(&local).cursor, 1);
        assert_eq!(stored(&local).endpoints, vec![endpoint(0), endpoint(1)]);

        read_only(false);
        // Within the retry interval no store is tried.
        cache.write(
            &local,
            view(3, vec![endpoint(0), endpoint(2)]),
            patch(vec![], vec![]),
        );
        assert_eq!(stored(&local).cursor, 1);
        *lock(&cache.unstored) = std::time::Instant::now().checked_sub(STORE_RETRY);
        cache.write(
            &local,
            view(4, vec![endpoint(0), endpoint(2)]),
            patch(vec![], vec![]),
        );
        assert!(!cache.unstored());
        assert_eq!(stored(&local).cursor, 4);
        assert_eq!(stored(&local).endpoints, vec![endpoint(0), endpoint(2)]);
    }
}
