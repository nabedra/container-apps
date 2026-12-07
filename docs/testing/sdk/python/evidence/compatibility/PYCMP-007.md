# PYCMP-007

## Code and performance review

- Verdict: FAIL
- Source: `handles.py#Collection.get and AppCollection; sdk/python/pyproject.toml`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The public app lookup statically returns Any, so its .jobs chain cannot provide the fully typed reference even though py.typed is in package data. A strict installed check and five return assertions have been scheduled. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Collect both checker logs and exact error counts. Full reference client, 20 strict return assertions, 10 intentional type errors and missing-marker mutation remain.
- Performance: No separate performance obligation.
