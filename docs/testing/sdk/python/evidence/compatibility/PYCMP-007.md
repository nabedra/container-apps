# PYCMP-007

## Code and performance review

- Verdict: FAIL
- Source: `handles.py#Collection.get and AppCollection; sdk/python/pyproject.toml`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Installed package strict mypy went from 24 diagnostics at 0bb9cc0 to zero in ten SDK modules at 45d2a75. The expanded 21-expression client passed strict mypy and pyright. Generic app and pod handles now preserve concrete return types through app.jobs.create. Other published paths such as callable machine.status use StrStatus.__call__ annotated Any. [Baseline](https://github.com/nabedra/container-apps/actions/runs/47718921540/job/146301826697), [repaired typing](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307779267), [negative checks](https://github.com/nabedra/container-apps/actions/runs/47721439398).
- Outstanding: Type all remaining public calls and run a complete client. Ten known-invalid call diagnostics and missing py.typed negative control are queued, and file inventory still awaits 0118c99.
- Performance: No separate performance obligation.
