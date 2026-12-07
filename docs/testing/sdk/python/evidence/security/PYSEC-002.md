# PYSEC-002

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#_parse_endpoint/_new_conn and cluster.py#Cluster.load_profile`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Scheme normalization rejects non-HTTPS and SDK creates only HTTPSConnection. The profile path reuses the same constructor. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Three direct scheme cases and one profile, raw listener and packet capture for plaintext answering an HTTPS port, plaintext mutation.
- Performance: Required zero plaintext bytes containing credentials unmeasured.
