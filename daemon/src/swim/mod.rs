//! Owner: B. Plan: Decisions ("Membership"), Architecture ("swim ... liveness hints only"),
//! Scale, trust model (per-machine packet signatures), Tests T2.
//!
//! SWIM with gossip over authenticated UDP on the advertise port. Two layers:
//! - [`Swim`], the I/O-free core: `step(now, input) -> Vec<Output>`. Deterministic given a
//!   seed; T2 drives 2,000 of them over a simulated lossy network.
//! - [`SwimHandle`], the runtime: owns the UDP socket, signs and verifies packets with
//!   its enrolled leaf key, feeds the core and publishes [`MembershipEvent`]s.
//!
//! SWIM is never authoritative: its events are hints the leader uses for contact times.
//!
//! # The protocol as implemented
//!
//! - **Probing.** Once per period a member pings the next member of a shuffled round-robin
//!   order (SWIM's bounded-detection variant). Alive and dead members are probed, so a healed
//!   partition reconnects; suspected members are re-probed separately (below). With no ack
//!   after `probe_timeout_ms` it asks `indirect_probes` random alive members to ping it
//!   (`PingReq`); the direct ping is not re-sent and its ack still counts, so a probe costs at
//!   most `2 + 4k` messages in all, SWIM's own worst case. An ack from any path counts.
//!   A probe stays open for [`PROBE_PERIODS`] periods, long enough for the indirect path (four
//!   hops after the timeout) to come back; probes of consecutive periods overlap.
//! - **Suspicion is local.** A probe without an ack when it closes makes the target
//!   `suspect` here only; suspicion is never gossiped (at 20 % loss gossiped suspicions and
//!   their refutations would swamp the piggyback budget). The suspector re-probes the member
//!   once per period, direct and indirect, carrying the claim "you are suspect at incarnation
//!   i"; the member refutes by raising its incarnation and acking, and any ack clears the
//!   suspicion. After `suspicion_periods` periods without one, and at least one failed
//!   re-probe, the member is declared `dead` and that is gossiped. A member that has heard
//!   nothing at all for a whole suspicion window holds its suspicions instead of declaring (it
//!   is the isolated one), and re-probes them before declaring once it hears from others.
//! - **Incarnations.** `alive` at a higher incarnation overrides anything (a refuted death, a
//!   rejoin after leave); `dead` and `left` at an equal or higher incarnation override `alive`.
//!   A member that hears it is suspect, dead or left at its own incarnation or above refutes
//!   with that incarnation plus one; dead and left refutations are gossiped.
//! - **Dissemination.** Every message piggybacks at most `piggyback` updates (capped at
//!   [`MAX_PIGGYBACK`]), least-sent first, each retransmitted at most
//!   `3 * ceil(log2(n + 1))` times; the queue is capped at [`QUEUE_CAP`]. A message to a member
//!   this node holds as suspect or dead also carries that claim, so the member can refute.
//!   Packets never exceed [`MAX_PACKET`] bytes: updates that do not fit wait for the next one.
//! - **Join.** A joiner pings its seeds, gossips its own `alive` and pulls the member list from a
//!   seed in pages that fit one packet, at most [`SYNC_PAGES_PER_PERIOD`] pages per period. No
//!   message ever carries the full member list. The pull ends at the last page, or at the
//!   first page that brings no member this node did not know (a member that already holds the
//!   view's hints stops after one page instead of walking the whole list).
//! - **Bounded cost.** Per period a member starts at most `(1 + k)` messages for its probe,
//!   `SUSPECT_PROBES * (1 + k)` for re-probes, `SYNC_PAGES_PER_PERIOD` sync requests and
//!   [`REPLY_BUDGET`] replies (acks, relayed pings and acks, sync pages), with
//!   `k = min(indirect_probes, MAX_INDIRECT)`; [`Swim::message_bound`] returns that number.
//!   None of it depends on cluster size. Join and leave add a one-off burst bounded by
//!   [`MAX_SEEDS`] and `k + 1`.

use crate::types::*;
use crate::{Error, Result};
use std::collections::{BTreeMap, HashMap};
use std::net::SocketAddr;
use std::ops::Bound;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::{broadcast, mpsc, oneshot};

/// Largest packet on the wire, tag included (fits a 1500-byte MTU with IPv6 headers).
pub const MAX_PACKET: usize = 1400;
/// HMAC-SHA256 tag length.
pub const TAG_LEN: usize = 32;
/// Maximum signing header length, including the complete P-384 public key.
const MAX_SIGNED_HEADER: usize =
    2 + crate::auth::signed::MAX_PUBLIC_KEY_BYTES + crate::auth::signed::MAX_SIGNATURE_BYTES;
/// Largest encoded message.
pub const MAX_PAYLOAD: usize = MAX_PACKET - MAX_SIGNED_HEADER;
/// Upper bound on piggybacked updates per message, whatever the configuration says.
pub const MAX_PIGGYBACK: usize = 32;
/// Upper bound on indirect probes per failed probe.
pub const MAX_INDIRECT: usize = 16;
/// Suspected members re-probed per period.
pub const SUSPECT_PROBES: usize = 2;
/// Replies sent per period at most; requests beyond it are dropped.
pub const REPLY_BUDGET: usize = 48;
/// Relayed probes in flight at most.
pub const RELAY_CAP: usize = 64;
/// Updates waiting for dissemination at most; the most-sent is dropped first.
pub const QUEUE_CAP: usize = 512;
/// Seeds contacted on join at most.
pub const MAX_SEEDS: usize = 16;
/// Sync pages pulled per period at most.
pub const SYNC_PAGES_PER_PERIOD: u32 = 4;
/// Members per sync page at most (the packet size usually binds first).
pub const SYNC_PAGE_MAX: usize = 64;
/// Members tracked at most; further unknown members are ignored.
pub const MAX_MEMBERS: usize = 65_536;
const SYNC_STALL_PERIODS: u64 = 3;
const RETRANSMIT_MULT: u32 = 3;
/// Periods a probe (and a relayed probe) waits for its ack before it counts as failed. The
/// indirect path is four hops after the probe timeout, which on a slow network does not fit in
/// one period; a probe that is resolved too early makes healthy members suspect and buys a
/// re-probe for nothing. Overlapping probes cost nothing extra: each still sends at most
/// `2 + 4k` messages in total, and one regular probe starts per period.
const PROBE_PERIODS: u64 = 3;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Liveness {
    Alive,
    Suspect,
    Dead,
    /// Announced a graceful leave.
    Left,
}

/// A member as gossiped.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Member {
    pub id: MachineId,
    pub addr: SocketAddr,
    pub incarnation: u64,
    pub liveness: Liveness,
}

/// A liveness change seen by this node.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct MembershipEvent {
    pub member: Member,
    /// Local time of the change.
    pub at: Millis,
}

/// Core parameters (from [`crate::NodeConfig`]; T2 sets its own).
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct SwimConfig {
    pub period_ms: u64,
    pub probe_timeout_ms: u64,
    pub indirect_probes: usize,
    pub suspicion_periods: u32,
    pub piggyback: usize,
}

