# PYCOR-023

## Code and performance review

- Verdict: UNVERIFIED
- Source: `__init__.py#__all__ and status.py#EventType construction`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Public exports are explicitly listed and EventType is populated from scope/event names at import. T8 invokes root names but no full extraction comparison exists. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Exact 49 constant strings, complete 1.0.0 root allow/exclusion sets, 10 live return types and Lifecycle removal mutation.
- Performance: No separate performance obligation.
