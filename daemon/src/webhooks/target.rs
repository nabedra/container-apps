//! Where a cluster webhook may send (v2.md §7.4, §14; rubric SEC-040). The rule itself is
//! `v2::validate::webhook::TargetPolicy`; this builds it from the daemon's configuration and
//! the cluster's machines, applies it to a declared URL on the API node, and to the address a
//! host name resolves to at every delivery, so a name that points at a refused address (DNS
//! rebinding included) is never sent to: the request goes to the very address checked.

use crate::Result;
use crate::error::Error;
use crate::types::*;
use crate::v2::validate::webhook::TargetPolicy;
use std::collections::BTreeSet;
use std::net::{IpAddr, SocketAddr};

/// The policy of this daemon for the cluster in `state`: its own listen, advertise and proxy
/// admin ports, every machine's advertised port and addresses, and
/// `NodeConfig::allow_loopback_webhooks`.
pub(crate) fn policy(
    cfg: &crate::NodeConfig,
    state: &crate::state::StateReader,
) -> Result<TargetPolicy> {
    build(cfg, Some(state))
}

/// (1.2.5) [`policy`] on a machine that is in no cluster yet: the same rule, with only this
/// machine's own ports and address to refuse.
pub(crate) fn policy_before_cluster(cfg: &crate::NodeConfig) -> Result<TargetPolicy> {
    build(cfg, None)
}

fn build(
    cfg: &crate::NodeConfig,
    state: Option<&crate::state::StateReader>,
) -> Result<TargetPolicy> {
    let mut ports: BTreeSet<u16> = [cfg.listen.port(), cfg.caddy_admin.port()].into();
    let mut machines: BTreeSet<IpAddr> = BTreeSet::new();
    if let Some(a) = cfg.advertise {
        ports.insert(a.port());
        machines.insert(a.ip());
    }
    let mut page = PageRequest {
        limit: Some(1_000),
        page_token: None,
    };
    while let Some(state) = state {
        let p = state.machines(&page)?;
        for m in p.items {
            ports.insert(m.info.advertise.port());
            machines.insert(m.info.advertise.ip());
            machines.extend(m.info.addresses.iter().copied());
        }
        match p.next_page_token {
            Some(t) => page.page_token = Some(t),
            None => break,
        }
    }
    ports.remove(&0);
    let machines = machines
        .into_iter()
        .map(|ip| match ip {
            IpAddr::V6(v6) => v6.to_ipv4_mapped().map_or(ip, IpAddr::V4),
            v4 => v4,
        })
        .collect();
    Ok(TargetPolicy {
        allow_loopback: cfg.allow_loopback_webhooks,
        daemon_ports: ports,
        machines,
    })
}

/// A deploy of a cluster webhook: `invalid` at `url` when the declared URL names an address (or
/// `localhost`) the policy refuses.
pub(crate) fn check_declared(
    cfg: &crate::NodeConfig,
    state: &crate::state::StateReader,
    url: &str,
) -> Result<()> {
    policy(cfg, state)?.check_url("url", url)
}

/// Where a daemon-local webhook (v2.md §11.13, `nca webhook`) may send: the cluster rule
/// where it applies to a facility of this machine's own operator. Link-local and unspecified
/// addresses, IPv4 hosts written in another notation than dotted decimal, and the daemon's
/// own ports on loopback or on this machine's addresses stay refused. Loopback is allowed
/// (the cluster rule refuses it so a remote key cannot reach this machine's local services;
/// the local operator is already root here), and so is plain `http://` (v2.md §11.13).
pub(crate) fn local_policy(cfg: &crate::NodeConfig) -> TargetPolicy {
    let mut ports: BTreeSet<u16> = [cfg.listen.port(), cfg.caddy_admin.port()].into();
    let mut machines: BTreeSet<IpAddr> = BTreeSet::new();
    if let Some(a) = cfg.advertise {
        ports.insert(a.port());
        machines.insert(a.ip());
    }
    if !cfg.listen.ip().is_unspecified() {
        machines.insert(cfg.listen.ip());
    }
    ports.remove(&0);
    let machines = machines
        .into_iter()
        .map(|ip| match ip {
            IpAddr::V6(v6) => v6.to_ipv4_mapped().map_or(ip, IpAddr::V4),
            v4 => v4,
        })
        .collect();
    TargetPolicy {
        allow_loopback: true,
        daemon_ports: ports,
        machines,
    }
}

