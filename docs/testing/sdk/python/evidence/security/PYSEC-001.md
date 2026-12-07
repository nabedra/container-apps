# PYSEC-001

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport.__init__/_new_conn and _parse_endpoint`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Uses verifying default SSLContext with configured cadata and leaves check_hostname enabled. Wire fixture passed trusted CA and zero requests to untrusted and wrong hostname. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Different CA, self-signed, expired, wrong-IP through bootstrap, failover and watch; SSL-setting overrides, system store isolation and hostname-check mutation.
- Performance: TLS verification happens before sending any HTTP request. No separate latency obligation.
