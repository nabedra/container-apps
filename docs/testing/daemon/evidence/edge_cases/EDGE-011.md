# EDGE-011 Names outside allowed alphabet or length refused

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [Admin write admission and scale](../../../../../daemon/src/api/admin.rs), [Replicated blueprint replay grammar](../../../../../daemon/src/state/blueprint.rs#L38).
- Verification: Several resource handlers previously admitted underscores and uppercase. Round one validates names for individual resources, nested and top-level blueprint resources, and pod ordinals during apply, plan and scale. The state-machine grammar stays compatible with existing log commands. The three-voter name corpus, five duplicate declarations and legacy registry read/delete checks passed along with the original-handler control. [Integration cases](../../../../../daemon/tests/review_admin_boundaries.rs) [Hosted regression](https://github.com/nabedra/container-apps/actions/runs/47720390243/job/146306462371)
- Performance: N/A. The byte/name bounds are input conditions.
- Outstanding: Resolve the maximum legal ordinal across live DNS and perform the duplicate-wins control separately from the original-name-handler control.
