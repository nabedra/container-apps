# FT-031 implementation evidence

The deterministic harness ran the production cron sweep and persistent Raft apply on three independent SQLite state stores. Its event dispatcher modeled network and election timing. Seeds 0–49 each ran 600 virtual seconds with 24 leader kills at 25-second intervals, offset assignments of −5, 0 and +5 seconds, and all three concurrency policies.

- 9,000 scheduled occurrences were recorded once. All three replica histories agreed.
- 1,908 due times elapsed without a leader and before their occurrence had been recorded. Every seed and policy crossed at least one such time.
- The largest observed virtual lateness was 13,750 ms against the 20,000 ms bound. The per-seed assertion checked every due time against that bound.
- The separate three-daemon loopback test used actual OpenRaft traffic and real time. It verified that the due time had no occurrence while quorum was unavailable and that the successor recorded one run 361 ms after its due time. Docker, networking setup and Caddy used the existing test fakes for that loopback test.
- The existing T6 jobs, cron and webhooks integration also passed.

Run from the daemon directory:

```sh
cargo test --offline --test cron_failure_replay --test cron_real_failover \
  --test t6_jobs_crons_events_webhooks -- --nocapture
```

The observed local runs used the PR 1 implementation working tree over design commit `63e96b6`. The simulated timing figures are specific to its event dispatcher and clock model.
