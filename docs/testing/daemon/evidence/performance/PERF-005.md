# PERF-005 — Crash suspicion time versus Nomad and Swarm

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: SWIM membership feeds observed suspicion to the daemon; the `leader.rs`/cluster path commits externally visible reachability/events. [swim/mod.rs](../../../../../daemon/src/swim/mod.rs)
- Verification: T2 reports a simulated 2,000-member death and checks suspicion on a real in-process member. Live step 7 kills a container without recording suspicion arrival latency. [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397) [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Plain-member host kill to committed suspicion median ≤3 s, max ≤5 s and ≤0.5x each comparator median.
- Outstanding: Seven real 5-node kills and rejoin cycles at defaults, event-watch timing, matched 5-node Nomad and Swarm status detection.
