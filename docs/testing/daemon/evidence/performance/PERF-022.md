# PERF-022 — Event to webhook delivery latency

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Dispatcher authorizes a batch from committed cursor state and completes via receiver response, with event timestamp set by committing leader. [webhooks/cluster.rs](../../../../../daemon/src/webhooks/cluster.rs)
- Verification: T6 checks stable IDs and backoff with a receiver. Live step 8 proves signed delivery, not leader-stamped delay at the sustained rate. [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397) [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: p50≤750 ms/p99≤1.5 s, exactly 300 consecutive events; 2 s receiver delay control yields p50≥2 s.
- Outstanding: Fourth container with shared host clock, apply twice/s for 150 s after 20 warmups, exact merged timestamp and matched delay check.
