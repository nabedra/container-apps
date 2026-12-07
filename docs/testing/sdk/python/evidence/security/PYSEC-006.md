# PYSEC-006

## Code and performance review

- Verdict: UNVERIFIED
- Source: `credentials.py#Secret; handles.py#SecretCollection.set/rotate; transport.py#Transport._response_error`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Secret exposes just name; set and rotate return this reference, and error responses scrub a matching submitted value. No success Body is cached intentionally. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Three unique live set/rotates, scripted invalid echo, GC reachability and blueprint/plan scan, retaining-body mutation.
- Performance: No separate performance obligation.
