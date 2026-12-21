//! Owner: P2a. Validation and normalization of `Webhook` (v2.md §7.4; plan `webhooks.md`).
//!
//! Order in which failures are reported: `name`, `url`, `events` (empty, then each
//! `events[i]`: format, then duplicate), `secret.secret`. The secret existing is checked at
//! commit by the state machine.
//!
//! Where a webhook may send (SEC-040): never to a link-local address (the cloud metadata
//! service included) or the unspecified address, refused here for any URL that names one;
//! never to loopback or `localhost`, and never to a port of the daemon itself on a machine of
//! the cluster, refused on the API node with a [`TargetPolicy`] built from the daemon's
//! configuration and the machine list (`webhooks::target`). A host name is checked again on
//! the address it resolves to at every delivery. Private ranges are allowed.

use super::{bad, dns_label, event_pattern, field, index, secret_ref};
use crate::error::Result;
use crate::v2::wire;
use serde_json::{Map, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::net::{IpAddr, Ipv4Addr};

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
    m.insert("url".into(), Value::String(url.normalized));
    m.insert(
        "events".into(),
        Value::Array(
            events
                .into_iter()
                .map(|e| Value::String(e.into()))
                .collect(),
        ),
    );
    if spec.infrastructure {
        crate::v3::validate_patterns(
            &spec
                .events
                .iter()
                .cloned()
                .map(Value::from)
                .collect::<Vec<_>>(),
            true,
        )?;
    }
    m.insert("infrastructure".into(), Value::from(spec.infrastructure));
    m.insert("secret".into(), secret_ref(&spec.secret.secret));
    Ok(Value::Object(m))
}

/// (1.2.3) A `UsageWebhook` URL under the same rules as a `Webhook` URL: the normalized form.
pub(crate) fn https_url(path: &str, u: &str) -> Result<String> {
    url(path, u).map(|u| u.normalized)
}

/// A checked webhook URL.
struct Url {
    /// Scheme and host lowercased.
    normalized: String,
    /// Lowercase, IPv6 literals without brackets.
    host: String,
    /// The explicit port, else 443.
    port: u16,
}

/// An absolute `https://` URL with a host, no user info and no fragment, whose host is not a
/// link-local or unspecified address and not an IPv4 address in another notation than dotted
/// decimal (`127.1`, `2130706433`, `0x7f.0.0.1` reach loopback through the resolver).
fn url(path: &str, u: &str) -> Result<Url> {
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
    let port = match port {
        None => 443,
        Some(p) => match p.parse::<u16>() {
            Ok(n) if n != 0 && p.bytes().all(|b| b.is_ascii_digit()) => n,
            _ => return Err(bad(path, "has a bad port (1-65535)")),
        },
    };
    let host = host
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_ascii_lowercase();
    match host_kind(&host) {
        Host::Address(ip) => {
            if let Some(why) = always_refused(ip) {
                return Err(refused(path, &host, why));
            }
        }
        Host::Loopback | Host::Name => {}
        Host::OtherIpv4Notation => {
            return Err(bad(
                path,
                format!(
                    "host {host:?} is neither a host name nor a dotted-decimal IPv4 address (a host name's last label is not numeric)"
                ),
            ));
        }
    }
    Ok(Url {
        normalized: format!("https://{}{tail}", authority.to_ascii_lowercase()),
        host,
        port,
    })
}

fn refused(path: &str, host: &str, why: &str) -> crate::Error {
    bad(
        path,
        format!("host {host} {why}; a webhook cannot target it"),
    )
}

/// What a URL's host (lowercase, no brackets) names.
enum Host {
    /// An IP literal.
    Address(IpAddr),
    /// `localhost` or a name under `.localhost` (RFC 6761: always loopback).
    Loopback,
    /// A host name, checked on the address it resolves to at delivery.
    Name,
    /// A name the resolver reads as an IPv4 address (`127.1`, `2130706433`, `0x7f.1`).
    OtherIpv4Notation,
}

