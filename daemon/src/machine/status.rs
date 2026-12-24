//! Owner: D. Plan: Architecture ("Observed state"), Protocol rules ("Status reports"),
//! Contracts (`POST /peer/v1/status`).
//!
//! Machine side: [`StatusSender`] queues instance reports (persisted in `local.db`
//! `pending_report`) and posts them to a voter until acknowledged, plus the jittered full
//! resync. Voter side: [`ingest`] turns a report into `RecordStatus` / `Release { confirmed }`
//! commands (a non-leader voter forwards through `RaftHandle::propose`) and hands usage to
//! the leader's metrics.
//!
//! Reports are kept per allocation, named by instance, generation and `allocated_at` (A16),
//! so two generations of one instance on this machine are reported independently. The
//! queue holds at most one report per allocation (the latest wins), so it is bounded by the
//! number of allocations on the machine.

use crate::types::*;
use crate::{Error, Result};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::Notify;

/// Reports per request.
const BATCH: usize = 500;
/// How long a pod start waits for the pod's next report before it is sent alone.
const START_PAIRING: Duration = Duration::from_millis(20);
const MAX_PENDING_RECEIPTS: usize = 16_384;
pub(crate) const WORKER_RECEIPTS_VIEW_KEY: &str = "worker_receipts_v1";
pub(crate) const WORKER_RECEIPT_LEADER_KEY: &str = "worker_receipt_leader";
pub(crate) const ROUTE_RECEIPTS_VIEW_KEY: &str = "route_receipts_v1";
pub(crate) const ROUTE_VERSIONS_KEY: &str = "route_receipt_versions";
pub(crate) const VOLUME_RECEIPTS_VIEW_KEY: &str = "volume_receipts_v1";
pub(crate) const VOLUME_VERSIONS_KEY: &str = "volume_receipt_versions";

pub(crate) fn volume_allocation_key(
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> String {
    format!("{instance}#{generation}#{allocated_at}")
}

pub(crate) fn observes_starts(view: &View) -> bool {
    view.extra
        .get(WORKER_RECEIPTS_VIEW_KEY)
        .and_then(serde_json::Value::as_bool)
        == Some(true)
}

/// A machine's status report and, while a stop gate waits on it, the view it loaded.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct MachineReport {
    #[serde(flatten)]
    pub status: StatusReport,
    /// The endpoint index (`View::endpoints_at`) of the newest view this machine's resolver
    /// and, on an ingress machine, proxy have loaded: neither sends a new connection to a pod
    /// withdrawn at or before it (decision 55).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub view_loaded: Option<LogIndex>,
    /// (1.2.6) The secret whose keys this machine has stored (`state::pairs`), until its view
    /// shows that the cluster knows.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pair_secret: Option<String>,
}

impl std::ops::Deref for MachineReport {
    type Target = StatusReport;
    fn deref(&self) -> &StatusReport {
        &self.status
    }
}

impl From<StatusReport> for MachineReport {
    fn from(status: StatusReport) -> MachineReport {
        MachineReport {
            status,
            view_loaded: None,
            pair_secret: None,
        }
    }
}

/// Keep timing separate from allocation identity, also used by gate and volume receipts.
#[derive(Clone, serde::Serialize, serde::Deserialize)]
pub(crate) struct TimedStart {
    #[serde(flatten)]
    allocation: PodStartReceipt,
    #[serde(default)]
    started_at: Option<Millis>,
}

/// Older peers consume the original report fields and acknowledge only status.
#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) struct WorkerStatus {
    #[serde(flatten)]
    pub report: MachineReport,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub starts: Vec<TimedStart>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub restarts: Vec<PodRestartReceipt>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub routes: Vec<RouteReadyReceipt>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub volumes: Vec<VolumeReceipt>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub deleted_disks: Vec<String>,
}

#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) struct WorkerAck {
    #[serde(flatten)]
    pub status: StatusAck,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub starts: Vec<TimedStart>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub restarts: Vec<PodRestartReceipt>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub routes: Vec<RouteReadyReceipt>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub volumes: Vec<VolumeReceipt>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub deleted_disks: Vec<String>,
}

/// Instance, generation, `allocated_at`.
type Key = (InstanceId, u64, LogIndex);

fn key(r: &InstanceReport) -> Key {
    (r.instance.clone(), r.generation, r.allocated_at)
}

/// The report of a job attempt that exited 0.
fn job_succeeded(r: &InstanceReport) -> bool {
    r.status == InstanceStatus::Stopped && !r.removed && super::joblogs::is_job(&r.instance)
}

/// `pending_report.instance` is the table's primary key, so a row is stored under the full
/// allocation key to keep two generations of one instance apart.
fn row_key(r: &InstanceReport) -> String {
    format!("{}#{}#{}", r.instance, r.generation, r.allocated_at)
}

/// A `pending_report` row: key, generation and body.
type ReportRow = (String, u64, String);

#[derive(Default)]
struct Pending {
    /// Not yet acknowledged by a voter.
    queue: BTreeMap<Key, InstanceReport>,
    /// The rows of `pending_report` as last written by [`StatusSender::persist`]; `None`
    /// before the first write and after a failed one.
    stored: Option<Vec<ReportRow>>,
    /// The last status reported per allocation, resent on the resync.
    latest: BTreeMap<Key, InstanceReport>,
    starts: BTreeMap<PodStartReceipt, Option<Millis>>,
    restarts: BTreeSet<PodRestartReceipt>,
    armed_restarts: BTreeMap<ContainerId, PodStartReceipt>,
    routes: BTreeSet<RouteReadyReceipt>,
    volumes: BTreeSet<VolumeReceipt>,
    deleted_disks: BTreeSet<String>,
    loaded_routes: BTreeMap<String, u64>,
    start_inventory_complete: bool,
    resync: bool,
    /// The newest stop gate index a loaded view carried, and the loaded view index a voter
    /// last acknowledged (decision 55).
    gate_at: LogIndex,
    gate_sent: LogIndex,
}

#[derive(Clone)]
pub struct StatusSender {
    inner: Arc<Mutex<Pending>>,
    notify: Arc<Notify>,
    restarting: Arc<Mutex<BTreeSet<ContainerId>>>,
    /// The endpoint index of the newest view this machine's resolver and proxy loaded.
    loaded: Arc<tokio::sync::watch::Sender<LogIndex>>,
}

pub(super) struct RestartLock {
    restarting: Arc<Mutex<BTreeSet<ContainerId>>>,
    container: ContainerId,
}

impl Drop for RestartLock {
    fn drop(&mut self) {
        if let Ok(mut ids) = self.restarting.lock() {
            ids.remove(&self.container);
        }
    }
}

