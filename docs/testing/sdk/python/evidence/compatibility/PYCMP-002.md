# PYCMP-002

**Full rubric status** PASS (1.1.0, tree 01d8c6e)

[Rubric](../../rubrics/compatibility.csv)

## 1.1.0 launch evidence

PASS: on a three-machine cluster with 2 controllers stopped, 5 of 5 runs of the `unavailable` test raised `UnavailableError` with every attempt answered 503, and the other five codes, the 70 scripted answers and the negative control passed.

| Sentence of the pass criteria | Check | Where | Result | Source |
|---|---|---|---|---|
| `unauthenticated` (revoked key), `forbidden` (read key on a write), `not_found`, `conflict` (stale `expected_revision`), `invalid` (a value only the server rejects): class matches, `code` and `status` equal those of the same request sent raw, and `request_id` equals the id of that answer (body field and `X-Request-Id`) | `live/test_launch_live.py::TestErrorCodes002.test_pycmp_002_unauthenticated_forbidden_not_found_conflict_and_invalid_on_a_real_cluster`; also `live/test_gap_a_live.py::TestCompatibilityLive.test_pycmp_002_a_revoked_key_and_a_read_key_give_the_typed_errors` and `..._the_same_failures_through_the_sdk_and_through_a_plain_https_request` | SDK live (3 controllers, Docker) | `ok` in the first run of the launch file (before the crash, see Limits). All three `ok` again from the installed wheel and from the installed sdist on Python 3.11, 3.12, 3.13 and 3.14 (15 tests each, all OK; the gap_a live pair is in those runs, the launch-file test is the last of the 15). | `final-sdk-live/launch-file-attempt1-segfault.log`, `wheel-3.11.log` to `wheel-3.14.log` |
| `unavailable` (2 of 3 controllers stopped, SDK attached to the third): class matches, `code` and `status` equal those of the same request sent raw, `request_id` equals that answer's | `live/test_launch_live.py::TestErrorCodes002.test_pycmp_002_unavailable_with_two_of_three_controllers_stopped_and_the_sdk_attached_to_the_third` (the test no longer carries `expectedFailure`) | SDK live | 5 runs, each `ok`, each raised `UnavailableError`, each with every attempt answered 503 (5 attempts per run). Survivor index 0, 1, 2, 0, 1. Last attempt of each run, seconds after the second stop: run 1 60.32, run 2 58.12, run 3 58.47, run 4 58.50, run 5 58.00. The test asserts the exception is exactly `UnavailableError`, status 503, code `unavailable`, `request_id` equal to the last attempt's, and that a raw deploy to the survivor answers 503 `unavailable` with the body `request_id` equal to the `X-Request-Id` header. Test time: run 1 104.675 s; runs 2 to 5 79.6 to 81.7 s. | `final-sdk-live/pycmp002-run1.log` to `pycmp002-run5.log`, `pycmp002-summary.txt`, `SUMMARY.txt` |
| Scripted HTTPS endpoint: each of the 7 codes on 10 routes (70 answers) plus an unknown code and a non-JSON 502 body: classes as stated, the 7 codes give 7 distinct classes | `test_transport.ErrorMappingTests.test_pycmp_002_seven_codes_on_ten_routes_give_seven_classes`; `..._unknown_code_and_non_json_bodies_raise_the_base_class_with_the_status`; `test_gap_a.ErrorMappingGap.test_pycmp_002_each_of_the_7_codes_on_12_routes_and_a_stream_through_the_public_calls` and `..._an_unknown_code_and_a_body_that_is_not_the_error_json_raise_the_base_class_with_the_status`; also `test_pycmp_002_503_on_every_attempt_for_every_kind_is_unavailable_error` | SDK unit, 3.11 and 3.14 | `ok` on both for all five. | `final-sdk-unit/int-sdk-3.11.log`, `int-sdk-3.14.log` |
| Negative control: mapping `unavailable` to `TransportError` fails | `test_gap_a.ErrorMappingGap.test_pycmp_002_negative_control_mapping_unavailable_to_transport_error_is_noticed` | SDK unit, 3.11 and 3.14 | `ok` on both. | unit logs |

Other tests of the record that passed on both interpreters: `test_pycmp_002_the_request_id_falls_back_to_the_header`, `test_pycmp_002_unknown_outcome_after_retries_carries_status_and_message`, `test_pycmp_002_every_method_maps_each_documented_status_to_the_plans_class`, `test_pycmp_002_error_lines_map_like_error_answers`, `test_pycmp_002_an_error_line_ends_the_stream_with_the_mapped_error_and_nothing_follows`, `test_pycmp_002_the_class_of_the_last_attempt_decides_what_ends_the_watch`.

### Runs

- Tree `01d8c6e`, date 2026-12-11 (live scripts of commit `4349001`; `daemon/` and `sdk/` identical to `01d8c6e`).
- SDK unit suite, whole suite on 3.11 and 3.14: 881 tests, OK, 5 skipped on each; no skip belongs to this record.
- SDK live: launch file, first attempt (15:03:26); `unavailable` test alone, 5 runs (`pycmp002.sh`, runs 1 to 5, 15:03:57 to 15:14:07); wheel and sdist runs on 3.11 to 3.14.

### Limits

- The first run of the launch test file (`launch-file-attempt1-segfault.log`) was ended by a crash of the harness's TLS proxy (`scripts/live/sdk/tcpproxy.py`), not of the SDK: the Python process died with a segmentation fault in libssl, exit 139, 1 s after the `unavailable` test started and after the first test (the five other codes) had passed. The `unavailable` test was rerun alone (run 1, passed), then 4 more times (runs 2 to 5, all passed). The 4 TLS tests of the file, which had not started, were then run and passed. The proxy was fixed afterwards (PR #58) and the live run was not repeated after the fix.
- Which runs cover which tests: the five-code test passed in the first attempt and again in each of the 8 installed-package runs; the `unavailable` test never completed in the first attempt and has 5 passing runs.
- Each `unavailable` run spends about 58 to 60 s on its 5 attempts (the retry waits). The test stops 2 of 3 controllers itself and, in its `finally`, starts them and waits for 3 machines and a quorum before it ends; each run passed, so that wait did not time out.
- The negative control is a patch inside the test process, not a separately built SDK.
- The `curl` comparison is a raw HTTPS request from the test helper, not the `curl` program.

## Earlier evidence (1.0.0 and before)

## Code and performance review

- Verdict: PASS
- Source: `errors.py#error_from_response and transport.py#Transport.request/stream`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At `e339e2b`, the normal installed SDK calls included a revoked read token (401), forbidden write (403), missing app (404), stale revision (409), server-only rejection (400) and a metric write to a voter without a Raft leader after two peers stopped (503). Each typed exception retained the status, code, message and request ID from the same real daemon response captured by curl. The wire suite passed 70 exact error/route pairs and three unknown or non-JSON answers. Changing the unavailable mapping to TransportError failed the exact-class check. [Live curl equivalence and wire controls](https://github.com/nabedra/container-apps/actions/runs/47738765590).
- Outstanding: none
- Performance: Request recorder showed one request for each complete error on these ten routes.
