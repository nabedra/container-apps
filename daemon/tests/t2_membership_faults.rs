//! T2 `membership_faults` (plan, Tests): five real nodes: partition one (suspected, then
//! unreachable, voters unchanged), heal (refutes, alive). Then 2,000 members on the I/O-free
//! SWIM core over a seeded lossy network: a crash is detected everywhere within a bounded
//! number of periods, 20 % loss causes no false removal, and messages per member per period
//! stay under a fixed bound that does not depend on size.
//! Guarantee: G12. Prints benchmark P3 on `bench:` lines.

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
                        message = review.wire(dst, message);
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
                #[cfg(feature = "integration-faults")]
                let join_response = matches!(
                    &packet.message,
                    Message::SyncPage { .. } | Message::Roster { .. }
                );
                let out = self.nodes[to].step(
                    now,
                    Input::Receive {
                        from: packet.source,
                        message: packet.message,
                    },
                );
                #[cfg(feature = "integration-faults")]
                if join_response && let Some(review) = self.review.as_mut() {
                    review.on_join_completion(self.tick, to, &self.nodes[to]);
                }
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

    fn any_false_removal(&self) -> Option<(usize, MachineId)> {
        for (i, v) in self.views.iter().enumerate() {
            if !self.alive[i] {
                continue;
            }
            for (id, l) in v {
                let j = (id.0 - 1) as usize;
                if self.alive[j] && matches!(l, Liveness::Dead | Liveness::Left) {
                    return Some((i, *id));
                }
            }
        }
        None
    }
}

/// Messages per member per period over `p` periods of steady state.
fn message_rate(n: usize, seed: u64, p: u64) -> f64 {
    let mut s = Sim::new(n, seed);
    s.periods(5);
    let before = s.sent;
    s.periods(p);
    (s.sent - before) as f64 / n as f64 / p as f64
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn membership_faults() {
    // ── five real nodes ──
    let mut c = Cluster::new(2).await;
    for _ in 0..5 {
        c.add_node(NodeOpts::default()).await;
    }
    c.init(0).await;
    for i in 1..5 {
        c.join(i).await;
    }
    let voters = c.wait_voters(3).await;
    let victim = (0..5)
        .find(|i| !voters.contains(&c.nodes[*i].id()))
        .expect("a member that is not a voter");
    let vid = c.nodes[victim].id();
    let observer = (0..5).find(|i| *i != victim).unwrap();

    c.partition(victim);
    wait_for(SHORT, "the partitioned member is suspected", || {
        let l = c.nodes[observer].cluster().swim.liveness(vid);
        async move { matches!(l, Some(Liveness::Suspect | Liveness::Dead)) }
    })
    .await;
    let admin = c.admin_of(observer);
    wait_for(
        LONG,
        "the partitioned member is committed unreachable",
        || {
            let a = admin.clone();
            async move { a.machine(vid).await.map(|m| !m.reachable).unwrap_or(false) }
        },
    )
    .await;
    let mut now_voters = c.voters().await;
    let mut was = voters.clone();
    was.sort();
    now_voters.sort();
    assert_eq!(
        now_voters, was,
        "NoVoterChangeFromHintAlone: voters changed on a partition"
    );

    c.heal(victim);
    wait_for(LONG, "the healed member refutes and is alive again", || {
        let l = c.nodes[observer].cluster().swim.liveness(vid);
        async move { l == Some(Liveness::Alive) }
    })
    .await;
    wait_for(LONG, "the healed member is committed reachable", || {
        let a = admin.clone();
        async move { a.machine(vid).await.map(|m| m.reachable).unwrap_or(false) }
    })
    .await;
    c.shutdown_all().await;

    // ── 2,000 members on the I/O-free core ──
    let n = 2_000;
    let seed = 0x5713_2026;
    let cfg = sim_cfg();
    let mut s = Sim::new(n, seed);
    s.periods(10);
    assert_eq!(s.any_false_removal(), None, "false removal without loss");

    // 20 % loss for 30 periods: suspicion and refutation, never a removal.
    s.loss = 0.20;
    s.periods(30);
    assert_eq!(
        s.any_false_removal(),
        None,
        "20 % loss caused a false removal"
    );
    s.loss = 0.0;
    s.periods(cfg.suspicion_periods as u64 + 2);

    // A crash is detected everywhere within a bound.
    let crashed = 1_234usize;
    let cid = MachineId(crashed as u64 + 1);
    s.alive[crashed] = false;
    let bound = cfg.suspicion_periods as u64 + 3 * (n as f64).log2().ceil() as u64 + 5;
    let mut detected = None;
    for p in 1..=bound {
        s.periods(1);
        if s.removed_by(cid) == n - 1 {
            detected = Some(p);
            break;
        }
    }
    let detected = detected.unwrap_or_else(|| {
        panic!(
            "crash not detected everywhere within {bound} periods ({} of {})",
            s.removed_by(cid),
            n - 1
        )
    });
    assert_eq!(
        s.any_false_removal(),
        None,
        "a live member was removed with the crash"
    );

    // Messages per member per period: bounded, and independent of size.
    let bound_rate = (2 + 4 * cfg.indirect_probes) as f64;
    let rate_small = message_rate(200, seed, 20);
    let rate_large = message_rate(n, seed, 20);
    println!(
        "bench: P3 swim members={n} crash_detected_everywhere_periods={detected} bound={bound}"
    );
    println!(
        "bench: P3 swim messages_per_member_per_period n=200:{rate_small:.2} n={n}:{rate_large:.2} bound={bound_rate}"
    );
    assert!(
        rate_large <= bound_rate,
        "{rate_large} messages per member per period"
    );
    assert!(
        rate_large <= rate_small * 1.5 + 0.5,
        "messages per member grow with size: {rate_small} at 200, {rate_large} at {n}"
    );
}