impl SwimConfig {
    pub fn from_node(cfg: &crate::NodeConfig) -> SwimConfig {
        SwimConfig {
            period_ms: cfg.swim_period.as_millis() as u64,
            probe_timeout_ms: cfg.swim_probe_timeout.as_millis() as u64,
            indirect_probes: cfg.swim_indirect_probes,
            suspicion_periods: cfg.swim_suspicion_periods,
            piggyback: cfg.swim_piggyback,
        }
    }
}

/// Decoded wire message. Encoded as JSON, then tagged with the HMAC.
///
/// Every message names its sender (`from`, the sender's own view of itself), which is direct
/// evidence that the sender is alive.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub enum Message {
    /// Probe. `target` is the member the sender expects to answer; `None` when pinging a seed
    /// whose id is unknown. A member acks only a ping addressed to it.
    Ping {
        seq: u64,
        from: Member,
        target: Option<MachineId>,
        updates: Vec<Member>,
    },
    /// Answer to a `Ping`, or relayed answer to a `PingReq` (same `seq` as the request).
    Ack {
        seq: u64,
        from: Member,
        updates: Vec<Member>,
    },
    /// Ask the receiver to ping `target` and relay its ack under `seq`.
    PingReq {
        seq: u64,
        from: Member,
        target: Member,
        updates: Vec<Member>,
    },
    /// Ask for the members with ids above `after`, one page.
    SyncReq {
        from: Member,
        after: Option<MachineId>,
    },
    /// One page; `next` is the cursor for the following page, `None` on the last one.
    SyncPage {
        from: Member,
        after: Option<MachineId>,
        members: Vec<Member>,
        next: Option<MachineId>,
    },
}

impl Message {
    /// The sender as it describes itself.
    pub fn from(&self) -> &Member {
        match self {
            Message::Ping { from, .. }
            | Message::Ack { from, .. }
            | Message::PingReq { from, .. }
            | Message::SyncReq { from, .. }
            | Message::SyncPage { from, .. } => from,
        }
    }

    fn updates_mut(&mut self) -> Option<&mut Vec<Member>> {
        match self {
            Message::Ping { updates, .. }
            | Message::Ack { updates, .. }
            | Message::PingReq { updates, .. } => Some(updates),
            Message::SyncReq { .. } | Message::SyncPage { .. } => None,
        }
    }
}

/// Inputs to the core.
#[derive(Clone, Debug, PartialEq)]
pub enum Input {
    /// Time passed; drives probes and suspicion timeouts.
    Tick,
    /// A verified message from `from`.
    Receive { from: SocketAddr, message: Message },
    /// Contact these seeds (join, or rejoin after isolation).
    Join { seeds: Vec<SocketAddr> },
    /// Announce a graceful leave.
    Leave,
    /// The local node learned out of band that a member exists (e.g. from the view).
    Hint { member: Member },
}

/// Outputs of the core.
#[derive(Clone, Debug, PartialEq)]
pub enum Output {
    Send { to: SocketAddr, message: Message },
    Changed(MembershipEvent),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ProbeKind {
    /// The period's round-robin probe: failure makes the target suspect.
    Regular,
    /// Re-probe of a suspect: an ack clears the suspicion, failure lets the timer run.
    Suspect,
}

struct Probe {
    seq: u64,
    target: MachineId,
    addr: SocketAddr,
    sent_at: u64,
    /// Indirect probes were sent (once, at the probe timeout).
    indirect: bool,
    acked: bool,
    kind: ProbeKind,
}

struct Suspicion {
    deadline: u64,
    last_probe: u64,
    /// Re-probes that failed while this node was hearing from others.
    failed: u32,
}

struct Relay {
    requester: SocketAddr,
    requester_id: MachineId,
    seq: u64,
    deadline: u64,
}

struct Broadcast {
    member: Member,
    sent: u32,
}

struct SyncState {
    seeds: Vec<SocketAddr>,
    idx: usize,
    after: Option<MachineId>,
    last_progress: u64,
    pages: u32,
}

/// Independent negative controls for the hosted membership performance fixture.
#[cfg(feature = "integration-faults")]
#[derive(Clone, Copy, Default)]
pub struct MembershipFixture {
    pub duplicate_direct_ping: bool,
    pub extra_regular_probes: usize,
    pub disable_refutation: bool,
    pub restart_pull_each_period: bool,
}

/// The I/O-free SWIM state machine.
pub struct Swim {
    cfg: SwimConfig,
    me: Member,
    rng: u64,
    /// Every other member ever learned (ordered, for paged sync).
    members: BTreeMap<MachineId, Member>,
    /// The same ids, indexable, for random choices.
    ids: Vec<MachineId>,
    /// Shuffled probe order for the current round.
    order: Vec<MachineId>,
    cursor: usize,
    suspects: BTreeMap<MachineId, Suspicion>,
    probes: Vec<Probe>,
    relays: HashMap<u64, Relay>,
    queue: Vec<Broadcast>,
    sync: Option<SyncState>,
    seq: u64,
    next_period: Option<u64>,
    replies_left: usize,
    last_heard: Option<u64>,
    version: u64,
    #[cfg(feature = "integration-faults")]
    fixture: MembershipFixture,
}

impl Swim {
    /// `seed` drives every random choice (probe order, indirect probe targets).
    pub fn new(cfg: SwimConfig, me: Member, seed: u64) -> Swim {
        let mut me = me;
        me.liveness = Liveness::Alive;
        Swim {
            cfg,
            me,
            rng: seed,
            members: BTreeMap::new(),
            ids: Vec::new(),
            order: Vec::new(),
            cursor: 0,
            suspects: BTreeMap::new(),
            probes: Vec::new(),
            relays: HashMap::new(),
            queue: Vec::new(),
            sync: None,
            seq: 0,
            next_period: None,
            replies_left: REPLY_BUDGET,
            last_heard: None,
            version: 0,
            #[cfg(feature = "integration-faults")]
            fixture: MembershipFixture::default(),
        }
    }

    /// `now` is milliseconds on any monotonic clock.
    pub fn step(&mut self, now: u64, input: Input) -> Vec<Output> {
        let mut out = Vec::new();
        match input {
            Input::Tick => self.tick(now, &mut out),
            Input::Receive { from, message } => self.receive(now, from, message, &mut out),
            Input::Join { seeds } => self.join(now, seeds, &mut out),
            Input::Leave => self.leave(&mut out),
            Input::Hint { member } => self.hint(now, member),
        }
        out
    }

    /// This member first, then every other member known, in id order.
    pub fn members(&self) -> Vec<Member> {
        let mut v = Vec::with_capacity(self.members.len() + 1);
        v.push(self.me.clone());
        v.extend(self.members.values().cloned());
        v
    }

    /// This member as it currently gossips itself.
    pub fn me(&self) -> &Member {
        &self.me
    }

    /// The liveness this node holds for `id`.
    pub fn liveness(&self, id: MachineId) -> Option<Liveness> {
        if id == self.me.id {
            return Some(self.me.liveness);
        }
        self.members.get(&id).map(|m| m.liveness)
    }

    /// Changes whenever the member table changes (lets a driver refresh a snapshot cheaply).
    pub fn version(&self) -> u64 {
        self.version
    }

    /// Sets the negative control on this simulated node only.
    #[cfg(feature = "integration-faults")]
    pub fn set_membership_fixture(&mut self, fixture: MembershipFixture) {
        self.fixture = fixture;
    }