impl StatusSender {
    /// The queue starts with the reports `local.db` still holds unacknowledged.
    pub fn new(local: crate::local::LocalHandle) -> StatusSender {
        let mut pending = Pending::default();
        if let Ok(conn) = local.conn.lock() {
            let rows: Vec<String> = conn
                .prepare("SELECT body FROM pending_report")
                .and_then(|mut s| {
                    s.query_map([], |r| r.get::<_, String>(0))
                        .and_then(|it| it.collect())
                })
                .unwrap_or_default();
            for body in rows {
                // A report from before `allocated_at` existed does not parse and is dropped:
                // it could not name its allocation (A16).
                if let Ok(r) = serde_json::from_str::<InstanceReport>(&body) {
                    pending.latest.insert(key(&r), r.clone());
                    pending.queue.insert(key(&r), r);
                }
            }
            let starts = conn
                .prepare(
                    "SELECT instance, generation, allocated_at, started_at FROM pending_pod_start",
                )
                .and_then(|mut s| {
                    s.query_map([], |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            r.get::<_, i64>(1)?,
                            r.get::<_, i64>(2)?,
                            r.get::<_, Option<i64>>(3)?,
                        ))
                    })
                    .and_then(|rows| rows.collect::<rusqlite::Result<Vec<_>>>())
                });
            match starts {
                Ok(starts) => pending.starts.extend(starts.into_iter().filter_map(
                    |(instance, generation, allocated_at, started_at)| {
                        Some((
                            PodStartReceipt {
                                instance: instance.parse().ok()?,
                                generation: u64::try_from(generation).ok()?,
                                allocated_at: u64::try_from(allocated_at).ok()?,
                            },
                            started_at,
                        ))
                    },
                )),
                Err(e) => tracing::error!("could not reload pending pod-start receipts: {e}"),
            }
            let routes = conn
                .prepare("SELECT app, route, version FROM pending_route_ready")
                .and_then(|mut s| {
                    s.query_map([], |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            r.get::<_, String>(1)?,
                            r.get::<_, i64>(2)?,
                        ))
                    })
                    .and_then(|rows| rows.collect::<rusqlite::Result<Vec<_>>>())
                });
            match routes {
                Ok(routes) => {
                    pending
                        .routes
                        .extend(routes.into_iter().filter_map(|(app, route, version)| {
                            Some(RouteReadyReceipt {
                                app,
                                route,
                                version: u64::try_from(version).ok()?,
                            })
                        }))
                }
                Err(e) => tracing::error!("could not reload pending route receipts: {e}"),
            }
            match super::volume_observer::pending(&conn) {
                Ok(volumes) => pending.volumes.extend(volumes),
                Err(e) => tracing::error!("could not reload pending volume receipts: {e}"),
            }
            match super::start_occurrences::armed(&conn) {
                Ok(armed) => pending.armed_restarts = armed,
                Err(e) => tracing::error!("could not reload armed pod restarts: {e}"),
            }
            match super::start_occurrences::pending(&conn) {
                Ok(restarts) => pending.restarts.extend(restarts),
                Err(e) => tracing::error!("could not reload pending pod restarts: {e}"),
            }
        }
        StatusSender {
            inner: Arc::new(Mutex::new(pending)),
            notify: Arc::new(Notify::new()),
            restarting: Arc::new(Mutex::new(BTreeSet::new())),
            loaded: Arc::new(tokio::sync::watch::channel(0).0),
        }
    }

    /// This machine's resolver and (on an ingress machine) proxy serve `view`'s endpoints: no
    /// new connection goes to a pod withdrawn at or before `view.endpoints_at`. Reported to
    /// the cluster while a stop gate waits on it (decision 55).
    pub(crate) fn view_loaded(&self, view: &View) {
        let at = view.endpoints_at;
        self.loaded.send_if_modified(|loaded| {
            let newer = at > *loaded;
            if newer {
                *loaded = at;
            }
            newer
        });
        let gate = super::view::stop_gate_at(view);
        let loaded = *self.loaded.borrow();
        if let Ok(mut p) = self.inner.lock() {
            p.gate_at = p.gate_at.max(gate);
            if p.gate_at > p.gate_sent && loaded > p.gate_sent {
                self.notify.notify_one();
            }
        }
        // (1.2.6) The first view with keys between the machines: every machine says at once that
        // it has them, so that the cluster records most of them together.
        if crate::state::pairs::PairView::of(view).is_some_and(|pairs| !pairs.held) {
            self.notify.notify_one();
        }
    }

    /// The endpoint index of the newest view this machine's resolver and proxy loaded.
    pub(crate) fn loaded_view(&self) -> LogIndex {
        *self.loaded.borrow()
    }

    /// Changes of [`StatusSender::loaded_view`].
    pub(crate) fn subscribe_loaded(&self) -> tokio::sync::watch::Receiver<LogIndex> {
        self.loaded.subscribe()
    }

    /// The loaded view to report, while a stop gate may wait on it.
    fn view_to_report(&self, p: &Pending) -> Option<LogIndex> {
        let loaded = *self.loaded.borrow();
        (p.gate_at > p.gate_sent && loaded > p.gate_sent).then_some(loaded)
    }

    /// Queues a report; the send loop delivers it.
    pub fn report(&self, report: InstanceReport) {
        let k = key(&report);
        if let Ok(mut p) = self.inner.lock() {
            // A probe that started before the stop view may finish after removal. Keep
            // the removal queued through retries and leadership changes.
            if !report.removed && p.latest.get(&k).is_some_and(|last| last.removed) {
                return;
            }
            if p.latest.get(&k) == Some(&report) && !p.queue.contains_key(&k) {
                return;
            }
            p.latest.insert(k.clone(), report.clone());
            p.queue.insert(k, report);
        }
        self.notify.notify_one();
    }

    /// The facts measured at this start are in `local.db`: the send loop compares them with
    /// the view now, not at its next resync. The wake is kept if the loop is not waiting yet.
    pub(crate) fn facts_measured(&self) {
        self.notify.notify_one();
    }

    pub(crate) fn has_start_room(&self) -> bool {
        self.inner
            .lock()
            .is_ok_and(|p| p.starts.len() < MAX_PENDING_RECEIPTS)
    }

    pub(crate) fn pod_started(&self, start: PodStartReceipt, started_at: Millis) -> bool {
        let Ok(mut pending) = self.inner.lock() else {
            return false;
        };
        if pending.starts.contains_key(&start) {
            return true;
        }
        if pending.starts.len() >= MAX_PENDING_RECEIPTS {
            return false;
        }
        pending.starts.insert(start, Some(started_at));
        self.notify.notify_one();
        true
    }

    pub(crate) fn inspected_starts(&self) {
        if let Ok(mut pending) = self.inner.lock() {
            if !pending.start_inventory_complete {
                pending.start_inventory_complete = true;
                self.notify.notify_one();
            }
        }
    }

    pub(super) fn lock_restart(&self, id: &ContainerId) -> Option<RestartLock> {
        self.restarting
            .lock()
            .ok()?
            .insert(id.clone())
            .then(|| RestartLock {
                restarting: self.restarting.clone(),
                container: id.clone(),
            })
    }

    /// The containers this daemon is stopping, to start them again or to remove them.
    pub(super) fn restarting(&self) -> BTreeSet<ContainerId> {
        self.restarting
            .lock()
            .map(|ids| ids.clone())
            .unwrap_or_default()
    }

    pub(super) fn arm_restart(&self, id: ContainerId, allocation: PodStartReceipt) {
        if let Ok(mut pending) = self.inner.lock() {
            pending.armed_restarts.insert(id, allocation);
        }
    }

    pub(super) fn armed_restarts(&self) -> Vec<ContainerId> {
        self.inner
            .lock()
            .map(|pending| pending.armed_restarts.keys().cloned().collect())
            .unwrap_or_default()
    }

    pub(super) fn is_restart_armed(&self, id: &ContainerId) -> bool {
        self.inner
            .lock()
            .is_ok_and(|pending| pending.armed_restarts.contains_key(id))
    }

    pub(super) fn settle_restart(&self, id: &ContainerId, receipt: Option<PodRestartReceipt>) {
        if let Ok(mut pending) = self.inner.lock() {
            if let Some(receipt) = receipt {
                pending.restarts.insert(receipt);
            }
            pending.armed_restarts.remove(id);
            self.notify.notify_one();
        }
    }

    pub(crate) fn volume_observations(&self, volumes: Vec<VolumeReceipt>) {
        if volumes.is_empty() {
            return;
        }
        if let Ok(mut pending) = self.inner.lock() {
            pending.volumes.extend(volumes);
            self.notify.notify_one();
        }
    }

    // On restart the deletion claim is still in the view. A missing directory
    // produces another receipt until its home has committed release.
    pub(super) fn deleted_disks(&self, ids: Vec<String>) {
        if !ids.is_empty()
            && let Ok(mut p) = self.inner.lock()
        {
            p.deleted_disks.extend(ids);
            self.notify.notify_one();
        }
    }

    pub(crate) fn routes_loaded(&self, view: &View, routes: &[ResolvedRoute]) {
        self.view_loaded(view);
        if view
            .extra
            .get(ROUTE_RECEIPTS_VIEW_KEY)
            .and_then(serde_json::Value::as_bool)
            != Some(true)
        {
            return;
        }
        let Some(versions) = view
            .extra
            .get(ROUTE_VERSIONS_KEY)
            .and_then(serde_json::Value::as_object)
        else {
            return;
        };
        let Ok(mut pending) = self.inner.lock() else {
            return;
        };
        pending
            .loaded_routes
            .retain(|route, _| versions.contains_key(route));
        let mut queued = false;
        for route in routes.iter().filter(|route| !route.upstreams.is_empty()) {
            if pending.routes.len() >= MAX_PENDING_RECEIPTS {
                break;
            }
            let key = format!("{}/{}", route.app, route.name);
            let Some(version) = versions.get(&key).and_then(serde_json::Value::as_u64) else {
                continue;
            };
            if pending.loaded_routes.insert(key, version) == Some(version) {
                continue;
            }
            queued |= pending.routes.insert(RouteReadyReceipt {
                app: route.app.clone(),
                route: route.name.clone(),
                version,
            });
        }
        if queued {
            self.notify.notify_one();
        }
    }

    /// The last status reported for an allocation.
    pub fn last(
        &self,
        instance: &InstanceId,
        generation: u64,
        allocated_at: LogIndex,
    ) -> Option<InstanceReport> {
        let k = (instance.clone(), generation, allocated_at);
        self.inner
            .lock()
            .ok()
            .and_then(|p| p.latest.get(&k).cloned())
    }

    /// The job attempts that exited 0 and whose report no voter has acknowledged yet.
    pub(super) fn succeeded_jobs(&self) -> BTreeSet<super::reconciler::AllocKey> {
        let Ok(p) = self.inner.lock() else {
            return BTreeSet::new();
        };
        let jobs = p.queue.values().filter(|r| job_succeeded(r));
        jobs.map(|r| super::reconciler::AllocKey {
            instance: r.instance.clone(),
            generation: r.generation,
            allocated_at: r.allocated_at,
        })
        .collect()
    }

    /// Forgets allocations that are neither listed in `keep` nor waiting for an ack.
    pub fn retain(&self, keep: &dyn Fn(&InstanceId, u64, LogIndex) -> bool) {
        if let Ok(mut p) = self.inner.lock() {
            let Pending { queue, latest, .. } = &mut *p;
            latest.retain(|k, _| keep(&k.0, k.1, k.2) || queue.contains_key(k));
        }
    }

    /// While pod starts are all there is to send, waits a little for what follows them: most
    /// pods are ready a few milliseconds after they start, and that report should neither be a
    /// second request nor wait for the first.
    async fn pair_starts(&self) {
        let until = tokio::time::Instant::now() + START_PAIRING;
        let only_starts = || {
            self.inner.lock().is_ok_and(|p| {
                !p.starts.is_empty()
                    && p.queue.is_empty()
                    && p.restarts.is_empty()
                    && p.routes.is_empty()
                    && p.volumes.is_empty()
                    && p.deleted_disks.is_empty()
                    && self.view_to_report(&p).is_none()
            })
        };
        while only_starts()
            && tokio::time::timeout_at(until, self.notify.notified())
                .await
                .is_ok()
        {}
    }

    /// Writes the queue to `local.db` and, in the same transaction, adds `starts` to the
    /// receipts it keeps or, once `acknowledged`, removes them. Only new receipts wait for the
    /// disk, and the success of a job: Docker can lose an exit in a power loss and then calls
    /// it a failure, which would run the job again ([`StatusSender::succeeded_jobs`]). The rest
    /// survives a restart of the daemon without it, and after a power loss it is not needed:
    /// every container is down by then and is reported anew, and what a voter had acknowledged
    /// is sent once more, as after an acknowledgement that got lost. Nothing is written when
    /// nothing changed.
    fn persist(
        &self,
        local: &crate::local::LocalHandle,
        starts: &[TimedStart],
        acknowledged: bool,
    ) -> Result<()> {
        let poisoned = || Error::internal("local state lock poisoned");
        let (rows, unchanged, succeeded) = {
            let p = self.inner.lock().map_err(|_| poisoned())?;
            let rows: Vec<ReportRow> = p
                .queue
                .values()
                .filter_map(|r| {
                    serde_json::to_string(r)
                        .ok()
                        .map(|b| (row_key(r), r.generation, b))
                })
                .collect();
            let unchanged = p.stored.as_ref() == Some(&rows);
            (rows, unchanged, p.queue.values().any(job_succeeded))
        };
        if unchanged && starts.is_empty() {
            return Ok(());
        }
        let written = (|| -> Result<()> {
            let mut conn = local.conn.lock().map_err(|_| poisoned())?;
            let write = |conn: &mut rusqlite::Connection| {
                let tx = conn.transaction()?;
                if !unchanged {
                    tx.execute("DELETE FROM pending_report", [])?;
                    for (i, g, b) in &rows {
                        tx.execute(
                            "INSERT INTO pending_report (instance, generation, body) VALUES (?1, ?2, ?3)",
                            rusqlite::params![i, *g as i64, b],
                        )?;
                    }
                }
                write_starts(&tx, starts, acknowledged)?;
                tx.commit()
            };
            if acknowledged || (starts.is_empty() && !succeeded) {
                crate::state::schema::unsynced(&mut conn, write)?;
            } else {
                write(&mut conn)?;
            }
            Ok(())
        })();
        if let Ok(mut p) = self.inner.lock() {
            p.stored = written.is_ok().then_some(rows);
        }
        written
    }

    fn persist_routes(
        &self,
        local: &crate::local::LocalHandle,
        routes: &[RouteReadyReceipt],
        acknowledged: bool,
    ) -> Result<()> {
        if routes.is_empty() {
            return Ok(());
        }
        let mut conn = local
            .conn
            .lock()
            .map_err(|_| Error::internal("local state lock poisoned"))?;
        let tx = conn.transaction()?;
        let sql = if acknowledged {
            "DELETE FROM pending_route_ready WHERE app = ?1 AND route = ?2 AND version = ?3"
        } else {
            "INSERT OR IGNORE INTO pending_route_ready (app, route, version) VALUES (?1, ?2, ?3)"
        };
        {
            let mut statement = tx.prepare_cached(sql)?;
            for route in routes {
                let version = i64::try_from(route.version)
                    .map_err(|_| Error::invalid("invalid route version"))?;
                statement.execute(rusqlite::params![route.app, route.route, version])?;
            }
        }
        tx.commit()?;
        Ok(())
    }
}

