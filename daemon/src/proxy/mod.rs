//! The daemon manages native ingress processes and systemd sockets on ingress machines.

mod ours;
mod ports;
pub(crate) mod units;

use crate::ingress::protocol::{Activity, Port};
use crate::machine::MachineContext;
use crate::types::*;
use crate::{Error, Proxy, Result};
use async_trait::async_trait;
use std::collections::{BTreeMap, BTreeSet};
use std::net::{IpAddr, SocketAddr};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

/// (1.2.1) A stored certificate selected by a loaded route, with its opened key. `Debug`
/// leaves the key out.
#[derive(Clone, PartialEq, Eq)]
pub struct LoadedCertificate {
    pub id: String,
    /// PEM, leaf first, then intermediates.
    pub chain_pem: String,
    /// Unencrypted PKCS#8 PEM.
    pub key_pem: String,
}

impl std::fmt::Debug for LoadedCertificate {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LoadedCertificate")
            .field("id", &self.id)
            .finish_non_exhaustive()
    }
}

/// Whether a machine runs the ingress proxy: label `ingress=true` (set by `nca setup` and
/// `nca join --ingress`).
pub fn is_ingress(record: &MachineRecord) -> bool {
    record.info.ingress || record.info.labels.get("ingress").map(String::as_str) == Some("true")
}

/// The pods of a route the ingress is given: those outside `unreachable`, or all of them when
/// none would be left.
fn reachable(pods: &[SocketAddr], unreachable: &BTreeSet<Ipv4Net>) -> Vec<SocketAddr> {
    let kept = outside(pods, unreachable);
    if kept.is_empty() { pods.to_vec() } else { kept }
}

/// The pods that are not in `unreachable`.
fn outside(pods: &[SocketAddr], unreachable: &BTreeSet<Ipv4Net>) -> Vec<SocketAddr> {
    let left_out = |pod: &&SocketAddr| match pod.ip() {
        IpAddr::V4(ip) => unreachable.iter().any(|block| block.contains(&ip)),
        IpAddr::V6(_) => false,
    };
    pods.iter().filter(|p| !left_out(p)).copied().collect()
}

// ───────────────────────────── what the cluster says ─────────────────────────────

pub(crate) const VIEW_KEY: &str = "ingress";
pub(crate) const REPORT_PATH: &str = "/peer/v1/ingress";

#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Report {
    pub reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub probe: Option<(LogIndex, bool)>,
}

/// What the ingress answers a certificate authority with.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct Checks {
    pub fingerprint: Option<String>,
    /// The sandbox namespace and the ID of its certificate, if available.
    pub wildcard: Option<(String, Option<String>)>,
    /// The domains the cluster asks certificates for, each with the token of a check on port 443.
    pub domains: BTreeMap<String, Option<String>>,
}

impl Checks {
    fn of(view: &View) -> Checks {
        let automatic = crate::machine::certificates::automatic_of(view);
        Checks {
            wildcard: automatic.wildcard.as_ref().map(|w| {
                let id = w
                    .uploaded
                    .clone()
                    .or_else(|| crate::machine::certificates::automatic_id(&automatic, &w.name));
                (w.name.clone(), id)
            }),
            fingerprint: Some(automatic.fingerprint).filter(|f| !f.is_empty()),
            // The authority never asks for one that the cluster signs itself.
            domains: automatic
                .domains
                .into_iter()
                .filter(|(_, domain)| !domain.internal)
                .map(|(name, domain)| (name, domain.token))
                .collect(),
        }
    }
}

// ───────────────────────────── the ingress of this machine ─────────────────────────────

/// The local ingress and its systemd sockets.
pub struct Edge {
    cfg: Arc<crate::NodeConfig>,
    ours: ours::Ours,
    view: Mutex<Option<crate::machine::view::ViewCache>>,
    checks: Mutex<Checks>,
    /// Serializes startup, shutdown and version changes. The processes keep serving
    /// independently of the daemon while these operations run.
    turn: tokio::sync::Mutex<()>,
    loaded: AtomicBool,
    closed: Mutex<units::Closed>,
}

