# PERF-007 — Leader failover gap seen by a client

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Leader watches and timeout handling determine whether a relayed write waits, retries or returns an uncertain outcome. [raft/mod.rs](../../../../../daemon/src/raft/mod.rs)
- Verification: T1 performs one successor write; SCA-007 logs high-churn leader timeline with different timeouts and client shape. [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397) [Corrected SCA-007 wave at b95da29](https://github.com/nabedra/container-apps/actions/runs/47719689605)
- Performance: Last pre-kill to first post-kill success ≤3 s median/6 s max; ≤1.5x k3s and Nomad medians.
- Seven completed diagnostic gates reported min/median/max 3.201097/3.692737/3.903651 s and 30–31 prior replies. The 3 s median was exceeded. The driver read a top-level error code, while the actual API places it inside `error`. Consequently 503 and 504 responses never triggered the required retry. No 2xx completed during the first 3.161575–3.863550 s after any measured kill. Five trial shutdowns then drained old 503s near the 10 s request budget; the event logs did not timestamp the term change during the gap. [Complete diagnostic](https://github.com/nabedra/container-apps/actions/runs/47733142168/job/146346926951)
- Outstanding: The final fixture has typed same-key retries and timed successor-leader transition capture. Matched k3s and Nomad handoffs remain open. [Corrected fixture](https://github.com/nabedra/container-apps/actions/runs/47735329278)
- The real follower stream observed 30 successes immediately before the warm-up SIGKILL and 31 before the first measured SIGKILL. Reply gaps were 3.202744 s and 3.600614 s respectively. The next repetition began before the restarted voter had a leader observation. The corrected fixture waits for that observation before starting the next trial. [First run](https://github.com/nabedra/container-apps/actions/runs/47731344273/job/146341206381) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733142168)