fn write_starts(
    tx: &rusqlite::Transaction<'_>,
    starts: &[TimedStart],
    acknowledged: bool,
) -> rusqlite::Result<()> {
    if starts.is_empty() {
        return Ok(());
    }
    let sql = if acknowledged {
        "DELETE FROM pending_pod_start WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3"
    } else {
        "INSERT OR IGNORE INTO pending_pod_start (instance, generation, allocated_at, started_at) VALUES (?1, ?2, ?3, ?4)"
    };
    let mut statement = tx.prepare_cached(sql)?;
    for TimedStart {
        allocation: start,
        started_at,
    } in starts
    {
        let number = |n: u64| {
            i64::try_from(n).map_err(|e| rusqlite::Error::ToSqlConversionFailure(Box::new(e)))
        };
        let generation = number(start.generation)?;
        let allocated = number(start.allocated_at)?;
        let instance = start.instance.to_string();
        if acknowledged {
            statement.execute(rusqlite::params![instance, generation, allocated])?;
        } else {
            statement.execute(rusqlite::params![
                instance, generation, allocated, started_at
            ])?;
        }
    }
    Ok(())
}

/// `resync_interval` +-10 %.
fn jittered(base: Duration) -> Duration {
    let ms = base.as_millis() as u64;
    let span = (ms / 5).max(1);
    let r = (uuid::Uuid::new_v4().as_u128() as u64) % span;
    Duration::from_millis(ms - ms / 10 + r)
}

