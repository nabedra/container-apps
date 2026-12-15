# PYCMP-007: typed package passes a strict type check

Python SDK 1.2.2, `sdk/python/src` at parent commit `e06b5dc29383199ba5b794aad096b9990347b913` of branch `bl/PYCMP-007` (helpers and this note sit on top; no product file changed). Source tree sha256 (sorted relative names and bytes of all `*.py`) `c4bcf0665fd072e324b2c7270a4f93d30322e8dab09fc3161a454f05bf906f4e`. Built from a copy of `sdk/python`: wheel `nabedra_container_apps-1.2.2-py3-none-any.whl` sha256 `710392ea...7541d5` (31 files), sdist `nabedra_container_apps-1.2.2.tar.gz` sha256 `3a4cc020...5655be` (73 files). Tools: mypy 2.4.1 (compiled), pyright 1.1.414, build 1.6.1, Python 3.14.4, WSL Ubuntu, `uptime` load 4.11 at the start. Reading table applied: `CronRun`/`crons.runs.trigger` is `JobRun`/`jobs.run`, `apps.deploy` is `cluster.deploy`, `PodSpec(image=None)` is `App(..., image=None)`; `Cluster`, `apps.list/get`, `watch`, `usage.costs`, `tokens.create` are unchanged. Everything else is as the record says.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYCMP-007/run.sh` (one script: build, fresh venv, all checks, control; exit 0 only when every line is TRUE). Logs: `evidence/assets/PYCMP-007/` (`run.log`, per-checker outputs). The script was developed over several runs; the logs are from the last one. Two of my own client defects (3 pyright errors: unused import, unused variable) were fixed in `client.py` before it; no product file was touched.

## Sentences of the criteria

1. `mypy --strict -p nabedra_container_apps` against the installed wheel reports 0 errors: **false**. It reports 1 error in 1 file (26 checked, all under the venv's site-packages, none in the source tree): `nabedra_container_apps/specs.py:1650: Argument "scale" to "App" has incompatible type "_Later | Any"; expected "int | Autoscale"  [arg-type]` (in `App._read`, `scale=_Later(...) if isinstance(scale, Mapping) else scale`, where `scale` is `Any`). Pyright reports the same line (`reportArgumentType`).
2. A client calling every method passes `mypy --strict` and strict pyright with 0 errors: **true**. `client.py` (about 250 lines): mypy "Success: no issues found in 1 source file", pyright 0 errors, 0 warnings. A guard compares it to the installed public surface (every method of `Cluster`, the 11 collections, `jobs.runs`, `Deployment`, `Watch`, `LogStream`, `Event`, `webhook.verify`, `aws.infra` and a constructor call of every spec class with all keywords): 0 calls missing (the match is by call name, so `status` of `Deployment` and of the cluster are not told apart).
3. `reveal_type` on 20 return values prints the plan's types, none `Any`: **true**, on 25 values, by both checkers: `Cluster(...)` and `from_env` are `Cluster`; `deploy` is `Deployment`, with `dry_run=True` `Preview`, with a preview `Deployment`; `apps.list` `list[App]`, `apps.get` `App`, `watch` `Watch` with `Event` yielded by `for` and `async for`, `jobs.run` and `jobs.runs.wait` `JobRun`, `usage.costs` `list[CostRow]` with `total`, `cpu`, `memory`, `disk` `Decimal`, `tokens.create` `Token`, and 9 more (`reveal-table.txt`). 0 mismatches, 0 `Any`.
4. Ten deliberate mistakes are all reported: **true**, 10 of 10 by mypy and 10 of 10 by pyright, 0 errors on other lines (`mistakes.py`): `App(1)`, `scale="3"`, `image=None`, `Autoscale(1, 10)`, `cluster.deploy("x")`, `apps.remove("x", True)`, `Cluster(url, key)` (positional for keyword-only: 3 cases), `list[Job]` assigned to `list[App]`, `apps.get(1)`, `Decimal + float`. Mypy codes: `call-arg`, `arg-type`, `call-overload`, `assignment`, `operator`.
5. The wheel and the sdist contain `py.typed`: **true**: `nabedra_container_apps/py.typed` in the wheel, `nabedra_container_apps-1.2.2/src/nabedra_container_apps/py.typed` in the sdist.

## Negative control

The same client check on a second fresh install of the same wheel with `py.typed` deleted fails: mypy 0 errors becomes 1, `client.py:13: Skipping analyzing "nabedra_container_apps": module is installed, but missing library stubs or py.typed marker [import-untyped]`; pyright 0 errors becomes 1, `Stub file not found for "nabedra_container_apps" [reportMissingTypeStubs]`.

## Not part of the criteria, recorded

Strict pyright on the installed package files reports 253 errors (105 `reportPrivateUsage`, 114 unknown-type rules, 20 `reportUnnecessaryIsInstance`, 6 possibly unbound at `specs.py:456-460`; list in `pyright-package.txt`). `pyright --verifytypes` scores 93.6%: 654 exported symbols, 9 of unknown type, 33 ambiguous (`pyright-verifytypes.txt`). `LogStream`, the type of `apps.logs` and `jobs.runs.logs`, is not in `nabedra_container_apps.__all__`; a client can name it only from `_common`.

## Not observed

Nothing in the criteria. The verdict for sentence 1 is false, so the record does not pass until `specs.py:1650` is fixed; after a fix, rerun the command above.
