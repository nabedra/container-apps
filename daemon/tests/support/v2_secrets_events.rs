//! Helpers kept from the `v2_secrets_events.rs` suite, used by the `v3` tests: daemon log
//! capture, planted-value leak scanning and container helpers over the fake runtime.
//!
//! - [`capture_logs`] / [`captured_logs`]: the daemon's `tracing` output at DEBUG level, kept in
//!   memory for the whole test process from the moment a test switches it on (the process's one
//!   subscriber, installed by `init_tracing`, carries the capture layer for every test).
//! - [`canary`], [`forms`], [`find_leaks`]: planting a unique value and looking for it, in
//!   every encoding, in captured answers, logs and files.
//! - Container helpers over the fake runtime: which environment a container was started with.

use super::cluster::{Cluster, LONG};
use super::fakes::FakeContainer;
use super::v2::*;
use std::io::Write;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

// ───────────────────────────── daemon logs ─────────────────────────────

static LOGS: OnceLock<Arc<Mutex<Vec<u8>>>> = OnceLock::new();

/// Whether the capture layer keeps events. Switched on by [`capture_logs`], never off.
static CAPTURING: AtomicBool = AtomicBool::new(false);

struct LogWriter(Arc<Mutex<Vec<u8>>>);

impl Write for LogWriter {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

fn log_buffer() -> &'static Arc<Mutex<Vec<u8>>> {
    LOGS.get_or_init(|| Arc::new(Mutex::new(Vec::new())))
}

/// Installs the process's one `tracing` subscriber (called once, by `super::init_tracing`, which
/// every `Cluster::new` runs): a WARN-only layer to the test output, and the capture layer, which
/// keeps every event at DEBUG and up from every crate in memory once [`capture_logs`] has
/// switched it on. A process can set its global subscriber only once, whichever test gets there
/// first; the capture layer is therefore part of that one subscriber for every test, and the
/// decision to keep events is a flag, so a test that starts after another test's cluster still
/// captures.
pub(super) fn install_subscriber() {
    use tracing_subscriber::Layer;
    use tracing_subscriber::filter::{LevelFilter, filter_fn};
    use tracing_subscriber::layer::SubscriberExt;
    use tracing_subscriber::util::SubscriberInitExt;
    let sink = log_buffer().clone();
    let capture = tracing_subscriber::fmt::layer()
        .with_ansi(false)
        .with_writer(move || LogWriter(sink.clone()))
        .with_filter(filter_fn(|meta| {
            CAPTURING.load(Ordering::Relaxed) && *meta.level() <= tracing::Level::DEBUG
        }));
    let shown = tracing_subscriber::fmt::layer()
        .with_test_writer()
        .with_filter(LevelFilter::WARN);
    let _ = tracing_subscriber::registry()
        .with(shown)
        .with(capture)
        .try_init();
}

/// Starts keeping the daemon's `tracing` output at DEBUG and up, from every crate, in memory
/// (everything logged from now on by every test of the process). Idempotent, and independent of
/// which test of the process started a cluster first: the subscriber is installed here if no
/// test has installed it yet (see [`install_subscriber`]). Panics if another subscriber was set
/// as the process default (the capture would be empty).
pub fn capture_logs() {
    super::init_tracing();
    CAPTURING.store(true, Ordering::SeqCst);
    // a lookup that cannot work must say so now, not at the end of a ten-minute scenario
    let marker = format!("capture-logs-marker-{}", uuid::Uuid::new_v4().simple());
    tracing::debug!("{marker}");
    assert!(
        captured_logs().contains(&marker),
        "the process's tracing subscriber is not the harness's: nothing is captured"
    );
}

/// Everything the daemons of this test process logged since [`capture_logs`].
pub fn captured_logs() -> String {
    assert!(
        CAPTURING.load(Ordering::SeqCst),
        "capture_logs() has not run"
    );
    String::from_utf8_lossy(&log_buffer().lock().unwrap()).into_owned()
}

// ───────────────────────────── canaries ─────────────────────────────

/// A unique value to plant: it contains `+`, `/` and `=` so that its URL and base64 forms
/// differ from the raw one.
pub fn canary(tag: &str) -> String {
    let u = uuid::Uuid::new_v4().simple().to_string();
    format!("cn-{tag}+{}/{}=", &u[..16], &u[16..])
}

/// The encodings SEC-204 names, as needles: raw, hex (both cases), base64 and base64url (with
/// and without padding, at the three alignments a value can have inside a larger text), URL
/// percent-encoding and the JSON-escaped string.
pub fn forms(v: &str) -> Vec<(String, String)> {
    use base64::Engine;
    use base64::engine::general_purpose::{STANDARD, STANDARD_NO_PAD, URL_SAFE, URL_SAFE_NO_PAD};
    let mut out: Vec<(String, String)> = vec![
        ("raw".into(), v.to_string()),
        ("hex".into(), hex::encode(v)),
        ("HEX".into(), hex::encode_upper(v)),
        ("base64".into(), STANDARD.encode(v)),
        ("base64-padded-url".into(), URL_SAFE.encode(v)),
        ("urlencoded".into(), enc(v)),
        (
            "json-escaped".into(),
            serde_json::to_string(v)
                .unwrap()
                .trim_matches('"')
                .to_string(),
        ),
    ];
    // Base64 of the value as it would sit after 0, 1 or 2 other bytes: only the characters
    // that lie wholly inside the value are comparable.
    for (name, engine) in [
        ("base64", &STANDARD_NO_PAD),
        ("base64url", &URL_SAFE_NO_PAD),
    ] {
        for k in 0..3usize {
            let mut bytes = vec![b'x'; k];
            bytes.extend_from_slice(v.as_bytes());
            let s = engine.encode(&bytes);
            let from = (k * 8).div_ceil(6);
            let to = (bytes.len() * 8) / 6;
            if to > from {
                out.push((format!("{name}-shift{k}"), s[from..to].to_string()));
            }
        }
    }
    out
}

/// What in `haystack` (any bytes, read as text) contains one of `canaries` (label, value) in
/// any [`forms`]: `"label as form"` for each hit.
pub fn find_leaks(haystack: &[u8], canaries: &[(&str, &str)]) -> Vec<String> {
    let text = String::from_utf8_lossy(haystack);
    let mut hits = Vec::new();
    for (label, value) in canaries {
        for (form, needle) in forms(value) {
            if !needle.is_empty() && text.contains(needle.as_str()) {
                hits.push(format!("{label} as {form}"));
            }
        }
    }
    hits
}

// ───────────────────────────── the fake runtime ─────────────────────────────

/// Every container the fake runtime ever created for app `app` (any state, removed ones too).
pub fn containers_of(c: &Cluster, app: &str) -> Vec<FakeContainer> {
    let prefix = format!("{app}/");
    c.world
        .containers()
        .into_iter()
        .filter(|k| k.alloc().is_some_and(|a| a.starts_with(&prefix)))
        .collect()
}

/// The containers of `app` that run now.
pub fn running_of(c: &Cluster, app: &str) -> Vec<FakeContainer> {
    containers_of(c, app)
        .into_iter()
        .filter(FakeContainer::running)
        .collect()
}

/// Waits until every `(app, n)` has `n` running containers.
pub async fn wait_running(c: &Cluster, apps: &[(&str, usize)]) {
    let what = format!("running containers {apps:?}");
    super::wait_until(LONG, &what, || async move {
        apps.iter()
            .all(|(app, n)| running_of(c, app).len() >= *n)
            .then_some(())
    })
    .await;
}
