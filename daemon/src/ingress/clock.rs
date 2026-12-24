//! (1.2.6) Milliseconds on the clock that nobody can set. Only a route's `until` is a time of day.

use std::sync::OnceLock;
use std::time::Instant;

/// Far enough from zero that a moment before the process started can be said too, and that zero
/// can mean "never".
const START: u64 = 1 << 40;

pub fn now() -> u64 {
    static BEGAN: OnceLock<Instant> = OnceLock::new();
    START + BEGAN.get_or_init(Instant::now).elapsed().as_millis() as u64
}

/// Unix milliseconds.
pub fn time_of_day() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |t| t.as_millis() as u64)
}
