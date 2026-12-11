//! Helpers of the handler tests (`v2_handlers.rs`): handler runs on in-process clusters
//! (v2.md §15, plans `cluster/app/handlers.md`, `cluster/machines/autoscaling.md`,
//! `cluster/app/volumes.md`). Test ids 118-125 (DECISIONS 19). Included by the test file with
//! `#[path = "support/v2_handlers.rs"] mod hh;` next to `mod cap;` and `mod mach;`, whose `Fleet`
//! (nodes of set sizes, joins, `bounce`) and capacity helpers it reuses.
//!
//! # A run is a container
//!
//! A handler run is a job attempt: the fake Docker holds one container per attempt, labelled
//! `nca.op=job`, whose environment is exactly what the product handed the container
//! (`NCA_EVENT`, `NCA_ENDPOINT`, `NCA_API_KEY`, the handler's own `env` and secrets). A [`Run`] is
//! that container as the test sees it; [`Script`] plays "the program in the image" by choosing
//! when and with which exit code its containers end (the fake exits a container by itself after
//! a time, per image: [`Script::hold`] keeps it running, [`Script::auto`] ends it soon,
//! [`Script::finish`] ends the running one with a code and holds again).
//!
//! The scripted handler of the autoscaling loops acts with the run's own key, read from the
//! container's environment ([`Run::client`]), exactly as a real handler would.
//!
//! # Events
//!
//! Most tests need events that start no pods and no other handler: [`ev_setup`] deploys the app
//! `ev` once and every [`bump`] after it relabels it, which commits one `app.updated` event
//! (v2.md §12.2) without a rollout.
//!
//! # Lanes
//!
//! Test ids 118..=125: [`fleet`] takes lane `n` (a mutex, so two clusters never share an
//! address range; at most four clusters run at a time, DECISIONS 23).

#![allow(dead_code)]

use crate::cap::{self, Timing};
use crate::mach::{self, Fleet, Spec};
use crate::support::fakes::{FakeContainer, FakeWorld};
use crate::support::v2::*;
use crate::support::wait_until;
use nabedra_container_apps::types::{ContainerState, ReserveRequest};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::io::Write;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

/// Test id of lane 0 (DECISIONS 19: handlers 118-125).
pub const FIRST_ID: u8 = 118;
pub const LANES: usize = 8;

pub const MIB: u64 = 1 << 20;

pub fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

pub fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
}

// ───────────────────────────── daemon logs ─────────────────────────────

/// Most bytes of daemon log kept (the scan reads what was kept).
const LOG_CAP: usize = 192 << 20;

static LOGS: OnceLock<Arc<Mutex<Vec<u8>>>> = OnceLock::new();

struct LogWriter(Arc<Mutex<Vec<u8>>>);

