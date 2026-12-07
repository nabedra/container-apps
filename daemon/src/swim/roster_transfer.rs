use super::roster::{self, Digest, MAX_PARTS, WINDOW};
use super::{
    Liveness, MAX_MEMBERS, Member, Message, Output, RosterBody, RosterLease, RosterOffer,
    RosterRange, SYNC_PAGE_MAX, SYNC_PAGES_PER_PERIOD, Swim,
};
use crate::types::MachineId;
use std::collections::{BTreeMap, VecDeque};
use std::net::SocketAddr;
use std::ops::Bound;

const RETRY_PERIODS: u64 = 2;
const IDLE_PERIODS: u64 = 12;
const STALL_PERIODS: u64 = 6;
const MAX_TRANSFERS: usize = 128;
const MAX_CACHED_ROWS: usize = 4 * MAX_MEMBERS;
const MAX_NEW_TRANSFERS_PER_PERIOD: usize = 8;

/// Join pulls across both formats and rapid explicit rejoins share one physical budget.
#[derive(Default)]
pub(super) struct PullBudget(VecDeque<u64>);

impl PullBudget {
    pub(super) fn take(&mut self, now: u64, period: u64) -> bool {
        while self
            .0
            .front()
            .is_some_and(|sent| now.saturating_sub(*sent) >= period)
        {
            self.0.pop_front();
        }
        if self.0.len() >= SYNC_PAGES_PER_PERIOD as usize {
            return false;
        }
        self.0.push_back(now);
        true
    }
}

#[derive(Default)]
pub(super) struct Snapshots {
    active: BTreeMap<MachineId, Snapshot>,
    cached_rows: usize,
    opens: VecDeque<u64>,
}

struct Snapshot {
    lease: RosterLease,
    source: SocketAddr,
    rows: Vec<Member>,
    metadata: RosterBody,
    last_request: u64,
    expires: u64,
}

impl Snapshots {
    pub(super) fn expire(&mut self, now: u64, period: u64) {
        if self.active.is_empty() {
            return;
        }
        let cached_rows = &mut self.cached_rows;
        self.active.retain(|_, snapshot| {
            let keep = now < snapshot.expires
                && now.saturating_sub(snapshot.last_request) < IDLE_PERIODS.saturating_mul(period);
            if !keep {
                *cached_rows -= snapshot.rows.len();
            }
            keep
        });
    }
}

pub(super) struct Incoming {
    lease: RosterLease,
    rows: usize,
    ranges: Vec<RosterRange>,
    remaining: usize,
    certified: Vec<bool>,
    pending: BTreeMap<u16, Slot>,
    next_slot: usize,
}

impl Incoming {
    fn new(lease: RosterLease, rows: u32, ranges: Vec<RosterRange>) -> Self {
        let rows = rows as usize;
        let slots = rows.div_ceil(SYNC_PAGE_MAX);
        Self {
            lease,
            rows,
            ranges,
            remaining: slots,
            certified: vec![false; slots],
            pending: BTreeMap::new(),
            next_slot: 0,
        }
    }

    fn expected_rows(&self, slot: usize) -> usize {
        self.rows
            .saturating_sub(slot * SYNC_PAGE_MAX)
            .min(SYNC_PAGE_MAX)
    }

    fn certify(&mut self, slot: usize) {
        self.certified[slot] = true;
        self.remaining -= 1;
    }

    fn next_pull(&mut self, now: u64, period: u64, budget: &mut PullBudget) -> Option<RosterBody> {
        let retry = RETRY_PERIODS.saturating_mul(period);
        if let Some((&slot, page)) = self
            .pending
            .iter_mut()
            .find(|(_, page)| now.saturating_sub(page.sent) >= retry)
        {
            if !budget.take(now, period) {
                return None;
            }
            page.sent = now;
            return Some(RosterBody::Pull {
                slot,
                missing: page.missing(),
            });
        }
        if self.pending.len() >= WINDOW {
            return None;
        }
        while self.certified.get(self.next_slot) == Some(&true) {
            self.next_slot += 1;
        }
        if self.next_slot >= self.certified.len() || !budget.take(now, period) {
            return None;
        }
        let slot = self.next_slot as u16;
        self.next_slot += 1;
        self.pending.insert(slot, Slot::new(now));
        Some(RosterBody::Pull { slot, missing: 0 })
    }
}

