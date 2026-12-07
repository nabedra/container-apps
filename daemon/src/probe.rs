//! Process-wide load counters: how long things take where the daemon does its work (log
//! appends, applies, view builds, the runtime's own scheduling delay). Each counter is a few
//! relaxed atomics, cheap enough to stay in production. A summary line is logged at `debug`
//! every two seconds, and to stderr when `NCA_PROBE` is set (load tests run with logging at
//! `warn`).

use std::sync::OnceLock;
use std::sync::atomic::{AtomicI64, AtomicU64, Ordering::Relaxed};
use std::time::{Duration, Instant};

pub const ADMIN_PROBE_HEADER: &str = "x-nca-admin-probe";
static ADMIN_REQUESTS: AtomicU64 = AtomicU64::new(0);
tokio::task_local! { pub static ADMIN_REQUEST: u64; }

pub fn admin_enabled() -> bool {
    static ENABLED: OnceLock<bool> = OnceLock::new();
    *ENABLED.get_or_init(|| std::env::var_os("NCA_ADMIN_PROBE").is_some())
}

pub fn admin_request(path: &str) -> Option<String> {
    (admin_enabled()
        && (path.starts_with("/v1/apps/") && path.ends_with(":scale")
            || path.starts_with("/v1/machines/")
                && [":label", ":cordon", ":uncordon"]
                    .iter()
                    .any(|suffix| path.ends_with(suffix))))
    .then(|| (ADMIN_REQUESTS.fetch_add(1, Relaxed) + 1).to_string())
}

pub fn admin_active() -> bool {
    admin_enabled() && ADMIN_REQUESTS.load(Relaxed) > 0
}

pub fn raft_trace_id() -> u64 {
    static NEXT: AtomicU64 = AtomicU64::new(1_000_000);
    NEXT.fetch_add(1, Relaxed)
}

pub fn admin_stage(stage: &str, detail: std::fmt::Arguments<'_>) {
    if let Ok(id) = ADMIN_REQUEST.try_with(|id| *id) {
        admin_record(id, stage, detail);
    }
}

pub fn admin_record(id: u64, stage: &str, detail: std::fmt::Arguments<'_>) {
    use std::io::Write;
    static START: OnceLock<Instant> = OnceLock::new();
    let us = START.get_or_init(Instant::now).elapsed().as_micros();
    ADMIN_REQUESTS.fetch_max(1, Relaxed);
    let wall_us = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_micros();
    let line = format!("CPTRACE us={us} wall_us={wall_us} id={id} stage={stage} {detail}\n");
    let _ = std::io::stderr().lock().write_all(line.as_bytes());
}

/// Count, total and maximum of one measured quantity (microseconds or units).
pub struct Stat {
    n: AtomicU64,
    sum: AtomicU64,
    max: AtomicU64,
}

impl Stat {
    pub const fn new() -> Stat {
        Stat {
            n: AtomicU64::new(0),
            sum: AtomicU64::new(0),
            max: AtomicU64::new(0),
        }
    }
    pub fn add(&self, v: u64) {
        self.n.fetch_add(1, Relaxed);
        self.sum.fetch_add(v, Relaxed);
        self.max.fetch_max(v, Relaxed);
    }
    pub fn since(&self, t: Instant) {
        self.add(u64::try_from(t.elapsed().as_micros()).unwrap_or(u64::MAX));
    }
    /// (count, sum, max) since the last take.
    fn take(&self) -> (u64, u64, u64) {
        (
            self.n.swap(0, Relaxed),
            self.sum.swap(0, Relaxed),
            self.max.swap(0, Relaxed),
        )
    }
}

impl Default for Stat {
    fn default() -> Self {
        Stat::new()
    }
}