impl Write for LogWriter {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        let mut g = self.0.lock().unwrap();
        if g.len() < LOG_CAP {
            g.extend_from_slice(buf);
        }
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

/// Installs a global `tracing` subscriber that keeps the daemon's own output (DEBUG and up for
/// the crate, WARN and up for the rest) in memory. Idempotent; it must run before the harness's
/// `Cluster::new` installs its WARN-only subscriber ([`fleet_with_spare`] does it first).
pub fn capture_logs() {
    use tracing_subscriber::Layer;
    use tracing_subscriber::layer::SubscriberExt;
    use tracing_subscriber::util::SubscriberInitExt;
    LOGS.get_or_init(|| {
        let buf = Arc::new(Mutex::new(Vec::new()));
        let sink = buf.clone();
        let layer = tracing_subscriber::fmt::layer()
            .with_ansi(false)
            .with_writer(move || LogWriter(sink.clone()))
            .with_filter(
                tracing_subscriber::filter::Targets::new()
                    .with_target("nabedra_container_apps", tracing::Level::DEBUG)
                    .with_default(tracing::Level::WARN),
            );
        let _ = tracing_subscriber::registry().with(layer).try_init();
        buf
    });
}

/// Everything captured so far.
pub fn captured_logs() -> String {
    let buf = LOGS.get().expect("capture_logs() has not run");
    String::from_utf8_lossy(&buf.lock().unwrap()).into_owned()
}

// ───────────────────────────── fleets ─────────────────────────────

/// Timings of the capacity machinery for tests that are not about capacity: the shortage clocks
/// of the capacity tests (grace 3 s, repeat 9 s) and an idle clock that never fires.
pub const QUIET: Timing = Timing {
    grace: Duration::from_secs(3),
    repeat: Duration::from_secs(9),
    idle: Duration::from_secs(600),
};

/// A roomy controller: 2 cores, 2 GiB, 20 GiB, no system reservation (so the handler
/// reservation is the only thing that comes off its allocatable).
pub fn big() -> Spec {
    Spec::exact(2.0, 2048, 20)
}

/// A worker of `cpu` cores, 4 GiB, 100 GiB.
pub fn worker(cpu: f64) -> Spec {
    cap::worker(cpu)
}

/// Three controllers of `ctl`, then `workers`, then `spare` nodes that exist but have not joined
/// (join one with `Fleet::join_controller`). Lane `lane_no` (0..8). `t` is in force when this
/// returns; its idle clock starts last, so nothing is reported idle while the fixture is built.
pub async fn fleet_with_spare(
    lane_no: usize,
    ctl: Spec,
    workers: Vec<Spec>,
    spare: usize,
    t: Timing,
) -> Fleet {
    assert!(lane_no < LANES, "lane {lane_no}: handlers have ids 118-125");
    capture_logs();
    mach::set_first_id(FIRST_ID);
    let mut specs = vec![ctl; 3];
    specs.extend(workers);
    let mut f = Fleet::empty(lane_no, specs.len() + spare, true).await;
    for n in f.c.nodes.iter_mut() {
        n.cfg.capacity_grace = t.grace;
        n.cfg.capacity_repeat = t.repeat;
        n.cfg.idle_after = t.idle;
    }
    f.init0(ReserveRequest::default()).await;
    f.join_controller(1, ReserveRequest::default()).await;
    f.join_controller(2, ReserveRequest::default()).await;
    f.c.wait_voters(3).await;
    cap::set_config(&f, "idle_after", 600_000).await;
    for i in 3..specs.len() {
        f.join_worker(i, ReserveRequest::default()).await;
    }
    f.inject_all(&specs, 0).await;
    cap::apply_timing(&f, t).await;
    f
}

/// [`fleet_with_spare`] with no spare node.
pub async fn fleet(lane_no: usize, ctl: Spec, workers: Vec<Spec>, t: Timing) -> Fleet {
    fleet_with_spare(lane_no, ctl, workers, 0, t).await
}

// ───────────────────────────── declarations ─────────────────────────────

/// One `handlers[i]` declaration under construction (v2.md §7.1): `cpu` 0.05, `memory` 32 MiB,
/// the default timeout unless one is given.
#[derive(Clone, Debug)]
pub struct H(pub Value);

/// A handler of `event` running `image`.
pub fn h(event: &str, image: &str) -> H {
    H(json!({
        "event": event,
        "pod_spec": {"image": image, "cpu": 0.05, "memory": 32 * MIB},
    }))
}

impl H {
    pub fn cpu(mut self, cores: f64) -> H {
        self.0["pod_spec"]["cpu"] = json!(cores);
        self
    }
    pub fn memory_mib(mut self, mib: u64) -> H {
        self.0["pod_spec"]["memory"] = json!(mib * MIB);
        self
    }
    /// `timeout` in milliseconds.
    pub fn timeout_ms(mut self, t: u64) -> H {
        self.0["timeout"] = json!(t);
        self
    }
    pub fn env(mut self, name: &str, value: &str) -> H {
        self.0["pod_spec"]["env"][name] = json!(value);
        self
    }
    pub fn env_secret(mut self, name: &str, secret: &str) -> H {
        self.0["pod_spec"]["env"][name] = json!({ "secret": secret });
        self
    }
    pub fn port(mut self, port: u16) -> H {
        self.0["pod_spec"]["port"] = json!(port);
        self
    }
    pub fn health(mut self, path: &str) -> H {
        self.0["pod_spec"]["health"] = json!(path);
        self
    }
    pub fn metrics_port(mut self, port: u16) -> H {
        self.0["pod_spec"]["metrics_port"] = json!(port);
        self
    }
    pub fn build(self) -> Value {
        self.0
    }
}

impl From<H> for Value {
    fn from(h: H) -> Value {
        h.0
    }
}

/// A handler-only app: no `pod_spec`, no `scale`, only these handlers.
pub fn handler_app(id: &str, handlers: Vec<H>) -> Value {
    json!({"id": id, "handlers": handlers.into_iter().map(|h| h.0).collect::<Vec<_>>()})
}

/// `app` with these handlers added.
pub fn with_handlers(app: AppJson, handlers: Vec<H>) -> Value {
    app.set(
        "handlers",
        Value::Array(handlers.into_iter().map(|h| h.0).collect()),
    )
    .build()
}

/// The image string a handler is declared with, for a [`Script`] named `name`.
pub fn image(name: &str) -> String {
    format!("fixture/hnd-{name}:1")
}

// ───────────────────────────── events to react to ─────────────────────────────

/// The app `ev`: a pod-sized app without a port, labelled `n`.
pub fn ev_app(n: u64) -> Value {
    mach::svc("ev", 0.05, 32).label("n", &n.to_string()).build()
}

/// Deploys the app `ev` (its `app.created` is the only event it commits now).
pub async fn ev_setup(api: &V2) {
    api.deploy(ev_app(0)).await.ok();
}

/// [`ev_setup`], then waits until its pod is placed and ready and `app.ready` is committed, so that
/// no event or allocation of `ev` comes later and shifts a count the test takes.
pub async fn ev_setup_ready(api: &V2) {
    let dep = api.deploy(ev_app(0)).await.ok();
    api.wait_ready(dep["id"].as_str().unwrap(), secs(40)).await;
    wait_until(secs(20), "ev reports ready", || {
        let api = api.clone();
        async move { (!api.events_after(0, &["app.ready"]).await.is_empty()).then_some(()) }
    })
    .await;
}

/// Commits one `app.updated` event for `ev` (a label change: no rollout) and returns its id.
pub async fn bump(api: &V2, n: u64) -> u64 {
    let before = last_id(api, "app.updated").await;
    api.deploy(ev_app(n)).await.ok();
    let evs = api.events_after(before, &["app.updated"]).await;
    let e = evs
        .iter()
        .find(|e| e["app_id"] == json!("ev"))
        .unwrap_or_else(|| panic!("no app.updated event of ev after {before}: {evs:?}"));
    e["id"].as_u64().expect("event id")
}

/// The id of the newest event of `ty` (0 when there is none).
pub async fn last_id(api: &V2, ty: &str) -> u64 {
    api.events_after(0, &[ty])
        .await
        .last()
        .and_then(|e| e["id"].as_u64())
        .unwrap_or(0)
}

/// The ids of `events`.
pub fn ids(events: &[Value]) -> Vec<u64> {
    events
        .iter()
        .map(|e| e["id"].as_u64().expect("event id"))
        .collect()
}

// ───────────────────────────── runs ─────────────────────────────

/// One handler attempt as the fake Docker holds it.
#[derive(Clone, Debug)]
pub struct Run {
    /// The container id (`fake-<node>-<seq>`).
    pub id: String,
    /// Creation order across the cluster.
    pub seq: u64,
    /// The node (index in the fleet) whose runtime holds it.
    pub node: usize,
    /// `<app>/<job>.<run>/<attempt>`.
    pub alloc: String,
    pub state: ContainerState,
    pub exit_code: Option<i64>,
    pub started_at: Option<i64>,
    pub removed: bool,
    pub ip: Option<std::net::Ipv4Addr>,
    pub env: BTreeMap<String, String>,
}

impl Run {
    pub fn of(c: &FakeContainer) -> Run {
        Run {
            id: c.id.clone(),
            seq: c
                .id
                .rsplit('-')
                .next()
                .and_then(|s| s.parse().ok())
                .unwrap_or(0),
            node: c.machine,
            alloc: c.alloc().unwrap_or_default(),
            state: c.state,
            exit_code: c.exit_code,
            started_at: c.started_at,
            removed: c.removed,
            ip: c.spec.ip,
            env: c.spec.env.clone(),
        }
    }
    pub fn running(&self) -> bool {
        !self.removed && self.state == ContainerState::Running
    }
    pub fn app(&self) -> &str {
        self.alloc.split('/').next().unwrap_or("")
    }
    /// The run id (`hr-...`) of the delivery.
    pub fn run_id(&self) -> String {
        let pod = self.alloc.split('/').nth(1).unwrap_or("");
        pod.split_once('.')
            .map(|(_, r)| r)
            .unwrap_or("")
            .to_string()
    }
    /// The attempt number.
    pub fn attempt(&self) -> u32 {
        self.alloc
            .rsplit('/')
            .next()
            .and_then(|s| s.parse().ok())
            .unwrap_or(0)
    }
    /// The public pod id of this attempt: `<app>:<job>.<run>:<attempt>`.
    pub fn pod_id(&self) -> String {
        let mut it = self.alloc.split('/');
        format!(
            "{}:{}:{}",
            it.next().unwrap_or(""),
            it.next().unwrap_or(""),
            it.next().unwrap_or("")
        )
    }
    /// `NCA_EVENT` as text.
    pub fn event_text(&self) -> String {
        self.env
            .get("NCA_EVENT")
            .unwrap_or_else(|| {
                panic!(
                    "run {} has no NCA_EVENT: env keys {:?}",
                    self.id,
                    self.env.keys()
                )
            })
            .clone()
    }
    /// `NCA_EVENT` parsed.
    pub fn event(&self) -> Value {
        serde_json::from_str(&self.event_text())
            .unwrap_or_else(|e| panic!("NCA_EVENT of {} is not JSON: {e}", self.id))
    }
    /// The id of the event this run is for.
    pub fn event_id(&self) -> u64 {
        self.event()["id"].as_u64().expect("NCA_EVENT.id")
    }
    pub fn key(&self) -> String {
        self.env
            .get("NCA_API_KEY")
            .unwrap_or_else(|| panic!("run {} has no NCA_API_KEY", self.id))
            .clone()
    }
    pub fn endpoint(&self) -> String {
        self.env
            .get("NCA_ENDPOINT")
            .unwrap_or_else(|| panic!("run {} has no NCA_ENDPOINT", self.id))
            .clone()
    }
    /// The address `NCA_ENDPOINT` names.
    pub fn endpoint_addr(&self) -> SocketAddr {
        let e = self.endpoint();
        e.strip_prefix("https://")
            .and_then(|a| a.parse().ok())
            .unwrap_or_else(|| panic!("NCA_ENDPOINT is not https://<ip>:<port>: {e:?}"))
    }
    /// A `/v2` client acting as the handler does: the run's endpoint and the run's key.
    pub fn client(&self) -> V2 {
        V2::tls(self.endpoint_addr(), Some(&self.key()))
    }
}

/// The program in a handler image, as the test plays it: the containers of one image.
#[derive(Clone)]
pub struct Script {
    pub world: Arc<FakeWorld>,
    /// The declared image (`fixture/hnd-<name>:1`).
    pub declared: String,
    needle: String,
}

/// The script of the image [`image`]`(name)` on `f`.
pub fn script(f: &Fleet, name: &str) -> Script {
    Script {
        world: f.c.world.clone(),
        declared: image(name),
        needle: format!("fixture/hnd-{name}"),
    }
}

impl Script {
    /// The containers never end by themselves (until [`Script::release`]).
    pub fn hold(&self) {
        self.world
            .exit_after(&self.needle, 0, Duration::from_secs(3600));
    }
    /// The containers end by themselves with `code` shortly after they start.
    pub fn auto(&self, code: i64) {
        self.world.exit_after(&self.needle, code, ms(150));
    }
    /// The running containers end at once with `code` (and so does any that starts before the
    /// next [`Script::hold`]).
    pub fn release(&self, code: i64) {
        self.world.exit_after(&self.needle, code, Duration::ZERO);
    }

