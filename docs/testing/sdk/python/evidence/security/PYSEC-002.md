# PYSEC-002

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#_parse_endpoint/_new_conn and cluster.py#Cluster.load_profile`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Scheme normalization rejects non-HTTPS and SDK creates only HTTPSConnection. The profile path reuses the same constructor. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07 defensive follow-up): Inspected the installed SDK's verified live TLS connection after an authorized call. The recorded scope took 0.022 s under a 30 s watchdog and returned partial pass. Remaining work includes plaintext listener, disallowed scheme and fallback scenarios, and altered transport. [Targeted observation and scope](../../../../daemon/evidence/laptop-followup/defensive-observations.jsonl).
- Outstanding: Three direct scheme cases and one profile, raw listener and packet capture for plaintext answering an HTTPS port, plaintext mutation.
- Performance: Required zero plaintext bytes containing credentials unmeasured.
