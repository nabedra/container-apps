# PYCOR-023: the package root exports exactly the new interface

Python SDK 1.2.2. Two runs of the same helpers:

- **First run**, commit `f624113a` (`origin/backlog/1.2.2` at `8c1f24c6` plus these helpers): offline part, negative control and live part. It found ten differences (table below). Raw files carry the prefix `first-run-` or `live-` in `evidence/assets/PYCOR-023/`.
- **Rerun**, commit `a0703d03` (`origin/backlog/1.2.2` with PR #158 merged into `bl/PYCOR-023`): offline part and both controls, once. `sdk/python/src` tree sha256 `b770b6ae1cc4a1d280157f8e2e4978538b8b801279c37a8f2a33b417a14ce204`. Wheel built from a copy of `sdk/python`: 31 files, sha256 `eba27c7d41ab14509e8a6669694cc2c2985d43e342125482a44e398592da200a`, installed in a fresh venv (Python 3.14.4); every probe is `python -I probe.py ...` in a fresh interpreter against that install. `uptime` load 11.13 at the start (other agents were running).

**The live part ran on `f624113a`, not on `a0703d03`.** Between the two commits product code changed by the `LogStream` export (2 lines in `__init__.py`, PR #158) and, from another merge, 3 lines in `specs.py` that add the four `certificate.*` event types. The live part was not repeated. It ran against the wheel of the first run (sha256 `206d361308f45125a8154ce02a93aa5808615a514dd8fe4c33990899898404fb`) on four Docker machines (`nca 1.2.2`, binary `nca-a725db55`, load 7.85 at the start and 12.40 at the end), with the wheel copied to `/wheel` in the client container (Python 3.11.18; the script asserts the package file is under `/wheel`).

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYCOR-023/run.sh offline`; with a cluster, `run.sh` (needs `LIVE_PREFIX`, `LIVE_SUBNET_PREFIX`, `LIVE_CLONE` as in the script).

## How the record is read

"The plan" is read as the 1.2.0, 1.2.1 and 1.2.2 documents, the release notes and `sdk/python/README.md`. `plans/1.2.0` has no result-type blocks of its own (it keeps those of `plans/1.1.0`), so the extraction also reads `plans/1.1.0/**`; the table marks the file of each name. Removed list: the record's 29 names, minus `Job`, plus 15 names that 1.2 removed = 43; each removal has its quote with file and line in `removed-quotes.tsv`, and the script refuses a quote that is not on the line it cites (21 quotes checked in the rerun).

- `Job` came back: `plans/1.2.0/README.md:5` "An `App` keeps replicas running. A `Job` runs a command to completion."; `docs/release-1.2.md:13` "Use `Job` for manual runs, schedules and event subscriptions."; the 1.1 plan had said "There is no separate `Job` type" (`plans/1.1.0/cluster/crons.md:7`).
- `CronRun` is `JobRun`; `Cron`, `Handler`, `Connection`, `PodSpec` have no class (flat `App` and `Job`, `connects_to`); `TimeoutError`, `DeploymentFailedError`, `SupersededError` and `DeploymentStoppedError` are `WaitTimeoutError` and `DeploymentError`.
- `InvalidError` is stale wording for `ValidationError` (settled by the coordinator, each source read). `plans/1.2.1/README.md:71` "Each failure is `InvalidError`" and `plans/1.2.2/implementation.md:175` "raises `InvalidError` at path `image.credentials.secret_key`" describe refusals that `sdk/python/README.md:96` ("a literal raises `ValidationError` at `image.credentials.password`") and `:106` ("A failed check raises `ValidationError` and stores nothing.") name `ValidationError`. All four quotes are verified on their lines. `InvalidError` is therefore off the expected list.
- `aws` is a module with `webhook` and `__version__` (settled): `plans/1.2.0/jobs.md:63` imports it from the root (`from nabedra_container_apps import aws`); the SDK README imports `from nabedra_container_apps.aws import IAM` (it names the module, it does not import it from the root).
- `LogStream`, `JobRun`, `Source`, `JobCollection`, `JobRunCollection` and `MachineScaleCollection` are expected at the root because of `sdk/python/README.md:121-123`. **They were documented after the first run found them exported and undocumented** (PR #158); the table (`names.tsv`) marks them so.

## Differences of the first run and how each was settled

| First run found | Document line, code line | Settled by |
|---|---|---|
| `InvalidError` documented, not exported | `plans/1.2.1/README.md:71`, `plans/1.2.2/implementation.md:175`; `errors.py:77`, `__init__.py:43` | Stale wording for `ValidationError`, sdk README `:96`, `:106`. Off the expected list. |
| `LogStream` returned by `apps.logs`, `jobs.runs.logs`, not exported, named nowhere | `_apps.py:148`, `_jobs.py:108`, `_common.py:263` | PR #158 exports it; README `:121`, `:123` name it. |
| `JobRun`, `Source`, `JobCollection`, `JobRunCollection`, `MachineScaleCollection` exported, named nowhere | `status.py:667`, `status.py:443`, `_jobs.py:125`, `_jobs.py:43`, `_machine_scale.py:12` | README `:123` names them (PR #158). |
| `aws` in `__all__`, not in the record | `__init__.py:34`; `plans/1.2.0/jobs.md:63` | A 1.2 module; exempt beside `webhook` and `__version__`. |
| 11 subclasses of `ContainerAppsError`, record says 13 | `errors.py`; record sentence | The reading table maps the 13 to the 11 (check S6). |
| `cluster`, `errors`, `events`, `specs`, `status` are public root attributes outside `__all__` | `__init__.py` | An observation about Python packages; the record compares with `__all__`. |

## Sentences of the criteria (rerun, `a0703d03`)

1. A script extracts the names with file and line, before any comparison: **observed**. `names-raw.tsv.gz` (270 candidate tokens, sha256 prefix `7169089098001b17`) was written in step 1, before the wheel was built. Classified in `names.tsv`: 75 exported names, `Job` (returned), `IAM` (submodule `aws`), `InvalidError` (stale wording), 15 removed by 1.2, 10 of the old list, 167 not SDK names. 76 names are expected at the root: 65 stand in a fenced block, 11 only in inline code.
2. Each imports from the root in a fresh interpreter, 0 failures: **observed true**, 76 of 76.
3. The set difference with `__all__` is empty both ways apart from `webhook`, `__version__` (and the module `aws`): **observed true**. `__all__` has 79 names; `docs_not_in_all=[]`, `all_not_in_docs=[]`, no duplicates.
4. Each exported class is the same object as the type the SDK's methods return: **observed true**. 0 of the classes in `__all__` differ from the object their module holds; no class returned by a public method of an exported class is missing from `__all__`. New check S5: starting from `Cluster` and every `*Collection`, 81 public methods and properties (overloads of `deploy` included) and the classes they return, element types and iterator bases included, followed transitively: 43 package classes, 0 not importable from the root as the same object, 0 annotation errors. Dataclass fields are not part of S5.
5. Live, 15 different calls return instances of the root names: **observed true, 30 calls, on `f624113a`**. Each call counts once with its own text; every returned object (all elements of lists) is `isinstance` and `type(x) is` the root class; none came back empty. Counting attributes and elements, 34 results cover 27 root names (`App`, `AppStatus`, `Certificate`, `Change`, `CheckResult`, `ClusterResources`, `ClusterStatus`, `Deployment`, `DeploymentStatus`, `Event`, `Job`, `JobRun`, `Log`, `Machine`, `MachineScaleStatus`, `Metrics`, `Pod`, `Preview`, `PriceSheet`, `Quantity`, `Revision`, `SecretInfo`, `Source`, `Token`, `VolumeStatus`, `Watch`, `Webhook`); `runs.logs` returned a `_common.LogStream`, which is now a root name only from PR #158. The calls are in `live-run.log`. Not seen live: `Delivery`, `UsageRow`, `CostRow` (empty after 90 s of polling); the record asks for 15 calls.
6. Each of the 29 removed or deferred names is absent from `dir()` of the root and of every module: **observed true**. 43 names in `dir()` of 26 modules (root, 18 private modules, `aws`, `cluster`, `errors`, `events`, `specs`, `status`, `webhook`): 0 hits; 0 of 43 import from the root. `Job` imports, as 1.2 says.
7. Negative control, re-exporting `Credentials` fails: **observed**. A `cp -rL` copy of the installed package with `from .aws import _Credentials as Credentials` and `__all__ += ["Credentials"]`: the same probes and comparison give `removed_in_dir=[('nabedra_container_apps','Credentials')]`, `removed_importable_from_root=['Credentials']`, and `Credentials` in `all_not_in_docs`. S3 (no removed name) is TRUE on the product and FALSE on the copy; S2 likewise.
8. Second control, for the new check S5: a copy without the two `LogStream` lines of `__init__.py` fails S5 (`reach_not_at_root=['nabedra_container_apps._common.LogStream']`), S4, S2 and S1; the product passes them.
9. The 13 subclasses (S6): the record's 13 names through the reading table (`TimeoutError` to `WaitTimeoutError`; `DeploymentFailedError`, `SupersededError`, `DeploymentStoppedError` to `DeploymentError`) are exactly the 11 direct subclasses of `ContainerAppsError` in `__all__`: 0 missing, 0 extra. Observed.

`git diff` of `sdk`, `daemon` and `aws-handler` after the rerun shows nothing beyond what the merge brought; no document or product file was edited here.

## Not observed

- `Delivery`, `UsageRow`, `CostRow` live (see 5), and the live part on `a0703d03`.
- The second control (8) was added after the first rerun of the check showed the new S5 passing; the check ran twice offline (both gave the same verdicts), the live part once on `f624113a`. During the first run the live probe was run three times while it was written (extras failed on a bad event pattern, a loopback webhook URL and a reused app id); the note describes the last.
