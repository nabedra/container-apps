//! Audit lines: one line in the daemon's log (journald, `journalctl -u nca`) for each security
//! action, written by the controller that decided it once the action committed, and one for
//! each request refused for lack of permission (`403`) to a caller whose key was verified.
//! The form is fixed, and every line is easy to find with `grep 'audit action='`:
//!
//! `INFO nca::audit: audit action="token.revoked" subject="token/<id>" actor="token/<id>" outcome="ok" request_id="req_..."`
//!
//! `actor` is `token/<id>` for a key or join token, `local` for the Unix socket. Every value
//! is written through the log formatter's field quoting (`Debug` of a string): a quote, a
//! backslash, a newline or another control character is escaped, so no value can end its
//! field or start a line of its own. A line holds names and ids only: never a secret value,
//! an API key, a join token, a key digest or a request body.

use crate::auth::Principal;
use std::collections::HashMap;
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, Instant};

/// The `tracing` target of every audit line.
pub(crate) const TARGET: &str = "nca::audit";

/// How a caller is named in an audit line.
pub(crate) fn actor(principal: &Principal) -> String {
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
}