    /// Every container of this image ever created, oldest first.
    pub fn runs(&self) -> Vec<Run> {
        let mut v: Vec<Run> = self
            .world
            .containers()
            .iter()
            .filter(|c| c.spec.image.0.contains(&self.needle))
            .map(Run::of)
            .collect();
        v.sort_by_key(|r| r.seq);
        v
    }
    pub fn count(&self) -> usize {
        self.runs().len()
    }
    pub fn running(&self) -> Vec<Run> {
        self.runs().into_iter().filter(Run::running).collect()
    }
    /// The container with this id as it is now.
    pub fn get(&self, id: &str) -> Run {
        self.runs()
            .into_iter()
            .find(|r| r.id == id)
            .unwrap_or_else(|| panic!("no container {id}"))
    }

    /// Waits until the `n`-th container (1-based) exists and runs; returns it.
    pub async fn nth(&self, n: usize, secs: u64) -> Run {
        let this = self.clone();
        wait_until(
            Duration::from_secs(secs),
            &format!("run #{n} of {} is running", self.needle),
            || {
                let this = this.clone();
                async move { this.runs().get(n - 1).filter(|r| r.running()).cloned() }
            },
        )
        .await
    }

    /// Waits until at least `n` containers exist; returns them all.
    pub async fn wait_count(&self, n: usize, secs: u64) -> Vec<Run> {
        let this = self.clone();
        wait_until(
            Duration::from_secs(secs),
            &format!("{n} containers of {}", self.needle),
            || {
                let this = this.clone();
                async move {
                    let r = this.runs();
                    (r.len() >= n).then_some(r)
                }
            },
        )
        .await
    }