/// Send loop: batches, posts to a voter, resends until acked, full resync every
/// `cfg.resync_interval` +-10 %.
pub async fn send_loop(ctx: super::MachineContext, shutdown: tokio::sync::watch::Receiver<bool>) {
    let resync = Notify::new();
    // Docker stats can block for seconds per container. Neither telemetry cadence may
    // hold the reliable lifecycle reports, or each other's samples.
    tokio::join!(
        send_reports(&ctx, shutdown.clone(), &resync),
        sample_usage(&ctx, shutdown.clone(), None),
        sample_usage(&ctx, shutdown, Some(&resync)),
    );
}

async fn send_reports(
    ctx: &super::MachineContext,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
    resync: &Notify,
) {
    let sender = ctx.status.clone();
    let mut next_voter = 0usize;
    let mut resync_at = tokio::time::Instant::now() + jittered(ctx.cfg.resync_interval);
    let mut views = ctx.view.subscribe();
    loop {
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        let has_pending = sender
            .inner
            .lock()
            .map(|p| {
                !p.queue.is_empty()
                    || !p.starts.is_empty()
                    || !p.restarts.is_empty()
                    || !p.routes.is_empty()
                    || !p.volumes.is_empty()
                    || !p.deleted_disks.is_empty()
                    || sender.view_to_report(&p).is_some()
            })
            .unwrap_or(false);
        // 1.1.0 (P6): facts measured at start that the cluster does not have yet.
        let has_pending =
            has_pending || pending_facts(ctx).is_some() || pending_pair_secret(ctx).is_some();
        let wait = if has_pending {
            ctx.cfg.status_retry
        } else {
            resync_at.saturating_duration_since(tokio::time::Instant::now())
        };
        tokio::select! {
            // The first change goes at once; the ones that arrive while its request is under
            // way go together in the next.
            _ = sender.notify.notified() => sender.pair_starts().await,
            // Facts are compared with a view: a start without one looks again at the first.
            _ = views.changed(), if ctx.view.current().is_none() => {}
            _ = tokio::time::sleep(wait) => {}
            _ = shutdown.changed() => return,
        }

        if tokio::time::Instant::now() >= resync_at {
            resync_at = tokio::time::Instant::now() + jittered(ctx.cfg.resync_interval);
            let listed: BTreeSet<Key> = ctx
                .view
                .current()
                .map(|v| {
                    v.allocations
                        .iter()
                        .map(|a| {
                            (
                                a.record.instance.clone(),
                                a.record.generation,
                                a.record.allocated_at,
                            )
                        })
                        .collect()
                })
                .unwrap_or_default();
            sender.retain(&|i, g, at| listed.contains(&(i.clone(), g, at)));
            if let Ok(mut p) = sender.inner.lock() {
                let all: Vec<InstanceReport> = p.latest.values().cloned().collect();
                for r in all {
                    p.queue.insert(key(&r), r);
                }
                p.resync = true;
            }
            resync.notify_one();
        }

        let view = ctx.view.current();
        let active = view.as_deref().is_some_and(observes_starts);
        let (batch, starts, restarts, routes, volumes, deleted_disks, resync, view_loaded) =
            match sender.inner.lock() {
                Ok(p) => {
                    let selected: BTreeSet<_> = p.starts.keys().take(BATCH).cloned().collect();
                    let restarts: Vec<_> = p.restarts.iter().take(BATCH).cloned().collect();
                    let held_restarts: BTreeSet<_> = p
                        .armed_restarts
                        .values()
                        .chain(
                            p.restarts
                                .iter()
                                .skip(BATCH)
                                .map(|restart| &restart.allocation),
                        )
                        .collect();
                    let volumes: Vec<_> = p.volumes.iter().take(BATCH).cloned().collect();
                    let unsent_volumes: BTreeSet<_> = p
                        .volumes
                        .iter()
                        .skip(BATCH)
                        .map(|v| &v.allocation)
                        .collect();
                    let batch: Vec<_> = p
                        .queue
                        .values()
                        .filter(|r| {
                            if active
                                && !p.start_inventory_complete
                                && r.status == InstanceStatus::Ready
                            {
                                return false;
                            }
                            if p.starts.is_empty()
                                && unsent_volumes.is_empty()
                                && held_restarts.is_empty()
                            {
                                return true;
                            }
                            let start = PodStartReceipt {
                                instance: r.instance.clone(),
                                generation: r.generation,
                                allocated_at: r.allocated_at,
                            };
                            !unsent_volumes.contains(&start)
                                && (!p.starts.contains_key(&start) || selected.contains(&start))
                                && (r.status != InstanceStatus::Ready
                                    || !held_restarts.contains(&start))
                        })
                        .take(BATCH)
                        .cloned()
                        .collect();
                    let routes = p.routes.iter().take(BATCH).cloned().collect::<Vec<_>>();
                    (
                        batch,
                        selected
                            .into_iter()
                            .map(|allocation| TimedStart {
                                started_at: p.starts[&allocation],
                                allocation,
                            })
                            .collect::<Vec<_>>(),
                        restarts,
                        routes,
                        volumes,
                        p.deleted_disks
                            .iter()
                            .take(BATCH)
                            .cloned()
                            .collect::<Vec<_>>(),
                        p.resync,
                        sender.view_to_report(&p),
                    )
                }
                Err(_) => return,
            };
        // Reports and start receipts are kept in `local.db` so that a restart sends them again.
        // One that cannot be stored (a full disk) is sent from memory all the same: no step
        // waits for it to be stored, holding it would hold every report of this machine, and
        // after a restart a start is recovered from its container (`recover_starts`). So the
        // disk and the request go at the same time; the answer is handled once both are done.
        // Only the success of a job is on disk first: Docker can lose that exit in a power loss,
        // and the machine must not then report the opposite of what a voter may have taken.
        let stored = {
            let (sender, local, starts) = (sender.clone(), ctx.local.clone(), starts.clone());
            async move {
                match crate::probe::blocking(move || sender.persist(&local, &starts, false)).await {
                    Ok(Ok(())) => {}
                    Ok(Err(e)) => tracing::warn!(
                        "persisting status reports and pod-start receipts failed: {e}"
                    ),
                    Err(e) => tracing::warn!("persisting status reports failed: {e}"),
                }
            }
        };
        let facts = pending_facts(ctx);
        let pair_secret = pending_pair_secret(ctx);
        let nothing = batch.is_empty()
            && starts.is_empty()
            && restarts.is_empty()
            && routes.is_empty()
            && volumes.is_empty()
            && deleted_disks.is_empty()
            && facts.is_none()
            && pair_secret.is_none()
            && view_loaded.is_none();
        // Route receipts likewise: after a restart the next proxy load reports the route.
        if let Err(e) = sender.persist_routes(&ctx.local, &routes, false) {
            tracing::warn!("persisting route receipts failed: {e}");
        }
        let volumes_stored = super::volume_observer::persist(&ctx.local, &volumes);
        if let Err(e) = &volumes_stored {
            tracing::warn!("persisting volume receipts failed: {e}");
        }
        let voters = super::voters(ctx);
        if nothing || volumes_stored.is_err() || voters.is_empty() {
            stored.await;
            continue;
        }
        let receipt_leader = if (!starts.is_empty()
            || !restarts.is_empty()
            || !routes.is_empty()
            || !volumes.is_empty()
            || !deleted_disks.is_empty())
            && next_voter == 0
        {
            view.as_ref()
                .and_then(|view| view.extra.get(WORKER_RECEIPT_LEADER_KEY))
                .and_then(serde_json::Value::as_str)
                .and_then(|addr| addr.parse().ok())
                .filter(|addr| voters.contains(addr))
        } else {
            None
        };
        let addr = receipt_leader.unwrap_or(voters[next_voter % voters.len()]);
        let body = WorkerStatus {
            report: MachineReport {
                status: StatusReport {
                    machine: ctx.me,
                    resync,
                    instances: batch.clone(),
                    machine_usage: None,
                    usage: Vec::new(),
                    facts,
                    scraped: Vec::new(),
                    route_activity: Vec::new(),
                    trials: Vec::new(),
                },
                view_loaded,
                pair_secret,
            },
            starts: starts.clone(),
            restarts: restarts.clone(),
            routes: routes.clone(),
            volumes: volumes.clone(),
            deleted_disks: deleted_disks.clone(),
        };
        let Ok(body) = serde_json::to_value(&body) else {
            stored.await;
            continue;
        };
        let client = super::peer_client(ctx, addr);
        let sent = tokio::time::Instant::now();
        let call = client.request::<WorkerAck>("POST", "/peer/v1/status", Some(&body), &[]);
        let call = tokio::time::timeout(ctx.cfg.propose_timeout + Duration::from_secs(5), call);
        let answer = if batch.iter().any(job_succeeded) {
            stored.await;
            call.await
        } else {
            tokio::join!(call, stored).0
        };
        match answer {
            Ok(Ok(ack)) => {
                tracing::debug!(
                    reports = batch.len(),
                    starts = starts.len(),
                    view_loaded,
                    took = ?sent.elapsed(),
                    "status acknowledged"
                );
                if !ack.starts.is_empty()
                    || !ack.restarts.is_empty()
                    || !ack.routes.is_empty()
                    || !ack.volumes.is_empty()
                    || !ack.deleted_disks.is_empty()
                {
                    next_voter = 0;
                }
                let acknowledged: Vec<_> = ack
                    .starts
                    .into_iter()
                    .filter(|start| {
                        starts
                            .binary_search_by(|s| s.allocation.cmp(&start.allocation))
                            .is_ok()
                    })
                    .collect();
                let acknowledged_restarts: Vec<_> = ack
                    .restarts
                    .into_iter()
                    .filter(|restart| restarts.binary_search(restart).is_ok())
                    .collect();
                let restart_ack =
                    super::start_occurrences::acknowledge(&ctx.local, &acknowledged_restarts);
                if let Err(e) = &restart_ack {
                    tracing::warn!("acknowledging pod restart receipts failed: {e}");
                }
                let acknowledged_routes: Vec<_> = ack
                    .routes
                    .into_iter()
                    .filter(|route| routes.binary_search(route).is_ok())
                    .collect();
                let route_ack = sender.persist_routes(&ctx.local, &acknowledged_routes, true);
                if let Err(e) = &route_ack {
                    tracing::warn!("acknowledging route receipts failed: {e}");
                }
                let acknowledged_volumes: Vec<_> = ack
                    .volumes
                    .into_iter()
                    .filter(|volume| volumes.binary_search(volume).is_ok())
                    .collect();
                let volume_ack =
                    super::volume_observer::acknowledge(&ctx.local, &acknowledged_volumes);
                if let Err(e) = &volume_ack {
                    tracing::warn!("acknowledging volume receipts failed: {e}");
                }
                if let Ok(mut p) = sender.inner.lock() {
                    if let Some(index) = view_loaded {
                        p.gate_sent = p.gate_sent.max(index);
                    }
                    if restart_ack.is_ok() {
                        for receipt in acknowledged_restarts {
                            p.restarts.remove(&receipt);
                        }
                    }
                    if route_ack.is_ok() {
                        for receipt in acknowledged_routes {
                            p.routes.remove(&receipt);
                        }
                    }
                    if volume_ack.is_ok() {
                        for receipt in acknowledged_volumes {
                            p.volumes.remove(&receipt);
                        }
                    }
                    for id in ack.deleted_disks {
                        if deleted_disks.binary_search(&id).is_ok() {
                            p.deleted_disks.remove(&id);
                        }
                    }
                    let acked: BTreeSet<(InstanceId, u64)> =
                        ack.status.committed.into_iter().collect();
                    // The ack names (instance, generation); `ingest` withholds a pair while
                    // any report for it in the request is unsettled, so every sent report
                    // with an acked pair is final.
                    for sent in batch
                        .iter()
                        .filter(|r| acked.contains(&(r.instance.clone(), r.generation)))
                    {
                        let k = key(sent);
                        // Only drop what was sent: a newer report queued meanwhile stays.
                        if p.queue.get(&k) == Some(sent) {
                            p.queue.remove(&k);
                        }
                        if sent.removed {
                            p.latest.remove(&k);
                        }
                    }
                    if p.queue.is_empty() {
                        p.resync = false;
                    }
                }
                match sender.persist(&ctx.local, &acknowledged, true) {
                    Ok(()) => {
                        if let Ok(mut p) = sender.inner.lock() {
                            for receipt in acknowledged {
                                p.starts.remove(&receipt.allocation);
                            }
                        }
                    }
                    Err(e) => {
                        tracing::warn!(
                            "acknowledging status reports and pod-start receipts failed: {e}"
                        );
                    }
                }
            }
            Ok(Err(e)) => {
                next_voter += 1;
                if e.code != crate::ErrorCode::Gone {
                    tracing::debug!(voter = %addr, "status report failed: {e}");
                }
            }
            Err(_) => {
                next_voter += 1;
                tracing::debug!(voter = %addr, "status report timed out");
            }
        }
    }
}

