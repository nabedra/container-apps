# PYSEC-004

## Code and performance review

- Verdict: UNVERIFIED
- Source: `status.py#Token.__str__; transport.py#Transport._response_error; credentials.py#Credentials`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Changed token text to ID and scrubbed echoed bearer from error message, request ID and args. Scripted admin token echo and created token repr/str assertions passed. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07 defensive follow-up): Checked the installed SDK's normal public representations, warnings and debug records. The recorded scope took 0.114 s under a 40 s watchdog and returned partial pass. Remaining work includes full exception/failure corpus, controlled echoed headers and altered redaction. [Targeted observation and scope](../../../../daemon/evidence/laptop-followup/defensive-observations.jsonl).
- Outstanding: All nine exception classes under captured logs/warnings/tracebacks and live T8, reachability scan and error-header mutation.
- Performance: No separate performance obligation.
