# EDGE-023 Single-retry check with long timeout

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`probe` in health.rs](../../../../../daemon/src/machine/health.rs#L57), [`watch` in health.rs](../../../../../daemon/src/machine/health.rs#L176), [`validate_spec` in admin.rs](../../../../../daemon/src/api/admin.rs#L675).
- Verification: Health watchers await each probe and apply configured failure counts and timeouts. Probe transport handlers handle their own timeout and scheduling. Existing readiness/liveness tests use fake runtime. [t4_workload_lifecycle.rs](../../../../../daemon/tests/t4_workload_lifecycle.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: No live 4-second response, 5–7-second removal or 60-second concurrent-probe trace.
- Outstanding: Run real slow/hung readiness, a single liveness failure, and zero-retry validation with endpoint concurrency witness.
