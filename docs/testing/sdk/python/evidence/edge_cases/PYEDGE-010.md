# PYEDGE-010

## Code and performance review

- Verdict: FAIL
- Source: `specs.py#Blueprint.from_dict; handles.py#BlueprintCollection.get; status.py#_Snapshot`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Snapshot raw preserves unknown keys and the malformed revision guard now raises TransportError, but blueprint.get feeds unknown top-level response keys to Blueprint.from_dict, which rejects them outright. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Record 25 live reads and replay 75 mutations, preserve known fields, exact state and wrong-revision type, strict parser mutation.
- Performance: No separate performance obligation.
