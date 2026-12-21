//! In-process SWIM reviews on the simulated wire: `Sim` runs `n` real SWIM cores over a seeded
//! lossy network (latency 1-3 ticks), and `support/swim_review.rs` drives it (SCA-001 to SCA-004,
//! all `#[ignore]`d manual reviews, and the wire-format test `legacy_sync_wire`, which runs by
//! default). The harness is the one that `t2_membership_faults.rs` carried until that file, whose
//! five-node cluster test cannot start a cluster any more, was removed.
//!
//! Run: `cg test --locked --features integration-faults --test swim_review`.

#![cfg(feature = "integration-faults")]

mod support;
#[cfg(feature = "integration-faults")]
#[path = "support/swim_review.rs"]
mod swim_review;

use nabedra_container_apps::swim::{Input, Liveness, Member, Message, Output, Swim, SwimConfig};
use nabedra_container_apps::types::*;
use std::collections::{BTreeMap, VecDeque};
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use support::*;

const PERIOD_MS: u64 = 100;
const TICK_MS: u64 = 20;
type ProbeTag = (usize, u64);

struct WireMessage {
    at: u64,
    destination: usize,
    source: SocketAddr,
    message: Message,
    probe: Option<ProbeTag>,
}

fn sim_cfg() -> SwimConfig {
    SwimConfig {
        period_ms: PERIOD_MS,
        probe_timeout_ms: 40,
        indirect_probes: 3,
        suspicion_periods: 6,
        piggyback: 8,
    }
}

fn sim_addr(i: usize) -> SocketAddr {
    SocketAddr::new(
        IpAddr::V4(Ipv4Addr::new(10, (i >> 16) as u8, (i >> 8) as u8, i as u8)),
        7400,
    )
}

/// `n` SWIM cores over a simulated network: latency 1–3 ticks, loss `loss`, seeded.
struct Sim {
    nodes: Vec<Swim>,
    alive: Vec<bool>,
    by_addr: BTreeMap<SocketAddr, usize>,
    queue: VecDeque<WireMessage>,
    rng: Rng,
    tick: u64,
    loss: f64,
    sent: u64,
    /// For each node, the latest liveness it holds for each member it reported a change on.
    views: Vec<BTreeMap<MachineId, Liveness>>,
    #[cfg(feature = "integration-faults")]
    review: Option<swim_review::Observation>,
}

impl Sim {
    fn new(n: usize, seed: u64) -> Sim {
        Self::with_config(n, seed, sim_cfg())
    }

    fn with_config(n: usize, seed: u64, config: SwimConfig) -> Sim {
        let mut nodes = Vec::with_capacity(n);
        let mut by_addr = BTreeMap::new();
        for i in 0..n {
            let me = Member {
                id: MachineId(i as u64 + 1),
                addr: sim_addr(i),
                incarnation: 0,
                liveness: Liveness::Alive,
            };
            nodes.push(Swim::new(config.clone(), me, seed.wrapping_add(i as u64)));
            by_addr.insert(sim_addr(i), i);
        }
        let mut sim = Sim {
            nodes,
            alive: vec![true; n],
            by_addr,
            queue: VecDeque::new(),
            rng: Rng::new(seed),
            tick: 0,
            loss: 0.0,
            sent: 0,
            views: vec![BTreeMap::new(); n],
            #[cfg(feature = "integration-faults")]
            review: None,
        };
        // Every member learns every other one out of band (as from the view), then joins.
        for i in 0..n {
            for j in 0..n {
                if i != j {
                    let m = Member {
                        id: MachineId(j as u64 + 1),
                        addr: sim_addr(j),
                        incarnation: 0,
                        liveness: Liveness::Alive,
                    };
                    let out = sim.nodes[i].step(0, Input::Hint { member: m });
                    sim.handle(i, out, None);
                }
            }
            let seeds = vec![sim_addr((i + 1) % n)];
            let out = sim.nodes[i].step(0, Input::Join { seeds });
            sim.handle(i, out, None);
        }
        sim
    }

    fn handle(&mut self, from: usize, out: Vec<Output>, parent: Option<ProbeTag>) {
        for o in out {
            match o {
                Output::Send {
                    to,
                    #[allow(unused_mut)]
                    mut message,
                } => {
                    self.sent += 1;
                    let Some(&dst) = self.by_addr.get(&to) else {
                        continue;
                    };
                    let probe = parent.or_else(|| match &message {
                        Message::Ping { seq, .. } | Message::PingReq { seq, .. } => {
                            Some((from, *seq))
                        }
                        _ => None,
                    });
                    #[cfg(feature = "integration-faults")]
                    if let Some(review) = self.review.as_mut() {
                        review.on_send(self.tick, from, dst, &self.alive, probe, &mut message);
                    }
                    if self.rng.chance(self.loss) {
                        continue;
                    }
                    let at = self.tick + 1 + self.rng.below(3);
                    self.queue.push_back(WireMessage {
                        at,
                        destination: dst,
                        source: sim_addr(from),
                        message,
                        probe,
                    });
                }
                Output::Changed(ev) => {
                    #[cfg(feature = "integration-faults")]
                    if let Some(review) = self.review.as_mut() {
                        review.on_change(self.tick, from, &ev.member, &self.alive);
                    }
                    self.views[from].insert(ev.member.id, ev.member.liveness);
                }
            }
        }
    }

    /// One tick: deliver due messages, then tick every live node.
    fn step(&mut self) {
        self.tick += 1;
        let now = self.tick * TICK_MS;
        let mut later = VecDeque::new();
        let due: Vec<_> = std::mem::take(&mut self.queue).into_iter().collect();
        for packet in due {
            if packet.at > self.tick {
                later.push_back(packet);
            } else if self.alive[packet.destination] {
                let to = packet.destination;
                #[cfg(feature = "integration-faults")]
                if let Some(review) = self.review.as_mut() {
                    review.on_receive(self.tick, to, &self.nodes[to], &packet.message);
                }
                let out = self.nodes[to].step(
                    now,
                    Input::Receive {
                        from: packet.source,
                        message: packet.message,
                    },
                );
                self.handle(to, out, packet.probe);
            }
        }
        self.queue.extend(later);
        for i in 0..self.nodes.len() {
            if self.alive[i] {
                let out = self.nodes[i].step(now, Input::Tick);
                self.handle(i, out, None);
            }
        }
    }

    fn periods(&mut self, p: u64) {
        for _ in 0..(p * PERIOD_MS / TICK_MS) {
            self.step();
        }
    }

    /// Live nodes that consider `id` dead (or left).
    fn removed_by(&self, id: MachineId) -> usize {
        (0..self.nodes.len())
            .filter(|i| self.alive[*i])
            .filter(|i| {
                matches!(
                    self.views[*i].get(&id),
                    Some(Liveness::Dead | Liveness::Left)
                )
            })
            .count()
    }
}