struct Slot {
    sent: u64,
    pieces: u8,
    parts: [Option<Vec<Member>>; MAX_PARTS],
}

impl Slot {
    fn new(sent: u64) -> Self {
        Self {
            sent,
            pieces: 0,
            parts: [const { None }; MAX_PARTS],
        }
    }

    fn missing(&self) -> u8 {
        let mut missing = 0;
        for piece in 0..self.pieces {
            if self.parts[usize::from(piece)].is_none() {
                missing |= 1 << piece;
            }
        }
        missing
    }

    fn install(&mut self, piece: u8, pieces: u8, members: Vec<Member>) -> bool {
        if self.pieces != 0 && self.pieces != pieces {
            return false;
        }
        let Some(part) = self.parts.get_mut(usize::from(piece)) else {
            return false;
        };
        if part.is_some() {
            return false;
        }
        self.pieces = pieces;
        *part = Some(members);
        true
    }

    fn assemble(self, expected: usize) -> Option<Vec<Member>> {
        let rows: Vec<_> = self.parts.into_iter().flatten().flatten().collect();
        if rows.len() != expected || !rows.windows(2).all(|pair| pair[0].id < pair[1].id) {
            return None;
        }
        Some(rows)
    }
}

fn compact_row(member: &Member) -> Option<Member> {
    if member.liveness == Liveness::Left {
        return None;
    }
    let mut row = member.clone();
    if row.liveness == Liveness::Suspect {
        row.liveness = Liveness::Alive;
    }
    Some(row)
}

impl Swim {
    pub(super) fn new_roster_offer(&self) -> Option<RosterOffer> {
        #[cfg(feature = "integration-faults")]
        if self.fixture.legacy_roster || self.fixture.restart_pull_each_period {
            return None;
        }
        Some(RosterOffer {
            nonce: uuid::Uuid::new_v4().as_u128(),
            held: (!self.members.is_empty())
                .then(|| roster::digest(self.members.values().filter_map(compact_row))),
        })
    }

    pub(super) fn send_sync_request(
        &mut self,
        now: u64,
        to: SocketAddr,
        after: Option<MachineId>,
        roster: Option<RosterOffer>,
        out: &mut Vec<Output>,
    ) {
        let period = self.period_ms();
        if self.pulls.take(now, period) {
            out.push(Output::Send {
                to,
                message: Message::SyncReq {
                    from: self.me.clone(),
                    after,
                    roster,
                },
            });
        }
    }

    /// An open must be legacy-decodable. Every later compact datagram is scoped to its lease.
    pub(super) fn open_roster(
        &mut self,
        now: u64,
        src: SocketAddr,
        from: Member,
        offer: RosterOffer,
        out: &mut Vec<Output>,
    ) {
        let period = self.period_ms();
        self.rosters.expire(now, period);
        if self.me.liveness != Liveness::Alive
            || from.liveness != Liveness::Alive
            || offer.nonce == 0
        {
            return;
        }
        if let Some(active) = self.rosters.active.get(&from.id) {
            if active.source != src || active.lease.nonce != offer.nonce {
                return;
            }
            let lease = active.lease;
            let body = active.metadata.clone();
            self.roster_reply(src, lease, body, out);
            return;
        }
        let opens = &mut self.rosters.opens;
        while opens
            .front()
            .is_some_and(|sent| now.saturating_sub(*sent) >= period)
        {
            opens.pop_front();
        }
        if self.rosters.active.len() >= MAX_TRANSFERS
            || opens.len() >= MAX_NEW_TRANSFERS_PER_PERIOD
            || self.replies_left == 0
        {
            return;
        }
        // Charge before copying or hashing the roster, even if the row pool is full.
        opens.push_back(now);
        let mut rows: Vec<_> = self
            .members
            .values()
            .filter(|member| member.id != from.id)
            .filter_map(compact_row)
            .take(MAX_MEMBERS - 1)
            .collect();
        let insert = rows.partition_point(|member| member.id < self.me.id);
        rows.insert(insert, self.me.clone());
        let len = rows.len();
        let digest = roster::digest(rows.iter().cloned());
        let mut ranges = Vec::new();
        if offer.held == Some(digest) {
            rows = Vec::new();
        } else {
            if self.rosters.cached_rows + len > MAX_CACHED_ROWS {
                return;
            }
            if offer.held.is_some() {
                ranges = roster::ranges(&rows);
            }
        }
        let lease = RosterLease {
            requester: from.id,
            seed: self.me.id,
            nonce: offer.nonce,
            lease: uuid::Uuid::new_v4().as_u128(),
        };
        let metadata = RosterBody::Offer {
            rows: len as u32,
            digest,
            ranges,
        };
        let lifetime = 64 + 2 * len.div_ceil(SYNC_PAGE_MAX) as u64;
        self.rosters.cached_rows += rows.len();
        self.rosters.active.insert(
            from.id,
            Snapshot {
                lease,
                source: src,
                rows,
                metadata: metadata.clone(),
                last_request: now,
                expires: now.saturating_add(period.saturating_mul(lifetime)),
            },
        );
        // A replayed capability offer may open a bounded lease after expiry. It cannot
        // refresh SWIM health or clear suspicion. The normal join ping supplies direct evidence.
        self.roster_reply(src, lease, metadata, out);
    }

