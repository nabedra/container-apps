//! A service address exists only at the caller's bridge. The app incarnation
//! supplies its address across sleeps, IP reuse, restarts and template changes.
//! Only a primary TCP grant replaces the ordinary service A record. Slot
//! addresses and UDP-only callers continue to use pod addresses.

use crate::types::*;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::net::{Ipv4Addr, SocketAddrV4};
use std::sync::Arc;

pub(crate) const KEY: &str = "private_services";

/// All hosts choose the same service space from immutable cluster settings.
/// Prefer reserved unicast space, then benchmarking or shared space if a
/// custom pod CIDR already covers the entire reserved block.
pub(super) fn range(cidr: Ipv4Net) -> Ipv4Net {
    let primary = Ipv4Net::new_assert(Ipv4Addr::new(240, 0, 0, 0), 5);
    [
        primary,
        Ipv4Net::new_assert(Ipv4Addr::new(248, 0, 0, 0), 6),
        Ipv4Net::new_assert(Ipv4Addr::new(198, 18, 0, 0), 15),
        Ipv4Net::new_assert(Ipv4Addr::new(100, 64, 0, 0), 10),
    ]
    .into_iter()
    .find(|r| !cidr.contains(&r.network()) && !r.contains(&cidr.network()))
    .unwrap_or(primary)
}

// Gateway traffic is otherwise external ingress. Identify a relay's SYN
// across WireGuard by its DSCP, then both directions by the grant's mark.
// The tag grants no access: the source must be a permitted peer gateway.
pub(crate) const DSCP: u32 = 1;
pub(super) const TAG: u32 = 0xfc00_0000;

pub(super) fn relay_mark(id: u32) -> u32 {
    TAG | id
}

pub(super) fn public_mark(id: u32) -> u32 {
    if id & TAG == TAG {
        id ^ 0x8000_0000
    } else {
        id
    }
}

#[derive(Clone, Copy, Serialize, Deserialize)]
pub(crate) struct Service {
    pub incarnation: u64,
    pub port: u16,
}

impl Service {
    fn address(self, pool: Ipv4Net) -> Ipv4Addr {
        let hosts = u32::from(pool.hostmask()) - 1;
        let offset = self.incarnation.saturating_sub(1) % u64::from(hosts);
        Ipv4Addr::from(u32::from(pool.network()) + 1 + offset as u32)
    }
}

pub(crate) fn permits(c: &Connection, source: &str, target: &str, port: u16) -> bool {
    c.source == source
        && c.target == target
        && c.protocol == Protocol::Tcp
        && (c.ports.is_empty() || c.ports.contains(&port))
        && c.name.as_deref() == Some(&format!("grant:{source}:{target}:tcp"))
}

pub(crate) type Flow = (Ipv4Addr, SocketAddrV4);

pub(crate) struct Grant {
    pub app: String,
    pub source: PrivateWake,
    pub ready: Arc<Vec<SocketAddrV4>>,
    pub expires_at: Option<Millis>,
}

/// The caller side of the network policy. Empty for views from older voters.
#[derive(Default)]
pub struct Policy {
    pub(crate) boxes: super::sandboxes::Projection,
    pub(crate) listener: Option<u16>,
    pub(crate) grants: BTreeMap<Flow, Grant>,
    pub(super) udp: BTreeMap<Flow, Ipv4Addr>,
}

pub(super) fn services(view: &View) -> BTreeMap<String, Service> {
    view.extra
        .get(KEY)
        .and_then(|v| serde_json::from_value(v.clone()).ok())
        .unwrap_or_default()
}

impl Policy {
    pub(crate) fn of(view: &View) -> Self {
        let mut policy = Self {
            boxes: super::sandboxes::Projection::of(view),
            ..Self::default()
        };
        let services = services(view);
        if services.is_empty() {
            return policy;
        }
        let mut callers = HashMap::<_, Vec<_>>::new();
        for a in &view.allocations {
            let r = &a.record;
            if r.state == AllocationState::Active
                && r.machine == view.machine
                && view.record.block.contains(&r.ip)
            {
                callers
                    .entry(super::network_owner(&r.instance))
                    .or_default()
                    .push(r);
            }
        }
        let mut ready = HashMap::<_, Vec<SocketAddrV4>>::new();
        for e in &view.endpoints {
            if e.ready
                && e.instance.pod == "main"
                && services.contains_key(&e.instance.app)
                && let [port] = e.ports.as_slice()
                && *port != 0
            {
                ready
                    .entry(e.instance.app.as_str())
                    .or_default()
                    .push(SocketAddrV4::new(e.ip, *port));
            }
        }
        let ready: HashMap<_, _> = ready
            .into_iter()
            .map(|(a, ips)| (a, Arc::new(ips)))
            .collect();
        let udp: BTreeSet<_> = view
            .connections
            .iter()
            .filter(|c| c.protocol == Protocol::Udp)
            .map(|c| (&c.source, &c.target))
            .collect();
        let expires =
            |app: &str| crate::machine::view::app_runtime(view, app).and_then(|run| run.expires_at);
        let mut collisions = BTreeSet::new();
        let pool = range(view.settings.pod_cidr);
        for c in &view.connections {
            let Some(service) = services.get(&c.target) else {
                continue;
            };
            let Some(local) = callers.get(c.source.as_str()) else {
                continue;
            };
            if !permits(c, &c.source, &c.target, service.port) {
                continue;
            }
            let vip = service.address(pool);
            if view.settings.pod_cidr.contains(&vip) {
                continue;
            }
            let destination = SocketAddrV4::new(vip, service.port);
            let backends = ready.get(c.target.as_str()).cloned().unwrap_or_default();
            for caller in local {
                let key = (caller.ip, destination);
                // After a full cycle of the address space, never conflate
                // two grants or route a packet to the wrong service.
                if policy.grants.contains_key(&key) {
                    collisions.insert(key);
                    continue;
                }
                let expires_at = expires(&caller.instance.app)
                    .into_iter()
                    .chain(expires(&c.target))
                    .min();
                let source = PrivateWake {
                    machine: view.machine,
                    instance: caller.instance.clone(),
                    allocated_at: caller.allocated_at,
                    incarnation: service.incarnation,
                    port: service.port,
                };
                policy.grants.insert(
                    key,
                    Grant {
                        app: c.target.clone(),
                        source,
                        ready: backends.clone(),
                        expires_at,
                    },
                );
                // A caller can have both TCP and UDP grants for one name.
                // UDP still goes directly through the normal forward policy
                // and never causes a wake.
                if udp.contains(&(&c.source, &c.target))
                    && let Some(addr) = backends.iter().find(|a| a.port() == service.port)
                {
                    policy.udp.insert(key, *addr.ip());
                }
            }
        }
        for key in collisions {
            policy.grants.remove(&key);
            policy.udp.remove(&key);
        }
        policy
    }
}
