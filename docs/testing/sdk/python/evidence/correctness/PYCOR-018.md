# PYCOR-018 Scale and update send only their change

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/correctness.csv)

## Code and performance review

- Verdict: PASS
- Source: `handles.py#ResourceHandle._modify and PodHandle.scale/update`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The repair uses the handle's observed version in `If-Match`, keeps scale's replica-only body and leaves the handle spec intact on conflict. The hosted wire case passed with one replica-only `POST` and one version-19 `PUT`, which returned conflict and preserved the handle's old image. A handle from a legacy response without a version may require a refresh before writing. [Round-one CI](https://github.com/nabedra/container-apps/actions/runs/47718474090), [wire witness](https://github.com/nabedra/container-apps/actions/runs/47740751649/job/146371143339).
- Verification (2026-12-07): Installed SDK completed ten live scale races with the competing writer's env marker preserved and the replica count set to three. Ten stale partial updates each raised `ConflictError` and preserved the competing writer's marker. The proxy logged one request for every measured write and confirmed the scale payload and stale `If-Match`. The rebuilt whole-spec scale control replaced the competing writer's marker with the old value. [Live results](../laptop-2026-12-07/partial-pod-writes-observations.jsonl), [matched control](../laptop-2026-12-07/control-whole-pod-scale.txt).
- Outstanding: none
- Performance: Every versioned update used one request. The full live race campaign took 1.63 s under its 85 s cap.
