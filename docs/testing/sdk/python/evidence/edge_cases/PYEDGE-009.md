# PYEDGE-009

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#Collection.get/delete and errors.py#error_from_response`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: A complete canonical not_found response maps to exact NotFoundError. The wire error matrix exercised missing responses on ten read routes and six write routes. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Each collection/missing/deleted/wrong-app case, ten deleted resource handles, ten delete checks and raw state comparison, None-on-404 mutation.
- Performance: No separate performance obligation.