/// A daemon-local webhook's URL: absolute `http://` or `https://` with a host, no user info,
/// no fragment, and a host [`local_policy`] does not refuse; `invalid` at `url` otherwise. A
/// host name passes here and is checked on the address it resolves to at every delivery.
pub(crate) fn check_local_url(policy: &TargetPolicy, url: &str) -> Result<()> {
    let bad = |why: String| Error::invalid_at("url", why);
    if url.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err(bad("must not contain spaces or control characters".into()));
    }
    if url.contains('#') {
        return Err(bad("must not have a fragment ('#')".into()));
    }
    let uri: axum::http::Uri = url
        .parse()
        .map_err(|_| bad("must be an absolute http:// or https:// URL".into()))?;
    let default_port = match uri.scheme_str() {
        Some(s) if s.eq_ignore_ascii_case("https") => 443,
        Some(s) if s.eq_ignore_ascii_case("http") => 80,
        _ => return Err(bad("must be an absolute http:// or https:// URL".into())),
    };
    let authority = uri.authority().ok_or_else(|| bad("needs a host".into()))?;
    if authority.as_str().contains('@') {
        return Err(bad(
            "must not contain user info; sign deliveries with the webhook secret instead".into(),
        ));
    }
    let host = authority
        .host()
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_ascii_lowercase();
    if host.is_empty() {
        return Err(bad("needs a host".into()));
    }
    let port = match uri.port_u16() {
        Some(0) => return Err(bad("has a bad port (1-65535)".into())),
        Some(p) => p,
        None => default_port,
    };
    let ip = if let Ok(ip) = host.parse::<IpAddr>() {
        ip
    } else if host == "localhost" || host.ends_with(".localhost") {
        IpAddr::V4(std::net::Ipv4Addr::LOCALHOST)
    } else {
        let last = host.rsplit('.').next().unwrap_or(&host);
        let numeric = !last.is_empty() && last.bytes().all(|b| b.is_ascii_digit());
        let hex = last
            .strip_prefix("0x")
            .is_some_and(|h| h.bytes().all(|b| b.is_ascii_hexdigit()));
        if numeric || hex {
            return Err(bad(format!(
                "host {host:?} is neither a host name nor a dotted-decimal IPv4 address (a host name's last label is not numeric)"
            )));
        }
        return Ok(());
    };
    match policy.refusal(ip, port) {
        Some(why) => Err(bad(format!(
            "host {host} {why}; a webhook cannot target it"
        ))),
        None => Ok(()),
    }
}

/// The address a delivery connects to: the first resolved address the policy allows. When
/// every one is refused the delivery fails with the reason (no request is sent; the attempt
/// counts and is retried on the usual backoff, then dead-lettered like any failure).
pub(super) fn pick(
    policy: &TargetPolicy,
    to: super::Receiver,
    host: &str,
    addrs: impl IntoIterator<Item = SocketAddr>,
) -> Result<SocketAddr> {
    let mut first_refusal = None;
    for addr in addrs {
        match policy.refusal(addr.ip(), addr.port()) {
            None => return Ok(addr),
            Some(why) => {
                first_refusal.get_or_insert((addr, why));
            }
        }
    }
    match first_refusal {
        Some((addr, why)) => Err(Error::invalid(format!(
            "{to} host {host} resolves to {addr}, which {why}; {}",
            match to {
                super::Receiver::Webhook => "not delivered (a webhook cannot target it)",
                super::Receiver::Website => "not called",
            }
        ))),
        None => Err(Error::unavailable(format!("{to} host has no address"))),
    }
}
