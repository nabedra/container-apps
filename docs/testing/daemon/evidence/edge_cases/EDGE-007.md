# EDGE-007 Cordoning every machine

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`set_state` in machines.rs](../../../../../daemon/src/state/machines.rs#L140), [`eligible_machine` in alloc.rs](../../../../../daemon/src/state/alloc.rs#L386), [`place` in mod.rs](../../../../../daemon/src/jobs/mod.rs#L303), [`reconcile` in mod.rs](../../../../../daemon/src/reconciler/mod.rs#L37).
- Verification: Cordon changes eligibility without making reconcile remove existing containers. The job and pod placement loops require an eligible machine, so all-cordoned state should retain Pending work. Existing tests hit selected eligibility and scheduling cases. [t3_blueprint_and_scheduling.rs](../../../../../daemon/tests/t3_blueprint_and_scheduling.rs), [t4_workload_lifecycle.rs](../../../../../daemon/tests/t4_workload_lifecycle.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: No complete 60-second all-cordoned liveness and post-uncordon timing.
- Verification (2026-12-07 final core follow-up): Two fixture replicas stayed Scheduled for 45 s, preventing the Ready baseline and cordon phase. Measured scope 45.069 s. Full three-machine cordon interval, pending job and pod, DNS/caller continuity and uncordon. [Saved local witness](../laptop-followup/core-salvaged-EDGE-007-attempt-1.ndjson)
- Outstanding: Run all prescribed scale/job/uncordon operations on three live VMs with six Ready instances, checking DNS, IDs and API reads during the pause.
