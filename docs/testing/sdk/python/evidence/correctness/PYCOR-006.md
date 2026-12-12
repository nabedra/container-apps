# PYCOR-006

**Full rubric status** PASS (1.1.0, tree 01d8c6e)

[Rubric](../../rubrics/correctness.csv)

## 1.1.0 launch evidence

PASS: every check passed, and the live corpus agreed with the daemon on all 74 documents (49 refused, 25 accepted, 0 mismatches). The negative control "a build that reports the defects in set order fails the repeated-run check" was not shown in the first pass; it was added afterwards as a test that runs a set-order build in 20 child processes, and it is now shown.

| Sentence of the pass criteria | Check | Where | Result | Source |
|---|---|---|---|---|
| Corpus of 60 declarations: 20 valid and 40 each with exactly one defect of a different locally checkable kind across all spec classes | `test_gap_a.CorpusOf60Tests.test_pycor_006_the_local_verdicts_of_the_60_declarations` (local verdicts under an audit hook) | SDK unit, 3.11 and 3.14 | `ok` on both. Live corpus lines read back from the log: 60 documents, SDK rejected 40 and accepted 20. | `final-sdk-unit/int-sdk-3.11.log`, `int-sdk-3.14.log`; `final-sdk-live/pycor006-corpus.log` |
| For each, the SDK's local verdict equals the daemon's answer to the same raw JSON document: the 40 rejected locally and answered `invalid`, the 20 accepted locally and not answered `invalid`; each local `path` equals the daemon's `path` | `live/test_gap_a_live.py::TestDeclarationsLive.test_pycor_006_the_daemon_refuses_the_40_invalid_declarations_and_accepts_the_20_valid_ones_like_the_sdk` (each document prints a `PYCOR-006 VERDICT` line with the SDK and daemon answers) | SDK live (3 controllers, Docker) | `ok`, 1.677 s. Counted from the 74 printed lines: of the first 60, 40 SDK `rejected` and daemon `invalid`, 20 SDK `accepted` and daemon `accepted`, 40 of 40 paths equal, 0 disagreements. 14 further cron documents (never-occurring dates, forms outside the grammar, valid look-alikes, the Madrid time-zone gap): 9 refused with the same `schedule` path, 5 accepted, 0 disagreements. All 74: 49 refused, 25 accepted, 49 of 49 paths equal. The 60 include Connection documents (`connection to itself` refused at `target`, `unknown protocol` refused at `protocol`, `udp connection` accepted), which the earlier live test skipped. | `final-sdk-live/pycor006-corpus.log`, `SUMMARY.txt` |
| A declaration with 5 defects (`id`, `pod_spec.image`, `pod_spec.port`, `scale`, `routes[0].domain`) raises `ValidationError` with path `id`, a message that names only that path, identical in 20 repeated runs whatever the key order; with that fixed the next is `pod_spec.image` | `test_specs.ValidationTableTests.test_pycor_006_a_declaration_with_five_defects_reports_the_first_in_document_order` and `..._names_the_same_first_path_on_every_run` (20 raises: 10 in the given key order, 10 reordered; none of the other four paths in the text; then `pod_spec.image`); `test_gap_a.FirstDefectTests.test_pycor_006_twenty_runs_and_any_order_of_the_callers_keys_give_the_same_error`; `test_spec_order` (75 tests) | SDK unit, 3.11 and 3.14 | `ok` on both: both `test_specs` tests, the 20-runs test, and 75 of 75 `test_spec_order` tests. | unit logs |
| The audit hook records 0 `socket.connect` and `socket.getaddrinfo` events during local validation | `test_gap_a.FirstDefectTests.test_pycor_006_local_rejection_through_the_deploy_call_makes_no_network_call`; `test_spec_order.TestBatch.test_pycor_006_local_rejection_of_every_class_makes_no_network_call_and_no_request` | SDK unit, 3.11 and 3.14 | `ok` on both (asserts no `socket.connect` or `socket.getaddrinfo` event and, in the first, no event at all). | unit logs |
| Negative control: removing the DNS-label check on `App.id` makes a case disagree with the server | `test_gap_a.FirstDefectTests.test_pycor_006_negative_control_without_the_dns_label_check_a_bad_app_id_reaches_the_server` (the check patched out in process; the bad id is then sent, 1 request) | SDK unit, 3.11 and 3.14 | `ok` on both. The live corpus shows the daemon answers `invalid` at `id` for that id (`app id with an upper-case letter`). | unit logs; `pycor006-corpus.log` |
| Negative control: a build that reports the defects in set order or the last defect first fails the repeated-run check | `test_spec_order.TestNegativeControls`: `test_a_podspec_that_checks_health_before_the_fields_in_front_of_it_is_caught`, `test_a_pricesheet_that_checks_rules_before_basis_is_caught_the_way_the_old_defect_showed`, `test_the_same_pairs_with_the_oracle_order_reversed_fail_every_pair`; for set order, `test_gap_a.FirstDefectTests.test_pycor_006_negative_control_a_build_that_reports_the_defects_in_set_order_fails_the_repeated_run_check`: 20 child processes with `PYTHONHASHSEED` 0 to 19 run the real SDK on the five-defect `App` (keys shuffled by the seed) and must pass the repeated-run check (every run reports path `id`, a message that names only `id`, the same answer in all 20); 20 more children run an SDK whose `App._read` is patched to collect the five defects keyed by path, put the five paths in a Python `set` and raise the error of the path the set yields first, and must fail the same check (`repeated_run_problems`, also applied to the in-process 20-run test) | SDK unit, 3.11 and 3.14 | `ok` on both. Later-defect-first is shown by two patched builds that the pair tests catch and by a reversed oracle. Set order: the 20 real children pass the check; the 20 set-order children fail it. They reported 5 distinct paths over the 20 seeds on 3.11 and 5 on 3.14, the same list on both (`id` 5 times, `pod_spec.image` 5, `pod_spec.port` 3, `scale` 1, `routes[0].domain` 6), so 15 of 20 runs named a path other than `id` and the answers differed between runs. | `pycor006-control/py3.11.log`, `py3.14.log`; unit logs |