/// Scheduling delay of a 10 ms sleeper on the runtime (us late).
pub static LAG: Stat = Stat::new();
/// Log store: SQLite time per append (us); entries per append.
pub static LOG_APPEND: Stat = Stat::new();
pub static LOG_ENTRIES: Stat = Stat::new();
/// Log store: how long the Raft core's `append` call took in all (us).
pub static LOG_CORE: Stat = Stat::new();
/// Other log store work (meta reads and writes, range reads), SQLite time (us).
pub static LOG_OTHER: Stat = Stat::new();
/// Wait for a blocking-pool thread (us), every `spawn_blocking` this module measures.
pub static BLOCK_WAIT: Stat = Stat::new();
/// State machine: SQLite time per applied batch (us); normal entries per batch.
pub static APPLY: Stat = Stat::new();
pub static APPLY_ENTRIES: Stat = Stat::new();
/// One `Allocate` inside apply (us).
pub static ALLOCATE: Stat = Stat::new();
/// Blocking work preparing placement and reconciliation decisions (us).
pub static PLACEMENT_WORK: Stat = Stat::new();
/// `persist_position` after each batch (us).
pub static PERSIST: Stat = Stat::new();
/// Voter: view build plus hash (us); view size in bytes.
pub static VIEW_BUILD: Stat = Stat::new();
pub static VIEW_BYTES: Stat = Stat::new();
/// Serializing a view reply on the voter (us).
pub static VIEW_ENCODE: Stat = Stat::new();
/// Large JSON response sizes, as observed by the receiving client.
pub static VIEW_WIRE_BYTES: Stat = Stat::new();
/// Wait for a peer-read permit (us).
pub static READ_PERMIT: Stat = Stat::new();
/// Member: parsing a view answer (us), and merging and storing it (us).
pub static VIEW_PARSE: Stat = Stat::new();
pub static VIEW_STORE: Stat = Stat::new();
/// Member-side view feed preparation and delay waiting to start it (us).
pub static FEED_PREP: Stat = Stat::new();
pub static FEED_QUEUE: Stat = Stat::new();
/// Endpoints supplied to the member-side feed.
pub static FEED_ENDPOINTS: Stat = Stat::new();
/// Leader: `client_write` round (us); outcome counts.
pub static PROPOSE: Stat = Stat::new();
pub static PROPOSE_TIMEOUT: AtomicU64 = AtomicU64::new(0);
pub static PROPOSE_ERR: AtomicU64 = AtomicU64::new(0);
pub static IN_FLIGHT: AtomicI64 = AtomicI64::new(0);
/// Raft RPCs: handling an inbound append / vote (us); outbound append round trip (us).
pub static RPC_APPEND_IN: Stat = Stat::new();
pub static RPC_VOTE_IN: Stat = Stat::new();
pub static RPC_APPEND_OUT: Stat = Stat::new();
pub static RPC_OUT_FAIL: AtomicU64 = AtomicU64::new(0);

#[cfg(feature = "integration-faults")]
pub static LEADER_SELECTION: Stat = Stat::new();
#[cfg(feature = "integration-faults")]
pub static PROPOSAL_CHECKOUT: Stat = Stat::new();
#[cfg(feature = "integration-faults")]
pub static PROPOSAL_HANDOFF: Stat = Stat::new();
#[cfg(feature = "integration-faults")]
pub static FORWARD_READ_APPLIED: Stat = Stat::new();
#[cfg(feature = "integration-faults")]
pub static ADMIN_RELAY_CALL: Stat = Stat::new();

#[cfg(feature = "integration-faults")]
static VIEW_VOTERS: std::sync::LazyLock<
    std::sync::Mutex<std::collections::BTreeMap<std::net::SocketAddr, (u64, u64)>>,
> = std::sync::LazyLock::new(Default::default);

/// Per-voter member view arrivals, collected only during the hosted diagnostic.
#[cfg(feature = "integration-faults")]
pub(crate) fn view_voter(addr: std::net::SocketAddr, received: bool) {
    if loud() {
        let mut voters = VIEW_VOTERS.lock().unwrap();
        let counts = voters.entry(addr).or_default();
        if received {
            counts.1 += 1;
        } else {
            counts.0 += 1;
        }
    }
}

/// Count a staged wait even when its caller hits a deadline or cancels an unsent call.
#[cfg(feature = "integration-faults")]
pub(crate) fn observe(stat: &'static Stat) -> Option<StageTimer> {
    loud().then(|| StageTimer {
        stat,
        start: Instant::now(),
    })
}

#[cfg(feature = "integration-faults")]
pub(crate) struct StageTimer {
    stat: &'static Stat,
    start: Instant,
}

#[cfg(feature = "integration-faults")]
impl Drop for StageTimer {
    fn drop(&mut self) {
        self.stat.since(self.start);
    }
}

/// Whether probe lines go to stderr (`NCA_PROBE` is set).
pub fn loud() -> bool {
    static LOUD: OnceLock<bool> = OnceLock::new();
    *LOUD.get_or_init(|| std::env::var_os("NCA_PROBE").is_some())
}

/// Runs `f` on the blocking pool, recording how long it waited for a thread.
pub async fn blocking<T: Send + 'static>(
    f: impl FnOnce() -> T + Send + 'static,
) -> Result<T, tokio::task::JoinError> {
    let queued = Instant::now();
    tokio::task::spawn_blocking(move || {
        BLOCK_WAIT.since(queued);
        f()
    })
    .await
}

