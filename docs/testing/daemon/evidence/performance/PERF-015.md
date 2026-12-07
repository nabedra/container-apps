# PERF-015 — Lost machine's stateless instances serve elsewhere

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Only stateless allocations are released after a machine is durably unreachable; reschedule and runtime readiness are separate delays. [reconciler/mod.rs](../../../../../daemon/src/reconciler/mod.rs)
- Verification: Live step 7 confirms rescheduling after m3 kill. It uses three total machines and gives completion without five explicit timed repetitions of a plain-member loss. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: ≤72 s median/95 s max, healthy holders untouched.
- Hosted diagnostics confirm two or more Ready allocations on the stopped VM and record the time to replacement Ready. Surviving runtime container IDs must stay the same. Four stock nodes place the workload on a standby, and six stock nodes permit a plain member. The exact four-node shape with a plain member is unavailable under stock standby selection. [Hosted measurements](https://github.com/nabedra/container-apps/actions/runs/47729180297)
- Outstanding: Five measured replacement timelines and the exact four-node plain-member precondition.
- Warm-up loss replacement completed at 66.151576 s for the four-node standby and 71.253316 s for the six-node plain member. Each restored four lost allocations and preserved all healthy Docker IDs. Neither fixture advanced to a measured repeat because workload deletion did not finish before the reset window expired. The fixture used a bare BusyBox sleep as PID 1, so the recheck runs an explicit SIGTERM trap and preserves the daemon defaults. [Four nodes](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349803) · [Six nodes](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349844) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733142168)