    fn roster_reply(
        &mut self,
        to: SocketAddr,
        lease: RosterLease,
        body: RosterBody,
        out: &mut Vec<Output>,
    ) {
        if self.take_reply() {
            out.push(Output::Send {
                to,
                message: Message::Roster {
                    from: self.me.clone(),
                    lease,
                    body,
                },
            });
        }
    }

    pub(super) fn roster_period(&mut self, now: u64, out: &mut Vec<Output>) {
        let period = self.period_ms();
        let Some(sync) = self.sync.as_mut() else {
            return;
        };
        if now.saturating_sub(sync.last_progress) >= STALL_PERIODS.saturating_mul(period) {
            sync.idx = (sync.idx + 1) % sync.seeds.len();
            sync.last_progress = now;
            sync.open_sent = now;
            sync.incoming = None;
            // New seed/lease. Keep the exact held digest advertised for this join attempt.
            if let Some(offer) = sync.offer.as_mut() {
                offer.nonce = uuid::Uuid::new_v4().as_u128();
            }
            let to = sync.seeds[sync.idx];
            let offer = sync.offer.clone();
            self.send_sync_request(now, to, None, offer, out);
            return;
        }
        let to = sync.seeds[sync.idx];
        if let Some(incoming) = sync.incoming.as_mut() {
            while let Some(body) = incoming.next_pull(now, period, &mut self.pulls) {
                out.push(Output::Send {
                    to,
                    message: Message::Roster {
                        from: self.me.clone(),
                        lease: incoming.lease,
                        body,
                    },
                });
            }
        } else if now.saturating_sub(sync.open_sent) >= RETRY_PERIODS.saturating_mul(period) {
            sync.open_sent = now;
            let offer = sync.offer.clone();
            self.send_sync_request(now, to, None, offer, out);
        }
    }

