//! When a domain is tried again, and when its certificate is renewed.
//!
//! Every time here is worked out from what is stored *and* looked at once more at each pass, because
//! what is stored may be wrong: the authority may have named a time after the certificate's end, and
//! a leader's clock may have been wrong for a minute. So no stored time counts that lies further
//! ahead than this module would ever set it, and a certificate near its end is due whatever else is
//! written about it.

use crate::acme::handover::Issuer;
use crate::state::automatic::{Cause, DomainRow};
use crate::types::Millis;

const SECOND: Millis = 1000;
const MINUTE: Millis = 60 * SECOND;
const HOUR: Millis = 60 * MINUTE;
const DAY: Millis = 24 * HOUR;

/// The longest that a domain waits for its next try.
const LONGEST: Millis = DAY;
/// The longest that it does because the authority said so.
pub const LONGEST_LIMIT: Millis = 7 * DAY;
/// The least that it does after a refusal, whatever the authority said.
const SHORTEST: Millis = 30 * SECOND;
/// The clocks of two machines may differ by this much.
const SKEW: Millis = HOUR;
/// What passes at least between two certificates for one name, when each came long before the last
/// one needed it: a wrong answer of the authority must not use up what it allows for a name.
const GAPS: [Millis; 5] = [HOUR, 6 * HOUR, DAY, 3 * DAY, 7 * DAY];

/// After the try that was the `tries`-th in a row to fail: 5 and 15 minutes, then every hour for
/// a day, every 6 hours for a week, then once a day. The authority forgives one failure a day and
/// pauses a name with more than a thousand of them, so once a day can go on for ever.
fn pause(tries: u32) -> Millis {
    match tries {
        0 | 1 => 5 * MINUTE,
        2 => 15 * MINUTE,
        3..=26 => HOUR,
        27..=54 => 6 * HOUR,
        _ => LONGEST,
    }
}

/// The longest pause at `now`. A certificate that ends at `not_after` is not left to end because
/// of one: at most a quarter of what is left of it passes.
fn longest(now: Millis, not_after: Option<Millis>, limit: bool) -> Millis {
    let longest = if limit { LONGEST_LIMIT } else { LONGEST };
    match not_after.map(|end| end.saturating_sub(now)) {
        Some(left) if left > 0 => longest.min((left / 4).max(SHORTEST)),
        _ => longest,
    }
}

/// The next try after the `tries`-th failure in a row, at `now`. `asked`: the authority wants no
/// request before. `limit`: it is over a limit of the authority, which knows when there is room.
pub fn next_try(
    tries: u32,
    now: Millis,
    not_after: Option<Millis>,
    asked: Option<Millis>,
    limit: bool,
) -> Millis {
    let own = pause(tries);
    let pause = match asked.map(|at| at.saturating_sub(now)) {
        Some(asked) if limit => asked.max(SHORTEST),
        Some(asked) => asked.max(own),
        None => own,
    };
    now + pause.min(longest(now, not_after, limit))
}

/// When the failing `row` is tried again.
pub fn retry(row: &DomainRow, now: Millis) -> Millis {
    let not_after = row.not_after.filter(|_| row.id.is_some());
    let longest = longest(now, not_after, row.cause == Some(Cause::Limit));
    // The time that was left of the certificate when this was set was a little longer, and the
    // clock of another leader was another.
    let believed = longest + longest / 10 + MINUTE;
    row.next_try
        .filter(|at| at.saturating_sub(now) <= believed)
        .unwrap_or(now)
}

/// The last moment at which a certificate is renewed, whatever the authority says: a fifth of its
/// life is left.
pub fn last_moment(not_before: Millis, not_after: Millis) -> Millis {
    not_after.saturating_sub(not_after.saturating_sub(not_before) / 5)
}

/// When the certificate of `row`, which has one, is renewed.
pub fn renewal(row: &DomainRow, now: Millis) -> Millis {
    let (Some(not_before), Some(not_after)) = (row.not_before, row.not_after) else {
        return now;
    };
    let at = row
        .renew_at
        .unwrap_or(now)
        .min(last_moment(not_before, not_after));
    match row.issuer {
        // The cluster signed it while the leader's clock was ahead: nobody accepts it yet.
        Issuer::Internal if not_before.saturating_sub(now) > SKEW => now,
        Issuer::Internal => at,
        Issuer::Acme => match row.issued_at.filter(|issued| issued - now <= SKEW) {
            Some(issued) => at.max(issued + gap(row.rushed, not_after.saturating_sub(not_before))),
            None => at,
        },
    }
}

/// The least time to the next certificate, after `rushed` early ones in a row. Never so long that a
/// certificate of `life` would need it sooner.
fn gap(rushed: u32, life: Millis) -> Millis {
    let last = GAPS.len() - 1;
    let gap = GAPS[usize::try_from(rushed).unwrap_or(last).min(last)];
    gap.min(life / 3)
}

/// How many early certificates in a row there are with the one that is issued at `now` for a
/// `life`. The authority asks for a new one after about half of its life at the earliest.
pub fn rushed(row: &DomainRow, now: Millis, life: Millis) -> u32 {
    match row.issued_at.map(|issued| now.saturating_sub(issued)) {
        Some(passed) if passed < 0 => row.rushed,
        Some(passed) if passed < life / 5 * 2 => row.rushed.saturating_add(1),
        _ => 0,
    }
}
