# PYCOR-010 apply returns the committed revision

**Full rubric status** PASS (1.1.0, tree 01d8c6e)

[Rubric](../../rubrics/correctness.csv)

## 1.1.0 launch evidence

PASS: every sentence is shown by a check that passed on the final tree; the live run made 20 sequential deploys that each returned the next revision, and a deploy of a never-ready app returned in under 5 s.

| Sentence of the pass criteria | Check | Where | Result | Source |
|---|---|---|---|---|
| The 4 combinations of `refresh_images` and `expected_revision` send exactly the stated query flag (only for `True`) and `If-Match` header (only when given), and a body that holds only the apps | `test_gap_a.DeployReturnsCommittedTests.test_pycor_010_the_four_combinations_send_the_flag_only_for_true_and_if_match_only_when_given`; `test_deployments.BatchDeployTests.test_pycor_010_refresh_images_is_a_query_flag_only_when_true` | SDK unit (scripted HTTPS endpoint), 3.11 and 3.14 | `ok` on both. The first test runs the 4 combinations on both entry points (`apps.deploy` and `cluster.deploy`) and asserts the query is `{"refresh_images": ["true"]}` only for `True`, never `refresh_images=false`, `If-Match` only when given, and no `refresh_images` or `expected_revision` in the body. | `final-sdk-unit/int-sdk-3.11.log`, `int-sdk-3.14.log` |
| A batch of 3 apps is 1 request with 3 documents | `test_deployments.BatchDeployTests.test_pycor_038_a_batch_is_one_atomic_request` | SDK unit, 3.11 and 3.14 | `ok` on both. Asserts one `POST /v2/apps:deploy` whose `apps` list is `["c", "a", "b"]` and 1 request in total. | same |
| `cluster.deploy()` and a batch with a repeated id raise `ValidationError` with 0 requests | `test_pycor_038_an_empty_batch_and_a_non_app_are_refused_locally`; `test_pycor_038_a_repeated_id_is_refused_locally_at_the_second_position` | SDK unit, 3.11 and 3.14 | `ok` on both. Empty batch gives `ValidationError` at `apps`; a repeated id at `apps[2].id`; 0 API requests in both. | same |
| An answer naming revision 17 returns a `Deployment` numbered 17 with the answer's `changes` | `test_gap_a.DeployReturnsCommittedTests.test_pycor_010_an_answer_naming_revision_17_gives_a_deployment_numbered_17_with_the_answers_values` | SDK unit, 3.11 and 3.14 | `ok` on both. | same |
| Live: 20 sequential deploys, each changing one env value; each returned revision is the previous plus 1 and equals the next `status().revision` | `live/test_gap_a_live.py::TestDeclarationsLive.test_pycor_010_twenty_sequential_deploys_each_return_the_next_revision_and_a_never_ready_app_returns_within_5_seconds` | SDK live (3 controllers, Docker) | `ok` (gap-test run, 10 tests OK in 169.477 s). The test asserts `deployment.revision == previous + 1` and `== status().revision` for each of the 20 deploys. In process: `test_pycor_010_twenty_sequential_deploys_each_return_the_next_revision_which_status_reports`, `ok` on 3.11 and 3.14. | `final-sdk-live/launch-gap-tests.log`; unit logs |
| A deploy of an app whose container never becomes ready returns within 5 s | the same live test (a `sleep 3600` app; asserts the deploy takes under 5.0 s); in process `test_pycor_010_a_deploy_returns_when_the_answer_arrives_and_never_waits_for_pods` | SDK live; SDK unit | `ok` on both. The log does not print the measured time; the test fails if it is 5 s or more. | same |
| Negative control: a build that returns the revision read before the write fails | `test_pycor_010_negative_control_a_build_returning_the_revision_read_before_the_write_is_caught` | SDK unit, 3.11 and 3.14 | `ok` on both. | unit logs |

### Runs

- Tree `01d8c6e`, date 2026-12-11 (live scripts of commit `4349001`; `daemon/` and `sdk/` identical to `01d8c6e`).
- SDK unit suite, whole suite on Python 3.11 and 3.14: 881 tests, OK, 5 skipped on each (497.601 s and 524.954 s); no skip belongs to this record.
- SDK live gap-test run (`-k pycor_024 -k pycor_010 -k pycor_034 -k pysec_004`): 10 tests OK, 169.477 s.

### Limits

- The first run of the launch test file in the SDK live run was ended by a crash of the harness's TLS proxy (`scripts/live/sdk/tcpproxy.py`), not of the SDK: the Python process died with a segmentation fault in libssl between the first and second test. The interrupted test was rerun alone once and passed, the four TLS tests that had not started then ran and passed, and the proxy was fixed afterwards (PR #58) without a repeat of the live run. No test of this record was in that file.
- The live log prints `ok` only: the 20 revisions and the time of the never-ready deploy are asserted by the test but not printed.
- The negative control is a patched build inside the test process (`mock.patch`), not a separate build.

## Earlier evidence (1.0.0 and before)

The section below is the earlier record of this file. It describes the `/v1` blueprint API of 1.0.0 and is kept as history; it does not apply to the 1.1.0 verdict above.

## Code and performance review

- Verdict: PASS
- Source: `handles.py#BlueprintCollection.apply and status.py#Revision.from_dict`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Observed PUT to /v1/blueprint with If-Match and unchanged body. The returned SDK revision matched the fixture reply. Hosted driver verifies 20 increments, status and history against the live daemon. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). The four scripted apply combinations recovered revision 17 and sent matching If-Match and prune values. In WSL the 20 live revisions advanced consecutively and agreed with status and history. The daemon committed a pod with a permanently failing readiness probe within 29 ms while its instance was Pending. The rebuilt stale-return wheel failed the revision-17 wire check. [Wire cases](../laptop-2026-12-07/blueprint-wire-exact-observations.jsonl), [live series](../laptop-2026-12-07/live-observations.jsonl), [unready timing](../laptop-2026-12-07/blueprint-observations.jsonl), [negative](../laptop-2026-12-07/control-apply-old-revision.txt).
- Outstanding: none
- Performance: 5 s bound on apply of a permanently unready pod unmeasured.