### Runs

- Tree `01d8c6e`, date 2026-12-11 (live scripts of commit `4349001`; `daemon/` and `sdk/` identical to `01d8c6e`).
- SDK unit suite, whole suite on 3.11 and 3.14: 881 tests, OK, 5 skipped on each (497.601 s and 524.954 s); no skip belongs to this record.
- SDK live: `pycor006.sh` step, the one corpus test: 1 test OK, 1.677 s.
- Set-order control, date 2026-12-11: commit `29c4e42` (one commit on `690c488` that changes only `sdk/python/tests/test_gap_a.py`; `git diff --stat 01d8c6e 29c4e42 -- sdk/python/src` is empty, so `sdk/python/src` is identical to tree `01d8c6e`). Modules `test_gap_a test_specs test_spec_order` on 3.11 and on 3.14: 218 tests, OK, 1 skipped on each (51.540 s and 56.192 s); the skip is `test_pycmp_005_the_wheel_installs_and_works_in_a_fresh_venv_of_every_interpreter_of_nca_pythons` (skipped with the message `NCA_PYTHONS names more interpreters (3.12, 3.13, ...) to install into`), not part of this record. Logs `pycor006-control/py3.11.log` and `py3.14.log`, tree in `pycor006-control/tree.txt`.

### Limits

- The first run of the launch test file in the SDK live run was ended by a crash of the harness's TLS proxy (`scripts/live/sdk/tcpproxy.py`), not of the SDK: the Python process died with a segmentation fault in libssl between the first and second test. The interrupted test was rerun alone once and passed, the four TLS tests that had not started then ran and passed, and the proxy was fixed afterwards (PR #58) without a repeat of the live run. The corpus test of this record is not in that file and ran separately after it.
- The corpus of the live test is 74 documents (the 60 of the record plus 14 cron documents), not 60; the first 60 are counted separately above. Disposable ids and their removal are in the test; the log does not show the cleanup.
- The negative controls are patches of the SDK inside the test process, not separately built SDKs. The DNS-label control shows the request reaching a scripted endpoint; that the daemon refuses that id comes from the live corpus.
- The set-order build is a patch of `App._read` inside child processes of the test (decision 73), not a separately built SDK. The seeds are fixed (`PYTHONHASHSEED` 0 to 19), so the paths the set-order build reports depend on CPython's string hash; the test asserts that the build fails the repeated-run check, not a particular list of paths.
- The earlier 2026-12-07 rounds below were run on `/v1` plan routes and are history.

## Earlier evidence (1.0.0 and before)

## Code and performance review