fn host_kind(host: &str) -> Host {
    if let Ok(ip) = host.parse::<IpAddr>() {
        return Host::Address(canonical(ip));
    }
    if host == "localhost" || host.ends_with(".localhost") {
        return Host::Loopback;
    }
    let last = host.rsplit('.').next().unwrap_or(host);
    let numeric = !last.is_empty() && last.bytes().all(|b| b.is_ascii_digit());
    let hex = last
        .strip_prefix("0x")
        .is_some_and(|h| h.bytes().all(|b| b.is_ascii_hexdigit()));
    if numeric || hex {
        Host::OtherIpv4Notation
    } else {
        Host::Name
    }
}

/// An IPv4-mapped IPv6 address (`::ffff:a.b.c.d`) as the IPv4 address it reaches.
fn canonical(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map_or(ip, IpAddr::V4),
        v4 => v4,
    }
}

/// Why `ip` is refused whatever the configuration: the unspecified address (it reaches this
/// machine) and link-local addresses (169.254.0.0/16, fe80::/10: the cloud metadata service).
fn always_refused(ip: IpAddr) -> Option<&'static str> {
    match canonical(ip) {
        IpAddr::V4(v4) if v4.is_unspecified() => Some("is the unspecified address"),
        IpAddr::V4(v4) if v4.is_link_local() => {
            Some("is a link-local address (where the cloud metadata service answers)")
        }
        IpAddr::V6(v6) if v6.is_unspecified() => Some("is the unspecified address"),
        IpAddr::V6(v6) if v6.segments()[0] & 0xffc0 == 0xfe80 => {
            Some("is a link-local address (where the cloud metadata service answers)")
        }
        _ => None,
    }
}

/// The ports of the daemon itself in a default install: admin API and peer RPC (7400) and the
/// ingress proxy's admin API (2019). They are refused on loopback and on cluster machines
/// whatever ports this machine is configured with, as are the configured ones.
pub const DEFAULT_DAEMON_PORTS: [u16; 2] = [7400, 2019];

/// The configuration- and cluster-dependent half of the webhook target rule (SEC-040), built
/// by `webhooks::target` from `NodeConfig` and the machine list; [`Self::refusal`] is the
/// whole rule for one address.
#[derive(Clone, Debug, Default)]
pub struct TargetPolicy {
    /// `NodeConfig::allow_loopback_webhooks` (off in production; in-process tests deliver to
    /// loopback receivers). Even with it, the daemon's own ports stay refused.
    pub allow_loopback: bool,
    /// The daemon's own ports: [`DEFAULT_DAEMON_PORTS`], this machine's listen, advertise and
    /// proxy admin ports, and the advertised port of every machine.
    pub daemon_ports: BTreeSet<u16>,
    /// Every address of every machine of the cluster (IPv4-mapped addresses as IPv4).
    pub machines: BTreeSet<IpAddr>,
}

impl TargetPolicy {
    /// Why a request to `ip:port` is refused, or `None` when it may be sent.
    pub fn refusal(&self, ip: IpAddr, port: u16) -> Option<&'static str> {
        let ip = canonical(ip);
        if let Some(why) = always_refused(ip) {
            return Some(why);
        }
        let daemon_port = self.daemon_ports.contains(&port) || DEFAULT_DAEMON_PORTS.contains(&port);
        if ip.is_loopback() {
            if !self.allow_loopback {
                return Some("is a loopback address (this machine)");
            }
            if daemon_port {
                return Some("is this machine, on a port of the daemon itself");
            }
        }
        if daemon_port && self.machines.contains(&ip) {
            return Some("is a machine of this cluster, on a port of the daemon itself");
        }
        None
    }

    /// The rule for a declared URL (already valid, [`normalized`]): `invalid` at `path` when
    /// its host is an address (or `localhost`) the rule refuses. A host name passes here and
    /// is checked on the address it resolves to at delivery.
    pub fn check_url(&self, path: &str, u: &str) -> Result<()> {
        let url = url(path, u)?;
        let ip = match host_kind(&url.host) {
            Host::Address(ip) => ip,
            Host::Loopback => IpAddr::V4(Ipv4Addr::LOCALHOST),
            Host::Name | Host::OtherIpv4Notation => return Ok(()),
        };
        match self.refusal(ip, url.port) {
            Some(why) => Err(refused(path, &url.host, why)),
            None => Ok(()),
        }
    }
}
