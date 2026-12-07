# PERF-002 — Idle member memory and CPU versus agents

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Plain-member view sync, runtime reconciliation and SWIM are active around hosted workloads. Parked Raft handles avoid idle consensus timers. [machine/view.rs](../../../../../daemon/src/machine/view.rs)
- Verification: P4 baseline has one 58,548 KiB RSS sample on m1, a voter. No matched plain-member sample. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Plain member with ten Ready: p95 ≤80 MiB and mean ≤1% core, ≤0.4/0.5x k3s RSS/CPU and ≤1x Nomad both.
- Hosted diagnostics sample all processes in the daemon's service cgroup for 300 seconds, with ten Ready allocations on a standby at four nodes and on a plain member at six. k3s/Nomad side-by-side measurements are outstanding. [Hosted measurements](https://github.com/nabedra/container-apps/actions/runs/47729180297)
- Stock voter management fills two standby slots with eligible nonvoters. An eligible fourth machine becomes a standby, so the exact four-machine, three-voter and one-plain-member precondition is unavailable in the stock deployment. [Standby selection](../../../../../daemon/src/cluster/mod.rs)
- Outstanding: Four-machine plain-member precondition and same-run k3s/Nomad comparisons.
