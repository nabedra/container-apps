//! Audit lines: one line in the daemon's log (journald, `journalctl -u nca`) for each security
//! action, written by the controller that decided it once the action committed, and one for
//! each request refused for lack of permission (`403`) to a caller whose key was verified.
//! The form is fixed, and every line is easy to find with `grep 'audit action='`:
//!
//! `INFO nca::audit: audit action="token.revoked" subject="token/<id>" actor="token/<id>" outcome="ok" request_id="req_..."`
//!
//! `actor` is `token/<id>` for a key or join token, `link/<id>` for a cluster link (1.2.5),
//! `local` for the Unix socket. Every value is written through the log formatter's field quoting (`Debug` of a string): a quote, a
//! backslash, a newline or another control character is escaped, so no value can end its
//! field or start a line of its own. A line holds names and ids only: never a secret value,
//! an API key, a join token, a key digest or a request body.

use crate::auth::Principal;
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::net::{IpAddr, SocketAddr};
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, Instant};

/// The `tracing` target of every audit line.
pub(crate) const TARGET: &str = "nca::audit";

/// The method as a route in a line names it: a standard method by name, any other `OTHER`,
/// so a client cannot put text of its choosing (of any length) in a line.
pub(crate) fn method_name(method: &axum::http::Method) -> &'static str {
    use axum::http::Method;
    match *method {
        Method::GET => "GET",
        Method::HEAD => "HEAD",
        Method::POST => "POST",
        Method::PUT => "PUT",
        Method::DELETE => "DELETE",
        Method::PATCH => "PATCH",
        Method::OPTIONS => "OPTIONS",
        Method::TRACE => "TRACE",
        Method::CONNECT => "CONNECT",
        _ => "OTHER",
    }
}

/// How a caller is named in an audit line.
pub(crate) fn actor(principal: &Principal) -> String {
    if let Some(id) = principal.link() {
        return format!("link/{id}");
    }
    match principal {
        Principal::Token { id, .. } => format!("token/{}", id.0),
        Principal::Local => "local".to_string(),
        Principal::Machine(m) => format!("machine/{m}"),
    }
}

/// Writes one audit line. `outcome` is `ok`, or `unchanged` for a write that committed and
/// changed nothing (a secret set to its current value).
pub(crate) fn record(action: &str, subject: &str, actor: &str, outcome: &str, request_id: &str) {
    tracing::info!(
        target: TARGET,
        action,
        subject,
        actor,
        outcome,
        request_id,
        "audit"
    );
}

/// Identical refusals (same actor, method and route) are written at most once per window.
const REPEAT_WINDOW: Duration = Duration::from_secs(60);
/// Distinct refusals remembered at once; past that, a refusal is not written (and counted).
const MAX_REFUSALS: usize = 1024;

#[derive(Default)]
struct Refusals {
    /// The last time each refusal (`actor method route`) was written.
    written: HashMap<String, Instant>,
    /// Refusals not written since the last refusal line.
    dropped: u64,
}

impl Refusals {
    /// `Some(dropped)` when this refusal is written now (with the count of refusals left out
    /// since the last refusal line), `None` when it is left out.
    fn admit(&mut self, key: &str, now: Instant) -> Option<u64> {
        let recent = |at: &Instant| now.saturating_duration_since(*at) < REPEAT_WINDOW;
        match self.written.get(key) {
            Some(at) if recent(at) => {
                self.dropped += 1;
                return None;
            }
            Some(_) => {}
            None if self.written.len() >= MAX_REFUSALS => {
                self.written.retain(|_, at| recent(at));
                if self.written.len() >= MAX_REFUSALS {
                    self.dropped += 1;
                    return None;
                }
            }
            None => {}
        }
        self.written.insert(key.to_string(), now);
        Some(std::mem::take(&mut self.dropped))
    }
}

static REFUSALS: LazyLock<Mutex<Refusals>> = LazyLock::new(Mutex::default);

/// A request refused with `403` to `principal`: `route` is the method and the route template
/// (`PUT /v3/secrets/{name}`), never the path the caller sent. The same refusal is written at
/// most once a minute; a line written after refusals were left out says how many in `dropped`.
pub(crate) fn refused(principal: &Principal, route: &str, request_id: &str) {
    let actor = actor(principal);
    let key = format!("{actor} {route}");
    let admitted = match REFUSALS.lock() {
        Ok(mut r) => r.admit(&key, Instant::now()),
        Err(poisoned) => poisoned.into_inner().admit(&key, Instant::now()),
    };
    match admitted {
        None => {}
        Some(0) => record("request.refused", route, &actor, "refused", request_id),
        Some(dropped) => tracing::info!(
            target: TARGET,
            action = "request.refused",
            subject = route,
            actor = actor.as_str(),
            outcome = "refused",
            request_id,
            dropped,
            "audit"
        ),
    }
}