#[derive(Default)]
struct Health {
    unanswered: u64,
    cpu_time: Option<u64>,
    region: Option<String>,
    probe: Option<(LogIndex, bool)>,
    failed_checks: u32,
}

impl Health {
    /// Probe independently of route loads. Give a busy process more time to answer.
    async fn check(&mut self, ingress: &ours::Ours, looks: u64) {
        if self.unanswered == 0 && !looks.is_multiple_of(5) {
            return;
        }
        let Some(serving) = ingress.serving() else {
            self.unanswered = 0;
            return;
        };
        if ingress.answers().await {
            self.unanswered = 0;
            return;
        }
        let time = serving.cpu_time();
        if self.unanswered == 0 {
            self.cpu_time = time;
        }
        self.unanswered += 1;
        // Ten hundredths of CPU time since the first failed probe.
        let busy = self
            .cpu_time
            .zip(time)
            .is_none_or(|(first, now)| now.saturating_sub(first) >= 10);
        if self.unanswered >= if busy { 10 } else { 3 } {
            self.unanswered = 0;
            tracing::error!("the ingress does not answer, restarting it");
            let _ = tokio::task::spawn_blocking(units::kill_newest).await;
        }
    }
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

/// How often the machine looks after its ingress.
const LOOK: Duration = Duration::from_secs(1);
/// For the first load of a daemon that just started. The process has its last table on disk.
const FIRST_LOAD: Duration = Duration::from_secs(10);
/// How often a port that another program has is tried again.
const PORT_RETRY: Duration = Duration::from_secs(15);

impl Edge {
    pub fn new(cfg: Arc<crate::NodeConfig>) -> Edge {
        Edge {
            cfg,
            ours: ours::Ours::default(),
            view: Mutex::default(),
            checks: Mutex::default(),
            turn: tokio::sync::Mutex::new(()),
            loaded: AtomicBool::new(false),
            closed: Mutex::default(),
        }
    }

    fn enabled(&self) -> Option<bool> {
        lock(&self.view)
            .as_ref()?
            .current()
            .map(|view| is_ingress(&view.record))
    }

    /// The caller holds the lock for changes to units and sockets.
    async fn start(&self) -> Result<()> {
        let closed = tokio::task::spawn_blocking(|| -> Result<units::Closed> {
            units::write()?;
            Ok(units::open())
        })
        .await
        .map_err(Error::internal)??;
        let all = closed.len() == units::PORTS.len();
        *lock(&self.closed) = closed;
        if all {
            return Err(Error::unavailable(self.trouble().unwrap_or_default()));
        }
        self.ours.restart().await?;
        self.ours.await_serving().await?;
        tokio::task::spawn_blocking(units::enable)
            .await
            .map_err(Error::internal)?
    }

    /// Opens a port that another program had, once it is free. The process knows which ports it
    /// has; this daemon may have started after it.
    async fn retry_ports(&self) {
        let _turn = self.turn.lock().await;
        let Some(serving) = self.ours.serving() else {
            return;
        };
        let lacks: Vec<u16> = units::PORTS
            .into_iter()
            .filter(|port| {
                let port = if *port == 80 { Port::Http } else { Port::Https };
                !serving.hello().ports.contains(&port)
            })
            .collect();
        if lacks.is_empty() {
            lock(&self.closed).clear();
            return;
        }
        let opened = tokio::task::spawn_blocking(units::open).await;
        let Ok(closed) = opened else { return };
        if lacks.iter().any(|port| !closed.contains_key(port)) {
            match self.ours.restart().await {
                Ok(()) => tracing::info!("a port of the ingress is open again"),
                Err(e) => tracing::warn!(error = %e, "the ingress did not get its port"),
            }
        }
        *lock(&self.closed) = closed;
    }

