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
    loop {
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

/// `PUT /v2/webhooks/{name}`: `invalid` at `url` when the declared URL names an address (or
/// `localhost`) the policy refuses.
pub(crate) fn check_declared(
    cfg: &crate::NodeConfig,
    state: &crate::state::StateReader,
    url: &str,
) -> Result<()> {
    policy(cfg, state)?.check_url("url", url)
}

/// The address a delivery connects to: the first resolved address the policy allows. When
/// every one is refused the delivery fails with the reason (no request is sent; the attempt
/// counts and is retried on the usual backoff, then dead-lettered like any failure).
pub(super) fn pick(
    policy: &TargetPolicy,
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
            "webhook host {host} resolves to {addr}, which {why}; not delivered (a webhook cannot target it)"
        ))),
        None => Err(Error::unavailable("webhook host has no address")),
    }
}
