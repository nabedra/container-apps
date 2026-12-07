# PYSEC-003

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport.request/_response_error/stream`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: All five redirect codes across status/apply/logs/watch passed on the wire, raised with status and left the other loopback listener without a connection. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07 defensive follow-up): Audited actual destinations of normal SDK calls on the configured endpoints. The recorded scope took 0.091 s under a 35 s watchdog and returned partial pass. Remaining work includes redirected calls and streams, proxy target census for full T8, and altered redirect handling. [Targeted observation and scope](../../../../daemon/evidence/laptop-followup/defensive-observations.jsonl).
- Outstanding: Full live endpoint destination map and redirect-following mutation.
- Performance: Zero second-listener connections in 20 scripted checks.