/// Best-effort telemetry. A slow full resync coalesces later requests, while the autoscaler
/// retains a separate sampler for its configured period.
async fn sample_usage(
    ctx: &super::MachineContext,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
    resync: Option<&Notify>,
) {
    // Leave room for runtime stats and delivery within an autoscale interval.
    let interval = ctx.cfg.autoscale_interval;
    let every = (interval - interval / 4).clamp(Duration::from_millis(100), ORDINARY_USAGE_EVERY);
    let mut timer = tokio::time::interval_at(tokio::time::Instant::now() + every, every);
    timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut next_voter = 0usize;
    // Every running instance is sampled at least every ORDINARY_USAGE_EVERY (COR-127); the
    // ticks in between sample only autoscaled pods.
    let all_every = (ORDINARY_USAGE_EVERY.as_millis() / every.as_millis().max(1)).max(1) as u64;
    let mut ticks = 0u64;
    loop {
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        tokio::select! {
            _ = async {
                if let Some(resync) = resync {
                    resync.notified().await;
                } else {
                    timer.tick().await;
                }
            } => {}
            _ = shutdown.changed() => return,
        }
        let all = ticks % all_every == 0;
        ticks = ticks.wrapping_add(1);
        tokio::select! {
            reported = send_usage(ctx, next_voter, resync.is_some(), all) => {
                if !reported {
                    next_voter = next_voter.wrapping_add(1);
                }
            }
            _ = shutdown.changed() => return,
        }
    }
}

