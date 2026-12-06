//! Owner: D. Plan: Architecture ("long-polls any voter for its view"), Contracts
//! (`GET /peer/v1/view?machine=&cursor=`), Protocol rules ("Boot fencing").
//!
//! Both sides of the view: [`build_delta`] runs on a voter (the API mounts it), and
//! [`ViewCache`] / [`sync`] run on every machine, caching the view in `local.db` so
//! workloads keep running while voters are unreachable.
//!
//! Wire shape: a changed view is always answered as a `full` view (idempotent, so a delta
//! that arrives late, twice or out of order is harmless), and the machine accepts a view
//! only if it is not older than the one it holds (`ViewNeverRunsReleasedAllocation`). A
//! voter remembers the content hash it last served each machine at each cursor, so an
//! unrelated cluster write does not wake every member's long-poll.

use crate::types::*;
use crate::{Error, ErrorCode, Result};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::hash::{Hash, Hasher};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;
use tokio::sync::watch;

// ───────────────────────────── voter side ─────────────────────────────

/// Content hash of the view last served per (cluster, machine), at the cursor it carried.
/// Log indexes mean the same state on every voter (apply is deterministic), so sharing the
/// memory between voters in one process is sound.
fn served() -> &'static Mutex<HashMap<(uuid::Uuid, MachineId), (LogIndex, u64)>> {
    static SERVED: OnceLock<Mutex<HashMap<(uuid::Uuid, MachineId), (LogIndex, u64)>>> =
        OnceLock::new();
    SERVED.get_or_init(|| Mutex::new(HashMap::new()))
}

fn content_hash(view: &View) -> u64 {
    let mut v = view.clone();
    v.cursor = 0;
    let bytes = serde_json::to_vec(&v).unwrap_or_default();
    crate::probe::VIEW_BYTES.add(bytes.len() as u64);
    let mut h = std::collections::hash_map::DefaultHasher::new();
    bytes.hash(&mut h);
    h.finish()
}

/// Longest a changed view waits before it is answered, so a burst of commits is served as
/// one view instead of one per commit: the staleness bound of a long-poll, which a stop
/// intent may also wait at most. Each polling machine costs a voter at most one view build
/// per bound while the cluster changes, however fast it commits.
pub const VIEW_COALESCE: Duration = Duration::from_secs(1);
/// Upper bound of the coalescing interval of a large view (see [`coalesce_for`]): the most
/// a stop intent ever waits for its machine's next view.
pub const VIEW_COALESCE_MAX: Duration = Duration::from_secs(5);

/// The coalescing interval after answering a view with `endpoints` endpoints: one second per
/// started thousand, between [`VIEW_COALESCE`] and [`VIEW_COALESCE_MAX`]. A view lists the
/// endpoints of every instance of its apps, so its size follows the cluster; spacing its
/// answers by its size keeps what a voter serializes per machine per second, and what the
/// machine parses and stores, roughly constant as the cluster grows.
fn coalesce_for(endpoints: usize) -> Duration {
    let thousands = u32::try_from(endpoints / 1000).unwrap_or(u32::MAX);
    (VIEW_COALESCE * thousands.saturating_add(1)).min(VIEW_COALESCE_MAX)
}

/// When `machine` was last answered with a changed view by the voter whose state reader is
/// the first key, and the earliest time its view is built again (coalescing).
fn last_answer() -> &'static Mutex<HashMap<(usize, MachineId), tokio::time::Instant>> {
    static LAST: OnceLock<Mutex<HashMap<(usize, MachineId), tokio::time::Instant>>> =
        OnceLock::new();
    LAST.get_or_init(|| Mutex::new(HashMap::new()))
}

type EndpointCache = HashMap<(uuid::Uuid, String), (LogIndex, Arc<Vec<Endpoint>>)>;