    fn trouble(&self) -> Option<String> {
        let closed = lock(&self.closed);
        (!closed.is_empty()).then(|| closed.values().cloned().collect::<Vec<_>>().join("; "))
    }

    pub(crate) async fn proxy_ready(&self) -> bool {
        self.loaded.load(Ordering::Acquire) && self.trouble().is_none() && self.ours.answers().await
    }

    async fn paths_ready(&self, health: &mut Health) -> bool {
        if !self.proxy_ready().await {
            return false;
        }
        if health.region.is_none() {
            health.region =
                crate::machine::facts::aws_region(self.cfg.metadata_url.as_deref()).await;
        }
        let Some(region) = &health.region else {
            return false;
        };
        crate::ecr::egress(region).await.unwrap_or(false)
    }

    async fn look(
        &self,
        ctx: &MachineContext,
        looks: u64,
        health: &mut Health,
        active: &mut bool,
    ) -> Result<()> {
        let Some(view) = ctx.view.current() else {
            return Ok(());
        };
        if !is_ingress(&view.record) {
            if *active {
                let _turn = self.turn.lock().await;
                if self.enabled() == Some(false) {
                    units::close().await;
                    self.ours.forget().await;
                    self.loaded.store(false, Ordering::Release);
                    lock(&self.closed).clear();
                    *active = false;
                    *health = Health::default();
                }
            }
            return Ok(());
        }
        *active = true;
        health.check(&self.ours, looks).await;
        self.ours.refresh().await?;
        if self.loaded.load(Ordering::Acquire) {
            // The updater switches processes itself before confirming its version.
            if looks.is_multiple_of(60) && !self.cfg.data_dir.join("update/pending.json").exists() {
                self.become_current().await?;
            }
            if looks.is_multiple_of(PORT_RETRY.as_secs()) {
                self.retry_ports().await;
            }
        }
        let reason = self.trouble();
        if reason.is_none() && !self.loaded.load(Ordering::Acquire) {
            return Ok(());
        }
        let known = view
            .extra
            .get("zone_probe")
            .and_then(|v| serde_json::from_value::<(LogIndex, bool)>(v.clone()).ok());
        if let Some((epoch, _)) = known {
            let fresh = health.probe.is_none_or(|(e, _)| e != epoch);
            if fresh || looks.is_multiple_of(10) || health.failed_checks == 1 {
                let good = tokio::time::timeout(Duration::from_secs(3), self.paths_ready(health))
                    .await
                    .unwrap_or(false);
                health.failed_checks = if good {
                    0
                } else {
                    health.failed_checks.saturating_add(1)
                };
                // A reconnect has no grace period. In service, recheck a single timeout
                // before making the whole zone unavailable for new placements.
                if fresh || good || health.failed_checks >= 2 {
                    health.probe = Some((epoch, good));
                }
            }
        } else {
            health.probe = None;
        }
        if view.extra.get(VIEW_KEY).and_then(|value| value.as_str()) != reason.as_deref()
            || health.probe != known
        {
            let body = serde_json::to_value(Report {
                reason,
                probe: health.probe,
            })?;
            ask_voters::<serde_json::Value>(ctx, REPORT_PATH, &body).await?;
        }
        Ok(())
    }
}

/// The answer of the first controller that gives one.
async fn ask_voters<T: serde::de::DeserializeOwned>(
    ctx: &MachineContext,
    path: &str,
    body: &serde_json::Value,
) -> Result<T> {
    let mut last = Error::unavailable("no controller is known");
    for addr in crate::machine::voters(ctx) {
        let client = crate::machine::peer_client(ctx, addr);
        let call = client.request::<T>("POST", path, Some(body), &[]);
        match tokio::time::timeout(ctx.cfg.propose_timeout, call).await {
            Ok(Ok(answer)) => return Ok(answer),
            Ok(Err(e)) => last = e,
            Err(_) => last = Error::unavailable(format!("controller {addr} did not answer")),
        }
    }
    Err(last)
}

/// How a request that waits for a pod asks a controller.
struct Answers(MachineContext);

#[async_trait]
impl crate::ingress::client::Waker for Answers {
    async fn sandbox(&self, id: uuid::Uuid) {
        let _ = crate::api::sandbox::web::relay(&self.0, id).await;
    }

