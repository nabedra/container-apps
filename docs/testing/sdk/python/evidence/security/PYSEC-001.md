# PYSEC-001

**Full rubric status** PASS (1.1.0, tree 01d8c6e)

[Rubric](../../rubrics/security.csv)

## 1.1.0 launch evidence

PASS: every sentence is shown by a check that passed on the final tree: the five bad certificates are refused under each process setting with 0 requests received, the right and rotated certificates are accepted, plain HTTP on the TLS port is refused with no secret sent, and the hostname-off mutation is caught.

| Sentence of the pass criteria | Check | Where | Result | Source |
|---|---|---|---|---|
| Scripted HTTPS endpoint presenting another CA, a self-signed one, an expired one from the key's CA, one naming another IP, one from a CA in the default store, and the right one, then a rotated leaf: the first 5 raise `TransportError` on the first call, after a swap and on a watch reconnect with 0 secrets received; the right certificate and the rotated leaf succeed | `test_gap_b.TlsGapTests.test_pysec_001_the_five_bad_certificates_are_refused_and_the_right_ones_accepted_under_each_process_setting`; `..._a_swapped_certificate_is_refused_on_the_next_call_and_the_same_client_recovers`; `..._a_watch_reconnect_to_a_swapped_certificate_is_refused`; `..._a_ca_in_the_default_store_is_really_trusted_by_the_process_and_still_refused_by_the_sdk` (control); `..._the_name_is_checked_as_well_as_the_chain`; `test_construction.TlsTrustTests.test_pysec_001_only_the_keys_ca_is_trusted`, `..._a_failed_verification_is_not_followed_by_a_weaker_connection` | SDK unit, 3.11 and 3.14 | `ok` on both for all seven. The first test asserts `TransportError` on the first call with 0 requests received for each bad certificate, and that the right certificate and a rotated leaf of the same CA succeed. | `final-sdk-unit/int-sdk-3.11.log`, `int-sdk-3.14.log` |
| The same on a real cluster | `live/test_launch_live.py::TestTlsRefusal001`: `test_pysec_001_a_certificate_of_another_ca_is_refused_on_a_real_cluster`, `..._a_certificate_that_does_not_name_the_host_is_refused_on_a_real_cluster`, `..._the_forged_key_of_the_proxys_own_ca_is_accepted_as_the_positive_control` | SDK live (3 controllers, Docker; a TLS proxy of the harness presents the certificates) | All 4 tests of the class (the three named, and `..._no_switch_...` in the next row) `ok`, 0.104 s, run after the first attempt of the file stopped (see Limits). Also `ok` from the installed wheel and the installed sdist on Python 3.11, 3.12, 3.13 and 3.14 (15 tests each, all OK). | `final-sdk-live/launch-file-tls001.log`, `wheel-3.11.log` to `wheel-3.14.log` |
| The same results with `PYTHONHTTPSVERIFY=0`, with `SSL_CERT_FILE` naming the wrong CA, and with `ssl._create_default_https_context` replaced by the unverified one | `test_construction.TlsTrustTests.test_pysec_001_environment_and_process_settings_cannot_widen_trust`; `test_gap_b.TlsGapTests.test_pysec_001_a_swapped_certificate_is_refused_under_each_process_setting_too`; live `TestTlsRefusal001.test_pysec_001_no_switch_turns_verification_off_or_widens_trust` | SDK unit, 3.11 and 3.14; SDK live | `ok` on all. The five-bad-certificates test of the first row runs each certificate under no setting, `PYTHONHTTPSVERIFY=0`, `SSL_CERT_FILE` naming the wrong CA and an unverified default https context. | unit logs; `launch-file-tls001.log` |
| A server speaking plain HTTP on the HTTPS port makes the handshake fail, raises `TransportError`, and a loopback capture holds 0 occurrences of the secret or `Authorization` | `test_construction.TlsTrustTests.test_pysec_001_plain_http_on_the_https_port_is_refused_without_sending_the_secret` | SDK unit, 3.11 and 3.14 | `ok` on both. Asserts `TransportError`, that the client did send bytes (a TLS hello), and that the captured bytes hold no `Authorization`, no key marker and no `HTTP/1.1`. | unit logs |
| Negative control: a build with hostname checking off accepts the wrong-IP certificate and fails | `test_gap_b.TlsGapTests.test_pysec_001_negative_control_a_build_with_hostname_checking_off_accepts_the_wrong_ip_certificate` | SDK unit, 3.11 and 3.14 | `ok` on both. | unit logs |