    /// Hard upper bound on the messages this member sends in one period, join and leave
    /// bursts aside. Independent of cluster size.
    pub fn message_bound(&self) -> usize {
        let k = self.cfg.indirect_probes.min(MAX_INDIRECT);
        (1 + SUSPECT_PROBES) * (1 + k) + SYNC_PAGES_PER_PERIOD as usize + REPLY_BUDGET
    }

    fn probe_life_ms(&self) -> u64 {
        PROBE_PERIODS.saturating_mul(self.period_ms())
    }

    // ───────────────────────────── time ─────────────────────────────

    fn period_ms(&self) -> u64 {
        self.cfg.period_ms.max(1)
    }

    fn suspicion_ms(&self) -> u64 {
        (self.cfg.suspicion_periods.max(1) as u64).saturating_mul(self.period_ms())
    }

    /// Heard from some other member within one suspicion window.
    fn healthy(&self, now: u64) -> bool {
        let window = self.suspicion_ms();
        self.last_heard
            .is_some_and(|t| now.saturating_sub(t) < window)
    }

    fn tick(&mut self, now: u64, out: &mut Vec<Output>) {
        self.probe_timeouts(now, out);
        self.suspicion_timeouts(now, out);
        if self.next_period.is_none_or(|t| now >= t) {
            self.period(now, out);
            self.next_period = Some(now.saturating_add(self.period_ms()));
        }
    }

    /// At the probe timeout: ask `k` random alive members to ping the target. The direct ping
    /// stays open and its ack still counts; it is not re-sent (SWIM's `2 + 4k` per probe).
    fn probe_timeouts(&mut self, now: u64, out: &mut Vec<Output>) {
        let timeout = self.cfg.probe_timeout_ms;
        let mut due = Vec::new();
        for p in self.probes.iter_mut() {
            if !p.acked && !p.indirect && now >= p.sent_at.saturating_add(timeout) {
                p.indirect = true;
                due.push((p.seq, p.target));
            }
        }
        let k = self.cfg.indirect_probes.min(MAX_INDIRECT);
        for (seq, target) in due {
            let Some(tm) = self.members.get(&target).cloned() else {
                continue;
            };
            #[cfg(feature = "integration-faults")]
            if self.fixture.duplicate_direct_ping {
                self.send(
                    tm.addr,
                    Message::Ping {
                        seq,
                        from: self.me.clone(),
                        target: Some(target),
                        updates: Vec::new(),
                    },
                    Some(target),
                    out,
                );
            }
            for relay in self.random_alive(k, target) {
                let Some(raddr) = self.members.get(&relay).map(|m| m.addr) else {
                    continue;
                };
                let req = Message::PingReq {
                    seq,
                    from: self.me.clone(),
                    target: tm.clone(),
                    updates: Vec::new(),
                };
                self.send(raddr, req, Some(relay), out);
            }
        }
    }

    fn suspicion_timeouts(&mut self, now: u64, out: &mut Vec<Output>) {
        let expired: Vec<MachineId> = self
            .suspects
            .iter()
            .filter(|(_, s)| now >= s.deadline)
            .map(|(id, _)| *id)
            .collect();
        if expired.is_empty() {
            return;
        }
        let window = self.suspicion_ms();
        // An isolated member hears nobody: it holds its suspicions rather than declaring
        // everyone dead. A suspect is declared only after at least one of our re-probes failed
        // while we were hearing from others, so a member back from isolation re-checks first.
        let healthy = self.healthy(now);
        for id in expired {
            let failed = self.suspects.get(&id).map_or(0, |s| s.failed);
            if healthy && failed > 0 {
                self.suspects.remove(&id);
                if let Some(m) = self.members.get_mut(&id) {
                    if m.liveness == Liveness::Suspect {
                        #[cfg(feature = "integration-faults")]
                        if std::env::var("NCA_SWIM_TRACE_SUBJECT")
                            .ok()
                            .and_then(|value| value.parse::<u64>().ok())
                            == Some(id.0)
                        {
                            eprintln!(
                                "swim-check subject={} observer={} time_ms={now} incarnation={} failed_rechecks={failed}",
                                id.0, self.me.id.0, m.incarnation,
                            );
                        }
                        m.liveness = Liveness::Dead;
                        let m = m.clone();
                        self.version += 1;
                        tracing::debug!(member = %m.id, "swim: suspicion expired, dead");
                        self.enqueue(m.clone());
                        out.push(changed(m, now));
                    }
                }
            } else if let Some(s) = self.suspects.get_mut(&id) {
                s.deadline = now.saturating_add(window);
            }
        }
    }

    /// Period boundary: close the probes that were acked or ran out of time, start the next
    /// ones, pull a sync page.
    fn period(&mut self, now: u64, out: &mut Vec<Output>) {
        let life = self.probe_life_ms();
        let (done, open): (Vec<Probe>, Vec<Probe>) = std::mem::take(&mut self.probes)
            .into_iter()
            .partition(|p| p.acked || now >= p.sent_at.saturating_add(life));
        self.probes = open;
        let healthy = self.healthy(now);
        for p in done {
            if p.acked {
                continue;
            }
            match p.kind {
                ProbeKind::Regular => self.suspect(now, p.target, out),
                ProbeKind::Suspect => {
                    if let Some(s) = self.suspects.get_mut(&p.target) {
                        if healthy {
                            s.failed = s.failed.saturating_add(1);
                        }
                    }
                }
            }
        }
        self.replies_left = REPLY_BUDGET;
        self.relays.retain(|_, r| r.deadline > now);
        if self.me.liveness == Liveness::Left {
            return;
        }
        let probes = 1;
        #[cfg(feature = "integration-faults")]
        let probes = probes + self.fixture.extra_regular_probes;
        for _ in 0..probes {
            if let Some(target) = self.next_target() {
                self.start_probe(now, target, ProbeKind::Regular, out);
            }
        }
        if !self.suspects.is_empty() {
            let mut picks: Vec<(u64, MachineId)> = self
                .suspects
                .iter()
                .map(|(id, s)| (s.last_probe, *id))
                .collect();
            picks.sort_unstable();
            for (_, id) in picks.into_iter().take(SUSPECT_PROBES) {
                if let Some(s) = self.suspects.get_mut(&id) {
                    s.last_probe = now;
                }
                self.start_probe(now, id, ProbeKind::Suspect, out);
            }
        }
        self.sync_period(now, out);
    }

    fn suspect(&mut self, now: u64, id: MachineId, out: &mut Vec<Output>) {
        let Some(m) = self.members.get_mut(&id) else {
            return;
        };
        if m.liveness != Liveness::Alive {
            return;
        }
        m.liveness = Liveness::Suspect;
        let m = m.clone();
        self.version += 1;
        let deadline = now.saturating_add(self.suspicion_ms());
        // `last_probe: 0` puts a new suspect first in line for a re-probe this period.
        self.suspects.insert(
            id,
            Suspicion {
                deadline,
                last_probe: 0,
                failed: 0,
            },
        );
        tracing::debug!(member = %id, "swim: suspect");
        out.push(changed(m, now));
    }

