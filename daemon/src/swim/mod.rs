//! Owner: B. Plan: Decisions ("Membership"), Architecture ("swim ... liveness hints only"),
//! Scale, Trust model (HMAC-SHA256 under the gossip key), Tests T2.
//!
//! SWIM with gossip over authenticated UDP on the advertise port. Two layers:
//! - [`Swim`], the I/O-free core: `step(now, input) -> Vec<Output>`. Deterministic given a
//!   seed; T2 drives 2,000 of them over a simulated lossy network.
//! - [`SwimHandle`], the runtime: owns the UDP socket, signs and verifies packets with
//!   [`crate::auth::GossipKey`], feeds the core and publishes [`MembershipEvent`]s.
//!
//! SWIM is never authoritative: its events are hints the leader uses for contact times.

use crate::Result;
use crate::types::*;
use std::net::SocketAddr;
use std::sync::Arc;
use tokio::sync::broadcast;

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

/// Decoded wire message (B chooses the variants: ping, ack, ping-req, with piggybacked
/// member updates). Encoded as JSON or a compact binary, then tagged with the HMAC.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub enum Message {
    // B: extend here
    Placeholder,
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

/// The I/O-free SWIM state machine.
pub struct Swim {
    // B: fields
}

impl Swim {
    /// `seed` drives every random choice (probe order, indirect probe targets).
    pub fn new(cfg: SwimConfig, me: Member, seed: u64) -> Swim {
        todo!("B")
    }
    /// `now` is milliseconds on any monotonic clock.
    pub fn step(&mut self, now: u64, input: Input) -> Vec<Output> {
        todo!("B")
    }
    pub fn members(&self) -> Vec<Member> {
        todo!("B")
    }
}

/// Wire framing: `[tag 32 bytes][payload]`, tag = HMAC-SHA256(gossip key, payload).
pub fn encode(key: &crate::auth::GossipKey, message: &Message) -> Vec<u8> {
    todo!("B")
}

/// Verifies the tag (constant time) and decodes; forged or malformed packets are `Err`.
pub fn decode(key: &crate::auth::GossipKey, packet: &[u8]) -> Result<Message> {
    todo!("B")
}

/// Runtime handle. Cheap to clone.
#[derive(Clone)]
pub struct SwimHandle {
    inner: Arc<SwimInner>,
}

struct SwimInner {
    // B: socket task, members snapshot, broadcast sender
}

impl SwimHandle {
    /// Binds UDP on `cfg.listen` and starts the loop.
    pub async fn start(
        cfg: Arc<crate::NodeConfig>,
        me: Member,
        key: crate::auth::GossipKey,
    ) -> Result<SwimHandle> {
        todo!("B")
    }
    /// Liveness changes. Lagging receivers miss events and should re-read [`Self::members`].
    pub fn subscribe(&self) -> broadcast::Receiver<MembershipEvent> {
        todo!("B")
    }
    pub fn members(&self) -> Vec<Member> {
        todo!("B")
    }
    pub fn liveness(&self, id: MachineId) -> Option<Liveness> {
        todo!("B")
    }
    pub async fn join(&self, seeds: Vec<SocketAddr>) -> Result<()> {
        todo!("B")
    }
    pub async fn hint(&self, member: Member) {
        todo!("B")
    }
    pub async fn leave(&self) -> Result<()> {
        todo!("B")
    }
    pub async fn shutdown(&self) {
        todo!("B")
    }
}