/// The endpoints of one app (its active allocations with their pod ports), computed once per
/// log index and shared by every machine's view: 200 views of an app with 5,000 instances do
/// not each read and decode 5,000 rows. An entry at least as new as `index` is reused (a
/// view never needs older data); one entry per app.
fn app_endpoints(
    state: &crate::state::StateReader,
    cluster: uuid::Uuid,
    app: &str,
    index: LogIndex,
) -> Result<Arc<Vec<Endpoint>>> {
    static CACHE: OnceLock<Mutex<EndpointCache>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    let key = (cluster, app.to_string());
    if let Some((at, v)) = cache.lock().ok().and_then(|c| c.get(&key).cloned()) {
        if at >= index {
            return Ok(v);
        }
    }
    let mut ports: BTreeMap<String, Vec<u16>> = BTreeMap::new();
    let mut out = Vec::new();
    for rec in state.allocations_of_app(app)? {
        if rec.state != AllocationState::Active {
            continue;
        }
        let p = match ports.get(&rec.instance.pod) {
            Some(p) => p.clone(),
            None => {
                let p = state
                    .resource(Kind::Pod, Some(app), &rec.instance.pod)?
                    .and_then(|r| row_spec::<Pod>(&r))
                    .map(|p| p.ports)
                    .unwrap_or_default();
                ports.insert(rec.instance.pod.clone(), p.clone());
                p
            }
        };
        out.push(Endpoint {
            instance: rec.instance.clone(),
            machine: rec.machine,
            ip: rec.ip,
            ready: rec.status == CommittedStatus::Ready,
            ports: p,
        });
    }
    let v = Arc::new(out);
    if let Ok(mut c) = cache.lock() {
        let newer = c.get(&key).is_some_and(|(at, _)| *at > index);
        if !newer {
            c.insert(key, (index, v.clone()));
        }
    }
    Ok(v)
}

type PeerCache = HashMap<uuid::Uuid, (LogIndex, Arc<HashMap<MachineId, PeerRoute>>)>;

/// Every machine's overlay route, read once per log index and shared by every view (instead
/// of one record read per peer per view).
fn peer_routes(
    state: &crate::state::StateReader,
    cluster: uuid::Uuid,
    index: LogIndex,
) -> Result<Arc<HashMap<MachineId, PeerRoute>>> {
    static CACHE: OnceLock<Mutex<PeerCache>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Some((at, v)) = cache.lock().ok().and_then(|c| c.get(&cluster).cloned()) {
        if at >= index {
            return Ok(v);
        }
    }
    let mut out = HashMap::new();
    let mut page = PageRequest {
        limit: Some(1000),
        page_token: None,
    };
    loop {
        let p = state.machines(&page)?;
        for r in &p.items {
            out.insert(
                r.id,
                PeerRoute {
                    machine: r.id,
                    block: r.block,
                    underlay: r.info.advertise.ip(),
                },
            );
        }
        match p.next_page_token {
            Some(t) => page.page_token = Some(t),
            None => break,
        }
    }
    let v = Arc::new(out);
    if let Ok(mut c) = cache.lock() {
        let newer = c.get(&cluster).is_some_and(|(at, _)| *at > index);
        if !newer {
            c.insert(cluster, (index, v.clone()));
        }
    }
    Ok(v)
}

