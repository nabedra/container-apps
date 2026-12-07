# PERF-024 — Backup and restore time for a fixed state

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Backup exports committed state; restore reconstructs identity and accepts writes under a newly initialized voting group. [cluster/mod.rs](../../../../../daemon/src/cluster/mod.rs)
- Verification: T1 small snapshot restores secret and blueprint. No fixed-size archive/restore speed or matching etcd test was performed. [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397)
- Performance: Backup ≤10 s median/15 s max, restore ≤15/25 s; both medians ≤k3s.
- Outstanding: Five timings each after warmup, exact 500 apps/2,000 pods/10 revisions/200 secrets/50 tokens/20k events, matched k3s save/reset and archived sizes.
- The stock four-node topology assigns the fourth eligible node as a standby. A diagnostic can pair a four-node standby backup with a six-node plain-member backup, preserving the verified dataset and restore gates in both variants. [Standby selection](../../../../../daemon/src/cluster/mod.rs)