/// How often every running instance's usage is sampled (COR-127: metrics no older than
/// 60 s); an autoscaled pod's instances are sampled every `autoscale_interval`.
const ORDINARY_USAGE_EVERY: Duration = Duration::from_secs(30);
/// Container stats calls in flight at once (each takes about a second in Docker).
const USAGE_STATS_CONCURRENCY: usize = 8;
/// Usage entries per report: a machine's report stays small however many instances it runs.
const USAGE_PER_REPORT: usize = 256;

/// Usage of the instances of autoscaled pods, and with `all` of every active instance
/// (COR-127).
async fn periodic_usage(ctx: &super::MachineContext, all: bool) -> Vec<(InstanceId, Usage)> {
    use futures_util::StreamExt;
    let Some(view) = ctx.view.current() else {
        return Vec::new();
    };
    let wanted: BTreeSet<InstanceId> = view
        .allocations
        .iter()
        .filter(|a| {
            (all || a.pod.autoscaling.is_some()) && a.record.state == AllocationState::Active
        })
        .map(|a| a.record.instance.clone())
        .collect();
    if wanted.is_empty() {
        return Vec::new();
    }
    let Ok(list) = ctx.runtime.list().await else {
        return Vec::new();
    };
    let targets: Vec<(InstanceId, ContainerId)> = list
        .into_iter()
        .filter(|c| c.state == ContainerState::Running)
        .filter_map(|c| {
            let instance = c.alloc().filter(|i| wanted.contains(i))?;
            Some((instance, c.id))
        })
        .collect();
    futures_util::stream::iter(targets)
        .map(|(instance, id)| async move {
            match tokio::time::timeout(Duration::from_secs(10), ctx.runtime.stats(&id)).await {
                Ok(Ok(u)) => Some((instance, u)),
                _ => None,
            }
        })
        .buffer_unordered(USAGE_STATS_CONCURRENCY)
        .filter_map(|x| async move { x })
        .collect()
        .await
}

async fn resync_usage(ctx: &super::MachineContext) -> Vec<(InstanceId, Usage)> {
    // A resync contributes usage once per reported instance, including during a surge.
    let usage: BTreeMap<_, _> = super::metrics(ctx)
        .await
        .unwrap_or_default()
        .into_iter()
        .collect();
    let reported: BTreeSet<InstanceId> = ctx
        .status
        .inner
        .lock()
        .map(|p| p.latest.values().map(|r| r.instance.clone()).collect())
        .unwrap_or_default();
    usage
        .into_iter()
        .filter(|(id, _)| reported.contains(id))
        .collect()
}

async fn send_usage(ctx: &super::MachineContext, next_voter: usize, full: bool, all: bool) -> bool {
    let usage = if full {
        resync_usage(ctx).await
    } else {
        periodic_usage(ctx, all).await
    };
    let voters = super::voters(ctx);
    if !full {
        // 1.1.0 (P9): `/metrics` of pods with `source: "app"` rules, at its own pace and in
        // its own task, so a slow pod never delays the usage samples.
        let (ctx, voters) = (ctx.clone(), voters.clone());
        tokio::spawn(async move { super::scrape::send(&ctx, &voters).await });
    }
    if usage.is_empty() || voters.is_empty() {
        return true;
    }
    let addr = voters[next_voter % voters.len()];
    let client = super::peer_client(ctx, addr);
    for chunk in usage.chunks(USAGE_PER_REPORT) {
        let body = StatusReport {
            machine: ctx.me,
            resync: false,
            instances: Vec::new(),
            machine_usage: None,
            usage: chunk.to_vec(),
            facts: None,
            scraped: Vec::new(),
            route_activity: Vec::new(),
            trials: Vec::new(),
        };
        let Ok(body) = serde_json::to_value(&body) else {
            return true;
        };
        let call = client.request::<StatusAck>("POST", "/peer/v1/status", Some(&body), &[]);
        match tokio::time::timeout(ctx.cfg.propose_timeout, call).await {
            Ok(Ok(_)) => {}
            Ok(Err(e)) => {
                tracing::debug!(voter = %addr, "usage report failed: {e}");
                return false;
            }
            Err(_) => return false,
        }
    }
    true
}

/// 1.1.0 (P6): the facts and reservation measured at this start (`local.db` key
/// `facts`, written by `lib.rs`) when they differ from what the cluster records for this
/// machine. Sent with the next status report until the view shows them committed.
fn pending_facts(ctx: &super::MachineContext) -> Option<FactsReport> {
    let raw = ctx.local.get(crate::cluster::keys::FACTS).ok().flatten()?;
    let report: FactsReport = serde_json::from_slice(&raw).ok()?;
    let view = ctx.view.current()?;
    let info = &view.record.info;
    (info.facts != report.facts || info.reserve != report.reserve).then_some(report)
}

/// (1.2.6) The secret of the keys in this machine's view, once they are in `local.db`: a restart
/// without a controller must not lose a key the other machine uses.
fn pending_pair_secret(ctx: &super::MachineContext) -> Option<String> {
    let pairs = crate::state::pairs::PairView::of(&*ctx.view.current()?)?;
    (!pairs.held && !ctx.view.unstored()).then_some(pairs.id)
}

/// Statuses that `apply` may commit (`scheduled`, `ready`, `failed`); the rest are
/// machine-local and acknowledged without a proposal.
fn committable(status: InstanceStatus) -> bool {
    matches!(
        status,
        InstanceStatus::Scheduled
            | InstanceStatus::PullingImage
            | InstanceStatus::Starting
            | InstanceStatus::Ready
            | InstanceStatus::Running
            | InstanceStatus::Failed
    )
}

/// A job attempt's state from its container's status: running, exited 0 (`Stopped`, see
/// the machine reconciler) or exited non-zero (`Failed`). `None`: nothing to record.
fn job_attempt_state(status: InstanceStatus) -> Option<JobRunState> {
    match status {
        InstanceStatus::Running | InstanceStatus::Ready => Some(JobRunState::Running),
        InstanceStatus::Stopped => Some(JobRunState::Succeeded),
        InstanceStatus::Failed => Some(JobRunState::Failed),
        _ => None,
    }
}