    pub(super) fn receive_roster(
        &mut self,
        now: u64,
        src: SocketAddr,
        from: Member,
        lease: RosterLease,
        body: RosterBody,
        out: &mut Vec<Output>,
    ) {
        if from.id == self.me.id
            || from.liveness != Liveness::Alive
            || self.me.liveness != Liveness::Alive
            || self
                .members
                .get(&from.id)
                .is_some_and(|known| from.incarnation < known.incarnation)
        {
            return;
        }
        match body {
            RosterBody::Offer {
                rows,
                digest,
                ranges,
            } if lease.seed == from.id && lease.requester == self.me.id => {
                self.accept_roster(now, src, from, lease, rows, digest, ranges, out);
            }
            RosterBody::Pull { slot, missing }
                if lease.seed == self.me.id && lease.requester == from.id =>
            {
                self.serve_roster_slot(now, src, lease, slot, missing, out);
            }
            RosterBody::Part {
                slot,
                piece,
                pieces,
                members,
            } if lease.seed == from.id && lease.requester == self.me.id => {
                self.receive_roster_part(now, src, lease, slot, piece, pieces, members, out);
            }
            _ => {}
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn accept_roster(
        &mut self,
        now: u64,
        src: SocketAddr,
        from: Member,
        lease: RosterLease,
        rows: u32,
        digest: Digest,
        ranges: Vec<RosterRange>,
        out: &mut Vec<Output>,
    ) {
        let Some(sync) = self.sync.as_ref() else {
            return;
        };
        let Some(offer) = &sync.offer else { return };
        if sync.incoming.is_some()
            || sync.seeds[sync.idx] != src
            || offer.nonce != lease.nonce
            || rows == 0
            || rows as usize > MAX_MEMBERS
        {
            return;
        }
        let held = offer.held;
        self.last_heard = Some(now);
        self.observe(now, from, out);
        if held == Some(digest) {
            self.sync = None;
            return;
        }
        let mut incoming = Incoming::new(lease, rows, ranges);
        for slot in 0..incoming.ranges.len().min(incoming.certified.len()) {
            let range = &incoming.ranges[slot];
            let lower = range.lower.map_or(Bound::Unbounded, Bound::Excluded);
            let rows: Vec<_> = self
                .members
                .range((lower, Bound::Included(range.upper)))
                .filter_map(|(_, m)| compact_row(m))
                .take(SYNC_PAGE_MAX + 1)
                .collect();
            if rows.len() == incoming.expected_rows(slot) && roster::digest(rows) == range.digest {
                incoming.certify(slot);
            }
        }
        if incoming.remaining == 0 {
            self.sync = None;
        } else if let Some(sync) = self.sync.as_mut() {
            sync.last_progress = now;
            sync.incoming = Some(incoming);
        }
    }

    fn serve_roster_slot(
        &mut self,
        now: u64,
        src: SocketAddr,
        lease: RosterLease,
        slot: u16,
        missing: u8,
        out: &mut Vec<Output>,
    ) {
        let period = self.period_ms();
        self.rosters.expire(now, period);
        let Some(snapshot) = self.rosters.active.get_mut(&lease.requester) else {
            return;
        };
        if snapshot.lease != lease || snapshot.source != src || self.replies_left == 0 {
            return;
        }
        let start = usize::from(slot) * SYNC_PAGE_MAX;
        let end = (start + SYNC_PAGE_MAX).min(snapshot.rows.len());
        if start >= end {
            return;
        }
        let parts = roster::parts(&snapshot.rows[start..end]);
        let count = parts.len();
        if usize::from(missing) >= 1 << count {
            return;
        }
        snapshot.last_request = now;
        let replies: Vec<_> = parts
            .into_iter()
            .enumerate()
            .filter(|(piece, _)| missing == 0 || (missing & (1 << piece)) != 0)
            .take(self.replies_left)
            .map(|(piece, rows)| RosterBody::Part {
                slot,
                piece: piece as u8,
                pieces: count as u8,
                members: rows.to_vec(),
            })
            .collect();
        for body in replies {
            self.roster_reply(src, lease, body, out);
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn receive_roster_part(
        &mut self,
        now: u64,
        src: SocketAddr,
        lease: RosterLease,
        slot: u16,
        piece: u8,
        pieces: u8,
        members: Vec<Member>,
        out: &mut Vec<Output>,
    ) {
        let Some(sync) = self.sync.as_mut() else {
            return;
        };
        let Some(incoming) = sync.incoming.as_mut() else {
            return;
        };
        if sync.seeds[sync.idx] != src
            || incoming.lease != lease
            || pieces == 0
            || usize::from(pieces) > MAX_PARTS
            || piece >= pieces
        {
            return;
        }
        let expected = incoming.expected_rows(usize::from(slot));
        let Some(page) = incoming.pending.get_mut(&slot) else {
            return;
        };
        if members.is_empty()
            || members.len() > expected
            || members.iter().any(|member| member.id == self.me.id)
            || !page.install(piece, pieces, members)
        {
            return;
        }
        sync.last_progress = now;
        if page.missing() != 0 {
            return;
        }
        let received = std::mem::replace(page, Slot::new(now));
        let Some(rows) = received.assemble(expected) else {
            return;
        };
        if incoming.ranges.get(usize::from(slot)).is_some_and(|range| {
            rows.last().map(|m| m.id) != Some(range.upper)
                || rows
                    .first()
                    .is_some_and(|m| range.lower.is_some_and(|lower| m.id <= lower))
                || roster::digest(rows.iter().cloned()) != range.digest
        }) {
            return;
        }
        incoming.pending.remove(&slot);
        incoming.certify(usize::from(slot));
        if incoming.remaining == 0 {
            self.sync = None;
        }
        self.merge_all(now, rows, false, out);
    }
}