/// Voter side: the delta for `machine` from `cursor` (0 or too old: a full view). Waits up
/// to `timeout` for `state.changes()` to pass `cursor` before answering with an empty delta.
/// A removed machine gets `gone`.
pub async fn build_delta(
    state: &crate::state::StateReader,
    machine: MachineId,
    cursor: LogIndex,
    timeout: std::time::Duration,
) -> Result<ViewDelta> {
    let deadline = tokio::time::Instant::now() + timeout;
    let mut changes = state.changes();
    // Coalescing: a machine answered with a changed view waits out its coalescing interval
    // (`coalesce_for`, at most `VIEW_COALESCE_MAX`) before its view is built again, so a
    // voter builds at most one view per machine per interval while the cluster commits. A
    // first poll (cursor 0) and a boot confirmation (no hold) are never delayed.
    let coalesce_key = (Arc::as_ptr(&state.conn) as usize, machine);
    if cursor != 0 && !timeout.is_zero() {
        let next = last_answer()
            .lock()
            .ok()
            .and_then(|m| m.get(&coalesce_key).copied());
        if let Some(at) = next {
            tokio::time::sleep_until(at.min(deadline)).await;
        }
    }
    loop {
        changes.borrow_and_update();
        // Built on the blocking pool (many reads and a serialisation): a large view or a
        // busy read connection never stalls a runtime worker and its Raft heartbeats.
        let st = state.clone();
        let (view, hash) = crate::api::http::blocking_read(move || {
            let t = std::time::Instant::now();
            let view = build_view(&st, machine)?;
            let hash = content_hash(&view);
            crate::probe::VIEW_BUILD.since(t);
            Ok((view, hash))
        })
        .await?;
        let key = (view.settings.id, machine);
        let unchanged = cursor != 0
            && served()
                .lock()
                .ok()
                .and_then(|m| m.get(&key).copied())
                .is_some_and(|(c, h)| c == cursor && h == hash);
        // The coalescing interval starts at every build, not only at a changed answer: a
        // commit that does not touch this machine's view must not buy a rebuild per commit
        // (200 machines x every commit kept the voters' CPUs busy on an idle cluster).
        if let Ok(mut m) = last_answer().lock() {
            let next = tokio::time::Instant::now() + coalesce_for(view.endpoints.len());
            m.insert(coalesce_key, next);
        }
        if !unchanged {
            if let Ok(mut m) = served().lock() {
                m.insert(key, (view.cursor, hash));
            }
            return Ok(ViewDelta {
                from: cursor,
                to: view.cursor,
                full: Some(Box::new(view)),
                upsert_allocations: vec![],
                removed_allocations: vec![],
                upsert_secrets: vec![],
                record: None,
                registries: None,
                endpoints: None,
                connections: None,
                routes: None,
                peers: None,
            });
        }
        match tokio::time::timeout_at(deadline, changes.changed()).await {
            Ok(Ok(())) => {
                // Let a burst of commits settle before rebuilding: at least 20 ms, and until
                // this machine's coalescing interval since its last changed answer is over.
                let next = last_answer()
                    .lock()
                    .ok()
                    .and_then(|m| m.get(&coalesce_key).copied());
                let soon = tokio::time::Instant::now() + Duration::from_millis(20);
                let at = next.map_or(soon, |n| n.max(soon));
                tokio::time::sleep_until(at).await;
            }
            Ok(Err(_)) => return Err(Error::unavailable("state machine closed")),
            Err(_) => break,
        }
    }
    Ok(ViewDelta {
        from: cursor,
        to: cursor,
        full: None,
        upsert_allocations: vec![],
        removed_allocations: vec![],
        upsert_secrets: vec![],
        record: None,
        registries: None,
        endpoints: None,
        connections: None,
        routes: None,
        peers: None,
    })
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

/// The app a connection side (`"app"` or `"app/pod"`) names.
fn side_app(side: &str) -> &str {
    side.split('/').next().unwrap_or(side)
}

fn is_ingress(record: &MachineRecord) -> bool {
    record.info.ingress || record.info.labels.get("ingress").map(String::as_str) == Some("true")
}

/// Pod spec for an allocation; a job attempt's allocation is described by its job.
fn workload(
    state: &crate::state::StateReader,
    instance: &InstanceId,
) -> Result<Option<(Pod, Option<ViewJob>)>> {
    if let Some(row) = state.resource(Kind::Pod, Some(&instance.app), &instance.pod)? {
        return Ok(row_spec::<Pod>(&row).map(|p| (p, None)));
    }
    // A job attempt's instance is `app/<job>.<run>/<attempt>` (`state::alloc::job_instance`):
    // the job spec is found by the job's name, and the run and attempt come from the instance
    // itself (two runs of one job may be placed at once).
    let Some((job_name, run)) = instance.pod.split_once('.') else {
        return Ok(None);
    };
    let Some(row) = state.resource(Kind::Job, Some(&instance.app), job_name)? else {
        return Ok(None);
    };
    let Some(job) = row_spec::<Job>(&row) else {
        return Ok(None);
    };
    let pod = Pod {
        name: job.name.clone(),
        image: job.image.clone(),
        replicas: 1,
        resources: job.resources.clone(),
        command: job.command.clone(),
        args: job.args.clone(),
        env: job.env.clone(),
        mounts: job.mounts.clone(),
        ..Pod::default()
    };
    let view_job = ViewJob {
        job: job.clone(),
        run: JobRunId(run.to_string()),
        attempt: instance.ordinal,
    };
    Ok(Some((pod, Some(view_job))))
}

/// The full view for `machine` (also used by tests).
pub fn build_view(state: &crate::state::StateReader, machine: MachineId) -> Result<View> {
    let cursor = state.applied();
    let record = state
        .machine(machine)?
        .ok_or_else(|| Error::gone(format!("machine {machine} was removed")))?;
    let settings = state
        .settings()?
        .ok_or_else(|| Error::unavailable("cluster not initialised"))?;

    let mut apps: BTreeMap<String, Option<App>> = BTreeMap::new();
    let mut secret_names: BTreeSet<String> = BTreeSet::new();
    let mut allocations = Vec::new();

    for rec in state.allocations_of_machine(machine)? {
        let app_name = rec.instance.app.clone();
        if !apps.contains_key(&app_name) {
            let app = state
                .resource(Kind::App, None, &app_name)?
                .and_then(|r| row_spec::<App>(&r));
            apps.insert(app_name.clone(), app);
        }
        let app = apps.get(&app_name).cloned().flatten().unwrap_or_default();
        // A spec that is gone (deleted app or pod) still lists the allocation, with an empty
        // spec, so the machine keeps its container until the stop intent arrives.
        let (pod, job) = workload(state, &rec.instance)?.unwrap_or_else(|| {
            (
                Pod {
                    name: rec.instance.pod.clone(),
                    ..Pod::default()
                },
                None,
            )
        });
        let mut volumes = Vec::new();
        for m in &pod.mounts {
            let v = match state.resource(Kind::Volume, Some(&app_name), &m.volume)? {
                Some(r) => row_spec::<Volume>(&r),
                None => state
                    .resource(Kind::Volume, None, &m.volume)?
                    .and_then(|r| row_spec::<Volume>(&r))
                    .filter(|v| v.app.as_deref().is_none_or(|a| a == app_name)),
            };
            if let Some(v) = v {
                if !volumes.iter().any(|x: &Volume| x.name == v.name) {
                    volumes.push(v);
                }
            }
        }
        let mut secret_versions = BTreeMap::new();
        for name in app.secrets.values() {
            secret_names.insert(name.clone());
            if let Some(s) = state.secret(name)? {
                secret_versions.insert(name.clone(), s.version);
            }
        }
        allocations.push(ViewAllocation {
            record: rec,
            app_env: app.env.clone(),
            app_secrets: app.secrets.clone(),
            pod,
            volumes,
            secret_versions,
            job,
        });
    }

    let registries: Vec<Registry> = all_rows(state, Kind::Registry, None)?
        .iter()
        .filter_map(row_spec::<Registry>)
        .collect();
    if !allocations.is_empty() {
        for r in &registries {
            if let Some(a) = &r.auth {
                secret_names.insert(a.password.secret.clone());
            }
        }
    }
    let mut secrets = Vec::new();
    for name in &secret_names {
        if let Some(s) = state.secret(name)? {
            secrets.push(SealedSecret {
                name: s.name,
                version: s.version,
                ciphertext: s.ciphertext,
            });
        }
    }

    // Connections that touch this machine's apps, from the top level and from every app.
    let own: BTreeSet<String> = apps.keys().cloned().collect();
    let all_apps: Vec<String> = all_rows(state, Kind::App, None)?
        .into_iter()
        .map(|r| r.name)
        .collect();
    let mut connections: Vec<Connection> = Vec::new();
    let mut candidates: Vec<Connection> = all_rows(state, Kind::Connection, None)?
        .iter()
        .filter_map(row_spec::<Connection>)
        .collect();
    for a in &all_apps {
        candidates.extend(
            all_rows(state, Kind::Connection, Some(a))?
                .iter()
                .filter_map(row_spec::<Connection>),
        );
    }
    let mut reach: BTreeSet<String> = own.clone();
    for c in candidates {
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
    if is_ingress(&record) {
        for r in all_rows(state, Kind::Route, None)?
            .iter()
            .filter_map(row_spec::<Route>)
        {
            // Top-level routes carry their app; a route nested in an app is added (with its
            // app set) by the loop below, so a row without one is not listed twice.
            let Some(a) = r.app.clone().filter(|a| !a.is_empty()) else {
                continue;
            };
            reach.insert(a);
            if !routes.contains(&r) {
                routes.push(r);
            }
        }
        for a in &all_apps {
            for mut r in all_rows(state, Kind::Route, Some(a))?
                .iter()
                .filter_map(row_spec::<Route>)
            {
                r.app = Some(a.clone());
                reach.insert(a.clone());
                if !routes.contains(&r) {
                    routes.push(r);
                }
            }
        }
    }

    let mut endpoints = Vec::new();
    let mut peer_machines: BTreeSet<MachineId> = BTreeSet::new();
    for app in &reach {
        // Shared by every machine's view at this log index (see `app_endpoints`).
        for e in app_endpoints(state, settings.id, app, cursor)?.iter() {
            if e.machine != machine {
                peer_machines.insert(e.machine);
            }
            endpoints.push(e.clone());
        }
    }
    // Ingress machines proxying to this machine's pods need a route back: if a route
    // targets one of this machine's apps, every ingress machine is a peer.
    let mut routed_here = false;
    for a in &own {
        if !all_rows(state, Kind::Route, Some(a))?.is_empty() {
            routed_here = true;
            break;
        }
    }
    if !routed_here {
        routed_here = all_rows(state, Kind::Route, None)?
            .iter()
            .filter_map(row_spec::<Route>)
            .any(|r| r.app.as_ref().is_some_and(|a| own.contains(a)));
    }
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

    // Peers: machines hosting endpoints this machine reaches or is reached from (both ends
    // of every connection touching its apps, and its own apps' other machines, so replies
    // have a route back), plus the ingress machines above.
    let mut peers = Vec::new();
    let routes_by_machine = peer_routes(state, settings.id, cursor)?;
    for m in peer_machines {
        if let Some(r) = routes_by_machine.get(&m) {
            peers.push(r.clone());
        }
    }

    Ok(View {
        machine,
        cursor,
        settings,
        record,
        allocations,
        secrets,
        registries,
        endpoints,
        connections,
        routes,
        peers,
        extra: BTreeMap::new(),
    })
}

// ───────────────────────────── machine side ─────────────────────────────

/// Applies a delta to a cached view. A `full` view replaces it; a patch applies only on
/// top of the cursor it was cut from. Never moves the view backwards.
pub fn merge(view: &mut View, delta: ViewDelta) {
    if let Some(full) = delta.full {
        if full.cursor >= view.cursor {
            *view = *full;
        }
        return;
    }
    if delta.to <= view.cursor || delta.from != view.cursor {
        return;
    }
    // An allocation is named by instance, generation and `allocated_at` (A16); two
    // generations of one instance may be listed at once. (Voters send full views only, so
    // `removed_allocations`, which names instances, is not produced.)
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
    if let Some(r) = delta.registries {
        view.registries = r;
    }
    if let Some(e) = delta.endpoints {
        view.endpoints = e;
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
    view.cursor = delta.to;
}

/// The current view, shared by the machine reconciler, DNS, policy and proxy feeders.
#[derive(Clone)]
pub struct ViewCache {
    rx: watch::Receiver<Option<Arc<View>>>,
    tx: Arc<watch::Sender<Option<Arc<View>>>>,
    confirmed: Arc<AtomicBool>,
}

impl ViewCache {
    /// Loads the cached view from `local.db` (may be `None` on first boot).
    pub fn load(local: &crate::local::LocalHandle) -> Result<ViewCache> {
        let body: Option<String> = {
            let conn = local
                .conn
                .lock()
                .map_err(|_| Error::internal("local.db lock poisoned"))?;
            let mut stmt = conn.prepare("SELECT body FROM view WHERE id = 1")?;
            let mut rows = stmt.query([])?;
            match rows.next()? {
                Some(row) => Some(row.get(0)?),
                None => None,
            }
        };
        let view = match body {
            Some(b) => match serde_json::from_str::<View>(&b) {
                Ok(v) => Some(Arc::new(v)),
                Err(e) => {
                    tracing::warn!("cached view unreadable, waiting for a voter: {e}");
                    None
                }
            },
            None => None,
        };
        Ok(Self::new(view))
    }

    /// A cache holding `view` (tests and `load`).
    pub fn new(view: Option<Arc<View>>) -> ViewCache {
        let (tx, rx) = watch::channel(view);
        ViewCache {
            rx,
            tx: Arc::new(tx),
            confirmed: Arc::new(AtomicBool::new(false)),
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

    /// Persists `view` in `local.db`, then publishes it.
    pub fn store(&self, local: &crate::local::LocalHandle, view: View) -> Result<()> {
        let body = serde_json::to_string(&view)?;
        {
            let conn = local
                .conn
                .lock()
                .map_err(|_| Error::internal("local.db lock poisoned"))?;
            conn.execute(
                "INSERT INTO view (id, cursor, body, confirmed_at) VALUES (1, ?1, ?2, ?3)
                 ON CONFLICT (id) DO UPDATE SET cursor = ?1, body = ?2, confirmed_at = ?3",
                rusqlite::params![view.cursor as i64, body, now_ms()],
            )?;
        }
        self.tx.send_replace(Some(Arc::new(view)));
        Ok(())
    }

    fn confirm(&self) {
        self.confirmed.store(true, Ordering::SeqCst);
    }

    fn clear(&self, local: &crate::local::LocalHandle) {
        if let Ok(conn) = local.conn.lock() {
            let _ = conn.execute("DELETE FROM view", []);
        }
        self.tx.send_replace(None);
    }
}

/// Rule "Boot fencing": a removed machine removes all its `nca` containers and stops.
pub async fn fence(ctx: &super::MachineContext) {
    tracing::warn!("this machine was removed from the cluster: removing all nca containers");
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

/// Long-poll loop against the voters listed in `local.db` (any voter, rotating on error).
/// Persists each merged view, then publishes it. On `gone`: removes every `nca` container
/// and stops the daemon (rule "Boot fencing").
pub async fn sync(ctx: super::MachineContext, mut shutdown: watch::Receiver<bool>) {
    let mut next = 0usize;
    let mut failures = 0u32;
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
        let addr = voters[next % voters.len()];
        let cursor = ctx.view.current().map(|v| v.cursor).unwrap_or(0);
        // G07_NoConcurrentStatefulWriter: until the view has been confirmed once in this run,
        // every poll asks for confirmation; the voter answers it only after a read barrier.
        let path = if ctx.view.confirmed() {
            format!("/peer/v1/view?machine={}&cursor={}", ctx.me, cursor)
        } else {
            format!(
                "/peer/v1/view?machine={}&cursor={}&confirm=1",
                ctx.me, cursor
            )
        };
        let client = super::peer_client(&ctx, addr);
        let call = client.request::<ViewDelta>("GET", &path, None, &[]);
        let limit = ctx.cfg.view_poll_timeout + Duration::from_secs(15);
        let result = tokio::select! {
            r = tokio::time::timeout(limit, call) => r
                .unwrap_or_else(|_| Err(Error::unavailable("view poll timed out"))),
            _ = shutdown.changed() => return,
        };
        match result {
            Ok(delta) => {
                failures = 0;
                if delta.to < cursor {
                    // A lagging voter: its answer is older than what we hold.
                    next += 1;
                    continue;
                }
                // G07_NoConcurrentStatefulWriter: after ANY start of the daemon (host boot or
                // daemon restart), stateful instances start only once a voter has answered
                // in this run and the view we hold is that answer. `confirmed` lives in
                // memory only and starts false on every `ViewCache::load`, so the cached view
                // from `local.db` never starts a stateful instance by itself. Confirm only
                // after the voter's view is the one published, never before it is stored.
                if delta.full.is_none() && delta.to == cursor {
                    if ctx.view.current().is_some() {
                        ctx.view.confirm();
                    }
                    continue;
                }
                // Merging, serialising and the `local.db` write (a disk sync) run on the
                // blocking pool: a view of thousands of endpoints must not hold a runtime
                // worker that this daemon's Raft and SWIM tasks need.
                let cache = ctx.view.clone();
                let local = ctx.local.clone();
                let stored = crate::probe::blocking(move || -> Result<()> {
                    let t = std::time::Instant::now();
                    let mut view = match (delta.full.is_some(), cache.current()) {
                        (false, Some(v)) => (*v).clone(),
                        _ => match delta.full.clone() {
                            Some(full) => *full,
                            None => return Ok(()),
                        },
                    };
                    merge(&mut view, delta);
                    let voters: Vec<std::net::SocketAddr> = view
                        .extra
                        .get(super::VOTERS_KEY)
                        .and_then(|v| serde_json::from_value(v.clone()).ok())
                        .unwrap_or_default();
                    let r = cache.store(&local, view);
                    crate::probe::VIEW_STORE.since(t);
                    r?;
                    cache.confirm();
                    // Keep the voter list current on every machine (sync, status, relays).
                    if !voters.is_empty() {
                        if let Err(e) = crate::cluster::store_voters(&local, &voters) {
                            tracing::warn!("storing the voter list failed: {e}");
                        }
                    }
                    Ok(())
                })
                .await;
                match stored {
                    Ok(Ok(())) => {}
                    Ok(Err(e)) => tracing::warn!("persisting the view failed: {e}"),
                    Err(e) => tracing::warn!("persisting the view failed: {e}"),
                }
            }
            Err(e) if e.code == ErrorCode::Gone => {
                fence(&ctx).await;
                return;
            }
            Err(e) => {
                failures = failures.saturating_add(1);
                next += 1;
                tracing::debug!(voter = %addr, "view poll failed: {e}");
                let backoff = Duration::from_millis(250u64 << failures.min(5));
                tokio::select! {
                    _ = tokio::time::sleep(backoff) => {}
                    _ = shutdown.changed() => {}
                }
            }
        }
    }
}
