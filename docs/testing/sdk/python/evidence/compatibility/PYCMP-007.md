# PYCMP-007

## Code and performance review

- Verdict: FAIL
- Source: `handles.py#Collection.get and AppCollection; sdk/python/pyproject.toml`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Installed package strict mypy went from 24 baseline errors to zero at `45d2a75`. At `e339e2b` the expanded reference client passed strict mypy and pyright and revealed all 20 expected types. Each checker reported all 10 deliberate errors, and removing `py.typed` triggered the missing-marker diagnostic. Installed package checking identified a single incompatible connection-delete override after the documented `id=` spelling was added. The override now declares both supported call forms explicitly. [Baseline](https://github.com/nabedra/container-apps/actions/runs/47718921540/job/146301826697), [wheel and sdist inventory](https://github.com/nabedra/container-apps/actions/runs/47721439398), [latest strict checks](https://github.com/nabedra/container-apps/actions/runs/47738765590/job/146365013078).
- Outstanding: The hosted installed package must recheck the final `connections.delete` overload successfully. The client calls the documented reference operations, but its positive check must match the candidate signature.
- Performance: No separate performance obligation.
