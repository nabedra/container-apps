//! The ingress of a machine labelled `ingress=true`: what serves its ports 80 and 443.
//!
//! (1.2.6) It is our own (`crate::ingress`), run by systemd beside the daemon ([`units`]). A
//! machine that had Caddy keeps it until the leader lets it move ([`takeover`]), and after a day
//! without trouble nothing of Caddy is left. [`Edge`] knows which of the two this machine has;
//! the rest of the daemon does not.

mod caddy;
mod handshake;
mod kept;
mod ours;
mod place;
mod ports;
mod takeover;
pub(crate) mod turns;
pub(crate) mod units;

pub use caddy::*;
pub(crate) use place::remove_file;

use crate::ingress::protocol::{Activity, Port};
use crate::machine::MachineContext;
use crate::machine::certificates::is_automatic;
use crate::types::*;
use crate::{Error, Proxy, Result};
use async_trait::async_trait;
use place::{CaddyIs, Phase, Place};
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
    let left_out = |pod: &&SocketAddr| match pod.ip() {
        IpAddr::V4(ip) => unreachable.iter().any(|block| block.contains(&ip)),
        IpAddr::V6(_) => false,
    };
    let kept: Vec<SocketAddr> = pods.iter().filter(|p| !left_out(p)).copied().collect();
    if kept.is_empty() { pods.to_vec() } else { kept }
}

// ───────────────────────────── what the cluster says ─────────────────────────────

/// The key of a view's `extra` with [`Section`]; there once every daemon has 1.2.6.
pub(crate) const VIEW_KEY: &str = "ingress";
/// `POST`: what a machine says of its ingress ([`Report`]).
pub(crate) const REPORT_PATH: &str = "/peer/v1/ingress";
/// Which of some images a declaration names: `{"names": [..]}` is answered with those that one does.
pub(crate) const DECLARED_IMAGES_PATH: &str = "/peer/v1/declared-images";

#[derive(Clone, Debug, Default, serde::Serialize, serde::Deserialize)]
pub(crate) struct Images {
    #[serde(default)]
    pub names: BTreeSet<String>,
}

/// What the cluster has recorded of an ingress machine (`state::ingress`), in its own view.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub(crate) struct Section {
    /// It gave the cluster what Caddy kept.
    #[serde(default)]
    pub handed_over: bool,
    #[serde(default)]
    pub state: Option<IngressState>,
    #[serde(default)]
    pub attempt: u64,
    #[serde(default)]
    pub reason: Option<String>,
    /// It served with ours once; it is not put in the line again by a new start of its daemon.
    #[serde(default)]
    pub moved: bool,
}

impl Section {
    fn of(view: &View) -> Option<Section> {
        serde_json::from_value(view.extra.get(VIEW_KEY)?.clone()).ok()
    }
}

/// What became of a machine's move, or what is wrong with its ingress now. Sent until the view
/// says the same.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub(crate) struct Report {
    pub attempt: u64,
    pub state: IngressState,
    #[serde(default)]
    pub reason: Option<String>,
}

/// What the ingress answers a certificate authority with.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct Checks {
    pub fingerprint: Option<String>,
    /// The domains the cluster asks certificates for, each with the token of a check on port 443.
    pub domains: BTreeMap<String, Option<String>>,
}

