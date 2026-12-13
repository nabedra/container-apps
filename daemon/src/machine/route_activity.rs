//! (1.2.2) Route activity of an ingress machine, the input of the sleep rule
//! (`scaling::sleep`).
//!
//! Every `autoscale_interval` the daemon reads Caddy's metrics (`GET /metrics` on the admin
//! address; the config turns on per-host counters). An app had a request at this scrape when a
//! `caddy_http_requests_total` series of one of its route domains moved since the last scrape
//! (a decrease counts: Caddy restarted) or a `caddy_http_requests_in_flight` series of one is
//! above zero. Each app with a loaded route is then reported with the time of its last request
//! (`0`: none since this daemon started) to every voter (`StatusReport.route_activity`).
//! Nothing is reported while Caddy's metrics cannot be read, so the voters' reports go stale
//! and the apps stay awake.

use super::MachineContext;
use crate::types::*;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::time::Duration;

const REQUESTS_TOTAL: &str = "caddy_http_requests_total";
const REQUESTS_IN_FLIGHT: &str = "caddy_http_requests_in_flight";
/// One read of Caddy's metrics gives up after this.
const SCRAPE_TIMEOUT: Duration = Duration::from_secs(5);

/// What the reporter remembers between scrapes.
#[derive(Default)]
struct Tracker {
    /// Series (name and labels) of `caddy_http_requests_total` -> value at the last scrape.
    totals: HashMap<String, f64>,
    scraped: bool,
    /// App -> last request seen.
    last_request: HashMap<String, Millis>,
}

impl Tracker {
    /// The report of this scrape of `text` at `now`, for the apps of `routes`.
    fn observe(
        &mut self,
        text: &str,
        routes: &[ResolvedRoute],
        now: Millis,
    ) -> Vec<(String, Millis)> {
        let mut totals = HashMap::new();
        let mut active: BTreeSet<String> = BTreeSet::new();
        for (name, series, host, value) in series(text) {
            if name == REQUESTS_IN_FLIGHT {
                if value > 0.0 {
                    active.insert(host);
                }
            } else {
                let moved = match self.totals.get(&series) {
                    Some(old) => *old != value,
                    None => self.scraped && value > 0.0,
                };
                if moved {
                    active.insert(host);
                }
                totals.insert(series, value);
            }
        }
        self.totals = totals;
        self.scraped = true;
        let mut out: BTreeMap<String, Millis> = BTreeMap::new();
        for r in routes.iter().filter(|r| !r.domain.is_empty()) {
            let last = out
                .entry(r.app.clone())
                .or_insert_with(|| self.last_request.get(&r.app).copied().unwrap_or(0));
            if active.contains(&r.domain) {
                *last = now;
            }
        }
        self.last_request = out.iter().map(|(a, t)| (a.clone(), *t)).collect();
        out.into_iter().collect()
    }
}

/// `(name, series, host, value)` of each request counter line that has a `host` label. The
/// host is lowercased, without a port or a trailing dot.
fn series(text: &str) -> Vec<(&'static str, String, String, f64)> {
    let mut out = Vec::new();
    for line in text.lines() {
        let line = line.trim();
        let name = if line.starts_with(REQUESTS_TOTAL) {
            REQUESTS_TOTAL
        } else if line.starts_with(REQUESTS_IN_FLIGHT) {
            REQUESTS_IN_FLIGHT
        } else {
            continue;
        };
        let rest = &line[name.len()..];
        if !rest.starts_with('{') {
            continue;
        }
        let Some((labels, close)) = labels(rest) else {
            continue;
        };
        let Some(host) = labels.get("host") else {
            continue;
        };
        let Some(value) = rest[close + 1..]
            .split_whitespace()
            .next()
            .and_then(|v| v.parse::<f64>().ok())
            .filter(|v| v.is_finite())
        else {
            continue;
        };
        let host = host.to_ascii_lowercase();
        let host = match host.rsplit_once(':') {
            Some((h, port)) if !h.is_empty() && port.bytes().all(|b| b.is_ascii_digit()) => h,
            _ => host.as_str(),
        };
        let host = host.trim_end_matches('.').to_string();
        out.push((
            name,
            line[..name.len() + close + 1].to_string(),
            host,
            value,
        ));
    }
    out
}

/// The labels of a set that starts at index 0 (`{a="b",c="d"}`), and the index of its `}`.
fn labels(s: &str) -> Option<(HashMap<String, String>, usize)> {
    let mut out = HashMap::new();
    let mut key = String::new();
    let mut value = String::new();
    let (mut in_value, mut escaped) = (false, false);
    for (i, c) in s.char_indices().skip(1) {
        if in_value {
            match c {
                _ if escaped => {
                    value.push(c);
                    escaped = false;
                }
                '\\' => escaped = true,
                '"' => {
                    in_value = false;
                    out.insert(std::mem::take(&mut key), std::mem::take(&mut value));
                }
                _ => value.push(c),
            }
            continue;
        }
        match c {
            '}' => return Some((out, i)),
            '"' => in_value = true,
            '=' | ',' | ' ' => {}
            _ => key.push(c),
        }
    }
    None
}

/// Scrapes and reports every `autoscale_interval` while this machine is an ingress machine.
pub(super) async fn run(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let mut timer = tokio::time::interval(ctx.cfg.autoscale_interval);
    timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut tracker = Tracker::default();
    loop {
        tokio::select! {
            _ = timer.tick() => {}
            _ = shutdown.changed() => return,
        }
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        if !ctx
            .view
            .current()
            .is_some_and(|v| crate::proxy::is_ingress(&v.record))
        {
            continue;
        }
        let routes = ctx.wake.routes();
        if routes.is_empty() {
            continue;
        }
        let text = tokio::time::timeout(SCRAPE_TIMEOUT, super::scrape::fetch(ctx.cfg.caddy_admin))
            .await
            .ok()
            .flatten();
        let Some(text) = text else {
            tracing::debug!(admin = %ctx.cfg.caddy_admin, "cannot read the proxy's metrics; no route activity reported");
            continue;
        };
        let activity = tracker.observe(&text, &routes, now_ms());
        send(&ctx, activity).await;
    }
}

/// Sends the report to every voter.
async fn send(ctx: &MachineContext, activity: Vec<(String, Millis)>) {
    if activity.is_empty() {
        return;
    }
    let report = StatusReport {
        machine: ctx.me,
        resync: false,
        instances: Vec::new(),
        machine_usage: None,
        usage: Vec::new(),
        facts: None,
        scraped: Vec::new(),
        route_activity: activity,
    };
    let Ok(body) = serde_json::to_value(&report) else {
        return;
    };
    let voters = super::voters(ctx);
    let calls = voters.iter().map(|addr| {
        let client = super::peer_client(ctx, *addr);
        let body = &body;
        async move {
            let call = client.request::<StatusAck>("POST", "/peer/v1/status", Some(body), &[]);
            match tokio::time::timeout(ctx.cfg.propose_timeout, call).await {
                Ok(Ok(_)) => {}
                Ok(Err(e)) => tracing::debug!(voter = %addr, "route activity not delivered: {e}"),
                Err(_) => tracing::debug!(voter = %addr, "route activity not delivered in time"),
            }
        }
    });
    futures_util::future::join_all(calls).await;
}
