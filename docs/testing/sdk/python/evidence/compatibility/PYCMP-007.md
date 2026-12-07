# PYCMP-007

## Code and performance review

- Verdict: FAIL
- Source: `handles.py#Collection.get and AppCollection; sdk/python/pyproject.toml`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Installed package strict mypy went from 24 diagnostics at `0bb9cc0` to zero in ten SDK modules at `45d2a75`. At `ddccc392`, both strict checkers accepted the 21-expression client and reported all 10 deliberate client errors. Removing `py.typed` raised the untreated import diagnostic, and wheel and offline sdist inventories include the marker. Callable machine and instance status now has concrete type parameters. [Baseline](https://github.com/nabedra/container-apps/actions/runs/47718921540/job/146301826697), [installed inventory](https://github.com/nabedra/container-apps/actions/runs/47721439398), [strict positive and negative checks](https://github.com/nabedra/container-apps/actions/runs/47731982410).
- Outstanding: A client invoking every SDK reference method and 20 literal `reveal_type` diagnostics remain. Some public mutation return annotations are imprecise and need review against the route outcome before declaring compliance.
- Performance: No separate performance obligation.