impl Checks {
    fn of(view: &View) -> Checks {
        let automatic = crate::machine::certificates::automatic_of(view);
        Checks {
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

/// What was loaded last: what a move, or a way back, starts with.
#[derive(Clone, Default)]
struct Wanted {
    routes: Vec<ResolvedRoute>,
    certificates: Vec<LoadedCertificate>,
    seen: Seen,
}

/// What a view says beside its routes.
#[derive(Clone, Default)]
struct Seen {
    section: Option<Section>,
    checks: Checks,
}

impl Wanted {
    /// Changes when a route or a certificate does, and not when a pod does: until then Caddy can
    /// go on with the connections it has.
    fn config(&self) -> String {
        let routes: Vec<_> = self
            .routes
            .iter()
            .map(|r| (&r.app, &r.name, &r.domain, &r.path, &r.https, r.port))
            .collect();
        let certificates: Vec<_> = self
            .certificates
            .iter()
            .map(|c| &c.id)
            .filter(|id| !is_automatic(id))
            .collect();
        let text = serde_json::json!([routes, certificates]).to_string();
        hex::encode(aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, text.as_bytes()).as_ref())
    }

    /// The names that a client needs a certificate for.
    fn https_domains(&self) -> BTreeSet<String> {
        self.routes
            .iter()
            .filter(|r| r.https != Https::Bool(false) && !r.domain.is_empty())
            .map(|r| r.domain.clone())
            .collect()
    }
}

/// Which ingress this machine has, and that one.
pub struct Edge {
    cfg: Arc<crate::NodeConfig>,
    caddy: Arc<Caddy>,
    ours: ours::Ours,
    /// `None` until the first view of a machine that never said.
    place: Mutex<Option<Place>>,
    seen: Mutex<Seen>,
    /// `None` until this daemon loaded: a move, or a way back, must not start with no routes.
    wanted: Mutex<Option<Wanted>>,
    /// Held while our units are opened, started or closed. Who holds it looks at `place` again: a
    /// load that began before this machine went back to Caddy must not open the ports once more.
    ours_turn: tokio::sync::Mutex<()>,
    /// Held while Caddy is started, stopped or given something.
    caddy_turn: tokio::sync::Mutex<()>,
    /// Caddy while it stops: it may still answer long requests.
    stopping: Mutex<Option<tokio::task::JoinHandle<()>>>,
    /// What is wrong with a port now.
    closed: Mutex<units::Closed>,
    /// This daemon has not tried to move yet: a move that failed before it started gets its next
    /// try now, so whoever put the cause right restarts the daemon and need not wait.
    fresh: AtomicBool,
    /// When this daemon started.
    born: std::time::Instant,
    /// What went wrong with ours while Caddy could come back.
    faults: Mutex<takeover::Faults>,
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

/// How often the machine looks after its ingress.
const LOOK: Duration = Duration::from_secs(1);
/// How long a new machine waits for a cluster that is all 1.2.6 to say so, before it starts Caddy.
const LEARN: Duration = Duration::from_secs(30);
/// For the first load of a daemon that just started. The process has its last table on disk.
const FIRST_LOAD: Duration = Duration::from_secs(10);
/// How often a port that another program has is tried again.
const PORT_RETRY: Duration = Duration::from_secs(15);

impl Edge {
    pub fn new(cfg: Arc<crate::NodeConfig>, runtime: Arc<dyn crate::ContainerRuntime>) -> Edge {
        Edge {
            caddy: Arc::new(Caddy::new(cfg.clone(), runtime)),
            ours: ours::Ours::default(),
            place: Mutex::new(Place::read(&cfg)),
            seen: Mutex::default(),
            wanted: Mutex::default(),
            ours_turn: tokio::sync::Mutex::new(()),
            caddy_turn: tokio::sync::Mutex::new(()),
            stopping: Mutex::default(),
            closed: Mutex::default(),
            fresh: AtomicBool::new(true),
            born: std::time::Instant::now(),
            faults: Mutex::default(),
            cfg,
        }
    }

    fn place(&self) -> Option<Place> {
        lock(&self.place).clone()
    }

    /// Written before it counts, so a daemon that stops here goes on from it.
    fn set_place(&self, place: Place) -> Result<()> {
        place.write(&self.cfg)?;
        *lock(&self.place) = Some(place);
        Ok(())
    }

    /// Where this machine is now, whether or not the disk takes it: what is forgotten would be
    /// tried again every second.
    fn keep_place(&self, place: Place) {
        if let Err(e) = place.write(&self.cfg) {
            tracing::error!(error = %e, "cannot write which ingress this machine has");
        }
        *lock(&self.place) = Some(place);
    }

    /// The ingress of a machine that has said nothing yet. A new one has ours, unless a machine
    /// of 1.2.5 is still in the cluster: nobody orders certificates then but Caddy.
    fn decide(&self, open: bool) -> Result<Place> {
        if let Some(place) = self.place() {
            return Ok(place);
        }
        let had_caddy = self.cfg.caddy_dir().join("data").is_dir();
        if !had_caddy && !open && units::available() && self.born.elapsed() < LEARN {
            // A new cluster says so within a second or two. Caddy would start for nothing.
            return Err(Error::unavailable(
                "the cluster has not said yet whether every machine knows the new ingress",
            ));
        }
        if had_caddy || !open || !units::available() {
            // Not kept: a cluster that opens a minute from now changes the answer.
            return Ok(Place::caddy());
        }
        let place = Place::ours(CaddyIs::Gone);
        self.set_place(place.clone())?;
        Ok(place)
    }

    fn now(&self) -> Result<Place> {
        let open = lock(&self.seen).section.is_some();
        self.decide(open)
    }

    /// Gives Caddy `wanted`, without the certificates the cluster got itself.
    async fn load_caddy(&self, wanted: &Wanted) -> Result<()> {
        let mut routes = wanted.routes.clone();
        for route in &mut routes {
            route.certificate = route.certificate.take().filter(|id| !is_automatic(id));
        }
        let certificates: Vec<LoadedCertificate> = wanted
            .certificates
            .iter()
            .filter(|c| !is_automatic(&c.id))
            .cloned()
            .collect();
        self.caddy.load(&routes, &certificates).await
    }

    async fn load_ours(&self, wanted: &Wanted) -> Result<crate::ingress::protocol::Loaded> {
        if self.ours.serving().is_none() && crate::ingress::client::processes()?.is_empty() {
            self.start_ours().await?;
        }
        self.ours
            .load(
                &wanted.routes,
                &wanted.certificates,
                wanted.seen.checks.clone(),
            )
            .await
    }

    /// Units, ports and a process. Every part of it may be there already.
    async fn start_ours(&self) -> Result<()> {
        let _turn = self.ours_turn.lock().await;
        if self.place().is_none_or(|place| place.phase != Phase::Ours) {
            return Err(Error::unavailable(
                "this machine does not have the new ingress any more",
            ));
        }
        if !crate::ingress::client::processes()?.is_empty() {
            return self.ours.await_serving().await.map(drop);
        }
        let closed = tokio::task::spawn_blocking(|| -> Result<units::Closed> {
            units::write()?;
            Ok(units::open().0)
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
        let _turn = self.ours_turn.lock().await;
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
        let Ok((closed, _)) = opened else { return };
        if lacks.iter().any(|port| !closed.contains_key(port)) {
            match self.ours.restart().await {
                Ok(()) => tracing::info!("a port of the ingress is open again"),
                Err(e) => tracing::warn!(error = %e, "the ingress did not get its port"),
            }
        }
        *lock(&self.closed) = closed;
    }

    /// The machine is no ingress any more: its ports close and requests in progress finish.
    async fn close(&self, ctx: &MachineContext) {
        let Some(place) = self.place() else { return };
        match place.phase {
            // As 1.2.5: Caddy stays with its last routes.
            Phase::Caddy => return,
            Phase::Taking => {
                let reason = "it is no ingress machine any more".to_string();
                self.stay_with_caddy(place.attempt, reason, false).await;
                return;
            }
            Phase::Ours => tracing::info!("this machine is no ingress any more: closing its ports"),
        }
        let _turn = self.ours_turn.lock().await;
        units::close().await;
        self.ours.forget().await;
        *lock(&self.closed) = BTreeMap::new();
        // With the role it starts again as a new one: what is left of Caddy would make it one
        // that has to move.
        let forgotten = async {
            let _turn = self.caddy_turn.lock().await;
            if place.caddy != CaddyIs::Gone {
                self.caddy.remove(&self.images_in_use(ctx).await?).await?;
            }
            remove_file(&self.cfg)?;
            Ok::<(), Error>(())
        };
        match forgotten.await {
            Ok(()) => *lock(&self.place) = None,
            Err(e) => tracing::warn!(error = %e, "cannot forget the ingress of this machine"),
        }
    }

    /// What is to say about the ingress now, if anything is.
    fn trouble(&self) -> Option<String> {
        let closed = lock(&self.closed);
        (!closed.is_empty()).then(|| told(&closed))
    }

    /// Tells the cluster what it doesn't know yet.
    async fn report(&self, ctx: &MachineContext, section: &Section, place: &Place) -> Result<()> {
        let report = match place.phase {
            Phase::Taking => return Ok(()),
            Phase::Ours => Report {
                attempt: section.attempt,
                state: IngressState::Ours,
                reason: self.trouble(),
            },
            // Also when the file of this machine does not know the try: it could not be written.
            Phase::Caddy
                if section.state == Some(IngressState::Failed)
                    && !section.moved
                    && self.fresh.load(Ordering::Relaxed) =>
            {
                Report {
                    attempt: section.attempt,
                    state: IngressState::Caddy,
                    reason: place.note.clone(),
                }
            }
            // Nothing to say before the first try, and before this one ended.
            Phase::Caddy
                if place.attempt < section.attempt
                    || section.attempt == 0
                    || section.state == Some(IngressState::Caddy) =>
            {
                return Ok(());
            }
            Phase::Caddy => Report {
                attempt: section.attempt,
                state: IngressState::Failed,
                reason: place.note.clone(),
            },
        };
        if section.state == Some(report.state) && section.reason == report.reason {
            return Ok(());
        }
        ask_voters::<serde_json::Value>(ctx, REPORT_PATH, &serde_json::to_value(&report)?)
            .await
            .map(drop)
    }

    /// The images of Caddy that this machine keeps when Caddy goes: someone else gave them another
    /// name, or an app, a cron job or a handler of the cluster names them, whether it has pods here
    /// or not. A container that uses one keeps it too: Docker sees to that.
    async fn images_in_use(&self, ctx: &MachineContext) -> Result<BTreeSet<&'static str>> {
        let mut used = BTreeSet::new();
        for image in caddy::IMAGES {
            let Some(names) = ctx.runtime.image_names(image).await? else {
                continue;
            };
            if names.tags.len() > 1 || names.digests.len() > 1 {
                used.insert(image);
                continue;
            }
            // By its tag, or by its content, whatever tag was declared.
            let digests = names.digests.iter().filter_map(|d| d.split_once('@'));
            let names = digests
                .map(|(_, digest)| digest.to_string())
                .chain([image.to_string()])
                .collect();
            let body = serde_json::to_value(Images { names })?;
            let declared: Images = ask_voters(ctx, DECLARED_IMAGES_PATH, &body).await?;
            if !declared.names.is_empty() {
                used.insert(image);
            }
        }
        Ok(used)
    }

    /// One look at the ingress of this machine: what the cluster allows, then what it needs.
    async fn look(&self, ctx: &MachineContext, looks: u64) -> Result<()> {
        let Some(view) = ctx.view.current() else {
            return Ok(());
        };
        if !is_ingress(&view.record) {
            self.close(ctx).await;
            return Ok(());
        }
        let Some(section) = Section::of(&view) else {
            return Ok(());
        };
        let mut place = self.decide(true)?;
        if !section.handed_over {
            return self
                .hand_over(ctx, place.phase == Phase::Caddy)
                .await
                .map(drop);
        }
        let may_go =
            section.state == Some(IngressState::Switching) && place.attempt < section.attempt;
        let loaded = lock(&self.wanted).is_some();
        match place.phase {
            Phase::Taking | Phase::Caddy if !loaded => {}
            Phase::Taking => self.take(ctx, place.attempt).await,
            Phase::Caddy if may_go => self.take(ctx, section.attempt).await,
            Phase::Caddy => {}
            Phase::Ours => {
                // First: a process that answers nothing holds up everything below. What goes wrong
                // with Caddy's end holds up nothing.
                let faults = self.check_ours(looks).await;
                let tended = self.tend_caddy(ctx, looks, faults).await;
                if self.place().is_none_or(|place| place.phase != Phase::Ours) {
                    return tended;
                }
                self.ours.refresh().await?;
                // Someone put another nca in place, or an update went back. During an update its
                // agent does this, before it confirms.
                let updating = self.cfg.data_dir.join("update/pending.json").exists();
                if looks.is_multiple_of(60) && !updating {
                    self.become_current().await?;
                }
                if looks.is_multiple_of(PORT_RETRY.as_secs()) {
                    self.retry_ports().await;
                }
                tended?;
            }
        }
        place = self.decide(true)?;
        self.report(ctx, &section, &place).await
    }
}

fn told(closed: &units::Closed) -> String {
    closed.values().cloned().collect::<Vec<_>>().join("; ")
}

/// Removes what the Caddy of another cluster left on this host, which is in none now: its
/// certificates and keys are not for the next one.
pub(crate) fn forget_caddy(cfg: &crate::NodeConfig) -> std::io::Result<()> {
    match std::fs::remove_dir_all(cfg.caddy_dir()) {
        Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e),
        _ => Ok(()),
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
        *lock(&self.seen) = Seen {
            section: Section::of(view),
            checks: Checks::of(view),
        };
    }

    async fn load(
        &self,
        routes: &[ResolvedRoute],
        certificates: &[LoadedCertificate],
    ) -> Result<()> {
        let wanted = Wanted {
            routes: routes.to_vec(),
            certificates: certificates.to_vec(),
            seen: lock(&self.seen).clone(),
        };
        *lock(&self.wanted) = Some(wanted.clone());
        let place = self.now()?;
        match place.phase {
            Phase::Caddy | Phase::Taking => {
                let turn = self.caddy_turn.lock().await;
                self.load_caddy(&wanted).await?;
                drop(turn);
                // The move has started a process: it must not fall behind.
                if place.phase == Phase::Taking && self.ours.serving().is_some() {
                    let _ = self.load_ours(&wanted).await;
                }
                Ok(())
            }
            Phase::Ours => {
                self.load_ours(&wanted).await?;
                if place.caddy == CaddyIs::Running {
                    self.follow(&wanted, &place).await;
                }
                Ok(())
            }
        }
    }

    async fn taken_ports(&self) -> Vec<u16> {
        lock(&self.closed).keys().copied().collect()
    }

    fn settled_at(&self) -> tokio::time::Instant {
        if self.caddy() {
            self.caddy.settled_at()
        } else {
            tokio::time::Instant::now()
        }
    }

    async fn leave_out(&self, unreachable: &BTreeSet<Ipv4Net>) -> Result<()> {
        // Both keep it: the one that takes over must know.
        let (caddy, ours) = tokio::join!(
            async {
                if self.caddy() {
                    self.caddy.leave_out(unreachable).await
                } else {
                    Ok(())
                }
            },
            self.ours.leave_out(unreachable)
        );
        caddy.and(ours)
    }

    fn caddy(&self) -> bool {
        match self.now() {
            Ok(place) => place.phase != Phase::Ours || place.caddy == CaddyIs::Running,
            Err(_) => false,
        }
    }

    async fn activity(&self) -> Result<BTreeMap<String, Activity>> {
        match self.now()?.phase {
            Phase::Ours => self.ours.activity().await,
            Phase::Caddy | Phase::Taking => Ok(BTreeMap::new()),
        }
    }

    fn trials(&self) -> Option<tokio::sync::watch::Receiver<Vec<TrialCount>>> {
        Some(self.ours.trials())
    }

    async fn run(&self, ctx: &MachineContext) {
        self.ours.answer_wakes(Some(Arc::new(Answers(ctx.clone()))));
        let _answering = Answering(&self.ours);
        let mut views = ctx.view.subscribe();
        let mut said: Option<String> = None;
        for looks in 0u64.. {
            views.borrow_and_update();
            match self.look(ctx, looks).await {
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
        // Right after its start a daemon has no table to give to the new process.
        let end = std::time::Instant::now() + FIRST_LOAD;
        while lock(&self.wanted).is_none() && std::time::Instant::now() < end {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        let _turn = self.ours_turn.lock().await;
        if self.place().is_none_or(|place| place.phase != Phase::Ours) {
            return Ok(());
        }
        self.ours.become_current().await?;
        tokio::task::spawn_blocking(units::enable)
            .await
            .map_err(Error::internal)?
    }
}
