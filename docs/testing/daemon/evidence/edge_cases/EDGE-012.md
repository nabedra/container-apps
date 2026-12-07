# EDGE-012 Dangling references and dependency cycles refused

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`validate_blueprint` in admin.rs](../../../../../daemon/src/api/admin.rs#L1016), [`flatten` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L104), [`plan_blueprint` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L1130).
- Verification: Blueprint validation traverses definitions and the state layer validates merged references. Apply and plan build their comparison from shared content rules. T3 exercises related merge/apply behavior. [t3_blueprint_and_scheduling.rs](../../../../../daemon/tests/t3_blueprint_and_scheduling.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435). The stock plan route and CLI accepted a missing dependency, a self-cycle, a missing mounted volume, a missing placement cell and a two-pod cycle. Each returned HTTP 200 or CLI exit 0. [Laptop programs and replies](../laptop-2026-12-07/edge-plans.jsonl).
- Performance: N/A. The corpus size defines coverage.
- Outstanding: Reject the documented inputs on plan, then complete the corpus across apply and plan with unchanged authoritative state and the altered-build control.

## Beta blocker run (2026-12-07)

- Verdict: FAIL
- Tested commit: `bb/admission` 4978cd6 (tester branch `bbt/admission`).
- Harness: test `edge012_dangling_and_cycles` in [review_admission.rs](../../helpers/edge_cases/ADMISSION/review_admission.rs). [Run log](assets/EDGE-012/sim-run.log).
- 18 of 19 cases pass: missing volume mount, secret not set, registry secret not set, missing `depends_on` pod, route target pod, connection source app / target pod / target app, machine autoscaling cell, pod and app placement cell, cron job, job mount, webhook secret, cycles of length 1, 2 and 4 (message names every pod), and a prune that leaves a dangling mount. Each is refused `invalid` naming the missing name, with state unchanged, and each twin applies.
- FAIL: an image naming a missing registry (`ghost.registry.example/w:1`) is accepted by plan and apply and commits. The rubric lists it; the implementer confirmed it is not implemented.
- Negative control: a build without the cycle check accepts the length-2 and length-4 cycles. [Log](assets/EDGE-012/negative-control-all.log).

### Retest on beta/launch-blockers 71bfb9f (2026-12-07)

- Verdict: PASS
- Under the amended rubric (no missing-registry image): 18 of 18 remaining cases pass (dangling references, cycles of length 1, 2, 4, prune), twins accepted, state unchanged; negative control from the first run (no cycle check) stands. The image case is expected to be accepted now. [log](assets/EDGE-012/retest/sim-run.log)