/// Voter side of `POST /peer/v1/status`. `apply` ignores a report whose allocation
/// (instance, generation, machine, `allocated_at`) is not the current row, and repeats.
/// The caller (the peer API) has checked that `report.machine` is the machine on the
/// client certificate.
///
/// `starts` (only when [`shares_entry`]) go into the same log entry just before the
/// statuses, so that a new pod's start and status take one commit instead of two. They need
/// the leader, as in [`ingest_starts`]: any failure fails the whole report.
pub(crate) async fn ingest(
    raft: &crate::raft::RaftHandle,
    metrics: &std::sync::Mutex<crate::scaling::Metrics>,
    starts: &[TimedStart],
    report: impl Into<MachineReport>,
) -> Result<StatusAck> {
    let MachineReport {
        status: report,
        view_loaded,
        pair_secret,
    } = report.into();
    if let Some(id) = pair_secret {
        raft.pair_holders().add(raft, report.machine, id);
    }
    // Decision 55: first, so a stop gate waiting on this machine passes without delay. The
    // machine sends it again (with the whole report) until a request is acknowledged.
    if let Some(index) = view_loaded {
        let command = Command::RecordViewLoaded {
            machine: report.machine,
            index,
        };
        match raft.propose_no_read(command, None).await {
            Ok(Ok(_)) => {}
            // A rejected index (newer than this voter's log) is final: the next view resends.
            Ok(Err(e)) => tracing::debug!("loaded view not recorded: {e}"),
            Err(e) => return Err(e),
        }
    }
    let mut settled: Vec<(InstanceId, u64)> = Vec::new();
    let mut unsettled: BTreeSet<(InstanceId, u64)> = BTreeSet::new();
    let mut stopped: Option<crate::Error> = None;
    // The commands this report needs, in report order, each with the pair it settles.
    let mut pending: Vec<((InstanceId, u64), Command)> = Vec::new();
    // Every voter serves the reported usage; the leader also uses it for autoscaling.
    let mut usage: Vec<(InstanceId, Usage)> = report.usage;
    usage.extend(
        report
            .instances
            .iter()
            .filter_map(|r| r.usage.map(|u| (r.instance.clone(), u))),
    );
    if !usage.is_empty() {
        let machine = report.machine;
        if let Ok(mut m) = metrics.lock() {
            for (i, u) in &usage {
                m.record_usage(i.clone(), *u, Some(machine));
            }
        }
        let raft = raft.clone();
        tokio::spawn(async move {
            raft.share_usage(machine, &usage).await;
        });
    }
    // 1.1.0 (P9): scraped custom metrics; the machine sends them to every voter itself.
    let scraped = report.scraped;
    if !scraped.is_empty()
        && let Ok(mut m) = metrics.lock()
    {
        m.record_scraped(report.machine, scraped);
    }
    // 1.2.2: an ingress machine's route activity; it sends it to every voter itself.
    if !report.route_activity.is_empty()
        && let Ok(mut m) = metrics.lock()
    {
        m.record_route_activity(report.machine, &report.route_activity, now_ms());
    }
    // 1.2.6: what its ingress counted in the trials of new versions; the same.
    if !report.trials.is_empty()
        && let Ok(mut m) = metrics.lock()
    {
        m.record_trials(report.machine, report.trials, now_ms());
    }
    // 1.1.0 (P6): facts measured at the machine's start; `apply` ignores unchanged ones. The
    // machine resends them until its view shows them, so a failure here only waits.
    if let Some(f) = report.facts {
        let command = Command::UpdateMachineFacts {
            machine: report.machine,
            facts: f.facts,
            reserve: f.reserve,
        };
        if let Err(e) = raft.propose_no_read(command, None).await {
            tracing::debug!("machine facts not recorded yet: {e}");
        }
    }
    for r in report.instances {
        let pair = (r.instance.clone(), r.generation);
        // The machine did not start an image of another platform than its own: the image's
        // platform is recorded first, so the commands below already see it. While a daemon that
        // cannot read that command may be in the cluster, the rest of the report goes without it.
        if let Some(platform) = r
            .message
            .as_deref()
            .and_then(super::facts::PlatformMismatch::parse)
            && matches!(
                raft.older_daemon(crate::state::LABEL_AND_PLATFORM_SINCE),
                Ok(None)
            )
        {
            pending.push((
                pair.clone(),
                Command::RecordImagePlatform {
                    instance: r.instance.clone(),
                    generation: r.generation,
                    machine: report.machine,
                    allocated_at: r.allocated_at,
                    platform,
                },
            ));
        }
        // A job attempt runs as instance `app/<job>.<run>/<attempt>`: its container's outcome
        // is the attempt's state (`RecordJobAttempt`; `apply` keeps attempts monotone and
        // deletes the allocation on a terminal state). Integrator: nothing else recorded it.
        let job_attempt = if r.removed {
            None
        } else {
            job_attempt_state(r.status).and_then(|state| {
                let (job, run) = r.instance.pod.split_once('.')?;
                let attempt = r.instance.ordinal;
                Some(Command::RecordJobAttempt {
                    app: r.instance.app.clone(),
                    job: job.to_string(),
                    run: JobRunId(run.to_string()),
                    attempt,
                    state,
                    machine: Some(report.machine),
                    cron: None,
                })
            })
        };
        let command = if let Some(cmd) = job_attempt {
            // The attempt's pod status (`running`, `Pod.status` of a handler-run pod) and how
            // its container ended (its exit code, an OOM kill) go on the pod's detail just
            // before the attempt's state; the attempt's end reads it for the run's
            // `exit_code` and `message` (the allocation and its detail go with that end).
            pending.push((
                pair.clone(),
                Command::RecordPodDetail {
                    instance: r.instance.clone(),
                    generation: r.generation,
                    machine: report.machine,
                    allocated_at: r.allocated_at,
                    status: r.status,
                    message: r.message.clone(),
                },
            ));
            cmd
        } else if r.instance.pod.contains('.') && !r.removed && !committable(r.status) {
            settled.push(pair);
            continue;
        } else if let Some(failure) = (r.status == InstanceStatus::Stopping && !r.removed)
            .then_some(r.message.as_deref())
            .flatten()
            .and_then(super::volumes::UnmountFailure::parse)
        {
            // The pod is gone but its disk is still mounted on the machine: the reason goes
            // on the volume's status (`volumes_v2::request`, `unmount_failed`).
            Command::VolumeRequest {
                volume_id: failure.volume_id,
                op: VolumeOp::Detach,
                payload: serde_json::json!({
                    "machine": report.machine,
                    "unmount_failed": failure.reason,
                }),
            }
        } else if r.removed {
            Command::Release {
                instance: r.instance.clone(),
                generation: r.generation,
                confirmed: true,
                allocated_at: Some(r.allocated_at),
            }
        } else if committable(r.status) {
            // (1.1.0, P3) A pod's status name and reason (`state/rollout.rs`), applied just
            // before its `RecordStatus` so a `pod.failed` event carries the reason. A run's
            // attempt (`pulling`, `starting`) gets one too: `Pod.status` of a handler-run pod.
            pending.push((
                pair.clone(),
                Command::RecordPodDetail {
                    instance: r.instance.clone(),
                    generation: r.generation,
                    machine: report.machine,
                    allocated_at: r.allocated_at,
                    status: r.status,
                    message: r.message.clone(),
                },
            ));
            Command::RecordStatus {
                instance: r.instance.clone(),
                generation: r.generation,
                machine: report.machine,
                allocated_at: r.allocated_at,
                status: r.status,
            }
        } else {
            settled.push(pair);
            continue;
        };
        pending.push((pair, command));
    }
    if !starts.is_empty() {
        starts_accepted(raft, starts)?;
        let (pairs, statuses): (Vec<_>, Vec<_>) = std::mem::take(&mut pending).into_iter().unzip();
        let commands = starts
            .iter()
            .map(|start| record_start(report.machine, start))
            .chain(statuses)
            .collect();
        let results = propose_receipts(raft, commands).await?;
        // A status is final whether applied or rejected (stale or repeated), as below.
        for result in results.into_iter().take(starts.len()) {
            receipt_done(result)?;
        }
        settled.extend(pairs);
    }
    // One log entry per `MAX_BATCH` reports (each command still checked on its own by
    // `apply`, in report order), proposed one after the other: a report of hundreds of
    // instances is a few entries, not hundreds of transactions on every voter.
    let mut pending = pending.into_iter().peekable();
    while pending.peek().is_some() {
        let chunk: Vec<((InstanceId, u64), Command)> = pending.by_ref().take(MAX_BATCH).collect();
        if stopped.is_some() {
            unsettled.extend(chunk.into_iter().map(|(pair, _)| pair));
            continue;
        }
        let (pairs, mut commands): (Vec<_>, Vec<_>) = chunk.into_iter().unzip();
        let command = if commands.len() == 1 {
            match commands.pop() {
                Some(c) => c,
                None => continue,
            }
        } else {
            Command::Batch { commands }
        };
        // Nothing reads a report back through this voter: no read-your-writes wait.
        match raft.propose_no_read(command, None).await {
            // Committed, or rejected by apply (stale or repeated): either way final.
            Ok(_) => settled.extend(pairs),
            Err(e) => {
                unsettled.extend(pairs);
                stopped = Some(e);
            }
        }
    }
    if settled.is_empty() {
        if let Some(e) = stopped {
            return Err(e);
        }
    } else if let Some(e) = &stopped {
        // The machine resends what is not acknowledged.
        tracing::debug!("status ingest stopped early: {e}");
    }
    // An ack names (instance, generation) only: withhold a pair while any report for it is
    // unsettled, so the machine never drops an unsettled report of another allocation.
    let mut ack = StatusAck::default();
    for pair in settled {
        if !unsettled.contains(&pair) && !ack.committed.contains(&pair) {
            ack.committed.push(pair);
        }
    }
    Ok(ack)
}

