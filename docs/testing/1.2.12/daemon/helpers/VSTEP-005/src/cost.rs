//! (5) What the rule costs while everything breaks at both versions, 10,000 requests a second each.
//! Only the calls of the rule are timed, by the processor time of the thread.

use nabedra_container_apps::ingress::rule::Rule;
use std::time::{Duration, Instant};

const SECONDS: u64 = 60;
/// To both versions together.
const EACH_MS: u64 = 20;

fn processor() -> Duration {
    let mut t = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: `t` is a valid place to write to.
    let ok = unsafe { libc::clock_gettime(libc::CLOCK_THREAD_CPUTIME_ID, &mut t) };
    assert_eq!(ok, 0);
    Duration::new(t.tv_sec as u64, t.tv_nsec as u32)
}

pub fn run() {
    // For 60 s of the clock on the wall, so with the caches as cold as they get between requests.
    let mut rule = Rule::default();
    let (began, mut counted, mut stops) = (Instant::now(), 0_u64, 0_u64);
    let (mut spent, mut all) = (Duration::ZERO, processor());
    let mut longest = Duration::ZERO;
    loop {
        let now = (began.elapsed().as_millis() as u64).min(SECONDS * 1000);
        let first = processor();
        while counted < now * EACH_MS {
            stops += u64::from(rule.count(counted.is_multiple_of(2), true, now));
            counted += 1;
        }
        let took = processor() - first;
        spent += took;
        longest = longest.max(took);
        if now == SECONDS * 1000 {
            break;
        }
        std::thread::sleep(Duration::from_millis(1));
    }
    all = processor() - all;
    report("in 60 s of real time", &rule, counted, stops, spent);
    println!(
        "  longest batch {:.1} us. The whole thread with its 1 ms sleeps: {:.3} s, {:.3}% of a core",
        longest.as_secs_f64() * 1e6,
        all.as_secs_f64(),
        100.0 * all.as_secs_f64() / SECONDS as f64
    );

    // The same requests with a simulated clock, one after the other.
    let mut rule = Rule::default();
    let (mut counted, mut stops) = (0, 0);
    let first = processor();
    for now in 0..SECONDS * 1000 {
        for _ in 0..EACH_MS {
            stops += u64::from(rule.count(counted % 2 == 0, true, now));
            counted += 1;
        }
    }
    report(
        "with a simulated clock",
        &rule,
        counted,
        stops,
        processor() - first,
    );
}

fn report(how: &str, rule: &Rule, counted: u64, stops: u64, spent: Duration) {
    let whole = rule.held(SECONDS * 1000).whole;
    let part = 100.0 * spent.as_secs_f64() / SECONDS as f64;
    println!(
        "(5) {how}: {counted} broken requests ({} new, {} old, {stops} times stopped), {:.6} s of a core, {:.0} ns each, {part:.4}% of one core (less than 1%): {}",
        whole.new.broken,
        whole.old.broken,
        spent.as_secs_f64(),
        spent.as_secs_f64() * 1e9 / counted as f64,
        if part < 1.0 { "PASS" } else { "FAIL" }
    );
}
