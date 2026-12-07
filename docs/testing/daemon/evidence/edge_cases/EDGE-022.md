# EDGE-022 Machine without free pod address ineligible

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`address_capacity` in mod.rs](../../../../../daemon/src/scheduler/mod.rs#L33), [`check_fit_with` in alloc.rs](../../../../../daemon/src/state/alloc.rs#L243), [`insert_alloc` in alloc.rs](../../../../../daemon/src/state/alloc.rs#L340).
- Verification: Fit checks account for machine subnet capacity alongside CPU/memory and allocate an unreserved address. Live runtime still has an independent network representation. Selected capacity and runtime network scenarios are exercised. [t3_blueprint_and_scheduling.rs](../../../../../daemon/tests/t3_blueprint_and_scheduling.rs), [run.sh](../../../../../scripts/live/run.sh). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435). [Hosted daemon operations run](https://github.com/nabedra/container-apps/actions/runs/47717958660).
- Performance: The exact /29 capacity and rolling surge have no complete witness.
- Verification (2026-12-07 final core follow-up): The two-machine constrained pool did not reach the non-vacuous predicate of ten uniquely assigned fixture addresses within 52 s. Measured scope 52.225 s. Exhaustion at every usable address, scaling down and reusing addresses, rolling surge and jobs. [Saved local witness](../laptop-followup/core-salvaged-EDGE-022-attempt-1.ndjson)
- Outstanding: Saturate each machine block incrementally, reconcile every reserved address and release two instances before a real surge, including address-ignoring control.
