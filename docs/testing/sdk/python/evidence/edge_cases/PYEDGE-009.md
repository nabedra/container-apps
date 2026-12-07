# PYEDGE-009

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#Collection.get/delete and errors.py#error_from_response`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: A complete canonical not_found response maps to exact NotFoundError. The wire error matrix exercised missing responses on ten read routes and six write routes. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). Thirty installed live absence/refusal checks exercised 13 missing gets, 12 missing deletes, three resources found only in the other app and two handles deleted by a second connected client. Every denial carried a request ID and the blueprint was unchanged after the absent deletes. [Laptop case table](../laptop-2026-12-07/focused-expanded-observations.jsonl).
- Outstanding: Complete the full cross-collection deleted/wrong-app matrix, all ten held-handle classes, full collection snapshots and the altered build returning None for 404.
- Performance: No separate performance obligation.