    fn clear_suspicion(&mut self, now: u64, id: MachineId, out: &mut Vec<Output>) {
        self.suspects.remove(&id);
        if let Some(m) = self.members.get_mut(&id) {
            if m.liveness == Liveness::Suspect {
                m.liveness = Liveness::Alive;
                let m = m.clone();
                self.version += 1;
                out.push(changed(m, now));
            }
        }
    }

    fn start_probe(&mut self, now: u64, target: MachineId, kind: ProbeKind, out: &mut Vec<Output>) {
        let Some(addr) = self.members.get(&target).map(|m| m.addr) else {
            return;
        };
        let seq = self.next_seq();
        self.probes.push(Probe {
            seq,
            target,
            addr,
            sent_at: now,
            indirect: false,
            acked: false,
            kind,
        });
        let ping = Message::Ping {
            seq,
            from: self.me.clone(),
            target: Some(target),
            updates: Vec::new(),
        };
        self.send(addr, ping, Some(target), out);
    }

    /// Next member of the shuffled round-robin order: alive or dead (so a healed member is
    /// found again), never suspect (re-probed separately) or left.
    fn next_target(&mut self) -> Option<MachineId> {
        let mut budget = 2 * self.ids.len() + 2;
        while budget > 0 {
            budget -= 1;
            if self.cursor >= self.order.len() {
                self.order = self.ids.clone();
                self.shuffle_order();
                self.cursor = 0;
                if self.order.is_empty() {
                    return None;
                }
            }
            let id = self.order.get(self.cursor).copied();
            self.cursor += 1;
            let Some(id) = id else { continue };
            if let Some(m) = self.members.get(&id) {
                if matches!(m.liveness, Liveness::Alive | Liveness::Dead) {
                    return Some(id);
                }
            }
        }
        None
    }

    fn shuffle_order(&mut self) {
        let n = self.order.len();
        for i in (1..n).rev() {
            let j = self.below(i + 1);
            self.order.swap(i, j);
        }
    }

    /// Up to `k` distinct random alive members other than `exclude`, O(k) whatever the size.
    fn random_alive(&mut self, k: usize, exclude: MachineId) -> Vec<MachineId> {
        let mut picked = Vec::with_capacity(k);
        if self.ids.is_empty() || k == 0 {
            return picked;
        }
        for _ in 0..k.saturating_mul(4) {
            if picked.len() >= k {
                break;
            }
            let i = self.below(self.ids.len());
            let Some(id) = self.ids.get(i).copied() else {
                continue;
            };
            if id == exclude || picked.contains(&id) {
                continue;
            }
            if self
                .members
                .get(&id)
                .is_some_and(|m| m.liveness == Liveness::Alive)
            {
                picked.push(id);
            }
        }
        picked
    }

    // ───────────────────────────── messages ─────────────────────────────

    fn receive(&mut self, now: u64, src: SocketAddr, message: Message, out: &mut Vec<Output>) {
        let from = message.from().clone();
        if from.id == self.me.id {
            return;
        }
        self.last_heard = Some(now);
        self.observe(now, from.clone(), out);
        match message {
            Message::Ping {
                seq,
                target,
                updates,
                ..
            } => {
                self.merge_all(now, updates, true, out);
                if target.is_some_and(|t| t != self.me.id) || !self.take_reply() {
                    return;
                }
                let ack = Message::Ack {
                    seq,
                    from: self.me.clone(),
                    updates: Vec::new(),
                };
                self.send(src, ack, Some(from.id), out);
            }
            Message::Ack { seq, updates, .. } => {
                self.merge_all(now, updates, true, out);
                if let Some(r) = self.relays.remove(&seq) {
                    if self.take_reply() {
                        let ack = Message::Ack {
                            seq: r.seq,
                            from: self.me.clone(),
                            updates: Vec::new(),
                        };
                        self.send(r.requester, ack, Some(r.requester_id), out);
                    }
                    return;
                }
                let mut hit = None;
                for p in self.probes.iter_mut() {
                    if p.seq == seq && !p.acked {
                        p.acked = true;
                        hit = Some(p.target);
                    }
                }
                if let Some(target) = hit {
                    // An ack from any path proves the target alive; suspicion is our own.
                    self.clear_suspicion(now, target, out);
                }
            }
            Message::PingReq {
                seq,
                target,
                updates,
                ..
            } => {
                self.merge_all(now, updates, true, out);
                if !self.take_reply() {
                    return;
                }
                if target.id == self.me.id {
                    let ack = Message::Ack {
                        seq,
                        from: self.me.clone(),
                        updates: Vec::new(),
                    };
                    self.send(src, ack, Some(from.id), out);
                    return;
                }
                if self.relays.len() >= RELAY_CAP {
                    return;
                }
                let rseq = self.next_seq();
                self.relays.insert(
                    rseq,
                    Relay {
                        requester: src,
                        requester_id: from.id,
                        seq,
                        deadline: now.saturating_add(self.probe_life_ms()),
                    },
                );
                let ping = Message::Ping {
                    seq: rseq,
                    from: self.me.clone(),
                    target: Some(target.id),
                    updates: Vec::new(),
                };
                self.send(target.addr, ping, Some(target.id), out);
            }
            Message::SyncReq { after, .. } => {
                if self.take_reply() {
                    let page = self.page(after);
                    out.push(Output::Send {
                        to: src,
                        message: page,
                    });
                }
            }
            Message::SyncPage {
                after,
                members,
                next,
                ..
            } => self.on_page(now, src, after, members, next, out),
        }
    }

    fn take_reply(&mut self) -> bool {
        if self.replies_left == 0 {
            return false;
        }
        self.replies_left -= 1;
        true
    }

    /// A message from `from` itself: direct evidence that it is alive.
    fn observe(&mut self, now: u64, from: Member, out: &mut Vec<Output>) {
        if from.liveness == Liveness::Left {
            self.merge(now, from, true, out);
            return;
        }
        let id = from.id;
        let Some(local) = self.members.get(&id) else {
            self.add(now, from, true, true, out);
            return;
        };
        let (inc, liveness, addr) = (local.incarnation, local.liveness, local.addr);
        if from.incarnation > inc {
            // Gossip only a resurrection; a bare incarnation bump spreads by direct contact.
            let gossip = matches!(liveness, Liveness::Dead | Liveness::Left);
            self.set_alive(now, from, gossip, out);
        } else if from.incarnation == inc {
            if liveness == Liveness::Suspect {
                self.clear_suspicion(now, id, out);
            }
            if addr != from.addr && liveness != Liveness::Dead && liveness != Liveness::Left {
                if let Some(m) = self.members.get_mut(&id) {
                    m.addr = from.addr;
                    self.version += 1;
                }
            }
        }
    }

    fn merge_all(&mut self, now: u64, updates: Vec<Member>, gossip: bool, out: &mut Vec<Output>) {
        for m in updates {
            self.merge(now, m, gossip, out);
        }
    }