    async fn wake(&self, app: &str) -> Option<WakeResult> {
        self.0.wake.ask(&self.0, app).await
    }
}

/// Gives the ingress's calls back when the machine's part of the daemon ends.
struct Answering<'a>(&'a ours::Ours);

impl Drop for Answering<'_> {
    fn drop(&mut self) {
        self.0.answer_wakes(None);
    }
}

#[async_trait]
impl Proxy for Edge {
    fn see(&self, view: &View) {
        *lock(&self.checks) = Checks::of(view);
    }

    async fn load(
        &self,
        routes: &[ResolvedRoute],
        certificates: &[LoadedCertificate],
    ) -> Result<()> {
        let _turn = self.turn.lock().await;
        if self.enabled() != Some(true) {
            return Err(Error::unavailable("this machine has no ingress role"));
        }
        // A killed process may leave a socket behind. Only a live connection
        // to a serving process justifies skipping startup.
        if self.ours.serving().is_none() {
            self.ours.refresh().await?;
        }
        if self.ours.serving().is_none() {
            self.start().await?;
        }
        let checks = std::mem::take(&mut *lock(&self.checks));
        self.ours.load(routes, certificates, checks).await?;
        self.loaded.store(true, Ordering::Release);
        Ok(())
    }

    async fn taken_ports(&self) -> Vec<u16> {
        lock(&self.closed).keys().copied().collect()
    }

    async fn leave_out(&self, unreachable: &BTreeSet<Ipv4Net>) -> Result<()> {
        self.ours.leave_out(unreachable).await
    }

    async fn activity(&self) -> Result<BTreeMap<String, Activity>> {
        self.ours
            .activity(false)
            .await?
            .ok_or_else(|| Error::unavailable("ingress has no domain activity"))
    }

    async fn app_activity(&self) -> Result<Option<BTreeMap<String, Activity>>> {
        self.ours.activity(true).await
    }

    fn trials(&self) -> Option<tokio::sync::watch::Receiver<Vec<TrialCount>>> {
        Some(self.ours.trials())
    }

    async fn run(&self, ctx: &MachineContext) {
        *lock(&self.view) = Some(ctx.view.clone());
        let mut active = units::installed();
        let mut health = Health::default();
        self.ours.answer_wakes(Some(Arc::new(Answers(ctx.clone()))));
        let _answering = Answering(&self.ours);
        let mut views = ctx.view.subscribe();
        let mut said: Option<String> = None;
        for looks in 0u64.. {
            views.borrow_and_update();
            match self.look(ctx, looks, &mut health, &mut active).await {
                Ok(()) => said = None,
                // Once for each trouble, not once a second.
                Err(e) if said.as_ref() != Some(&e.message) => {
                    tracing::warn!(error = %e, "the ingress of this machine needs another try");
                    said = Some(e.message);
                }
                Err(_) => {}
            }
            let _ = tokio::time::timeout(LOOK, views.changed()).await;
            // A burst of views is one look.
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }

    async fn become_current(&self) -> Result<()> {
        let end = std::time::Instant::now() + FIRST_LOAD;
        while !self.loaded.load(Ordering::Acquire) && std::time::Instant::now() < end {
            if self.enabled() == Some(false) {
                return Ok(());
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        let _turn = self.turn.lock().await;
        match self.enabled() {
            Some(false) => return Ok(()),
            None => return Err(Error::unavailable("the ingress role is not known yet")),
            Some(true) => {}
        }
        self.ours.become_current().await?;
        tokio::task::spawn_blocking(units::enable)
            .await
            .map_err(Error::internal)?
    }
}
