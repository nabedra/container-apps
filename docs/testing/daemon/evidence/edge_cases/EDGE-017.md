# EDGE-017 Rollback to a missing revision

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`blueprint_rollback` in admin.rs](../../../../../daemon/src/api/admin.rs#L1213), [`rollback` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L720), [`revision_blueprint` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L339).
- Verification: Rollback parses the requested revision into a numeric field, checks the expected version and looks up the referenced historical content without clamping to a prior row. Existing scenarios exercise rollback conflicts and history. [t3_blueprint_and_scheduling.rs](../../../../../daemon/tests/t3_blueprint_and_scheduling.rs), [con006_blueprint_cas.rs](../../../../../daemon/tests/con006_blueprint_cas.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: N/A. Invalid and unrecognized revision outcomes are functional.
- Outstanding: Test 0, negative, nonnumeric, next and far-future IDs with each expected-revision setting, compare history/events and fake starts, then live refusal and clamping control.