- Verdict: FAIL
- Source: `specs.py#_Validator.run/app and units.py#is_valid_name; daemon/src/state/blueprint.rs#valid_name`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The daemon name admission and SDK name rule now both reject non-DNS-safe names and oversized ordinals. SDK validators distinguish self-contained documents from partial changes that can reference existing resources. The 60-value scripted sender corpus covers names, units, numbers, enums and replica counts. A 60-document laptop run compared local construction and validation with the stock daemon HTTPS plan route. The local validator performed zero socket calls and the two surfaces disagreed on 15 documents. The daemon accepted several locally invalid values. The recorded cases pair each exact path and error message, including duration units, request units and probe values. [Case table](../laptop-2026-12-07/validation-observations.jsonl).
- Outstanding: Align live server validation with the supported SDK spec, verify five independent field diagnostics on a combined invalid blueprint and run the matched duplicate-name regression.
- Performance: Zero network effects of all 60 validation cases unmeasured.

## Beta blocker run (2026-12-07)

- Verdict: FAIL
- Tested commit: `bb/admission` 4978cd6.
- Driver: [pycor006.py](../../../daemon/helpers/../../sdk/python/helpers/correctness/PYCOR-006/pycor006.py) against the live fixture's plan route. [Rows](assets/PYCOR-006/live-compare.jsonl).
- 60-document corpus (20 valid, 40 one-defect): validate() and plan agree on all 60; 0 `socket.connect` or `getaddrinfo` events while validate() ran.
- An extra 25-document set of offline-checkable kinds (duplicate pod/app/volume/route/job names, missing mount volume, `depends_on` missing / self / cycle, route target missing / undeclared port / duplicate claim, cron missing job, connection ends, duplicate port, requests above limits, bounds): validate() and plan agree on all of them. Three differ: a never-occurring cron, an unknown time zone and an unknown field are accepted by validate() and refused by plan (outside the rule list of the rubric).
- FAIL: the message does not name the field path for every problem. Unit errors give `invalid volume size unit` or `invalid health interval unit` without any path, and the five-defect document raised only `invalid health interval unit` (1 problem, 0 of 5 paths); the daemon names all 4 it could parse.
- Missing: the negative control (removing the duplicate-pod check from validate()).

### Retest on beta/launch-blockers 71bfb9f (2026-12-07)

- Verdict: PARTIAL_PASS
- Live plan route: 60-document corpus 0 disagreements; the 25 extra documents (including unknown field, never-occurring cron, unknown zone) 0 disagreements; 0 socket events during validate(). The five-defect document now raises one error listing all 5 paths (`apps[0].volumes[0].size`, `...readiness.interval`, `...jobs[0].timeout`, `...crons[0].job`, `apps[1].pods[0].resources.cpu`). [rows](assets/PYCOR-006/retest-live-compare.jsonl)
- Missing: negative control (removing the duplicate-pod check from validate()).

## Final gap round (2026-12-07)

- Verdict: PASS
- Tested: `beta/launch-blockers` bbb164b (clone `bbt/gap-live`), debug build `cargo build --locked`; SDK from `sdk/python/src`. Host `uptime` at start: `19:13:00 up 1 day, 9:18, load average: 38.58, 15.62, 7.85`.
- Driver: [pycor006.py](../../helpers/correctness/PYCOR-006/pycor006.py) against the live plan route of cluster A, run once. 60-document corpus (20 valid, 40 one-defect) plus the 25 extra offline-checkable documents: `validate()` and `cluster.plan()` agree on all 85; 0 `socket.connect` or `getaddrinfo` events during the `validate()` calls; the five-defect document raises one error listing all 5 paths (`apps[0].volumes[0].size`, `apps[0].pods[0].readiness.interval`, `apps[0].jobs[0].timeout`, `apps[0].crons[0].job`, `apps[1].pods[0].resources.cpu`; the server names the 4 it can parse). [Rows](assets/PYCOR-006/final-gap-live-compare.jsonl).
- Negative control (copy of the SDK in a separate discarded worktree, duplicate-pod-name check removed from `specs.py`, `for entries in (volumes, routes, jobs, crons)`): same driver, 1 disagreement of 85, `B duplicate pod name` (the SDK accepts, the server answers `duplicate pod "fe" in app "web"`). [Rows](assets/PYCOR-006/final-gap-negative-control.jsonl).
