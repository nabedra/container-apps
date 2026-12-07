# PYSEC-003

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport.request/_response_error/stream`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: All five redirect codes across status/apply/logs/watch passed on the wire, raised with status and left the other loopback listener without a connection. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Full live endpoint destination map and redirect-following mutation.
- Performance: Zero second-listener connections in 20 scripted checks.
