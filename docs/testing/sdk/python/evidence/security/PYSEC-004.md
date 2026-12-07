# PYSEC-004

## Code and performance review

- Verdict: UNVERIFIED
- Source: `status.py#Token.__str__; transport.py#Transport._response_error; credentials.py#Credentials`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Changed token text to ID and scrubbed echoed bearer from error message, request ID and args. Scripted admin token echo and created token repr/str assertions passed. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: All nine exception classes under captured logs/warnings/tracebacks and live T8, reachability scan and error-header mutation.
- Performance: No separate performance obligation.