/// The authenticated status endpoint may submit facts to the current leader directly.
/// A follower cannot attest the original certificate to another voter through a generic
/// forwarded proposal. Callers rotate their normal voter targets after this response.
pub(crate) async fn ingest_starts(
    raft: &crate::raft::RaftHandle,
    machine: MachineId,
    starts: &[TimedStart],
) -> Result<Vec<TimedStart>> {
    if starts.is_empty() {
        return Ok(Vec::new());
    }
    starts_accepted(raft, starts)?;
    submit_receipts(raft, starts, |start| record_start(machine, start)).await
}

/// Whether the request's start receipts can go in one log entry with its statuses
/// ([`ingest`]): it carries nothing that is recorded between the two, and all of it fits (a
/// status is at most two commands).
pub(crate) fn shares_entry(request: &WorkerStatus) -> bool {
    request.restarts.is_empty()
        && request.routes.is_empty()
        && request.volumes.is_empty()
        && request.deleted_disks.is_empty()
        && request.starts.len() + 2 * request.report.instances.len() <= MAX_BATCH
}

fn starts_accepted(raft: &crate::raft::RaftHandle, starts: &[TimedStart]) -> Result<()> {
    if starts.len() > BATCH {
        return Err(Error::invalid("too many worker receipts in one report"));
    }
    if !raft.worker_receipts_active() {
        return Err(Error::unavailable("worker receipts are inactive here"));
    }
    Ok(())
}

fn record_start(machine: MachineId, start: &TimedStart) -> Command {
    Command::RecordPodStart {
        machine,
        start: start.allocation.clone(),
        started_at: start.started_at,
    }
}

pub(crate) async fn ingest_restarts(
    raft: &crate::raft::RaftHandle,
    machine: MachineId,
    restarts: &[PodRestartReceipt],
) -> Result<Vec<PodRestartReceipt>> {
    if restarts.len() > BATCH {
        return Err(Error::invalid(
            "too many pod restart receipts in one report",
        ));
    }
    if restarts.is_empty() {
        return Ok(Vec::new());
    }
    if !raft.pod_restarts_active() {
        return Err(Error::unavailable("pod restart receipts are inactive here"));
    }
    submit_receipts(raft, restarts, |restart| Command::RecordPodRestart {
        machine,
        restart: restart.clone(),
    })
    .await
}

pub(crate) async fn ingest_routes(
    raft: &crate::raft::RaftHandle,
    machine: MachineId,
    routes: &[RouteReadyReceipt],
) -> Result<Vec<RouteReadyReceipt>> {
    if routes.len() > BATCH {
        return Err(Error::invalid("too many route receipts in one report"));
    }
    if routes.is_empty() {
        return Ok(Vec::new());
    }
    if !raft.route_receipts_active() {
        return Err(Error::unavailable("route receipts are inactive here"));
    }
    submit_receipts(raft, routes, |route| Command::RecordRouteReady {
        machine,
        route: route.clone(),
    })
    .await
}

pub(crate) async fn ingest_volumes(
    raft: &crate::raft::RaftHandle,
    machine: MachineId,
    volumes: &[VolumeReceipt],
) -> Result<Vec<VolumeReceipt>> {
    if volumes.len() > BATCH {
        return Err(Error::invalid("too many volume receipts in one report"));
    }
    if volumes.is_empty() {
        return Ok(Vec::new());
    }
    if !raft.volume_receipts_active() {
        return Err(Error::unavailable("volume receipts are inactive here"));
    }
    submit_receipts(raft, volumes, |receipt| Command::RecordVolumeReceipt {
        machine,
        receipt: receipt.clone(),
    })
    .await
}

pub(crate) async fn ingest_deleted_disks(
    raft: &crate::raft::RaftHandle,
    machine: MachineId,
    ids: &[String],
) -> Result<Vec<String>> {
    if ids.is_empty() {
        return Ok(Vec::new());
    }
    if ids.len() > BATCH || ids.iter().any(|id| id.len() != 18 || !id.starts_with("v-")) {
        return Err(Error::invalid("invalid local disk receipts"));
    }
    submit_receipts(raft, ids, |id| Command::LocalDiskDeleted {
        machine,
        volume_id: id.clone(),
    })
    .await
}

async fn submit_receipts<T: Clone>(
    raft: &crate::raft::RaftHandle,
    receipts: &[T],
    command: impl Fn(&T) -> Command,
) -> Result<Vec<T>> {
    let mut accepted = Vec::new();
    for batch in receipts.chunks(MAX_BATCH) {
        let results = propose_receipts(raft, batch.iter().map(&command).collect()).await?;
        for (receipt, result) in batch.iter().zip(results) {
            receipt_done(result)?;
            accepted.push(receipt.clone());
        }
    }
    Ok(accepted)
}

/// One log entry of worker receipts, proposed only by this node as the leader: the result of
/// each command.
async fn propose_receipts(
    raft: &crate::raft::RaftHandle,
    commands: Vec<Command>,
) -> Result<Vec<Response>> {
    let leader = raft
        .leader()
        .filter(|info| info.is_self)
        .ok_or_else(|| Error::unavailable("worker receipts require the leader"))?;
    let sent = commands.len();
    let entry = Entry {
        at: now_ms(),
        idempotency: None,
        command: Command::Batch { commands },
    };
    let result = raft.propose_as_leader(leader.term, entry).await??;
    let Outcome::Batch { results } = result else {
        return Err(Error::internal("unexpected worker receipt outcome"));
    };
    if results.len() != sent {
        return Err(Error::internal("incomplete worker receipt outcome"));
    }
    Ok(results)
}

fn receipt_done(result: Response) -> Result<()> {
    match result? {
        Outcome::Done | Outcome::Ignored => Ok(()),
        _ => Err(Error::internal("unexpected worker receipt result")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Facts stored before the send loop waits still wake it: a start does not leave them to
    /// the resync.
    #[tokio::test]
    async fn facts_measured_before_the_loop_waits_still_wake_it() {
        let dir = tempfile::tempdir().unwrap();
        let local = crate::local::LocalHandle::open(&dir.path().join("local.db")).unwrap();
        let sender = StatusSender::new(local);
        sender.facts_measured();
        tokio::time::timeout(Duration::from_millis(100), sender.notify.notified())
            .await
            .expect("the send loop is woken");
    }
}
