# EDGE-023 Single-retry check with long timeout

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`probe` in health.rs](../../../../../daemon/src/machine/health.rs#L57), [`watch` in health.rs](../../../../../daemon/src/machine/health.rs#L176), [`validate_spec` in admin.rs](../../../../../daemon/src/api/admin.rs#L675).
- Verification: Health watchers await each probe and apply configured failure counts and timeouts. Probe transport handlers handle their own timeout and scheduling. Existing readiness/liveness tests use fake runtime. [t4_workload_lifecycle.rs](../../../../../daemon/tests/t4_workload_lifecycle.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: No live 4-second response, 5–7-second removal or 60-second concurrent-probe trace.
- Verification (2026-12-07 final core follow-up): The direct pod write with health check retries=0 returned HTTP 200 instead of invalid. Measured scope 0.068 s. One failing liveness or readiness check, hanging and slow probes, timing and no-overlap oracle. [Saved local witness](../laptop-followup/core-salvaged-EDGE-023-attempt-1.ndjson)
- Outstanding: Run real slow/hung readiness, a single liveness failure, and zero-retry validation with endpoint concurrency witness.
