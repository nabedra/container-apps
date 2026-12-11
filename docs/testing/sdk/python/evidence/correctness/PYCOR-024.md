# PYCOR-024 One URL and one nca_v1 key are enough to connect

**Full rubric status** PASS (1.1.0, tree 01d8c6e)

[Rubric](../../rubrics/correctness.csv)

## 1.1.0 launch evidence

PASS: every sentence of the pass criteria is shown by a check that passed on the final tree, and the live check connects with the key alone in a process with an empty environment (`env={}`, `python3 -I`) for an admin key and a `read` key.

| Sentence of the pass criteria | Check | Where | Result | Source |
|---|---|---|---|---|
| In-process with an audit hook on `socket.*` and `open`: 20 malformed keys raise `ValidationError` with 0 events, key text and secret absent from `str`, `repr` and traceback | `test_construction.ApiKeyTests.test_pycor_024_malformed_keys_fail_locally_without_echo` | SDK unit, Python 3.11 and 3.14 | `ok` on both. The test asserts at least 20 cases (`assertGreaterEqual(len(cases), 20)`), and for each case `recorder.events == []`, no key text in the exception text and `path` naming `api_key`. The log prints the test as one line, not the case count. | `final-sdk-unit/int-sdk-3.11.log`, `int-sdk-3.14.log` |
| Valid keys with the CA as PEM and as DER are accepted | `test_construction.ApiKeyTests.test_pycor_024_valid_keys_in_every_spelling_are_accepted` | SDK unit, 3.11 and 3.14 | `ok` on both (PEM, DER padded, DER unpadded, padded base64url parts, an extra metadata field; 0 audit events). | same |
| Live cluster with a private CA, process with an empty environment: `Cluster(url, api_key=key).status()` returns the cluster id, for the admin key and for a `read` key from `tokens.create` | `live/test_gap_a_live.py::TestEndpointsLive.test_pycor_024_a_process_with_an_empty_environment_connects_with_the_key_alone_for_an_admin_and_a_read_key` (subprocess with `env={}`; compares with `status().id`; compares with `nca cluster status --json` when `NCA_BIN` and `NCA_BIN_HOME` are set, which the harness env file sets) | SDK live (3 controllers `m1` to `m3` in Docker, client container) | `ok` in the gap-test run (10 tests, 169.477 s). Also `ok` from the installed wheel and from the installed sdist on Python 3.11, 3.12, 3.13 and 3.14 (15 tests each, all OK). | `final-sdk-live/launch-gap-tests.log`, `wheel-3.11.log` to `wheel-3.14.log` |
| Same, against a private CA in process | `test_gap_a.OneKeyIsEnoughTests.test_pycor_024_a_process_with_an_empty_environment_connects_with_an_admin_key_and_a_read_key` | SDK unit, 3.11 and 3.14 | `ok` on both. | `int-sdk-3.11.log`, `int-sdk-3.14.log` |
| Negative control: a build that also requires a CA argument or reads `~/.config/nca` fails the empty-environment case | `test_gap_a.OneKeyIsEnoughTests.test_pycor_024_negative_control_a_build_that_reads_the_environment_fails_the_empty_environment_run` (a mutant run in the same empty environment: non-zero exit, `KeyError` on stderr, 0 requests) | SDK unit, 3.11 and 3.14 | `ok` on both. | same |

Other tests of the record that passed on both interpreters: `test_pycor_024_a_key_the_server_rejects_fails_at_the_first_call_not_at_construction`, `test_pycor_024_a_silent_listener_is_a_transport_error_and_sends_nothing`, `test_pycor_024_sdk_01_url_and_key_are_enough`, `test_pycor_024_constructor_signature`, `test_pycor_024_endpoint_is_read_only`, `test_pycor_024_construction_validates_its_other_arguments`.

### Runs

- Tree `01d8c6e`, date 2026-12-11 (live scripts of commit `4349001`; `daemon/` and `sdk/` are identical to `01d8c6e`).
- SDK unit suite, whole suite on Python 3.11 and on Python 3.14: 881 tests, OK, 5 skipped on each (497.601 s and 524.954 s). None of the 5 skips is a test of this record.
- SDK live: gap-test run (`-k pycor_024 -k pycor_010 -k pycor_034 -k pysec_004`, 10 tests OK); wheel and sdist live runs on 3.11 to 3.14 (`wheels.sh`).

### Limits

- The first run of the launch test file in the SDK live run was ended by a crash of the harness's TLS proxy (`scripts/live/sdk/tcpproxy.py`), not of the SDK: the Python process died with a segmentation fault in libssl between the first and second test (`launch-file-attempt1-segfault.log`). The interrupted test was rerun alone once and passed, the four TLS tests that had not started then ran and passed, and the proxy was fixed afterwards (PR #58) without a repeat of the live run. No test of this record was in that file.
- The unit log prints one line per test, so the number of malformed-key cases (at least 20) is read from the test's assertion, not from the log.
- The negative control is a mutant process started by the test, not a separately built SDK.
- The live log prints `ok` only; it does not print the cluster id or the comparison with the CLI output.

## Earlier evidence (1.0.0 and before)

No earlier evidence file existed for this record.
