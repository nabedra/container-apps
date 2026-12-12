# PYCMP-008

**Full rubric status** PASS (1.1.0, tree 01d8c6e)

[Rubric](../../rubrics/compatibility.csv)

## 1.1.0 launch evidence

PASS: in CI run 48807800347 on a GitHub-hosted runner, `python -m build` made a `py3-none-any` wheel and an sdist that each installed into a fresh venv on Python 3.11, 3.12, 3.13 and 3.14, imported as 1.1.0, installed 30 equal files, and the `status()` smoke passed in both venvs on all four.

| Sentence of the pass criteria | Check | Where | Result | Source |
|---|---|---|---|---|
| `python -m build` produces both artifacts; the wheel tag is `py3-none-any` | `scripts/ci/sdk_package_check.py` step 1, in jobs `sdk-package` and `install-smoke` ("PYCMP-008, SDK package check against this cluster"); `test_gap_a.PackagingTests.test_pycmp_008_the_wheel_is_pure_python_py3_none_any_and_the_sdist_comes_from_the_same_source` | CI (hosted runner, driver Python 3.14.10); SDK unit 3.11 and 3.14 | CI: `Successfully built nabedra_container_apps-1.1.0.tar.gz and nabedra_container_apps-1.1.0-py3-none-any.whl` in both jobs, `tag py3-none-any (name and WHEEL file)`. sha256 in `sdk-package`: wheel `1120496ada1e99554ca380f4fe4944c3023b78ced4074cef86addb161785edaf`, sdist `118f1f0a27ffbd041ae5475ec380b72e361053a4a5567a4db97d279368a617f6`. sha256 in `install-smoke`: wheel `2a208b611c062c5364202e496993d08a2054e3be21a509975e1025d41ad205b5`, sdist `9c2c896a74b0b9b02ebd45bde9af78607a9afdd5c6341b5ee03faf7db8eb51bd`. Unit test `ok` on both. | `final-ci/run-48807800347.log`; `final-sdk-unit/int-sdk-3.11.log`, `int-sdk-3.14.log` |
| For each of 3.11 to 3.14: wheel and sdist each in their own fresh venv; importing gives `__version__` 1.1.0 equal to `importlib.metadata.version`; the installed file lists are equal | `sdk_package_check.py` step 2 | CI, both jobs | Both jobs, each of Python 3.11.18, 3.12.16, 3.13.18, 3.14.10: `__version__ 1.1.0 == metadata 1.1.0` for the wheel venv and the sdist venv, `installed file lists equal (30 files, py.typed included)`. Result lines: `Python 3.x: wheel and sdist import 1.1.0, 30 installed files equal, ...` four times, then `PASS`. In process: `test_pycmp_008_the_wheel_and_the_sdist_install_the_same_files_and_report_the_distribution_version`, `ok` on 3.11 and 3.14. | `run-48807800347.log` |
| A smoke of `Cluster(url, api_key=key).status()` against the live cluster passes | `install-smoke` step "PYCMP-008, SDK package check against this cluster" (`--require-smoke`, the cluster that the job creates with `nca init --name prod`) | CI, job `install-smoke` | On each of the 4 Pythons: `wheel venv: status() ok: cluster 'prod', 1 machine(s), 1 voter(s), 1 app(s), 1 pod(s)` and the same for the sdist venv; final line `PASS`. In job `sdk-package` the smoke is `NOT RUN` (no cluster given), as designed. Also against the 3-machine SDK-live cluster: `wheel-run` on Python 3.11, 3.12, 3.13, 3.14: `PKGCHECK OK`, wheel and sdist `Cluster(url, api_key=key).status()` ok (shown for 3.14 with the cluster id), then 15 live tests from the installed wheel and 15 from the sdist, all OK. | `run-48807800347.log`; `final-sdk-live/wheel-3.11.log` to `wheel-3.14.log`, `wheels.out` |
| The sdist builds offline with the backend preinstalled | `sdk_package_check.py` step 3 (`pip wheel --no-index --no-build-isolation` under a network guard); `test_pycmp_008_the_sdist_builds_into_a_wheel_offline_when_the_backend_is_installed` | CI, both jobs; SDK unit 3.11 and 3.14 | CI, for each of the 4 Pythons, both jobs: `guard control: a lookup of pypi.org was refused and logged`, then `sdist -> wheel offline ... same name and members as the release wheel; network attempts during the build: 0`. Unit test `ok` on both. | `run-48807800347.log`; unit logs |
| Negative control: the same list comparison against a wheel without `py.typed` fails | `sdk_package_check.py` step 4; `test_pycmp_008_negative_control_a_build_that_leaves_py_typed_out_fails_the_list_comparison` | CI, both jobs; SDK unit 3.11 and 3.14 | CI, for each of the 4 Pythons: `the list comparison failed as it must: only in sdist venv: nabedra_container_apps/py.typed`. Unit test `ok` on both. SDK live wheel runs: `CHECK ok: negative control: the file list of a wheel without py.typed differs and fails the comparison` (shown for 3.14). | `run-48807800347.log`; unit logs; `wheel-3.14.log` |

