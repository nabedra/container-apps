//! Decision 56 (1.1.0): placement only on machines known to be alive.
//!
//! The leader's liveness view, leader memory that is never committed. A machine is *suspected*
//! when SWIM reports it suspect, dead or left, or when it is a Raft member that has not
//! acknowledged this leader for one failure-detection period of the term. It is *not alive*
//! when suspected, or when nothing was heard from it within one failure-detection period:
//! for a Raft member (controllers), its acknowledgement of this leader's replication; for any
//! other machine, SWIM `alive` or a call to this leader. A join counts as heard: the machine just
//! called a controller, but this leader refuses its calls and its gossip until it has fetched the
//! roster that lists it. A machine that SWIM has not seen since its join is suspected one period
//! after the join, or after its last call when it called within that period: it died before the
//! gossip knew it. A new leader starts from its own SWIM view (kept while it was a
//! follower) and the replication progress of its own term: the old leader it replaced has not
//! acknowledged it, so it gets nothing new until it answers.
//!
//! Not alive: no new placement (app pods, drain move copies, run attempts, handler attempts),
//! `ClusterSnapshot::placeable`. Suspected: a stateless app pod placed there that the machine
//! never acknowledged (no start receipt) is released at once and placed again
//! (`Command::ReleaseUnacknowledged`). Nothing that runs there is touched: a slow machine keeps
//! its pods, and the committed `reschedule_delay` rule ("Unreachable") still governs them. A
//! machine that answers again gets placements again at the next pass.

use crate::leader::LeaderContext;
use crate::state::Rows;
use crate::state::machines::{Liveness, LivenessProbe};
use crate::swim::Liveness as Swim;
use crate::types::*;
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

/// One failure-detection period: SWIM's suspicion timeout or the longest election timeout,
/// whichever is longer (5 s with the defaults).
pub(crate) fn failure_detection_period(cfg: &crate::NodeConfig) -> Duration {
    (cfg.swim_period * cfg.swim_suspicion_periods).max(cfg.election_timeout_max)
}

/// Registers this term's liveness probe for the node's snapshots (`state::machines`). It
/// answers empty once this node no longer leads `ctx.term`.
pub(crate) fn register(ctx: &LeaderContext) {
    let raft = ctx.raft.clone();
    let swim = ctx.swim.clone();
    let contact = ctx.contact.clone();
    let joins = ctx.state.joins.clone();
    let (me, term) = (ctx.me, ctx.term);
    let window = failure_detection_period(&ctx.cfg);
    let window_ms = i64::try_from(window.as_millis()).unwrap_or(i64::MAX);
    let term_start = now_ms();
    let probe: LivenessProbe = Arc::new(move |machines: &Rows<MachineRecord>| {
        let mut out = Liveness::default();
        if !raft.leader().is_some_and(|l| l.is_self && l.term == term) {
            return out;
        }
        let now = now_ms();
        let recent = |at: Option<Millis>| at.is_some_and(|t| now.saturating_sub(t) <= window_ms);
        let view: HashMap<MachineId, Swim> = swim
            .members()
            .into_iter()
            .map(|m| (m.id, m.liveness))
            .collect();
        for m in machines.iter().filter(|m| m.id != me) {
            let seen = view.get(&m.id).copied();
            let swim_down = matches!(seen, Some(Swim::Suspect | Swim::Dead | Swim::Left));
            let joined = joins.last(m.id);
            let last = contact.last(m.id);
            let acked = raft.acked_within(m.id, window);
            let heard = acked.unwrap_or_else(|| seen == Some(Swim::Alive) || recent(last));
            let silent = match acked {
                // A Raft member that stopped answering.
                Some(acked) => {
                    !acked && !recent(Some(joined.unwrap_or(term_start).max(term_start)))
                }
                // A machine that died before SWIM saw it: only its first calls were heard.
                None => joined.is_some_and(|at| {
                    let called = last.unwrap_or(at);
                    seen.is_none()
                        && called <= at.saturating_add(window_ms)
                        && !recent(Some(at.max(called).max(term_start)))
                }),
            };
            if swim_down || silent {
                out.suspected.insert(m.id);
            }
            if swim_down || silent || !(heard || recent(joined)) {
                out.not_alive.insert(m.id);
            }
        }
        out
    });
    crate::state::machines::register_liveness(&ctx.state, probe);
}
