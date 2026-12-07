# PERF-015 — Lost machine's stateless instances serve elsewhere

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Only stateless allocations are released after a machine is durably unreachable; reschedule and runtime readiness are separate delays. [reconciler/mod.rs](../../../../../daemon/src/reconciler/mod.rs)
- Verification: Live step 7 confirms rescheduling after m3 kill. It uses three total machines and gives completion without five explicit timed repetitions of a plain-member loss. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: ≤72 s median/95 s max, healthy holders untouched.
- Outstanding: 3 voters +1 plain member with two actual Ready target allocations before each stop, five exact event timelines following warm-up.
