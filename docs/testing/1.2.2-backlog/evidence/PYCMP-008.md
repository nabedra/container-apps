# PYCMP-008: wheel and sdist install and import

Python SDK 1.2.2, `sdk/python` at commit `2a7862c7cfe73f3eba6c898a747366d629f09142` (`backlog/1.2.2`, PR #213 merged; branch `bl/PYCMP-008` adds only helpers and this note). Tree id of `sdk/python` `17384e020142429cd2a9a9445ed6a3e64deeb268`; sha256 over the relative names and bytes of `src/**/*.py` `2f2a0085ed3e133a20d67b2fdee132e33b0043fa72125ad6e7c79da7c53cbc29`. `git diff -- sdk daemon aws-handler` was empty after the run. Live cluster `nca-bl-pycmp008` (daemon `nca-4d75c7d5`; machines m1, m2, m4 controllers, m3 worker; endpoint `https://172.31.238.12:7400`), WSL Ubuntu, load average at the start of the run 12.58 16.85 15.16 (no timing is judged).

How the record is read: it names version 1.1.0 "for this release". The release here is the `version` of `sdk/python/pyproject.toml`, **1.2.2**, so every "1.1.0" of the record is 1.2.2. No other change of the reading table applies; the record uses no renamed API (`Cluster(url, api_key=key).status()` is unchanged in 1.2.2).

Run: `bash docs/testing/1.2.2-backlog/helpers/PYCMP-008/run.sh` (about 2 minutes; needs the live cluster, the four interpreters, `unshare` and network for pip). One full run was made. Logs in `evidence/assets/PYCMP-008/`: `run.log` (= `console.log`), `uptime.txt`, `unwanted.json`, `wheel-members.txt` and `sdist-members.txt` (sha256 and name of every member), `pip-install-*.log`, `files-<version>-<kind>.json.gz` (every file of each venv's site-packages with its sha256; compressed by hand after the run, the script writes them plain), `compare-<version>.json`, `control-compare-<version>.json`, `offline-build.log`. The wheel and the sdist themselves are not committed. The failed line (below) was diagnosed from the saved files and the two installed `WHEEL` files; the one allowed rerun was not used.

## Artifacts

Built from `git archive HEAD sdk/python` extracted to a directory outside the clone, in a tools venv of Python 3.11.18 with `build 1.6.1`, `setuptools 79.0.1`, `wheel 0.48.0`, `pip 26.3`, with `python -m build --no-isolation --outdir dist sdk/python`. That is the build step of `.github/workflows/review-sdk.yml` (job `build`: `pip install build setuptools wheel`, then `python -m build --no-isolation`). `release.yml` builds only the `nca` binary and has no Python step, and the SDK README gives only `python -m pip install ./sdk/python`.

| Artifact | sha256 | Members |
|---|---|---|
| `nabedra_container_apps-1.2.2-py3-none-any.whl` | `cc32ff3c25ec9f7f0f8c3f76a1f2f1523c33129919233d2c2df9c83533a03b5e` | 31 |
| `nabedra_container_apps-1.2.2.tar.gz` | `e0aed211ae35d4acf05549d69cf6c7b6ebaf78b27d411c465b24637e38d8d8c6` | 68 |

Interpreters (system or `uv`/earlier-installed builds on this host; pip is the one `python -m venv` installs, not uv): 3.11.18 (pip 26.3), 3.12.16 (pip 26.3), 3.13.18 (pip 26.3), 3.14.4 (`/usr/bin/python3`, pip 25.1.1).

## Sentences of the criteria

1. `python -m build` produces both artifacts: **true**, with `--no-isolation` as in the workflow (not the default isolated build; see Not observed). One build command gave one wheel and one sdist.
2. The wheel tag is `py3-none-any`: **true**. File name `nabedra_container_apps-1.2.2-py3-none-any.whl`, `WHEEL` has `Tag: py3-none-any`, `Root-Is-Purelib: true`, `Generator: setuptools (79.0.1)`.
3. Distribution name `nabedra-container-apps`, import name `nabedra_container_apps`: **true**. `Name: nabedra-container-apps` in the wheel's `METADATA` and the sdist's `PKG-INFO`; `top_level.txt` is `nabedra_container_apps` and the wheel has no other top-level path than the package and its `dist-info`; `Requires-Python >=3.11`.
4. Both come from the same source: **true**. The 27 package files of the wheel and the 27 of the sdist equal, byte for byte, the 27 files of `sdk/python/src/nabedra_container_apps` in the commit above (checked against the `git archive` tree, and `git status` of `sdk/python` was clean).
5. For each of 3.11, 3.12, 3.13 and 3.14, the wheel and the sdist each install with pip into their own fresh venv (8 venvs): **true**, pip exit 0 in all 8; the sdist installs built a wheel in pip's isolated build (network to PyPI, `setuptools 84.2.1` as `WHEEL` of the installed result shows).
6. Importing prints `__version__` 1.2.2 equal to `importlib.metadata.version("nabedra-container-apps")`: **true** in all 8 venvs, run with `python -I -B` from an empty directory; the module's file lies under the venv's site-packages (not the source tree); equal to the `pyproject.toml` version.
7. The installed file lists of the two venvs are equal: **true** on all 4 versions. The comparison is of names, nothing ignored: the 60 files of `nabedra_container_apps/` (26 `.py` sources, `py.typed`, 26 `__pycache__/*.pyc`) and `nabedra_container_apps-1.2.2.dist-info/` (`INSTALLER`, `METADATA`, `RECORD`, `REQUESTED`, `WHEEL`, `direct_url.json`, `top_level.txt`) are the same set in both venvs, and the whole site-packages (pip and, on 3.11, setuptools included) is the same set too. No entry had to be ignored for this.
8. `py.typed` is present: **true** in all 8 venvs (file on disk, `importlib.resources.files(...)/py.typed` and the distribution's `RECORD`).
9. `Cluster(url, api_key=key).status()` against the live cluster from each of the 8 venvs: **true**, 8 of 8 returned a `ClusterStatus` for `nca-bl-pycmp008` with 3 voters, quorum available, 4 machines, revision 0. The leader id read by the 3.12 wheel venv was `...04`, the other seven read `...01`: the leader differed between calls while the laptop was loaded (load 12 to 18); the record does not ask for a leader.
10. The sdist builds into a wheel with no network when the backend is installed: **true**. Run under `unshare -rn` (new user and network namespace). Observed in it: the only interface is `lo`, `getaddrinfo("pypi.org")` fails (`Temporary failure in name resolution`), a connection to `1.1.1.1:443` and one to the cluster address `172.31.238.12:7400` fail (`Network is unreachable`). Then `pip wheel --no-build-isolation --no-deps` of the sdist, using the tools venv's `setuptools 79.0.1` and `wheel`, exited 0 and wrote `nabedra_container_apps-1.2.2-py3-none-any.whl`. No `--no-index` was given: the missing network was the only guard. That wheel (sha256 `f1c19c90fc6c7f463f0ca7c901dafe379b6112755fb39b0607c8383614beb34a`) has the same 31 member names, the same bytes of each member, and the same modes and compression as the first wheel (`cc32ff3c...`); 4 members have another zip timestamp, so the two files differ as wholes. Only done on Python 3.11.18.

## Observed false, and an addition to the criteria

An addition of my own to the comparison, not a sentence of the record: the sha256 of each of the 60 files of each pair of venvs, ignoring only two entries pip itself writes from the artifact it installs (`direct_url.json`, which holds the artifact's path, and the 26 `.pyc` files, which pip compiles at install). Result: **false on all 4 versions**, 2 files differ: `dist-info/WHEEL` and `dist-info/RECORD` (RECORD only because it holds the hash of WHEEL). All 27 package files (`py.typed` included), `METADATA` and `top_level.txt` are equal. The cause, from the two installed `WHEEL` files: `Generator: setuptools (79.0.1)` in the wheel built by the tools venv, `Generator: setuptools (84.2.1)` in the wheel that pip built from the sdist, because `pyproject.toml` asks for `setuptools>=68` and an isolated build takes the newest. That is a difference of the build tool, not of the product's files; the check was not loosened after seeing it.

## Negative control

The same list comparison (`compare_lists`, the function used for sentence 7) against a wheel from which `nabedra_container_apps/py.typed` and its `RECORD` line were removed (zip rewritten, not installed from the tree), installed into a fresh venv on each of the 4 versions and compared with that version's sdist venv. It fails on every version: `equal_names False`, only in the sdist venv `['nabedra_container_apps/py.typed']`, nothing only in the control venv, and `py.typed` absent in the control venv (3.11, 3.12, 3.13, 3.14). `control-compare-<version>.json` holds the lists; the control run line is `TRUE control: the list comparison against the wheel without py.typed FAILS on every version, naming only py.typed`.

## What the artifacts hold that they should not (beside the criteria)

Names and positions only were scanned in all 31 + 68 members; values were not printed.

- The wheel: nothing. 27 package files (26 `.py` and `py.typed`) and the 4 dist-info files (`METADATA`, `WHEEL`, `top_level.txt`, `RECORD`); no tests, no caches, no local files, no private-key or certificate block, no `nca_v1.` key-shaped string, no home path, and not the live admin key's value. One name matched the pattern for credential-like names, `_secrets.py`, the module that implements `Secret`.
- The sdist: holds the **tests**: 33 files under `tests/` (`tests/test_*.py`, `tests/support/`, `tests/live/`) that setuptools includes, beside `README.md`, `pyproject.toml`, `setup.cfg`, `PKG-INFO` and the 4 `egg-info` files. No `__pycache__` or `.pyc`, no `.env` or `.git*` entries, no private key block, no `nca_v1.` key-shaped string, not the live admin key's value. Three `BEGIN CERTIFICATE` strings in tests (`test_certificates.py:116` and `:200`, `test_construction.py:108`) are placeholder bodies (`AAA`, `AAAA`) of refusal tests. One line of a test docstring (`tests/test_gap_b.py:5`) names a developer's notes path under `/home/<user>/` (the user name redacted here); that is a local path in a published file. `test_secrets_leaks.py` matched the credential-like name pattern; it is a test.

## Not observed

- The default isolated `python -m build` (no `--no-isolation`) was not run; the workflow's form was.
- The offline build ran once, on Python 3.11.18, not on each version, and with the tools venv's `setuptools 79.0.1`, not with the 84.2.1 that pip's isolated build takes. Installing the sdist into a venv with build isolation was done with network.
- The installed content comparison (hashes) is false, as above.
- Windows and macOS installs and the conda or uv installers were not run; only pip on Linux.
- `status()` was called once per venv; no other call was made from the installed packages.
- The wheel was built on 3.11 only; being `py3-none-any` it was not rebuilt per version.

## Verdict

PASS. "1.1.0 for this release" is read as 1.2.2. The wheel and the sdist install with pip and import on Python 3.11 to 3.14, report the version of their metadata, install the same files with `py.typed`, and reach the live cluster from all 8 environments; the sdist builds with no network. The control without `py.typed` fails on every version. The difference in `dist-info/WHEEL` is the version of setuptools that built it and concerns no module.