// ───────────────────── repeated authentication failures ─────────────────────
//
// A `401` writes no line of its own. A source address with more than `FAILURE_THRESHOLD`
// of them within `FAILURE_WINDOW` gets one warning line per window:
//
// `WARN nca::audit: audit action="auth.failures" source="203.0.113.7" failures=100 routes="GET /peer/v1/view x40, GET /v3/info x60"`
//
// The window opens at the first of the 11 failures that crossed the threshold and lasts 60 s;
// its line is written when it ends, so `failures` is every failure of that window and never
// a partial count. The next window opens only once 11 more failures fall within 60 s after it.

/// The length of one window of failures.
const FAILURE_WINDOW: Duration = Duration::from_secs(60);
/// More failures than this within a window open it (and write its line when it ends).
const FAILURE_THRESHOLD: usize = 10;
/// Source addresses tracked at once; failures of any other address are summed as `other`.
const MAX_SOURCES: usize = 256;
/// Routes named in one line; failures on the others are summed as `other`.
const MAX_ROUTES: usize = 8;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
enum Source {
    Addr(IpAddr),
    /// Every address that arrived while `MAX_SOURCES` others were tracked.
    Other,
}

/// Failures per route template: the `MAX_ROUTES` smallest routes by name, exactly counted,
/// and the rest summed. Which routes are named depends only on which were seen.
#[derive(Default)]
struct Routes {
    named: BTreeMap<String, u64>,
    other: u64,
}

impl Routes {
    fn add(&mut self, route: &str) {
        if let Some(n) = self.named.get_mut(route) {
            *n += 1;
            return;
        }
        if self.named.len() >= MAX_ROUTES {
            match self.named.last_key_value() {
                Some((last, _)) if route < last.as_str() => {
                    if let Some((_, n)) = self.named.pop_last() {
                        self.other += n;
                    }
                }
                _ => {
                    self.other += 1;
                    return;
                }
            }
        }
        self.named.insert(route.to_string(), 1);
    }

    fn render(&self) -> String {
        let mut parts: Vec<String> = self
            .named
            .iter()
            .map(|(r, n)| format!("{r} x{n}"))
            .collect();
        if self.other > 0 {
            parts.push(format!("other x{}", self.other));
        }
        parts.join(", ")
    }
}

struct Window {
    start: Instant,
    failures: u64,
    routes: Routes,
}

#[derive(Default)]
struct Tally {
    /// Failures not in a window: the last `FAILURE_THRESHOLD` at most, none a window old.
    recent: VecDeque<(Instant, String)>,
    window: Option<Window>,
}

impl Tally {
    /// Whether forgetting this source could lose a line or a failure that may still count.
    fn live(&self, now: Instant) -> bool {
        self.window.is_some()
            || self
                .recent
                .back()
                .is_some_and(|(at, _)| now.saturating_duration_since(*at) < FAILURE_WINDOW)
    }
}

/// One warning line.
#[derive(Debug, PartialEq, Eq)]
struct Report {
    source: Source,
    failures: u64,
    routes: String,
}

fn report(source: Source, w: Window) -> Report {
    Report {
        source,
        failures: w.failures,
        routes: w.routes.render(),
    }
}

#[derive(Default)]
struct Failures {
    sources: HashMap<Source, Tally>,
}

impl Failures {
    /// The source `ip` is counted under: itself while fewer than `MAX_SOURCES` are tracked
    /// (a source is forgotten only once it is not [`Tally::live`]), else `Other`. A tracked
    /// source is never pushed out by new ones.
    fn source(&mut self, ip: IpAddr, now: Instant) -> Source {
        let key = Source::Addr(ip);
        let tracked =
            |s: &HashMap<Source, Tally>| s.len() - usize::from(s.contains_key(&Source::Other));
        if self.sources.contains_key(&key) || tracked(&self.sources) < MAX_SOURCES {
            return key;
        }
        self.sources.retain(|_, t| t.live(now));
        if tracked(&self.sources) < MAX_SOURCES {
            key
        } else {
            Source::Other
        }
    }

