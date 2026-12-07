# EDGE-018 Zero replicas and back

**Full rubric status** PASS

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: PASS
- Source: [`scale` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L976), [`reconcile` in mod.rs](../../../../../daemon/src/reconciler/mod.rs#L37), [`is_stateful` in alloc.rs](../../../../../daemon/src/state/alloc.rs#L48), [`table_from_view` in dns.rs](../../../../../daemon/src/net/dns.rs#L53).
- Verification: Zero replica scale changes desired slots without deleting the resource and stops its allocated work through reconciliation. Stateful home and DNS records follow different observed state. Existing lifecycle and storage cases provide partial context. [t4_workload_lifecycle.rs](../../../../../daemon/tests/t4_workload_lifecycle.rs), [run.sh](../../../../../scripts/live/run.sh). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435). [Hosted daemon operations run](https://github.com/nabedra/container-apps/actions/runs/47717958660).
- Verification (2026-12-07 final core follow-up): Only one of two replicas reached Ready before the setup deadline. The scale-to-zero and restore oracle was not reached. Measured scope 43.478 s. Full zero and restore lifecycle with committed references, routes, DNS, disk markers and reservation checks. [Saved local witness](../laptop-followup/core-salvaged-EDGE-018-attempt-1.ndjson)
- The clean f510 daemon removed both allocations and Docker containers in 1.685 s after `nca pod scale --replicas 0`. The resource reservation fell by 40 millicores and 64 MiB. DNS returned NXDOMAIN, both active ingress endpoints changed from HTTP 200 to 503, and `nca connections list` still listed the unchanged Connection. Scaling back to two restored each ordinal on its original machine with its own marker and resumed traffic from the other app without applying the Connection again. A separate blueprint declared with zero replicas applied with no instances or containers. [Local commands and observations](../laptop-followup/lifecycle-EDGE-018-attempt-2.ndjson)
- Performance: The 1.685 s removal fit the one-second grace period plus 30-second allowance.
- Outstanding: none
