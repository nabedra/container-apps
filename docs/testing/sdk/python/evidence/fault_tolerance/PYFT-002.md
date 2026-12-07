# PYFT-002

## Code and performance review

- Verdict: FAIL
- Source: `transport.py#Transport._new_conn/_exchange`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The HTTP socket has a per-operation timeout. Successful short reads keep resetting that budget so slow-progress bodies can exceed an endpoint deadline; DNS resolution also is not governed by a socket read timeout. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: 48 silent listener/TLS/headers/drip/partial/blackhole cases across reads/writes/endpoints, completion deadline and per-read timeout mutation.
- Performance: One endpoint ≤32 s, three ≤95 s. The total deadline is absent.
