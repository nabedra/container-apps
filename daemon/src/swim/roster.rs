//! Authenticated join-only roster pages. The tag and size checks live in the parent codec.

use super::{Liveness, MAX_MEMBERS, MAX_PAYLOAD, Member, SYNC_PAGE_MAX};
use crate::types::MachineId;
use ring::digest::{Context, SHA256};
use std::net::{Ipv4Addr, Ipv6Addr, SocketAddr, SocketAddrV4, SocketAddrV6};

const MAGIC: &[u8] = b"\x89NCR\x01";
const MAX_SENDER_BYTES: usize = 45;
const PART_HEADER_BYTES: usize = 5;
const TRANSFER_BYTES: usize = 48;
const MAX_PART_ROWS_BYTES: usize =
    MAX_PAYLOAD - MAGIC.len() - 1 - MAX_SENDER_BYTES - TRANSFER_BYTES - PART_HEADER_BYTES;
pub(super) const MAX_PARTS: usize = 3;
pub(super) const WINDOW: usize = 8;
const MAX_RANGES: usize = 16;

pub(super) type Digest = [u8; 32];

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct RosterOffer {
    pub nonce: u128,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub held: Option<Digest>,
}

/// IDs and random episode identifiers are scoped further by the observed UDP addresses.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RosterLease {
    pub requester: MachineId,
    pub seed: MachineId,
    pub nonce: u128,
    pub lease: u128,
}

/// A contiguous range specified by its previous exclusive and current inclusive bounds.
#[derive(Clone, Debug, PartialEq)]
pub struct RosterRange {
    pub lower: Option<MachineId>,
    pub upper: MachineId,
    pub digest: Digest,
}

#[derive(Clone, Debug, PartialEq)]
pub enum RosterBody {
    Offer {
        rows: u32,
        digest: Digest,
        ranges: Vec<RosterRange>,
    },
    Pull {
        slot: u16,
        /// Bit set for each needed piece; zero asks for all pieces.
        missing: u8,
    },
    Part {
        slot: u16,
        piece: u8,
        pieces: u8,
        members: Vec<Member>,
    },
}

pub(super) fn digest(rows: impl IntoIterator<Item = Member>) -> Digest {
    let mut hash = Context::new(&SHA256);
    let mut encoded = Vec::with_capacity(MAX_SENDER_BYTES);
    for row in rows {
        encoded.clear();
        write_member(&mut encoded, &row);
        hash.update(&encoded);
    }
    hash.finish()
        .as_ref()
        .try_into()
        .expect("SHA256 digest length")
}

pub(super) fn ranges(rows: &[Member]) -> Vec<RosterRange> {
    let mut lower = None;
    rows.chunks(SYNC_PAGE_MAX)
        .take(MAX_RANGES)
        .map(|page| {
            let upper = page.last().expect("nonempty roster slot").id;
            let range = RosterRange {
                lower,
                upper,
                digest: digest(page.iter().cloned()),
            };
            lower = Some(upper);
            range
        })
        .collect()
}

/// Greedily pack whole rows. Worst case is 45 bytes a row and still fits in three pieces.
pub(super) fn parts(rows: &[Member]) -> Vec<&[Member]> {
    let mut result = Vec::with_capacity(MAX_PARTS);
    let mut first = 0;
    let mut used = 0;
    for (index, row) in rows.iter().enumerate() {
        let length = member_len(row);
        if used + length > MAX_PART_ROWS_BYTES {
            result.push(&rows[first..index]);
            first = index;
            used = 0;
        }
        used += length;
    }
    result.push(&rows[first..]);
    result
}

pub(super) fn is_compact(payload: &[u8]) -> bool {
    payload.first() == MAGIC.first()
}

pub(super) fn encode(from: &Member, lease: RosterLease, body: &RosterBody) -> Vec<u8> {
    let mut out = Vec::with_capacity(MAX_PAYLOAD);
    out.extend_from_slice(MAGIC);
    write_member(&mut out, from);
    out.extend_from_slice(&lease.requester.0.to_be_bytes());
    out.extend_from_slice(&lease.seed.0.to_be_bytes());
    out.extend_from_slice(&lease.nonce.to_be_bytes());
    out.extend_from_slice(&lease.lease.to_be_bytes());
    match body {
        RosterBody::Offer {
            rows,
            digest,
            ranges,
        } => {
            out.push(0);
            out.extend_from_slice(&rows.to_be_bytes());
            out.extend_from_slice(digest);
            out.push(ranges.len() as u8);
            for range in ranges {
                // Ranges form a contiguous prefix. The prior upper bound is the next lower.
                out.extend_from_slice(&range.upper.0.to_be_bytes());
                out.extend_from_slice(&range.digest);
            }
        }
        RosterBody::Pull { slot, missing } => {
            out.push(1);
            out.extend_from_slice(&slot.to_be_bytes());
            out.push(*missing);
        }
        RosterBody::Part {
            slot,
            piece,
            pieces,
            members,
        } => {
            out.push(2);
            out.extend_from_slice(&slot.to_be_bytes());
            out.extend_from_slice(&[*piece, *pieces, members.len() as u8]);
            for row in members {
                write_member(&mut out, row);
            }
        }
    }
    out
}

