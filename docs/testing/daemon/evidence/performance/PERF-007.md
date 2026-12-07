# PERF-007 — Leader failover gap seen by a client

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Leader watches and timeout handling determine whether a relayed write waits, retries or returns an uncertain outcome. [raft/mod.rs](../../../../../daemon/src/raft/mod.rs)
- Verification: T1 performs one successor write; SCA-007 logs high-churn leader timeline with different timeouts and client shape. [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397) [Corrected SCA-007 wave at b95da29](https://github.com/nabedra/container-apps/actions/runs/47719689605)
- Performance: Last pre-kill to first post-kill success ≤3 s median/6 s max; ≤1.5x k3s and Nomad medians.
- Outstanding: Seven SIGKILLs with follower endpoint and idempotent ten writes/s, at least 20 successes in previous 3 s, actual comparator handoffs.
