//! (1.2.2) Which machines behind the loaded routes this ingress machine can reach.
//!
//! The proxy's resolver lists the ready pods the cluster state holds, so after a crash, a power
//! loss or a cut between this machine and another one it lists that machine's pods until the
//! leader commits the machine unreachable (60 s without contact), and for a cut the others do
//! not share, never. Caddy passes over a pod it just failed to reach (`proxy::proxy_route`), but
//! only for some seconds, and it learns it once per pod, each time from requests that waited for
//! the dial timeout.
//!
//! So on an ingress machine this task probes every other machine that hosts a ready pod of a
//! loaded route, once per [`PROBE_INTERVAL`]: a TCP connection to [`PROBE_PORT`] at that
//! machine's bridge gateway. The connection takes the overlay route with the same inner source
//! (this machine's gateway) as the proxy's connections to the pods, and costs one handshake per
//! machine, however many pods it hosts. The receiving machine refuses that port at its gateway
//! from the overlay with a TCP reset (`net::policy::gateway_ingress`, input hook, which no
//! rule for pod traffic sees); a connection, a reset or a refusal means reachable. [`MISSES`]
//! probes in a row without an answer within [`PROBE_TIMEOUT`] make the machine unreachable: the
//! proxy leaves its pods out of every route that keeps another pod (`Proxy::leave_out`), and one
//! answer brings them back. Nothing else changes: not the cluster state, not the loaded routes.
//!
//! The numbers: the timeout is the proxy's dial timeout, so a machine that cannot answer a
//! handshake within it fails the proxy's tries as well. Two misses, not one, so that one lost
//! packet (the kernel resends a SYN only after 1 s) or one late answer leaves nothing out; and
//! the reset comes from the receiving kernel, not from a process that a busy machine holds up.
//! After a crash the second miss comes within 3 s; the resolver serves the new file within
//! 0.1 s and the proxy looks it up again within 0.5 s.

use super::MachineContext;
use crate::types::*;
use std::collections::{BTreeMap, BTreeSet};
use std::net::{IpAddr, SocketAddr};
use std::time::Duration;

/// How often each machine is probed.
const PROBE_INTERVAL: Duration = Duration::from_secs(1);
/// How long a probe waits for an answer (the proxy's dial timeout).
const PROBE_TIMEOUT: Duration = Duration::from_secs(1);
/// Probes in a row without an answer that make a machine unreachable.
const MISSES: u32 = 2;
/// The port probed at a machine's bridge gateway: refused there from the overlay on every
/// machine (`net::policy::gateway_ingress`).
const PROBE_PORT: u16 = 80;

/// Probes the machines behind the loaded routes and tells the proxy which to leave out.
pub(super) async fn run(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let mut timer = tokio::time::interval(PROBE_INTERVAL);
    timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    // Machine -> (its block, misses in a row).
    let mut machines: BTreeMap<MachineId, (Ipv4Net, u32)> = BTreeMap::new();
    let mut applied: BTreeSet<Ipv4Net> = BTreeSet::new();
    loop {
        tokio::select! {
            _ = timer.tick() => {}
            _ = shutdown.changed() => return,
        }
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        let targets = ctx
            .view
            .current()
            .map(|v| targets(&v, &ctx.wake.routes()))
            .unwrap_or_default();
        machines.retain(|m, _| targets.contains_key(m));
        let mut probes = tokio::task::JoinSet::new();
        for (&machine, &block) in &targets {
            probes.spawn(async move { (machine, block, answers(block).await) });
        }
        while let Some(done) = probes.join_next().await {
            let Ok((machine, block, answered)) = done else {
                continue;
            };
            let (b, misses) = machines.entry(machine).or_insert((block, 0));
            *b = block;
            if answered {
                if *misses >= MISSES {
                    tracing::info!(%machine, "the machine answers over the overlay again; the proxy sends requests to its pods");
                }
                *misses = 0;
            } else {
                *misses += 1;
                if *misses == MISSES {
                    tracing::warn!(%machine, "the machine does not answer over the overlay; the proxy leaves its pods out of each route that has another pod");
                }
            }
        }
        let unreachable: BTreeSet<Ipv4Net> = machines
            .values()
            .filter(|(_, misses)| *misses >= MISSES)
            .map(|(block, _)| *block)
            .collect();
        if unreachable != applied {
            match ctx.proxy.leave_out(&unreachable).await {
                Ok(()) => applied = unreachable,
                Err(e) => tracing::warn!(error = %e, "cannot update the proxy's upstreams"),
            }
        }
    }
}

/// The other machines that host a ready pod of `routes` (the loaded ones), with their blocks;
/// none when this machine is no ingress machine.
fn targets(view: &View, routes: &[ResolvedRoute]) -> BTreeMap<MachineId, Ipv4Net> {
    let mut out = BTreeMap::new();
    if !crate::proxy::is_ingress(&view.record) {
        return out;
    }
    let own = view.record.block.trunc();
    let remote: BTreeSet<std::net::Ipv4Addr> = routes
        .iter()
        .flat_map(|r| {
            r.upstreams
                .iter()
                .chain(r.trial.iter().flat_map(|(_, pods)| pods))
        })
        .filter_map(|u| match u.ip() {
            IpAddr::V4(ip) if !own.contains(&ip) => Some(ip),
            _ => None,
        })
        .collect();
    if remote.is_empty() {
        return out;
    }
    for p in view.peers.iter().filter(|p| p.machine != view.machine) {
        let block = p.block.trunc();
        if remote
            .range(block.network()..=block.broadcast())
            .next()
            .is_some()
        {
            out.insert(p.machine, block);
        }
    }
    out
}

/// Whether the machine of `block` answers a connection to its gateway within the timeout.
async fn answers(block: Ipv4Net) -> bool {
    let addr = SocketAddr::new(IpAddr::V4(crate::net::gateway(block)), PROBE_PORT);
    match tokio::time::timeout(PROBE_TIMEOUT, tokio::net::TcpStream::connect(addr)).await {
        Ok(Ok(_)) => true,
        Ok(Err(e)) => matches!(
            e.kind(),
            std::io::ErrorKind::ConnectionRefused | std::io::ErrorKind::ConnectionReset
        ),
        Err(_) => false,
    }
}
