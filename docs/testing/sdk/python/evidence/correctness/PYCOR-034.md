# PYCOR-034 status and wait_ready follow the committed generation

**Full rubric status** PASS (1.1.0, tree 01d8c6e)

[Rubric](../../rubrics/correctness.csv)

## 1.1.0 launch evidence

PASS: all six live cases (1) to (6) and the poll negative control passed on a three-machine cluster in one run of the final tree, and the eight in-process tests of the record passed on Python 3.11 and 3.14.

| Sentence of the pass criteria | Check | Where | Result | Source |
|---|---|---|---|---|
| (1) A healthy 3-pod app: `wait_ready` returns `ready` with `ready_pods == desired_pods == 3` | `live/test_gap_c_live.py::TestWaitReady034.test_pycor_034_case_1_a_healthy_three_pod_app_is_ready_with_three_ready_pods` | SDK live (3 controllers, Docker) | `ok`. The test asserts state `ready` and `(app_id, 3, 3)` for ready and desired pods, then `deployment.status().state == "ready"`. In process: `test_deployments.WaitReadyTests.test_pycor_034_wait_ready_returns_only_on_ready_after_pending_and_rolling_out`, `ok` on 3.11 and 3.14. | `final-sdk-live/launch-gap-tests.log`; `final-sdk-unit/int-sdk-3.11.log`, `int-sdk-3.14.log` |
| (2) With v1 ready, v2 crash-loops: `wait_ready` of v2 raises `DeploymentFailedError` while v1 pods keep serving and `status()` of v2 never reports `ready` | `...test_pycor_034_case_2_a_crash_looping_v2_fails_while_v1_keeps_serving_and_never_reports_ready` | SDK live | `ok`. The test asserts `ready` is not in v2's state timeline, the last state is `failed`, `DeploymentFailedError` is raised, `status()` is `failed` on a later call, and the serving pods are v1's. In process: `test_pycor_034_failed_names_the_reason`, `ok` on both. | same |
| (3) Deploy v2 with a 30 s start delay, then v3 at once: v2's `wait_ready` raises `SupersededError`, v3's returns `ready`, v2's `status()` is `superseded` | `...test_pycor_034_case_3_superseded_by_v3_and_the_negative_control_of_a_poll_of_app_status` | SDK live | `ok`. Asserts `SupersededError` for v2, v3 `ready`, v2 `status().state == "superseded"`, a second `SupersededError` on a later wait, and that v2 is never `ready`. In process: `test_pycor_034_superseded_by_a_later_deploy_a_rollback_a_restart_and_a_removal`, `ok` on both. | same |
| (4) `apps.stop` during a wait raises `DeploymentStoppedError` and `status()` is `stopped` | `...test_pycor_034_case_4_stop_during_a_wait_raises_stopped_and_status_is_stopped` | SDK live | `ok` (the test also asserts `apps.status(app_id).stopped`). In process: `test_pycor_034_stopped_is_its_own_error_and_status_reports_stopped`, `ok` on both. | same |
| (5) A batch of one good and one crash-looping app raises `DeploymentFailedError` naming the bad one; the good app alone returns `ready` while a third unrelated app crash-loops | `...test_pycor_034_case_5_a_batch_with_a_crash_looping_app_fails_naming_it_and_the_good_app_alone_is_ready` | SDK live | `ok`. Asserts the bad id is in the error text and the good id is not; the good app alone is `unchanged` and `wait_ready` returns `ready`. In process: `test_pycor_034_a_batch_is_ready_only_when_every_passed_app_is`, `ok` on both. | same |
| (6) An identical redeploy during a rollout returns action `unchanged` and its `wait_ready` follows the in-progress generation to `ready` | `...test_pycor_034_case_6_an_identical_redeploy_during_a_rollout_follows_the_generation_in_progress` | SDK live | `ok`. Asserts action `unchanged`, `changes == []`, state `ready`, the first deployment is `ready` too, and the generation equals the app's generation. | same |
| Negative control: a build that polls `apps.status()` returns `ready` in case (3) and fails | the case 3 live test (the naive poll of `apps.status()` is read and must be `ready`, which shows the check is not vacuous); in process `test_pycor_034_negative_control_a_state_that_never_converges_is_not_returned` | SDK live; SDK unit | `ok` on both (unit on 3.11 and 3.14). | same |

Also passed on both interpreters: `test_pycor_034_status_is_one_get_for_the_deployment_and_leaves_the_state_alone`, `test_pycor_034_the_four_terminal_outcomes_are_distinct_classes_of_one_family`.

### Runs

- Tree `01d8c6e`, date 2026-12-11 (live scripts of commit `4349001`; `daemon/` and `sdk/` identical to `01d8c6e`).
- SDK live gap-test run (`-k pycor_024 -k pycor_010 -k pycor_034 -k pysec_004` on `test_gap_a_live`, `test_gap_b_live`, `test_gap_c_live`, `test_gap_e_live`): 10 tests OK, 169.477 s; the six cases are 6 of the 10.
- SDK unit suite, whole suite on 3.11 and 3.14: 881 tests, OK, 5 skipped on each; the 8 `pycor_034` tests are `ok` on both.

### Limits

- The first run of the launch test file in the SDK live run was ended by a crash of the harness's TLS proxy (`scripts/live/sdk/tcpproxy.py`), not of the SDK: the Python process died with a segmentation fault in libssl between the first and second test. The interrupted test was rerun alone once and passed, the four TLS tests that had not started then ran and passed, and the proxy was fixed afterwards (PR #58) without a repeat of the live run. No test of this record was in that file.
- The rubric asks for a state timeline as evidence. The live log prints `ok` only; the timeline is built and asserted inside case 2 but is not printed.
- The live cases ran once each (no rerun was needed). The log shows a `ResourceWarning` for an unclosed socket in case 4 (a helper thread that makes its own `Cluster`); the test passed.
- The log gives one total for the ten tests (169.477 s), not a time per case.

## Earlier evidence (1.0.0 and before)

No earlier evidence file existed for this record.
