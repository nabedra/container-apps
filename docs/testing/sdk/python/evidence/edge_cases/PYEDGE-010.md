# PYEDGE-010

## Code and performance review

- Verdict: UNVERIFIED
- Source: `specs.py#Blueprint.from_dict; handles.py#BlueprintCollection.get; status.py#_Snapshot`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The old SDK rejected added top-level blueprint response fields. BlueprintCollection now accepts unknown response keys while preserving strict parsing for user files; the wire case verified a new key and equal known field values. Noninteger revision and malformed resource quantity now raise TransportError. [45d2a75 wire](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307668260).
- Outstanding: Record 25 live reads and replay 75 mutations, preserve known fields, exact state and wrong-revision type, strict parser mutation.
- Performance: No separate performance obligation.
