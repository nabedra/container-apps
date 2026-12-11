# PYSEC-004

**Full rubric status** PASS (1.1.0, tree 01d8c6e)

[Rubric](../../rubrics/security.csv)

## 1.1.0 launch evidence

PASS: every sentence is shown by a check that passed on the final tree: one exception of each of the 14 classes against a header-echoing server leaks nothing, the live end-to-end test with DEBUG logging and recorded warnings finds nothing, `repr(token)` redacts, and the header-in-message mutation is caught.

| Sentence of the pass criteria | Check | Where | Result | Source |
|---|---|---|---|---|
| Live cluster and a scripted HTTPS endpoint that echoes all request headers in its error messages; root logger at DEBUG capturing every record, `warnings` recording all: run the end-to-end suite and provoke 1 exception of each reachable class of the 14 | `test_gap_b.KeyTextSweepTests.test_pysec_004_one_exception_of_each_of_the_14_classes_with_a_header_echoing_server_leaks_nothing`; `test_construction.KeySecrecyTests.test_pysec_004_a_server_that_echoes_the_request_headers_cannot_make_the_sdk_leak`; live `test_gap_e_live.TestNoLeaks004And006.test_pysec_004_no_key_or_token_value_in_any_text_log_warning_or_traceback` (root logger at DEBUG, `warnings` recording, the end-to-end calls) and `test_gap_b_live.TestKeysAndTls.test_pysec_004_006_a_failing_call_and_a_secret_write_leave_no_key_or_value_in_text_or_memory` | SDK unit, 3.11 and 3.14 (scripted endpoint); SDK live (3 controllers, Docker) | `ok` on all. Live: both tests in the gap-test run (10 tests OK, 169.477 s). | `final-sdk-unit/int-sdk-3.11.log`, `int-sdk-3.14.log`; `final-sdk-live/launch-gap-tests.log` |
| Search for the admin key, its secret part, a created token's value, a join token's `bootstrap` and its secret in all records, warnings, formatted tracebacks (chained) and the `repr` and `str` of every object reachable from the `Cluster` through `gc.get_referents`: 0 hits outside the `Token` attribute itself | the same tests; `test_construction.KeySecrecyTests.test_pysec_004_no_exception_path_leaks_the_key`, `..._no_object_reachable_from_the_cluster_holds_the_key`, `..._the_key_travels_only_in_the_authorization_header`, `..._the_sdk_logs_and_warns_about_nothing`; `test_pysec_004_error_lines_redact_the_key` | SDK unit, 3.11 and 3.14; SDK live | `ok` on all (the unit tests on both interpreters). | same |
| `repr(token)` shows neither `value` nor `bootstrap` | `test_results.ImmutabilityTests.test_pysec_004_token_repr_never_shows_value_or_bootstrap` | SDK unit, 3.11 and 3.14 | `ok` on both. | unit logs |
| Negative control: a build that puts request headers in `TransportError` messages fails | `test_gap_b.KeyTextSweepTests.test_pysec_004_negative_control_a_build_that_puts_request_headers_in_transport_error_messages_fails` | SDK unit, 3.11 and 3.14 | `ok` on both. | unit logs |

### Runs

- Tree `01d8c6e`, date 2026-12-11 (live scripts of commit `4349001`; `daemon/` and `sdk/` identical to `01d8c6e`).
- SDK unit suite, whole suite on 3.11 and 3.14: 881 tests, OK, 5 skipped on each (497.601 s and 524.954 s); no skip belongs to this record.
- SDK live gap-test run (`-k pycor_024 -k pycor_010 -k pycor_034 -k pysec_004`): 10 tests OK, 169.477 s; 2 of the 10 are the PYSEC-004 tests.

### Limits

- The first run of the launch test file in the SDK live run was ended by a crash of the harness's TLS proxy (`scripts/live/sdk/tcpproxy.py`), not of the SDK: the Python process died with a segmentation fault in libssl between the first and second test. The interrupted test was rerun alone once and passed, the four TLS tests that had not started then ran and passed, and the proxy was fixed afterwards (PR #58) without a repeat of the live run. No test of this record was in that file.
- The live tests print `ok` only; the search results (0 hits) are asserted by the tests and not printed.
- The "14 classes" are the reachable classes the test enumerates; the log does not list them.
- The negative control is a patched build inside the test process, not a separately built SDK.

## Earlier evidence (1.0.0 and before)

## Code and performance review

- Verdict: UNVERIFIED
- Source: `status.py#Token.__str__; transport.py#Transport._response_error; credentials.py#Credentials`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Changed token text to ID and scrubbed echoed bearer from error message, request ID and args. Scripted admin token echo and created token repr/str assertions passed. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07 defensive follow-up): Checked the installed SDK's normal public representations, warnings and debug records. The recorded scope took 0.114 s under a 40 s watchdog and returned partial pass. Remaining work includes full exception/failure corpus, controlled echoed headers and altered redaction. [Targeted observation and scope](../../../../daemon/evidence/laptop-followup/defensive-observations.jsonl).
- Outstanding: All nine exception classes under captured logs/warnings/tracebacks and live T8, reachability scan and error-header mutation.
- Performance: No separate performance obligation.
