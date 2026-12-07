# PYFT-002

## Code and performance review

- Verdict: FAIL
- Source: `transport.py#Transport._new_conn/_exchange`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The earlier socket-only timeout let continuously arriving bytes reset the read budget. At 0118c99 the request shares a monotonic endpoint budget through TCP-to-TLS handoff, send, buffered response headers, and body reads. Added eight real HTTPS drip-body cases. The standard resolver and per-address iteration inside socket.create_connection can still exceed the endpoint budget. [Targeted hosted review](https://github.com/nabedra/container-apps/actions/runs/47721439398).
- Outstanding: 48 silent listener/TLS/headers/drip/partial/blackhole cases across reads/writes/endpoints, completion deadline and per-read timeout mutation.
- Performance: The mandatory one- and three-endpoint limits are still unverified across all 48 cases. The short drip cases use a 0.25 s budget and bytes every 0.06 s.