    /// Apply one gossiped claim. `gossip`: whether new information is passed on.
    fn merge(&mut self, now: u64, m: Member, gossip: bool, out: &mut Vec<Output>) {
        if m.id == self.me.id {
            self.claim_about_me(m);
            return;
        }
        let Some(local) = self.members.get(&m.id) else {
            if m.liveness == Liveness::Alive {
                self.add(now, m, gossip, true, out);
            }
            return;
        };
        let (inc, liveness) = (local.incarnation, local.liveness);
        match m.liveness {
            Liveness::Alive => {
                if m.incarnation > inc {
                    self.set_alive(now, m, gossip, out);
                }
            }
            // Suspicion is local and never gossiped; a suspect claim about a third member
            // carries nothing to act on.
            Liveness::Suspect => {}
            Liveness::Dead | Liveness::Left => {
                let newer = m.incarnation > inc;
                let overrides = m.incarnation >= inc
                    && match m.liveness {
                        Liveness::Dead => matches!(liveness, Liveness::Alive | Liveness::Suspect),
                        _ => liveness != Liveness::Left,
                    };
                if !overrides && !newer {
                    return;
                }
                self.suspects.remove(&m.id);
                let changed_liveness = overrides;
                let mut stored = m.clone();
                if !overrides {
                    // A newer dead claim about a member that already left keeps `left`.
                    stored.liveness = liveness;
                }
                stored.addr = self.members.get(&m.id).map_or(m.addr, |l| l.addr);
                self.members.insert(m.id, stored.clone());
                self.version += 1;
                if gossip {
                    self.enqueue(stored.clone());
                }
                if changed_liveness {
                    tracing::debug!(member = %m.id, liveness = ?stored.liveness, "swim: gossip");
                    out.push(changed(stored, now));
                }
            }
        }
    }

    /// Refute what others say about this member.
    fn claim_about_me(&mut self, m: Member) {
        #[cfg(feature = "integration-faults")]
        if self.fixture.disable_refutation {
            return;
        }
        if self.me.liveness == Liveness::Left {
            return;
        }
        let refute = match m.liveness {
            Liveness::Alive => m.incarnation > self.me.incarnation,
            _ => m.incarnation >= self.me.incarnation,
        };
        if !refute {
            return;
        }
        self.me.incarnation = m.incarnation.saturating_add(1);
        self.version += 1;
        // A suspicion is held by its suspector alone, which sees the new incarnation in our
        // ack; deaths and leaves were gossiped, so the refutation is gossiped too.
        if m.liveness != Liveness::Suspect {
            self.enqueue(self.me.clone());
        }
    }

    fn set_alive(&mut self, now: u64, m: Member, gossip: bool, out: &mut Vec<Output>) {
        self.suspects.remove(&m.id);
        let mut m = m;
        m.liveness = Liveness::Alive;
        let was = self.members.insert(m.id, m.clone()).map(|l| l.liveness);
        self.version += 1;
        if gossip {
            self.enqueue(m.clone());
        }
        if was != Some(Liveness::Alive) {
            out.push(changed(m, now));
        }
    }

    fn add(&mut self, now: u64, m: Member, gossip: bool, emit: bool, out: &mut Vec<Output>) {
        if self.members.len() >= MAX_MEMBERS || self.members.contains_key(&m.id) {
            return;
        }
        let mut m = m;
        m.liveness = Liveness::Alive;
        let id = m.id;
        self.members.insert(id, m.clone());
        self.ids.push(id);
        // Into the rest of this round at a random place, O(1).
        self.order.push(id);
        let rest = self.order.len().saturating_sub(self.cursor);
        if rest > 1 {
            let j = self.cursor + self.below(rest);
            let last = self.order.len() - 1;
            self.order.swap(j, last);
        }
        self.version += 1;
        if gossip {
            self.enqueue(m.clone());
        }
        if emit {
            tracing::debug!(member = %id, "swim: new member");
            out.push(changed(m, now));
        }
    }

    // ───────────────────────────── dissemination ─────────────────────────────

    fn retransmit_limit(&self) -> u32 {
        let n = self.members.len() as u64 + 2;
        RETRANSMIT_MULT * (64 - n.leading_zeros())
    }

    fn enqueue(&mut self, m: Member) {
        if let Some(b) = self.queue.iter_mut().find(|b| b.member.id == m.id) {
            b.member = m;
            b.sent = 0;
            return;
        }
        if self.queue.len() >= QUEUE_CAP {
            let most = self
                .queue
                .iter()
                .enumerate()
                .max_by_key(|(_, b)| b.sent)
                .map(|(i, _)| i);
            if let Some(i) = most {
                self.queue.swap_remove(i);
            }
        }
        self.queue.push(Broadcast { member: m, sent: 0 });
    }

    /// Fill the message's updates within the packet budget and emit it.
    fn send(
        &mut self,
        to: SocketAddr,
        mut message: Message,
        about: Option<MachineId>,
        out: &mut Vec<Output>,
    ) {
        self.fill(&mut message, about);
        out.push(Output::Send { to, message });
    }

    fn fill(&mut self, message: &mut Message, about: Option<MachineId>) {
        let base = json_len(&*message);
        let limit = self.retransmit_limit();
        let want = self.cfg.piggyback.min(MAX_PIGGYBACK);
        let Some(updates) = message.updates_mut() else {
            return;
        };
        let mut budget = MAX_PAYLOAD.saturating_sub(base);
        // The claim about the receiver, so it can refute.
        let mut claimed = None;
        if let Some(m) = about.and_then(|id| self.members.get(&id)) {
            if matches!(m.liveness, Liveness::Suspect | Liveness::Dead) {
                let len = json_len(m) + 1;
                if len <= budget {
                    budget -= len;
                    updates.push(m.clone());
                    claimed = Some(m.id);
                }
            }
        }
        if want == 0 || self.queue.is_empty() {
            return;
        }
        self.queue.sort_by_key(|b| b.sent);
        let mut taken = 0;
        for b in self.queue.iter_mut() {
            if taken >= want {
                break;
            }
            if claimed == Some(b.member.id) {
                continue;
            }
            let len = json_len(&b.member) + 1;
            if len > budget {
                continue;
            }
            budget -= len;
            b.sent += 1;
            updates.push(b.member.clone());
            taken += 1;
        }
        self.queue.retain(|b| b.sent < limit);
    }

    // ───────────────────────────── join, sync, leave, hint ─────────────────────────────

    fn join(&mut self, now: u64, seeds: Vec<SocketAddr>, out: &mut Vec<Output>) {
        let mut list: Vec<SocketAddr> = Vec::new();
        for s in seeds {
            if s != self.me.addr && !list.contains(&s) && list.len() < MAX_SEEDS {
                list.push(s);
            }
        }
        if self.me.liveness == Liveness::Left {
            self.me.liveness = Liveness::Alive;
            self.me.incarnation = self.me.incarnation.saturating_add(1);
            self.version += 1;
        }
        self.enqueue(self.me.clone());
        if list.is_empty() {
            return;
        }
        for s in &list {
            let seq = self.next_seq();
            let ping = Message::Ping {
                seq,
                from: self.me.clone(),
                target: None,
                updates: Vec::new(),
            };
            self.send(*s, ping, None, out);
        }
        let first = list.first().copied();
        self.sync = Some(SyncState {
            seeds: list,
            idx: 0,
            after: None,
            last_progress: now,
            pages: 1,
        });
        if let Some(seed) = first {
            out.push(Output::Send {
                to: seed,
                message: Message::SyncReq {
                    from: self.me.clone(),
                    after: None,
                },
            });
        }
    }