Version-specific tests, one runs on each interpreter: `test_pysec_001_strict_x509_verification_is_on` (a leaf without an Authority Key Identifier is refused) is `ok` on 3.14 and skipped on 3.11 (`strict X.509 verification is on from Python 3.13`); `test_pysec_001_leaf_without_aki_is_accepted_before_3_13` is `ok` on 3.11 and skipped on 3.14.

### Runs

- Tree `01d8c6e`, date 2026-12-11 (live scripts of commit `4349001`; `daemon/` and `sdk/` identical to `01d8c6e`).
- SDK unit suite, whole suite on 3.11 and 3.14: 881 tests, OK, 5 skipped on each (497.601 s and 524.954 s). One skip per interpreter is the version-specific test above.
- SDK live: launch file first attempt; `TestTlsRefusal001` run (`launch-file-tls001`, 4 tests OK); wheel and sdist live runs on 3.11 to 3.14.

### Limits

- The first run of the launch test file (`launch-file-attempt1-segfault.log`) was ended by a crash of the harness's TLS proxy (`scripts/live/sdk/tcpproxy.py`), not of the SDK: the Python process died with a segmentation fault in libssl between the first test and the second. The 4 TLS tests of this record (`TestTlsRefusal001`) had not started in that attempt. The interrupted test (an error-code test of PYCMP-002) was rerun alone once and passed, then the 4 TLS tests were run and passed (0.104 s). The proxy was fixed afterwards (PR #58) and the live run was not repeated after the fix.
- Which runs cover which tests: the 4 live TLS tests have no run in the first attempt; they have one run on the cluster after it, and one run in each of the 8 installed-package runs (wheel and sdist on 3.11 to 3.14), all passed.
- The live TLS tests go through the harness proxy, which is the component that crashed once. The unit tests (scripted endpoint) use no proxy and passed on both interpreters.
- The wrong-CA, wrong-name and process-setting rows are shown by in-process and live tests; the loopback capture of the plain-HTTP case is the test server's own received bytes, not a packet capture.
- The negative control is a patched build inside the test process, not a separately built SDK.

## Earlier evidence (1.0.0 and before)

## Code and performance review

- Verdict: PASS
- Source: `transport.py#Transport.__init__/_new_conn and _parse_endpoint`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At `5520195`, the HTTPS fixture checked five certificates (another CA, self-signed, expired, wrong IP, matching IP) against independently set `PYTHONHTTPSVERIFY=0`, process-global unverified SSL context, both settings and neither. Each certificate/configuration pair was exercised on connect, failover and watch reconnect. Rejected peers received zero HTTP requests. A root added to the fixture's process trust store was trusted with `ca=None` and rejected with explicit PEM credentials. A scratch build disabling hostname verification failed the wrong-host check as intended. [TLS matrix and mutation logs](https://github.com/nabedra/container-apps/actions/runs/47735960649).
- Outstanding: none
- Verification (2026-12-07): Installed fixed wheel verified the fixture CA on normal requests and kept request counts at zero for the untrusted and wrong-host certificate cases. Strict leaf validation on installed WSL CPython 3.13 and 3.14 stayed enabled during the initial T8 runs. [Fixture trust and request counts](../laptop-2026-12-07/final-wire-observations.jsonl), [CPython 3.13 strict-mode witness](../laptop-2026-12-07/python3.13-strict-leaf.txt).
- Performance: TLS verification happens before sending any HTTP request. No separate latency obligation.
