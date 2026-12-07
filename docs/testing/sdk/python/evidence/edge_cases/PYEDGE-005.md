# PYEDGE-005 Stale expected_revision raises ConflictError

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: PASS
- Source: `handles.py#BlueprintCollection.apply/rollback; transport.py#Transport.request`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The wire suite recorded If-Match on an apply and single-request conflict propagation. A live driver tests ten second-SDK apply conflicts and ten rollback conflicts and compares history. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07): Ten competing SDK applies and ten CLI applies were followed by stale SDK applies. Ten stale rollbacks split evenly across the two competing writers. Every measured stale write raised `ConflictError` with a request ID, sent one original `If-Match` through the proxy and preserved the revision, complete blueprint export and history. The rebuilt dropped-header control committed its first stale apply. [Live conflict counts](../laptop-2026-12-07/stale-blueprint-writes-observations.jsonl), [matched control](../laptop-2026-12-07/control-drop-blueprint-if-match.txt).
- Outstanding: none
- Performance: Thirty measured stale writes used one request each. Complete live campaign took 33.14 s under its 85 s cap.
