# EDGE-010 Malformed blueprint rejected whole

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`parse_apply` in admin.rs](../../../../../daemon/src/api/admin.rs#L999), [`validate_blueprint` in admin.rs](../../../../../daemon/src/api/admin.rs#L1016), [`Blueprint` in types.rs](../../../../../daemon/src/types.rs#L618), [`validate` in mod.rs](../../../../../daemon/src/jobs/mod.rs#L121).
- Verification: Blueprint input goes through serde and validation before proposal. Cron validation currently checks parsing and timezone without checking whether a parsed impossible schedule has any occurrence. T3 covers selected rejected blueprints. [t3_blueprint_and_scheduling.rs](../../../../../daemon/tests/t3_blueprint_and_scheduling.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435). On the stock three-voter fleet, HTTPS `POST /v1/blueprint/plan` returned 200 and local `nca blueprint plan` exited 0 for each of a nested unknown field, February 30 and a negative job timeout. [Laptop programs and replies](../laptop-2026-12-07/edge-plans.jsonl).
- Performance: N/A. Forty documents define the invalid corpus.
- Outstanding: Reject the three inputs on plan, then complete the 40-case corpus, apply-state invariance, valid twins and altered-build control.

## Beta blocker run (2026-12-07)

- Verdict: PARTIAL_PASS
- Tested commit: `bb/admission` 4978cd6 (tester branch `bbt/admission`).
- Harness: [review_admission.rs](../../helpers/edge_cases/ADMISSION/review_admission.rs), test `edge010_malformed_blueprints`; simulated 3-voter cluster, raw JSON through `PUT /v1/blueprint` and `POST /v1/blueprint/plan`. Command: `review_admission edge010 --test-threads=1 --nocapture`.
- Result: 52 of 53 cases pass. 47 single-defect documents (15 unknown fields at depth 1 to 5, 7 wrong JSON types, 14 durations incl. `10x`, `-5s`, `0s`, job timeout 0 and negative, 12 sizes/CPU values, cron garbage / `0 0 30 2 *` / unknown zone, negative retries, health `retries: 0`, bad names) are each refused `invalid` by both routes with a message containing the offending JSON path; revision, `GET /v1/blueprint`, every list route, filtered event count, fake-runtime container starts and ingress config are equal before and after; each valid twin is accepted by plan and apply. [Run log](assets/EDGE-010/sim-run.log).
- The one failing case is my five-defect document that includes an unknown field: the daemon reports parse-stage errors (unknown field/type) first and the semantic errors only once the document parses (observed in the altered build, which then reports 4 problems). Not a rubric violation; noted.
- Negative control (separate worktree, discarded): a build ignoring unknown fields accepts 14 of the 15 unknown-field cases (the top-level one is caught by serde). [Log](assets/EDGE-010/negative-control-all.log).
- Live CLI (3-VM fixture): `nca blueprint plan` and `apply` exit 1 with the path for unknown field, negative job timeout plus never-occurring cron, self-dependency and duplicate port. [Log](assets/EDGE-010/live-cli-refusals.log).
- Non-finite CPU: `1e999`, `NaN` and `-1e999` are refused `invalid` by the JSON parser, but the message is `json: number out of range at line 1 column 90`, which names no field path.
- Missing criteria: the whole corpus through `nca blueprint apply` (only 4 documents run through the CLI); path naming for non-finite CPU.

### Retest on beta/launch-blockers 71bfb9f (2026-12-07)

- Verdict: PARTIAL_PASS
- Sim corpus rerun: 52 of 53 as before; the failing case is only my five-defect document that includes an unknown field (staged parse errors, not a rubric violation). [log](assets/EDGE-010/retest/sim-run.log), sim load [uptime](assets/EDGE-010/retest/uptime-sim.txt).
- Non-finite CPU now names the path: `json: apps[0].pods[0].resources.cpu: number out of range` for `1e999`, `-1e999`, and `...expected value` for `NaN`, all `invalid`. [log](assets/EDGE-010/retest/live-cli-and-nonfinite.log)
- Missing: the whole corpus through `nca blueprint apply` (4 documents via CLI again exit 1 with paths).

## Final gap round (2026-12-07)

- Verdict: PASS
- Tested: `beta/launch-blockers` bbb164b (clone `bbt/gap-live`), debug build `cargo build --locked`. Host `uptime` at start: `19:18:49 up 1 day, 9:24, load average: 7.40, 9.35, 7.36`.
- Driver: [edge010_cli.py](../../helpers/edge_cases/EDGE-010/edge010_cli.py), run once on live cluster A (3 voters): the full corpus of the simulated harness (52 single-defect documents of `review_admission.rs`, classes: unknown fields at depth 1 to 5, wrong JSON types, durations, job timeouts, sizes, CPU, cron, timezone, retries, names) plus the five-defect document, each sent through `nca blueprint apply FILE`, `nca blueprint plan FILE` and raw `PUT /v1/blueprint`.
- Result: all 52 single-defect documents are refused `invalid` by the CLI `apply` (exit 1), the CLI `plan` (exit 1) and `PUT` (400), each message containing the offending JSON path. Before and after each case the status revision, `GET /v1/blueprint`, every list route (apps, cells, registries, secrets, history, webhooks, autoscaling, connections, per-app pods, volumes, routes, jobs, crons, connections), the filtered event count and the container set of every machine are equal; each valid twin plans and applies through the CLI. [Rows](assets/EDGE-010/final-gap-cli-corpus.jsonl), [log](assets/EDGE-010/final-gap-cli-corpus.log).
- The one case flagged BAD (`five-defects`) is my five-defect document that includes an unknown field: the daemon reports the parse-stage error (`apps[2].pods[0].bogus: unknown field`) first and the semantic errors only after the document parses, as in the earlier sections. Not a rubric violation (the rubric corpus is one defect per document); the multi-path message is PYCOR-006's concern.
- Negative control (build ignoring unknown fields) and the simulated-cluster run are those of the earlier sections; they were not repeated.