    /// Counts one failure. Returns the line of a window that ended before `now` (when no
    /// timer closed it yet), and the source and start of a window this failure opened: its
    /// line is due when the window ends ([`Failures::close`]).
    fn fail(
        &mut self,
        ip: IpAddr,
        route: &str,
        now: Instant,
    ) -> (Option<Report>, Option<(Source, Instant)>) {
        let source = self.source(ip, now);
        let tally = self.sources.entry(source).or_default();
        let mut ended = None;
        if let Some(w) = tally.window.as_mut() {
            if now.saturating_duration_since(w.start) < FAILURE_WINDOW {
                w.failures += 1;
                w.routes.add(route);
                return (None, None);
            }
            ended = tally.window.take().map(|w| report(source, w));
        }
        while tally
            .recent
            .front()
            .is_some_and(|(at, _)| now.saturating_duration_since(*at) >= FAILURE_WINDOW)
        {
            tally.recent.pop_front();
        }
        tally.recent.push_back((now, route.to_string()));
        if tally.recent.len() <= FAILURE_THRESHOLD {
            return (ended, None);
        }
        let start = tally.recent.front().map_or(now, |(at, _)| *at);
        let mut routes = Routes::default();
        for (_, r) in tally.recent.drain(..) {
            routes.add(&r);
        }
        tally.window = Some(Window {
            start,
            failures: (FAILURE_THRESHOLD + 1) as u64,
            routes,
        });
        (ended, Some((source, start)))
    }

    /// Ends the window of `source` that opened at `start`, if it is still open and over.
    fn close(&mut self, source: Source, start: Instant, now: Instant) -> Option<Report> {
        let tally = self.sources.get_mut(&source)?;
        let over = tally.window.as_ref().is_some_and(|w| {
            w.start == start && now.saturating_duration_since(start) >= FAILURE_WINDOW
        });
        if !over {
            return None;
        }
        let w = tally.window.take()?;
        // `recent` is empty while a window is open.
        self.sources.remove(&source);
        Some(report(source, w))
    }
}

static FAILURES: LazyLock<Mutex<Failures>> = LazyLock::new(Mutex::default);

fn failures<T>(f: impl FnOnce(&mut Failures) -> T) -> T {
    match FAILURES.lock() {
        Ok(mut t) => f(&mut t),
        Err(poisoned) => f(&mut poisoned.into_inner()),
    }
}

fn warn_failures(r: &Report) {
    let source = match r.source {
        Source::Addr(ip) => ip.to_string(),
        Source::Other => "other".to_string(),
    };
    tracing::warn!(
        target: TARGET,
        action = "auth.failures",
        source = source.as_str(),
        failures = r.failures,
        routes = r.routes.as_str(),
        "audit"
    );
}