pub(super) fn decode(payload: &[u8]) -> Option<(Member, RosterLease, RosterBody)> {
    let raw = payload.strip_prefix(MAGIC)?;
    let mut wire = Reader(raw);
    let from = wire.member()?;
    if from.liveness != Liveness::Alive {
        return None;
    }
    let lease = RosterLease {
        requester: MachineId(u64::from_be_bytes(wire.take()?)),
        seed: MachineId(u64::from_be_bytes(wire.take()?)),
        nonce: u128::from_be_bytes(wire.take()?),
        lease: u128::from_be_bytes(wire.take()?),
    };
    if lease.seed == lease.requester || lease.nonce == 0 || lease.lease == 0 {
        return None;
    }
    let body = match wire.byte()? {
        0 => {
            let rows = u32::from_be_bytes(wire.take()?);
            let digest = wire.take()?;
            let count = usize::from(wire.byte()?);
            if from.id != lease.seed
                || rows == 0
                || rows as usize > MAX_MEMBERS
                || count > MAX_RANGES
                || count > (rows as usize).div_ceil(SYNC_PAGE_MAX)
            {
                return None;
            }
            let mut ranges = Vec::with_capacity(count);
            let mut lower = None;
            for _ in 0..count {
                let upper = MachineId(u64::from_be_bytes(wire.take()?));
                if lower.is_some_and(|id| upper <= id) {
                    return None;
                }
                ranges.push(RosterRange {
                    lower,
                    upper,
                    digest: wire.take()?,
                });
                lower = Some(upper);
            }
            RosterBody::Offer {
                rows,
                digest,
                ranges,
            }
        }
        1 => {
            let slot = u16::from_be_bytes(wire.take()?);
            let missing = wire.byte()?;
            if from.id != lease.requester || missing >= (1 << MAX_PARTS) {
                return None;
            }
            RosterBody::Pull { slot, missing }
        }
        2 => {
            let slot = u16::from_be_bytes(wire.take()?);
            let piece = wire.byte()?;
            let pieces = wire.byte()?;
            let count = usize::from(wire.byte()?);
            if from.id != lease.seed
                || pieces == 0
                || usize::from(pieces) > MAX_PARTS
                || piece >= pieces
                || count == 0
                || count > SYNC_PAGE_MAX
            {
                return None;
            }
            let mut members = Vec::with_capacity(count);
            for _ in 0..count {
                let member = wire.member()?;
                if member.id == lease.requester
                    || members
                        .last()
                        .is_some_and(|last: &Member| last.id >= member.id)
                {
                    return None;
                }
                members.push(member);
            }
            RosterBody::Part {
                slot,
                piece,
                pieces,
                members,
            }
        }
        _ => return None,
    };
    wire.0.is_empty().then_some((from, lease, body))
}

fn member_len(member: &Member) -> usize {
    let bits = u64::BITS - member.incarnation.leading_zeros();
    8 + bits.div_ceil(7).max(1) as usize + 1 + if member.addr.is_ipv4() { 6 } else { 26 }
}

fn write_member(out: &mut Vec<u8>, member: &Member) {
    out.extend_from_slice(&member.id.0.to_be_bytes());
    let mut incarnation = member.incarnation;
    while incarnation >= 128 {
        out.push((incarnation as u8 & 0x7f) | 0x80);
        incarnation >>= 7;
    }
    out.push(incarnation as u8);
    let dead = u8::from(member.liveness == Liveness::Dead);
    match member.addr {
        SocketAddr::V4(addr) => {
            out.push(dead);
            out.extend_from_slice(&addr.ip().octets());
            out.extend_from_slice(&addr.port().to_be_bytes());
        }
        SocketAddr::V6(addr) => {
            out.push(2 | dead);
            out.extend_from_slice(&addr.ip().octets());
            out.extend_from_slice(&addr.port().to_be_bytes());
            out.extend_from_slice(&addr.flowinfo().to_be_bytes());
            out.extend_from_slice(&addr.scope_id().to_be_bytes());
        }
    }
}

struct Reader<'a>(&'a [u8]);

impl Reader<'_> {
    fn take<const N: usize>(&mut self) -> Option<[u8; N]> {
        let (prefix, rest) = self.0.split_first_chunk()?;
        self.0 = rest;
        Some(*prefix)
    }

    fn byte(&mut self) -> Option<u8> {
        self.take::<1>().map(|bytes| bytes[0])
    }

    fn incarnation(&mut self) -> Option<u64> {
        let mut result = 0;
        for shift in (0..64).step_by(7) {
            let byte = self.byte()?;
            if (shift == 63 && byte > 1) || (shift > 0 && byte == 0) {
                return None;
            }
            result |= u64::from(byte & 0x7f) << shift;
            if byte < 128 {
                return Some(result);
            }
        }
        None
    }

    fn member(&mut self) -> Option<Member> {
        let id = MachineId(u64::from_be_bytes(self.take()?));
        let incarnation = self.incarnation()?;
        let flags = self.byte()?;
        let addr = match flags {
            0 | 1 => SocketAddr::V4(SocketAddrV4::new(
                Ipv4Addr::from(self.take::<4>()?),
                u16::from_be_bytes(self.take()?),
            )),
            2 | 3 => SocketAddr::V6(SocketAddrV6::new(
                Ipv6Addr::from(self.take::<16>()?),
                u16::from_be_bytes(self.take()?),
                u32::from_be_bytes(self.take()?),
                u32::from_be_bytes(self.take()?),
            )),
            _ => return None,
        };
        let liveness = if flags & 1 == 0 {
            Liveness::Alive
        } else {
            Liveness::Dead
        };
        Some(Member {
            id,
            addr,
            incarnation,
            liveness,
        })
    }
}
