# EDGE-020 Pod larger than every machine accepted

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`apply_blueprint` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L695), [`schedule` in mod.rs](../../../../../daemon/src/scheduler/mod.rs#L309), [`capacity_event` in mod.rs](../../../../../daemon/src/scheduler/mod.rs#L289).
- Verification: Blueprint syntax/semantic checks are separated from fit checks, so a valid large pod may persist as Pending until suitable capacity appears. T3 covers one unschedulable workload and a capacity request. [t3_blueprint_and_scheduling.rs](../../../../../daemon/tests/t3_blueprint_and_scheduling.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: The 30-second placement deadline on a sufficiently large joined node is unmeasured.
- Verification (2026-12-07 final core follow-up): Apply accepted a pod requesting 100,000 CPU cores. The public instance view kept it Pending and no Docker allocation started. Measured scope 0.328 s. Separate plan, memory case, larger joiner relocation and stable small workload population. [Saved local witness](../laptop-followup/core-salvaged-EDGE-020-attempt-1.ndjson)
- Outstanding: Run exact CPU/memory large/small sizes in all 50 seeds plus live oversized acceptance, verify small starts unchanged and reject-oversize mutant.