    /// Waits until container `id` is no longer running; returns it.
    pub async fn ended(&self, id: &str, secs: u64) -> Run {
        let this = self.clone();
        let id = id.to_string();
        wait_until(
            Duration::from_secs(secs),
            &format!("container {id} of {} ends", self.needle),
            || {
                let this = this.clone();
                let id = id.clone();
                async move {
                    let r = this.get(&id);
                    (!r.running()).then_some(r)
                }
            },
        )
        .await
    }

    /// Ends the running container `run` with `code`, waits until it has ended and holds the
    /// next one again. Returns when the end was seen (Unix ms, the clock of `started_at`).
    pub async fn finish(&self, run: &Run, code: i64) -> i64 {
        self.release(code);
        let end = loop {
            let r = self.get(&run.id);
            if !r.running() {
                break cap::now_ms();
            }
            tokio::time::sleep(ms(10)).await;
        };
        self.hold();
        end
    }
}

// ───────────────────────────── deliveries ─────────────────────────────

/// Every delivery of `app`, newest first (`GET /v2/apps/{id}/deliveries`).
pub async fn deliveries(api: &V2, app: &str) -> Vec<Value> {
    api.list_all(&format!("/v2/apps/{}/deliveries", enc(app)), &[])
        .await
}

/// The delivery of `app` for event `event_id`.
pub async fn delivery_of(api: &V2, app: &str, event_id: u64) -> Option<Value> {
    deliveries(api, app)
        .await
        .into_iter()
        .find(|d| d["event_id"] == json!(event_id))
}

/// Waits until the delivery of `event_id` of `app` is in `state` and returns it.
pub async fn wait_delivery(api: &V2, app: &str, event_id: u64, state: &str, secs: u64) -> Value {
    wait_until(
        Duration::from_secs(secs),
        &format!("delivery of event {event_id} of {app} is {state}"),
        || {
            let api = api.clone();
            let app = app.to_string();
            async move {
                let r = api
                    .get(&format!("/v2/apps/{}/deliveries?limit=1000", enc(&app)))
                    .await;
                if r.status != 200 {
                    return None;
                }
                r.items()
                    .into_iter()
                    .find(|d| d["event_id"] == json!(event_id) && d["state"] == json!(state))
            }
        },
    )
    .await
}

/// Waits until `app` has no delivery pending.
pub async fn wait_all_delivered(api: &V2, app: &str, n: usize, secs: u64) -> Vec<Value> {
    wait_until(
        Duration::from_secs(secs),
        &format!("{n} deliveries of {app}, none pending"),
        || {
            let api = api.clone();
            let app = app.to_string();
            async move {
                let r = api
                    .get(&format!("/v2/apps/{}/deliveries?limit=1000", enc(&app)))
                    .await;
                if r.status != 200 {
                    return None;
                }
                let items = r.items();
                (items.len() == n && items.iter().all(|d| d["state"] != json!("pending")))
                    .then_some(items)
            }
        },
    )
    .await
}

/// `kind` of every pod of `app` (`GET /v2/apps/{id}/pods`).
pub async fn pod_kinds(api: &V2, app: &str) -> Vec<String> {
    api.pods(app)
        .await
        .iter()
        .map(|p| p["kind"].as_str().unwrap_or("?").to_string())
        .collect()
}

// ───────────────────────────── keys ─────────────────────────────

/// The status each call of `probe` gets with `k`: `(name, status)`.
pub async fn probe(k: &V2) -> BTreeMap<&'static str, u16> {
    let mut out = BTreeMap::new();
    let invite =
        |role: &str| json!({"role": role, "labels": null, "expires_in": 60_000, "max_uses": 1});
    out.insert("apps.list", k.get("/v2/apps").await.status);
    out.insert("machines.list", k.get("/v2/machines").await.status);
    out.insert("cluster.status", k.get("/v2/cluster/status").await.status);
    out.insert("events.list", k.get("/v2/events").await.status);
    out.insert("secrets.list", k.get("/v2/secrets").await.status);
    out.insert("tokens.list", k.get("/v2/tokens").await.status);
    out.insert(
        "invite.worker",
        k.post("/v2/machines:invite", invite("worker")).await.status,
    );
    out.insert(
        "invite.controller",
        k.post("/v2/machines:invite", invite("controller"))
            .await
            .status,
    );
    out.insert(
        "apps.deploy",
        k.deploy(mach::svc("probe", 0.05, 32)).await.status,
    );
    out.insert(
        "tokens.create.admin",
        k.post(
            "/v2/tokens",
            json!({"scope": "admin", "expires_in": null, "max_uses": null, "labels": null}),
        )
        .await
        .status,
    );
    out
}