    fn sync_period(&mut self, now: u64, out: &mut Vec<Output>) {
        let stall = SYNC_STALL_PERIODS.saturating_mul(self.period_ms());
        let me = self.me.clone();
        let Some(s) = self.sync.as_mut() else {
            return;
        };
        if s.seeds.is_empty() {
            self.sync = None;
            return;
        }
        if now.saturating_sub(s.last_progress) >= stall {
            s.idx = (s.idx + 1) % s.seeds.len();
            s.last_progress = now;
        }
        let Some(to) = s.seeds.get(s.idx).copied() else {
            return;
        };
        #[cfg(feature = "integration-faults")]
        if self.fixture.restart_pull_each_period {
            s.after = None;
        }
        s.pages = 1;
        out.push(Output::Send {
            to,
            message: Message::SyncReq {
                from: me,
                after: s.after,
            },
        });
    }

    fn on_page(
        &mut self,
        now: u64,
        src: SocketAddr,
        after: Option<MachineId>,
        members: Vec<Member>,
        next: Option<MachineId>,
        out: &mut Vec<Output>,
    ) {
        let Some(s) = self.sync.as_ref() else {
            return;
        };
        if s.after != after {
            return;
        }
        // Pulled state, not news: learned without passing it on.
        let mut learned = 0usize;
        for m in members {
            if m.id == self.me.id {
                self.claim_about_me(m);
            } else if self.members.contains_key(&m.id) {
                self.merge(now, m, false, out);
            } else if m.liveness == Liveness::Alive {
                learned += 1;
                self.add(now, m, false, true, out);
            }
        }
        let me = self.me.clone();
        let Some(s) = self.sync.as_mut() else {
            return;
        };
        let stop_without_news = true;
        #[cfg(feature = "integration-faults")]
        let stop_without_news = stop_without_news && !self.fixture.restart_pull_each_period;
        #[cfg(feature = "integration-faults")]
        if self.fixture.restart_pull_each_period && next.is_none() {
            s.after = None;
            return;
        }
        match next {
            None => self.sync = None,
            // A page of members all known already (from the view's hints, or an earlier pull)
            // ends the pull: walking the rest would cost pages in proportion to the cluster for
            // nothing. Members missed here announce themselves by gossip and direct contact.
            Some(_) if learned == 0 && stop_without_news => self.sync = None,
            Some(cursor) => {
                s.after = Some(cursor);
                s.last_progress = now;
                if s.pages < SYNC_PAGES_PER_PERIOD {
                    s.pages += 1;
                    out.push(Output::Send {
                        to: src,
                        message: Message::SyncReq {
                            from: me,
                            after: Some(cursor),
                        },
                    });
                }
            }
        }
    }

    /// One page of members with ids above `after`, within one packet.
    fn page(&self, after: Option<MachineId>) -> Message {
        let lower = match after {
            Some(a) => Bound::Excluded(a),
            None => Bound::Unbounded,
        };
        let mut page = Message::SyncPage {
            from: self.me.clone(),
            after,
            members: Vec::new(),
            next: None,
        };
        // Room for the `next` cursor, a 16-digit quoted id.
        let mut budget = MAX_PAYLOAD.saturating_sub(json_len(&page) + 24);
        let mut members = Vec::new();
        let mut more = false;
        for m in self
            .members
            .range((lower, Bound::Unbounded))
            .map(|(_, m)| m)
        {
            if m.liveness == Liveness::Left {
                continue;
            }
            let mut m = m.clone();
            if m.liveness == Liveness::Suspect {
                m.liveness = Liveness::Alive;
            }
            let len = json_len(&m) + 1;
            if members.len() >= SYNC_PAGE_MAX || len > budget {
                more = true;
                break;
            }
            budget -= len;
            members.push(m);
        }
        let next = if more {
            members.last().map(|m| m.id)
        } else {
            None
        };
        if let Message::SyncPage {
            members: slot,
            next: n,
            ..
        } = &mut page
        {
            *slot = members;
            *n = next;
        }
        page
    }

    fn leave(&mut self, out: &mut Vec<Output>) {
        if self.me.liveness == Liveness::Left {
            return;
        }
        self.me.incarnation = self.me.incarnation.saturating_add(1);
        self.me.liveness = Liveness::Left;
        self.version += 1;
        self.probes.clear();
        self.sync = None;
        self.enqueue(self.me.clone());
        let k = self.cfg.indirect_probes.min(MAX_INDIRECT) + 1;
        for id in self.random_alive(k, self.me.id) {
            let Some(addr) = self.members.get(&id).map(|m| m.addr) else {
                continue;
            };
            let seq = self.next_seq();
            let ping = Message::Ping {
                seq,
                from: self.me.clone(),
                target: Some(id),
                updates: Vec::new(),
            };
            self.send(addr, ping, Some(id), out);
        }
    }

    /// Out-of-band knowledge (the view): a member to probe. Not contact, so no event.
    fn hint(&mut self, now: u64, member: Member) {
        if member.id == self.me.id {
            return;
        }
        match self.members.get_mut(&member.id) {
            None => {
                let mut sink = Vec::new();
                self.add(now, member, false, false, &mut sink);
            }
            Some(local) => {
                if local.addr != member.addr {
                    local.addr = member.addr;
                    self.version += 1;
                }
            }
        }
    }

    // ───────────────────────────── randomness ─────────────────────────────

    fn next_seq(&mut self) -> u64 {
        self.seq = self.seq.wrapping_add(1);
        self.seq
    }

