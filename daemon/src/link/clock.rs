//! What this leader knows of a website's clock, so that a request never starts after its `before`
//! however long the answer that brought it was on its way.
//!
//! The two clocks need not agree. Let `ahead` be how far the website's clock is ahead of this
//! machine's boot clock. An answer's `now` was read somewhere between the start of its call
//! (`asked`) and its arrival (`arrived`), so `now - arrived <= ahead <= now - asked`. Each answer
//! gives such a range, and what holds for all of them is as narrow as the quickest one: a call
//! the website held for 30 s says little by itself, but one that was answered at once tells
//! `ahead` to within its own duration. A request is in time while the *highest* `ahead` that is
//! possible still puts the website's clock before `before`.
//!
//! [`SLACK`] is taken off on top, for clocks that run a little apart and for a website that
//! answers from several machines. An answer whose range lies further than that from what was
//! known proves that the website's clock was set, and only that answer counts from then on.

use crate::types::Millis;
use std::sync::{Arc, Mutex, PoisonError};

/// How far the website's clock may have moved without an answer that shows it.
const SLACK: Millis = 1_000;
/// An answer that took no longer than this tells the website's clock well enough.
const CLOSE: Millis = 2_000;

/// Milliseconds since this machine started, the time it was suspended included: a request that
/// arrived before a machine slept is as old as it is.
pub(crate) fn boot_ms() -> Millis {
    #[cfg(target_os = "linux")]
    {
        let mut time = libc::timespec {
            tv_sec: 0,
            tv_nsec: 0,
        };
        // SAFETY: `time` is a valid timespec for this call. It can't fail: the clock is there
        // since Linux 2.6.39.
        unsafe { libc::clock_gettime(libc::CLOCK_BOOTTIME, &mut time) };
        time.tv_sec as Millis * 1_000 + time.tv_nsec as Millis / 1_000_000
    }
    #[cfg(not(target_os = "linux"))]
    {
        static START: std::sync::OnceLock<std::time::Instant> = std::sync::OnceLock::new();
        let start = START.get_or_init(std::time::Instant::now);
        Millis::try_from(start.elapsed().as_millis()).unwrap_or(Millis::MAX)
    }
}

/// The range `ahead` is in.
#[derive(Clone, Copy)]
struct Ahead {
    low: Millis,
    high: Millis,
}

/// What an answer told of the clock.
pub(super) struct Heard {
    /// It tells the clock to within [`CLOSE`].
    pub close: bool,
    /// Nothing was known, or the clock was set: this answer is all there is.
    pub anew: bool,
}

/// Whether a request may start.
pub(super) enum Start {
    InTime,
    /// `before` has passed.
    Late,
    /// `before` may have passed: the website's clock is only known to within this time.
    Unsure(Millis),
}

/// Shared by the loop, which hears the answers, and the requests, which ask it when they start.
#[derive(Clone, Default)]
pub(super) struct WebsiteClock(Arc<Mutex<Option<Ahead>>>);

impl WebsiteClock {
    /// An answer said `now`. Its call started at `asked` and it arrived at `arrived` ([`boot_ms`]).
    pub fn heard(&self, now: Millis, asked: Millis, arrived: Millis) -> Heard {
        let low = now.saturating_sub(arrived);
        let high = now.saturating_sub(asked).max(low);
        let mut known = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        let fits = known
            .filter(|a| low <= a.high.saturating_add(SLACK) && high >= a.low.saturating_sub(SLACK));
        *known = Some(match fits {
            // Two ranges that just miss each other: the clocks drift, and the newer one is right.
            Some(a) => Ahead {
                low: a.low.max(low).min(high),
                high: a.high.min(high).max(low),
            },
            None => Ahead { low, high },
        });
        Heard {
            close: high.saturating_sub(low) <= CLOSE,
            anew: fits.is_none(),
        }
    }

    /// Whether a request that must not start from `before` on, by the website's clock, may start
    /// now. `latest` is when that time has passed however quick its answer was ([`boot_ms`]).
    pub fn start(&self, before: Millis, latest: Millis) -> Start {
        let now = boot_ms();
        let known = *self.0.lock().unwrap_or_else(PoisonError::into_inner);
        let Some(Ahead { low, high }) = known.filter(|_| now < latest) else {
            return Start::Late;
        };
        let high = high.saturating_add(SLACK);
        if now.saturating_add(high) < before {
            Start::InTime
        } else if now.saturating_add(low) >= before {
            Start::Late
        } else {
            Start::Unsure(high.saturating_sub(low))
        }
    }
}