### Runs

- CI run 48807800347 (`install-smoke` and `sdk-package`), commit `01d8c6edead4f0aba42311cb00800e7821566f93` as printed by the check; date 2026-12-11, `sdk-package` 14:56 to 14:57 UTC and `install-smoke` PYCMP-008 step 15:01 to 15:02 UTC; Python 3.11.18, 3.12.16, 3.13.18 and 3.14.10 from `setup-python`.
- SDK live: `wheels.sh`, one run per Python 3.11 to 3.14 (15:15 to 15:20), each exit 0.
- SDK unit suite, 881 tests, OK, 5 skipped on each of 3.11 and 3.14.

### Limits

- The file list is 30 files in the CI log (including `dist-info`) and 27 files in the SDK live `FILES` lines; both say wheel and sdist are equal.
- The `status()` smoke in CI is against a one-machine cluster (`install-smoke`); the three-machine cluster is the one of the SDK live `wheels.sh` runs. The `sdk-package` job runs no smoke.
- The sha256 values differ between the CI jobs and the SDK live runs because each run built its own artifacts; they are not release hashes.
- The first run of the launch test file in the SDK live run was ended by a crash of the harness's TLS proxy (`scripts/live/sdk/tcpproxy.py`), not of the SDK; the interrupted test was rerun alone once and passed, the four TLS tests that had not started then ran and passed, and the proxy was fixed afterwards (PR #58) without a repeat of the live run. The CI jobs and the `wheels.sh` runs of this record did not involve that file's first run.

## Earlier evidence (1.0.0 and before)

## Code and performance review

- Verdict: PASS
- Source: `sdk/python/pyproject.toml and sdk/python/tests/review_distribution.py`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Both artifacts are built from the SDK source, with SHA-256, canonical metadata, py3-none-any wheel tag and py.typed. At 0118c99 all nine legs completed pip install, pip check and equal installed inventories, including offline sdists. Four Ubuntu wire legs passed, and f69d662 completed the exact Windows/macOS 3.14 runtime legs after independent repairs. [Distribution artifacts](https://github.com/nabedra/container-apps/actions/runs/47721439398), [cross-platform runtime](https://github.com/nabedra/container-apps/actions/runs/47722653977). The December 7 wheel and offline sdist each installed into fresh venvs under WSL CPython 3.11 through 3.14. Their inventories matched at 19 files and both returned the live cluster name and three voters on all four interpreters. The wheel tag, package metadata and SHA-256 values were checked. A rebuilt wheel lacking py.typed failed the same installed-inventory check. [Artifact and interpreter matrix](../laptop-2026-12-07/README.md), [missing-marker build](../laptop-2026-12-07/no-marker-control.txt).
- Outstanding: none
- Performance: No separate performance obligation.
