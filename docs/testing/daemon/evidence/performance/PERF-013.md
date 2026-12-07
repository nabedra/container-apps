# PERF-013 — Placement throughput against the k3s scheduler

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Candidate scheduling orders constraints then uses committed snapshots. Apply rechecks final capacity/isolation obligations. [scheduler/mod.rs](../../../../../daemon/src/scheduler/mod.rs)
- Verification: P2 canonical T5 places ~5,000 on 200 members and measures total time at this different scale. [Canonical T5 at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621590)
- Performance: ≥300/s for 2,500 and ≥1.5x pinned k3s+KWOK rate.
- Outstanding: 103-node warmed optimized 4-CPU test, five seeded mixed shared/app/pod-isolated workloads, exact last allocation time and same-run bound-pod comparator.
