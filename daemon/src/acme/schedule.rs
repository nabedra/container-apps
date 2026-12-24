//! When a domain is tried again.

use crate::types::Millis;

const MINUTE: Millis = 60_000;
const HOUR: Millis = 60 * MINUTE;

/// After the try that was the `tries`-th in a row to fail: 5 and 15 minutes, then every hour for
/// a day, every 6 hours for a week, then once a day. The authority forgives one failure a day and
/// pauses a name with more than a thousand of them, so once a day can go on for ever.
fn pause(tries: u32) -> Millis {
    match tries {
        0 | 1 => 5 * MINUTE,
        2 => 15 * MINUTE,
        3..=26 => HOUR,
        27..=54 => 6 * HOUR,
        _ => 24 * HOUR,
    }
}

/// The next try after a failure at `now`. A certificate that ends at `not_after` is not left to
/// end because of a long pause.
pub fn next_try(tries: u32, now: Millis, not_after: Option<Millis>) -> Millis {
    let pause = pause(tries);
    let pause = match not_after.map(|end| end - now) {
        Some(left) if left > 0 => pause.min((left / 4).max(MINUTE / 2)),
        _ => pause,
    };
    now + pause
}
