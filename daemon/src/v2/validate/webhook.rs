//! Owner: P2a. Validation and normalization of `Webhook` (v2.md §7.4; plan `webhooks.md`).
//!
//! Order in which failures are reported: `name`, `url`, `events` (empty, then each
//! `events[i]`: format, then duplicate), `secret.secret`. The secret existing is checked at
//! commit by the state machine.

use super::{bad, dns_label, event_pattern, field, index, secret_ref};
use crate::error::Result;
use crate::v2::wire;
use serde_json::{Map, Value};
use std::collections::BTreeMap;

/// Checks every state-independent rule of `spec`.
pub fn validate(spec: &wire::Webhook) -> Result<()> {
    normalized(spec).map(|_| ())
}

/// The canonical declaration: the URL's scheme and host lowercased, `events` sorted.
pub fn normalized(spec: &wire::Webhook) -> Result<Value> {
    dns_label("name", &spec.name, "webhook name")?;
    let url = url("url", &spec.url)?;
    if spec.events.is_empty() {
        return Err(bad(
            "events",
            "must name at least one event type or \"<prefix>.*\" pattern",
        ));
    }
    let mut seen = BTreeMap::new();
    for (i, e) in spec.events.iter().enumerate() {
        let at = index("events", i);
        event_pattern(&at, e)?;
        if let Some(first) = seen.insert(e.as_str(), i) {
            return Err(bad(
                at,
                format!("{e:?} is already listed at {}", index("events", first)),
            ));
        }
    }
    dns_label(
        &field("secret", "secret"),
        &spec.secret.secret,
        "secret name",
    )?;
    let mut events: Vec<&str> = seen.into_keys().collect();
    events.sort_unstable();

    let mut m = Map::new();
    m.insert("name".into(), Value::String(spec.name.clone()));
    m.insert("url".into(), Value::String(url));
    m.insert(
        "events".into(),
        Value::Array(
            events
                .into_iter()
                .map(|e| Value::String(e.into()))
                .collect(),
        ),
    );
    m.insert("secret".into(), secret_ref(&spec.secret.secret));
    Ok(Value::Object(m))
}

/// An absolute `https://` URL with a host, no user info and no fragment; returned with the
/// scheme and host lowercased.
fn url(path: &str, u: &str) -> Result<String> {
    if u.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err(bad(path, "must not contain spaces or control characters"));
    }
    let rest = match u.get(..8) {
        Some(s) if s.eq_ignore_ascii_case("https://") => &u[8..],
        _ => {
            return Err(bad(
                path,
                "must be an absolute https:// URL (cluster webhooks are HTTPS only)",
            ));
        }
    };
    if u.contains('#') {
        return Err(bad(path, "must not have a fragment ('#')"));
    }
    let end = rest.find(['/', '?']).unwrap_or(rest.len());
    let (authority, tail) = rest.split_at(end);
    if authority.contains('@') {
        return Err(bad(
            path,
            "must not contain user info; sign deliveries with the webhook secret instead",
        ));
    }
    if authority.is_empty() {
        return Err(bad(path, "needs a host"));
    }
    let (host, port) = if authority.starts_with('[') {
        match authority.split_once(']') {
            Some((h, p)) => {
                if h[1..].parse::<std::net::Ipv6Addr>().is_err()
                    || !(p.is_empty() || p.starts_with(':'))
                {
                    return Err(bad(path, "has a bad IPv6 host"));
                }
                (&authority[..h.len() + 1], p.strip_prefix(':'))
            }
            None => return Err(bad(path, "has a bad IPv6 host")),
        }
    } else {
        match authority.rsplit_once(':') {
            Some((h, p)) => (h, Some(p)),
            None => (authority, None),
        }
    };
    if !host.starts_with('[') {
        let ok = !host.is_empty()
            && host.len() <= 253
            && host.split('.').all(|l| {
                let b = l.as_bytes();
                !b.is_empty()
                    && b.len() <= 63
                    && b[0].is_ascii_alphanumeric()
                    && b[b.len() - 1].is_ascii_alphanumeric()
                    && b.iter().all(|c| c.is_ascii_alphanumeric() || *c == b'-')
            });
        if !ok {
            return Err(bad(path, format!("has a bad host {host:?}")));
        }
    }
    if let Some(p) = port
        && (p.is_empty()
            || !p.bytes().all(|b| b.is_ascii_digit())
            || p.parse::<u16>().map_or(true, |n| n == 0))
    {
        return Err(bad(path, "has a bad port (1-65535)"));
    }
    Ok(format!("https://{}{tail}", authority.to_ascii_lowercase()))
}