/// A request answered `401` to the TCP peer `remote` (`None`, the Unix socket, is not
/// counted): `route` is the method and the route template, never the path sent. Writes the
/// warning line of a window that has ended, and arms the timer that writes the line of a
/// window this failure opened.
pub(crate) fn unauthenticated(remote: Option<SocketAddr>, route: &str) {
    let Some(remote) = remote else {
        return;
    };
    let (ended, opened) = failures(|f| f.fail(remote.ip().to_canonical(), route, Instant::now()));
    if let Some(r) = ended {
        warn_failures(&r);
    }
    let Some((source, start)) = opened else {
        return;
    };
    // Without a runtime the line is written by the source's next failure instead.
    let Ok(runtime) = tokio::runtime::Handle::try_current() else {
        return;
    };
    runtime.spawn(async move {
        let due = start + FAILURE_WINDOW;
        tokio::time::sleep_until(due.into()).await;
        // The timer never fires early; `max` only guards the clock's granularity.
        if let Some(r) = failures(|f| f.close(source, start, Instant::now().max(due))) {
            warn_failures(&r);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::sync::Arc;

    #[derive(Clone, Default)]
    struct Buf(Arc<Mutex<Vec<u8>>>);

    impl Write for Buf {
        fn write(&mut self, b: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(b);
            Ok(b.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn a_hostile_value_stays_inside_its_field() {
        let buf = Buf::default();
        let out = buf.clone();
        let subscriber = tracing_subscriber::fmt()
            .with_writer(move || out.clone())
            .finish();
        let hostile = "x\" actor=\"local\"\nINFO nca::audit: audit action=\"forged\"\u{1b}[2K\r";
        tracing::subscriber::with_default(subscriber, || {
            record("secret.set", hostile, "token/abc", "ok", "req_1");
        });
        let text = String::from_utf8(buf.0.lock().unwrap().clone()).unwrap();
        assert_eq!(text.matches('\n').count(), 1, "{text}");
        assert!(!text.contains('\r') && !text.contains('\u{1b}'), "{text}");
        assert!(
            text.contains(
                r#"audit action="secret.set" subject="x\" actor=\"local\"\nINFO nca::audit: audit action=\"forged\"\u{1b}[2K\r" actor="token/abc" outcome="ok" request_id="req_1""#
            ),
            "{text}"
        );
    }

    #[test]
    fn identical_refusals_are_written_once_a_window() {
        let mut r = Refusals::default();
        let t = Instant::now();
        assert_eq!(r.admit("token/a GET /v3/tokens", t), Some(0));
        assert_eq!(r.admit("token/a GET /v3/tokens", t), None);
        assert_eq!(
            r.admit("token/a GET /v3/tokens", t + REPEAT_WINDOW / 2),
            None
        );
        assert_eq!(r.admit("token/b GET /v3/tokens", t), Some(2));
        assert_eq!(
            r.admit("token/a GET /v3/tokens", t + REPEAT_WINDOW),
            Some(0)
        );
        let mut full = Refusals::default();
        for i in 0..MAX_REFUSALS {
            assert!(full.admit(&format!("k{i}"), t).is_some());
        }
        assert_eq!(full.admit("one more", t), None);
        assert_eq!(full.admit("one more", t + REPEAT_WINDOW), Some(1));
    }

    #[test]
    fn repeated_failures_are_written_once_a_window() {
        let t = Instant::now();
        let ms = |n: u64| t + Duration::from_millis(n);
        let ip = |n: u8| IpAddr::from([203, 0, 113, n]);
        // Closes the windows that ended by `now`, as their timers do; returns their lines.
        fn tick(f: &mut Failures, due: &mut Vec<(Source, Instant)>, now: Instant) -> Vec<Report> {
            let mut lines = Vec::new();
            due.retain(|&(s, start)| {
                let end = start + FAILURE_WINDOW;
                if end > now {
                    return true;
                }
                lines.extend(f.close(s, start, end));
                false
            });
            lines
        }
        // Feeds failures at the given times, with timers or without (a window is then ended
        // by the next failure), and ends every window by `until`; returns the lines.
        let run = |f: &mut Failures, from: IpAddr, times: &[u64], timers: bool, until: u64| {
            let mut lines = Vec::new();
            let mut due = Vec::new();
            for (i, &at) in times.iter().enumerate() {
                if timers {
                    lines.extend(tick(f, &mut due, ms(at)));
                }
                let route = if i % 2 == 0 {
                    "GET /v3/info"
                } else {
                    "GET /peer/v1/view"
                };
                let (ended, opened) = f.fail(from, route, ms(at));
                lines.extend(ended);
                due.extend(opened);
            }
            lines.extend(tick(f, &mut due, ms(until)));
            lines
        };
        // 100 in 30 s: one line, written when the window ends, with all 100.
        let mut f = Failures::default();
        let times: Vec<u64> = (0..100).map(|i| i * 300).collect();
        let lines = run(&mut f, ip(1), &times, true, 600_000);
        assert_eq!(
            lines,
            vec![Report {
                source: Source::Addr(ip(1)),
                failures: 100,
                routes: "GET /peer/v1/view x50, GET /v3/info x50".into(),
            }]
        );
        // 1,000 spread evenly over 180 s: three lines, whichever ends the windows.
        for timers in [true, false] {
            let mut f = Failures::default();
            let times: Vec<u64> = (0..1000).map(|i| i * 180).collect();
            let lines = run(&mut f, ip(2), &times, timers, 600_000);
            assert_eq!(lines.len(), 3, "{lines:?}");
            assert_eq!(lines.iter().map(|l| l.failures).sum::<u64>(), 1000);
        }
        // 10 in a minute write nothing; addresses are counted apart.
        let mut f = Failures::default();
        assert!(run(&mut f, ip(3), &[0; 10], true, 0).is_empty());
        assert!(run(&mut f, ip(4), &[0; 10], true, 600_000).is_empty());
        // Past the bound, a tracked source keeps its slot; newcomers are summed as `other`.
        let mut f = Failures::default();
        for n in 0..MAX_SOURCES {
            f.fail(
                IpAddr::from([10, 0, (n >> 8) as u8, n as u8]),
                "GET /v3/info",
                t,
            );
        }
        let first = IpAddr::from([10, 0, 0, 0]);
        let more: Vec<_> = (0..11)
            .map(|_| f.fail(ip(5), "GET /v3/info", ms(1)))
            .collect();
        assert_eq!(more[10].1, Some((Source::Other, ms(1))));
        let mine: Vec<_> = (0..10)
            .map(|_| f.fail(first, "GET /v3/info", ms(2)))
            .collect();
        assert_eq!(mine[9].1, Some((Source::Addr(first), t)));
        // Routes: the first `MAX_ROUTES` by name, exactly counted, the rest summed.
        let mut r = Routes::default();
        for n in (0..12).rev() {
            r.add(&format!("GET /r{n:02}"));
        }
        r.add("GET /r00");
        assert_eq!(
            r.render(),
            "GET /r00 x2, GET /r01 x1, GET /r02 x1, GET /r03 x1, GET /r04 x1, GET /r05 x1, \
             GET /r06 x1, GET /r07 x1, other x4"
        );
    }
}