/// Whether the cluster accepts `key` at all: the status of `GET /v2/info` with it (any
/// scope may read it; a key that does not exist or was revoked answers 401).
pub async fn key_status(addr: SocketAddr, key: &str) -> u16 {
    V2::tls(addr, Some(key)).get("/v2/info").await.status
}

/// Waits until `key` is refused with 401 and returns how long that took from `since`.
pub async fn wait_refused(addr: SocketAddr, key: &str, since: Instant, secs: u64) -> Duration {
    wait_until(
        Duration::from_secs(secs),
        "the run key is refused (401)",
        || async move { (key_status(addr, key).await == 401).then(|| since.elapsed()) },
    )
    .await
}

// ───────────────────────────── leak scan ─────────────────────────────

/// Everything the cluster shows about `apps` and about itself, as (name, text), plus the daemon
/// log of this test process (`capture_logs` must have run before the cluster was built).
pub async fn haystacks(api: &V2, apps: &[&str]) -> Vec<(String, String)> {
    let mut out = cap::everything_readable(api).await;
    for app in apps {
        let a = enc(app);
        for (name, path) in [
            ("app", format!("/v2/apps/{a}")),
            ("status", format!("/v2/apps/{a}/status")),
            ("pods", format!("/v2/apps/{a}/pods")),
            ("deliveries", format!("/v2/apps/{a}/deliveries?limit=1000")),
            ("revisions", format!("/v2/apps/{a}/revisions")),
        ] {
            let r = api.get(&path).await;
            out.push((format!("{name} of {app} ({})", r.status), r.text()));
        }
        for d in deliveries(api, app).await {
            if let Some(pid) = d["pod_id"].as_str() {
                let r = api
                    .call("GET", &format!("/v2/apps/{a}/logs"))
                    .query("pod_id", pid)
                    .send()
                    .await;
                out.push((format!("logs of {pid} ({})", r.status), r.text()));
            }
        }
    }
    for m in api.list_all("/v2/machines", &[]).await {
        if let Some(id) = m["id"].as_str() {
            let r = api.get(&format!("/v2/machines/{id}/pods")).await;
            out.push((format!("pods of machine {id}"), r.text()));
        }
    }
    out.push(("daemon log".to_string(), captured_logs()));
    out
}
