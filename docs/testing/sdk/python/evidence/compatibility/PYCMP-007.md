# PYCMP-007

## Code and performance review

- Verdict: FAIL
- Source: `handles.py#Collection.get and AppCollection; sdk/python/pyproject.toml`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Installed package strict mypy went from 24 baseline errors to zero at `45d2a75`. On the final candidate `9ca9c55`, both strict checkers accepted the expanded reference client and revealed all 20 expected types. Each checker identified 10 deliberately invalid client calls and deleting `py.typed` triggered the missing-marker error. The package check failed on one error at `handles.py:890`: mypy 2.4.1 reports that the overloaded `ConnectionCollection.delete` implementation does not accept all possible parameters of its first signature. The runtime wire witness passed with both the documented `id=` and legacy `name=` keywords. [Baseline](https://github.com/nabedra/container-apps/actions/runs/47718921540/job/146301826697), [wheel and sdist inventory](https://github.com/nabedra/container-apps/actions/runs/47721439398), [final typing candidate](https://github.com/nabedra/container-apps/actions/runs/47739763591/job/146368127544).
- Outstanding: Installed package strict mypy must report zero errors. The three repair rounds for this SDK typing-conformance review are exhausted.
- Performance: No separate performance obligation.
