# EDGE-013 Conflicting declarations refused

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`flatten` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L104), [`reconcile` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L638), [`validate_spec` in admin.rs](../../../../../daemon/src/api/admin.rs#L675).
- Verification: Duplicate keys are rejected during blueprint construction and request validation handles resource details. Conflict detection must be verified against both incoming and already committed routes. Existing blueprint tests exercise selected validation cases. [t3_blueprint_and_scheduling.rs](../../../../../daemon/tests/t3_blueprint_and_scheduling.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435). The stock plan route and CLI accepted duplicate ports, CPU requests above limits, inverted autoscaler replica bounds and a route to an undeclared port. Each returned HTTP 200 or CLI exit 0. [Laptop programs and replies](../laptop-2026-12-07/edge-plans.jsonl).
- Performance: N/A. The declaration corpus is functional.
- Outstanding: Check the actual apply path, the remaining conflict cases, legal neighbours and authoritative ingress configuration, and verify the altered-build control.

## Beta blocker run (2026-12-07)

- Verdict: FAIL
- Tested commit: `bb/admission` 4978cd6 (tester branch `bbt/admission`).
- Harness: test `edge013_conflicts` in [review_admission.rs](../../helpers/edge_cases/ADMISSION/review_admission.rs), cluster with `owner` app owning `a.test/`, ingress on all nodes. [Run log](assets/EDGE-013/sim-run.log).
- 9 of 10 conflicts refused `invalid` naming both entries with revision, lists and fake proxy config unchanged: duplicate port, route to an undeclared port on a pod that declares ports, duplicate claim inside one app, across two apps, against the committed app, CPU and memory requests above limits, `min_replicas` above `max_replicas`, `min_machines` above `max_machines`. The 3 legal neighbours are accepted.
- FAIL: a route to `noports:8080` on a pod declaring no ports is accepted by plan and apply and commits (the implementer kept this for an existing EDGE-011 test). The rubric says a route whose target port the pod does not declare is refused.
- Negative control: a build where a later route wins accepts the three duplicate-claim cases. [Log](assets/EDGE-013/negative-control-all.log).

### Retest on beta/launch-blockers 71bfb9f (2026-12-07)

- Verdict: PASS
- 10 of 10 conflicts refused naming both entries, including a route to a port on a pod with no declared ports; 3 legal neighbours accepted; state and fake proxy config unchanged. Negative control (later route wins) from the first run stands. [log](assets/EDGE-013/retest/sim-run.log)