    /// SplitMix64.
    fn next_u64(&mut self) -> u64 {
        self.rng = self.rng.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.rng;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    fn below(&mut self, n: usize) -> usize {
        if n == 0 {
            return 0;
        }
        (self.next_u64() % n as u64) as usize
    }
}

fn changed(member: Member, now: u64) -> Output {
    Output::Changed(MembershipEvent {
        member,
        at: now.min(i64::MAX as u64) as Millis,
    })
}

/// Counts serialised bytes without allocating.
struct Counter(usize);

impl std::io::Write for Counter {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0 += buf.len();
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

fn json_len<T: serde::Serialize + ?Sized>(value: &T) -> usize {
    let mut c = Counter(0);
    match serde_json::to_writer(&mut c, value) {
        Ok(()) => c.0,
        Err(_) => usize::MAX / 2,
    }
}

/// Wire framing: `[tag 32 bytes][payload]`, tag = HMAC-SHA256(gossip key, payload).
pub fn encode(key: &crate::auth::GossipKey, message: &Message) -> Vec<u8> {
    let payload = serde_json::to_vec(message).unwrap_or_default();
    let tag = key.sign(&payload);
    let mut packet = Vec::with_capacity(TAG_LEN + payload.len());
    packet.extend_from_slice(&tag);
    packet.extend_from_slice(&payload);
    packet
}

/// Verifies the tag (constant time) and decodes; forged or malformed packets are `Err`.
pub fn decode(key: &crate::auth::GossipKey, packet: &[u8]) -> Result<Message> {
    if packet.len() <= TAG_LEN || packet.len() > MAX_PACKET {
        return Err(Error::invalid("gossip packet has a bad size"));
    }
    let (tag, payload) = packet.split_at(TAG_LEN);
    if !key.verify(payload, tag) {
        return Err(Error::unauthenticated("gossip packet tag does not verify"));
    }
    serde_json::from_slice(payload).map_err(|_| Error::invalid("malformed gossip packet"))
}

// ───────────────────────────── runtime ─────────────────────────────

enum Command {
    Join(Vec<SocketAddr>, oneshot::Sender<()>),
    Hint(Member),
    Leave(oneshot::Sender<()>),
    Shutdown,
}

/// Runtime handle. Cheap to clone.
#[derive(Clone)]
pub struct SwimHandle {
    inner: Arc<SwimInner>,
}

struct SwimInner {
    commands: mpsc::Sender<Command>,
    events: broadcast::Sender<MembershipEvent>,
    snapshot: std::sync::Mutex<HashMap<MachineId, Member>>,
    /// The members this node has heard of over the network (a packet from the member, or a
    /// claim that it is alive in one from another member; a hint from the view is no such
    /// thing), each with the last Unix time it stopped holding it alive (suspected, declared
    /// dead, left). Locked inside `snapshot`, never the other way round.
    heard: std::sync::Mutex<HashMap<MachineId, Option<Millis>>>,
    task: tokio::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
    period: Duration,
}

const COMMAND_QUEUE: usize = 256;
const EVENT_QUEUE: usize = 1024;
const SEND_TIMEOUT: Duration = Duration::from_millis(200);
const SIGNING_DOMAIN: &[u8] = b"nca SWIM packet v1";

enum Transport {
    Fixture(crate::auth::GossipKey),
    Signed {
        signer: Arc<crate::auth::signed::Signer>,
        authorization: Arc<crate::machine::authorization::Authorizer>,
    },
}

impl Transport {
    fn encode(&self, message: &Message) -> Result<Vec<u8>> {
        match self {
            Self::Fixture(key) => Ok(encode(key, message)),
            Self::Signed { signer, .. } => {
                let payload = serde_json::to_vec(message)?;
                let key = signer.public();
                let signature = signer.sign(SIGNING_DOMAIN, &payload)?;
                let mut packet =
                    Vec::with_capacity(2 + key.len() + signature.as_ref().len() + payload.len());
                packet.push(u8::try_from(key.len()).map_err(Error::internal)?);
                packet.push(u8::try_from(signature.as_ref().len()).map_err(Error::internal)?);
                packet.extend_from_slice(key);
                packet.extend_from_slice(signature.as_ref());
                packet.extend_from_slice(&payload);
                Ok(packet)
            }
        }
    }

    fn decode(&self, packet: &[u8]) -> Result<Message> {
        let Self::Signed { authorization, .. } = self else {
            let Self::Fixture(key) = self else {
                unreachable!()
            };
            return decode(key, packet);
        };
        let [key_len, signature_len, bytes @ ..] = packet else {
            return Err(Error::invalid("empty gossip packet"));
        };
        let key_len = usize::from(*key_len);
        let signature_len = usize::from(*signature_len);
        let header = key_len + signature_len;
        if key_len == 0
            || key_len > crate::auth::signed::MAX_PUBLIC_KEY_BYTES
            || !matches!(signature_len, 64 | 96)
            || bytes.len() <= header
            || packet.len() > MAX_PACKET
        {
            return Err(Error::invalid("gossip packet has a bad size"));
        }
        let (key, rest) = bytes.split_at(key_len);
        let (signature, payload) = rest.split_at(signature_len);
        let mut message: Message = serde_json::from_slice(payload)
            .map_err(|_| Error::invalid("malformed gossip packet"))?;
        let sender = message.from();
        if !authorization.allowed(
            sender.id,
            &crate::auth::fingerprint_der(key),
            Some(sender.addr),
        ) {
            return Err(Error::forbidden("gossip sender is not authorized"));
        }
        crate::auth::signed::verify(key, SIGNING_DOMAIN, payload, signature)?;
        match &mut message {
            Message::PingReq { target, .. } if !authorization.permits_hint(target) => {
                return Err(Error::forbidden("gossip target is not authorized"));
            }
            Message::SyncPage { members, .. } => {
                members.retain(|member| authorization.permits_hint(member))
            }
            _ => {}
        }
        if let Some(updates) = message.updates_mut() {
            updates.retain(|member| authorization.permits_hint(member));
        }
        tracing::debug!(sender = %message.from().id, "swim: authenticated packet accepted");
        Ok(message)
    }
}

impl SwimHandle {
    /// Binds UDP on `cfg.listen` and starts the loop.
    pub async fn start(
        cfg: Arc<crate::NodeConfig>,
        me: Member,
        key: crate::auth::GossipKey,
    ) -> Result<SwimHandle> {
        Self::start_transport(cfg, me, Transport::Fixture(key)).await
    }

    pub(crate) async fn start_signed(
        cfg: Arc<crate::NodeConfig>,
        me: Member,
        signer: Arc<crate::auth::signed::Signer>,
        authorization: Arc<crate::machine::authorization::Authorizer>,
    ) -> Result<SwimHandle> {
        Self::start_transport(
            cfg,
            me,
            Transport::Signed {
                signer,
                authorization,
            },
        )
        .await
    }

    async fn start_transport(
        cfg: Arc<crate::NodeConfig>,
        me: Member,
        transport: Transport,
    ) -> Result<SwimHandle> {
        let socket = tokio::net::UdpSocket::bind(cfg.listen)
            .await
            .map_err(|e| Error::unavailable(format!("swim: bind udp {}: {e}", cfg.listen)))?;
        let swim_cfg = SwimConfig::from_node(&cfg);
        let period = Duration::from_millis(swim_cfg.period_ms.max(1));
        let tick = Duration::from_millis(
            (swim_cfg.period_ms.min(swim_cfg.probe_timeout_ms.max(1)) / 5).clamp(5, 200),
        );
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(0);
        let core = Swim::new(swim_cfg, me, nanos ^ me_seed(&cfg));
        let (commands, rx) = mpsc::channel(COMMAND_QUEUE);
        let (events, _) = broadcast::channel(EVENT_QUEUE);
        let inner = Arc::new(SwimInner {
            commands,
            events,
            snapshot: std::sync::Mutex::new(snapshot_of(&core)),
            heard: std::sync::Mutex::new(HashMap::new()),
            task: tokio::sync::Mutex::new(None),
            period,
        });
        let task = tokio::spawn(run(core, socket, transport, rx, inner.clone(), tick));
        *inner.task.lock().await = Some(task);
        tracing::info!(listen = %cfg.listen, "swim: started");
        Ok(SwimHandle { inner })
    }

    /// Liveness changes. Lagging receivers miss events and should re-read [`Self::members`].
    pub fn subscribe(&self) -> broadcast::Receiver<MembershipEvent> {
        self.inner.events.subscribe()
    }

    pub fn members(&self) -> Vec<Member> {
        let snap = self
            .inner
            .snapshot
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let mut v: Vec<Member> = snap.values().cloned().collect();
        v.sort_by_key(|m| m.id);
        v
    }

    pub fn liveness(&self, id: MachineId) -> Option<Liveness> {
        self.inner
            .snapshot
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .get(&id)
            .map(|m| m.liveness)
    }