fn fmt(name: &str, s: &Stat) -> String {
    let (n, sum, max) = s.take();
    if n == 0 {
        return format!(" {name}=0");
    }
    format!(
        " {name}={n}/{:.1}/{:.1}",
        sum as f64 / n as f64 / 1000.0,
        max as f64 / 1000.0
    )
}

fn fmt_units(name: &str, s: &Stat) -> String {
    let (n, sum, max) = s.take();
    if n == 0 {
        return format!(" {name}=0");
    }
    format!(" {name}={n}/{}/{}", sum / n, max)
}

/// Starts the sampler and the reporter once per process (the first node to start), only
/// when someone reads them: `NCA_PROBE` is set or `debug` logging is on. The counters
/// themselves always count.
pub fn start() {
    static STARTED: OnceLock<()> = OnceLock::new();
    let loud = std::env::var_os("NCA_PROBE").is_some();
    if !loud && !tracing::enabled!(tracing::Level::DEBUG) {
        return;
    }
    if STARTED.set(()).is_err() {
        return;
    }
    tokio::spawn(async {
        let tick = Duration::from_millis(10);
        loop {
            let t = Instant::now();
            tokio::time::sleep(tick).await;
            LAG.add(u64::try_from(t.elapsed().saturating_sub(tick).as_micros()).unwrap_or(0));
        }
    });
    tokio::spawn(async move {
        let start = Instant::now();
        let mut last = Instant::now();
        loop {
            tokio::time::sleep(Duration::from_secs(2)).await;
            let secs = last.elapsed().as_secs_f64();
            last = Instant::now();
            let m = tokio::runtime::Handle::current().metrics();
            // Every timed field reads count/avg ms/max ms over the last interval.
            let mut line = format!(
                "PROBE t={:.0} dt={secs:.1} rtq={} tasks={}",
                start.elapsed().as_secs_f64(),
                m.global_queue_depth(),
                m.num_alive_tasks(),
            );
            for (name, s) in [
                ("lag", &LAG),
                ("blockwait", &BLOCK_WAIT),
                ("logcore", &LOG_CORE),
                ("logsql", &LOG_APPEND),
                ("logother", &LOG_OTHER),
                ("apply", &APPLY),
                ("alloc", &ALLOCATE),
                ("placement", &PLACEMENT_WORK),
                ("persist", &PERSIST),
                ("propose", &PROPOSE),
                ("appin", &RPC_APPEND_IN),
                ("votein", &RPC_VOTE_IN),
                ("appout", &RPC_APPEND_OUT),
                ("vbuild", &VIEW_BUILD),
                ("vencode", &VIEW_ENCODE),
                ("permit", &READ_PERMIT),
                ("vparse", &VIEW_PARSE),
                ("vstore", &VIEW_STORE),
                ("fedprep", &FEED_PREP),
                ("fedqueue", &FEED_QUEUE),
            ] {
                line.push_str(&fmt(name, s));
            }
            #[cfg(feature = "integration-faults")]
            if loud {
                for (name, stat) in [
                    ("leader_select", &LEADER_SELECTION),
                    ("propose_checkout", &PROPOSAL_CHECKOUT),
                    ("propose_handoff", &PROPOSAL_HANDOFF),
                    ("applied_read_wait", &FORWARD_READ_APPLIED),
                    ("admin_relay", &ADMIN_RELAY_CALL),
                ] {
                    line.push_str(&fmt(name, stat));
                }
                let mut voters = VIEW_VOTERS.lock().unwrap();
                for (address, (attempted, entered)) in std::mem::take(&mut *voters) {
                    line.push_str(&format!(" view_voter_{address}={attempted}/{entered}"));
                }
            }
            for (name, s) in [
                ("logn", &LOG_ENTRIES),
                ("applyn", &APPLY_ENTRIES),
                ("vbytes", &VIEW_BYTES),
                ("vwire", &VIEW_WIRE_BYTES),
                ("fedend", &FEED_ENDPOINTS),
            ] {
                line.push_str(&fmt_units(name, s));
            }
            line.push_str(&format!(
                " inflight={} ptimeout={} perr={} rpcfail={}",
                IN_FLIGHT.load(Relaxed),
                PROPOSE_TIMEOUT.swap(0, Relaxed),
                PROPOSE_ERR.swap(0, Relaxed),
                RPC_OUT_FAIL.swap(0, Relaxed),
            ));
            if loud {
                eprintln!("{line}");
            }
            tracing::debug!("{line}");
        }
    });
}
