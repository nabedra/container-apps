# PERF-024 — Backup and restore time for a fixed state

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Backup exports committed state; restore reconstructs identity and accepts writes under a newly initialized voting group. [cluster/mod.rs](../../../../../daemon/src/cluster/mod.rs)
- Verification: T1 small snapshot restores secret and blueprint. No fixed-size archive/restore speed or matching etcd test was performed. [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397)
- Performance: Backup ≤10 s median/15 s max, restore ≤15/25 s; both medians ≤k3s.
- Outstanding: Exact four-node plain-member topology, literal restored count equality after bootstrap, and matched same-run k3s save/reset.
- The stock four-node topology assigns the fourth eligible node as a standby. A diagnostic can pair a four-node standby backup with a six-node plain-member backup, preserving the verified dataset and restore gates in both variants. [Standby selection](../../../../../daemon/src/cluster/mod.rs)
- Second hosted attempt completed five measured backups and restores after warm-up on both stock topologies. Both sources contained exactly 500 apps, 2,000 zero-replica pods, ten revisions, 200 secrets, 50 tokens and 20,000 events. The four-node standby source used 13,296,464 state bytes and measured backup median/max 0.110448/0.133889 s and restore 0.671118/0.686745 s. The six-node plain source used 13,387,104 bytes with backup 0.114284/0.127984 s and restore 0.763323/1.313194 s. All archives were 8,896,512 bytes. Restores retained the original tokens and identical event prefix plus two new enrollment/admin token rows and one enrollment event. The restored cluster accepted a label write. Sensitive archive bytes were never uploaded. [Standby backup](https://github.com/nabedra/container-apps/actions/runs/47731413882/job/146341425250) · [Plain-member backup](https://github.com/nabedra/container-apps/actions/runs/47731413882/job/146341425025)
