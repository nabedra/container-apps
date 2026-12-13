//! CLI for the exact calendar evaluator in the locally built daemon library.

use nabedra_container_apps::jobs::{latest_at_or_before, next_after};

fn main() {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [spec, zone, start, end] = args.as_slice() else {
        panic!("usage: calendar SCHEDULE TIMEZONE START_INCLUSIVE_MS END_EXCLUSIVE_MS");
    };
    let start = start.parse::<i64>().unwrap();
    let end = end.parse::<i64>().unwrap();
    let mut previous = start - 1;
    while let Some(instant) = next_after(spec, zone, previous).unwrap() {
        if instant >= end {
            break;
        }
        assert!(instant > previous);
        assert_eq!(
            latest_at_or_before(spec, zone, instant).unwrap(),
            Some(instant)
        );
        if previous >= start {
            assert_eq!(
                latest_at_or_before(spec, zone, instant - 1).unwrap(),
                Some(previous)
            );
        }
        println!("{instant}");
        previous = instant;
    }
}
