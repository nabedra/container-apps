# PERF-013 — Placement throughput against the k3s scheduler

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Candidate scheduling orders constraints then uses committed snapshots. Apply rechecks final capacity/isolation obligations. [scheduler/mod.rs](../../../../../daemon/src/scheduler/mod.rs)
- Verification: P2 canonical T5 places ~5,000 on 200 members and measures total time at this different scale. [Canonical T5 at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621590)
- Performance: ≥300/s for 2,500 and ≥1.5x pinned k3s+KWOK rate.
- All five seeds `240131–240135` completed 2,500 committed allocations and checked final ownership, capacity and isolation. The conservative rate min/median/max was 3,152.1239/3,294.8752/3,373.9421 placements/s, above the 300/s absolute floor. Both SQLite commit boundaries are bracketed, including polling uncertainty. [103-node run at 3361fcf](https://github.com/nabedra/container-apps/actions/runs/47732603742/job/146345233264)
- Outstanding: K3s plus pinned KWOK in the same runner, measuring identical resources and isolation on 100 simulated nodes with 2,500 bound and none pending.
- A hosted 103-node diagnostic uses five recorded seeds plus warm-up, exactly 2,500 committed allocations and read-only SQLite observations around the two commit boundaries. The time bound includes the 5 ms polling uncertainty. The regular test will verify single ownership, capacity and isolation. [Measurement at 3361fcf](https://github.com/nabedra/container-apps/actions/runs/47732603742)