    /// When this node last knew `id` alive, Unix ms: now while it holds the member alive,
    /// else the moment it stopped (suspected, declared dead, or left). `None` for a member
    /// this node has not heard of over the network since it started, or has never held alive
    /// since then (one known only from the view, or first learned as dead).
    pub fn last_seen(&self, id: MachineId) -> Option<Millis> {
        let snap = self
            .inner
            .snapshot
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let heard = self.inner.heard.lock().unwrap_or_else(|e| e.into_inner());
        let until = *heard.get(&id)?;
        if snap.get(&id).is_some_and(|m| m.liveness == Liveness::Alive) {
            Some(unix_ms())
        } else {
            until
        }
    }

    pub async fn join(&self, seeds: Vec<SocketAddr>) -> Result<()> {
        let (tx, rx) = oneshot::channel();
        self.inner
            .commands
            .send(Command::Join(seeds, tx))
            .await
            .map_err(|_| Error::unavailable("swim is not running"))?;
        rx.await
            .map_err(|_| Error::unavailable("swim is not running"))
    }

    pub async fn hint(&self, member: Member) {
        if self
            .inner
            .commands
            .send(Command::Hint(member))
            .await
            .is_err()
        {
            tracing::debug!("swim: hint dropped, not running");
        }
    }

    /// Gossips the leave, then keeps answering for one period so it spreads.
    pub async fn leave(&self) -> Result<()> {
        let (tx, rx) = oneshot::channel();
        self.inner
            .commands
            .send(Command::Leave(tx))
            .await
            .map_err(|_| Error::unavailable("swim is not running"))?;
        rx.await
            .map_err(|_| Error::unavailable("swim is not running"))?;
        tokio::time::sleep(self.inner.period).await;
        Ok(())
    }

    pub async fn shutdown(&self) {
        let _ = self.inner.commands.send(Command::Shutdown).await;
        let task = self.inner.task.lock().await.take();
        if let Some(task) = task {
            if tokio::time::timeout(Duration::from_secs(5), task)
                .await
                .is_err()
            {
                tracing::warn!("swim: loop did not stop in time");
            }
        }
    }
}

fn me_seed(cfg: &crate::NodeConfig) -> u64 {
    // Distinct seeds for nodes started in the same nanosecond (tests on one host).
    match cfg.listen {
        SocketAddr::V4(a) => (u32::from(*a.ip()) as u64) << 16 | a.port() as u64,
        SocketAddr::V6(a) => (u128::from(*a.ip()) as u64) << 16 | a.port() as u64,
    }
}

fn snapshot_of(core: &Swim) -> HashMap<MachineId, Member> {
    core.members().into_iter().map(|m| (m.id, m)).collect()
}

/// Marks the members a verified packet is evidence of: its sender, and those it claims alive.
fn note_heard(heard: &std::sync::Mutex<HashMap<MachineId, Option<Millis>>>, message: &Message) {
    let claims: &[Member] = match message {
        Message::Ping { updates, .. }
        | Message::Ack { updates, .. }
        | Message::PingReq { updates, .. } => updates,
        Message::SyncPage { members, .. } => members,
        Message::SyncReq { .. } => &[],
    };
    let mut heard = heard.lock().unwrap_or_else(|e| e.into_inner());
    heard.entry(message.from().id).or_insert(None);
    for m in claims.iter().filter(|m| m.liveness == Liveness::Alive) {
        heard.entry(m.id).or_insert(None);
    }
}

/// Records `now` for every heard member that was alive in `old` and is not in `new`. Called
/// with the snapshot lock held, so a reader never sees a member gone from alive without its
/// time.
fn note_alive_until(
    old: &HashMap<MachineId, Member>,
    new: &HashMap<MachineId, Member>,
    heard: &std::sync::Mutex<HashMap<MachineId, Option<Millis>>>,
    now: Millis,
) {
    let mut heard = heard.lock().unwrap_or_else(|e| e.into_inner());
    for (id, m) in old {
        if m.liveness == Liveness::Alive
            && new.get(id).is_none_or(|n| n.liveness != Liveness::Alive)
            && let Some(until) = heard.get_mut(id)
        {
            *until = Some(until.map_or(now, |t| t.max(now)));
        }
    }
}

fn unix_ms() -> Millis {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis().min(i64::MAX as u128) as Millis)
        .unwrap_or(0)
}

async fn run(
    mut core: Swim,
    socket: tokio::net::UdpSocket,
    transport: Transport,
    mut commands: mpsc::Receiver<Command>,
    inner: Arc<SwimInner>,
    tick: Duration,
) {
    let epoch = tokio::time::Instant::now();
    let now = || epoch.elapsed().as_millis().min(u64::MAX as u128) as u64;
    let mut buf = vec![0u8; MAX_PACKET + 1];
    let mut interval = tokio::time::interval(tick);
    interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut version = core.version();
    loop {
        let mut done = None;
        let outputs = tokio::select! {
            _ = interval.tick() => core.step(now(), Input::Tick),
            r = socket.recv_from(&mut buf) => match r {
                Ok((len, src)) => {
                    let Some(packet) = buf.get(..len) else { continue };
                    match transport.decode(packet) {
                        Ok(message) => {
                            note_heard(&inner.heard, &message);
                            core.step(now(), Input::Receive { from: src, message })
                        }
                        Err(e) => {
                            tracing::debug!(%src, code = e.code.as_str(), "swim: packet dropped");
                            continue;
                        }
                    }
                }
                Err(e) => {
                    tracing::debug!(error = %e, "swim: recv failed");
                    continue;
                }
            },
            c = commands.recv() => match c {
                None | Some(Command::Shutdown) => break,
                Some(Command::Join(seeds, tx)) => {
                    done = Some(tx);
                    core.step(now(), Input::Join { seeds })
                }
                Some(Command::Leave(tx)) => {
                    done = Some(tx);
                    core.step(now(), Input::Leave)
                }
                Some(Command::Hint(member)) => core.step(now(), Input::Hint { member }),
            },
        };
        for o in outputs {
            match o {
                Output::Send { to, message } => {
                    let packet = match transport.encode(&message) {
                        Ok(packet) => packet,
                        Err(error) => {
                            tracing::warn!(%error, "swim: packet signing failed");
                            continue;
                        }
                    };
                    if packet.len() > MAX_PACKET {
                        tracing::warn!(len = packet.len(), "swim: oversized packet not sent");
                        continue;
                    }
                    match tokio::time::timeout(SEND_TIMEOUT, socket.send_to(&packet, to)).await {
                        Ok(Ok(_)) => {}
                        Ok(Err(e)) => tracing::debug!(%to, error = %e, "swim: send failed"),
                        Err(_) => tracing::debug!(%to, "swim: send timed out"),
                    }
                }
                Output::Changed(mut event) => {
                    event.at = unix_ms();
                    // No receiver is fine: hints are optional.
                    let _ = inner.events.send(event);
                }
            }
        }
        if core.version() != version {
            version = core.version();
            let snap = snapshot_of(&core);
            let mut held = inner.snapshot.lock().unwrap_or_else(|e| e.into_inner());
            note_alive_until(&held, &snap, &inner.heard, unix_ms());
            *held = snap;
        }
        if let Some(tx) = done {
            let _ = tx.send(());
        }
    }
    tracing::info!("swim: stopped");
}
