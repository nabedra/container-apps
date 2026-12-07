# PYSEC-001

## Code and performance review

- Verdict: PASS
- Source: `transport.py#Transport.__init__/_new_conn and _parse_endpoint`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At `5520195`, the HTTPS fixture checked five certificates (another CA, self-signed, expired, wrong IP, matching IP) against independently set `PYTHONHTTPSVERIFY=0`, process-global unverified SSL context, both settings and neither. Each certificate/configuration pair was exercised on connect, failover and watch reconnect. Rejected peers received zero HTTP requests. A root added to the fixture's process trust store was trusted with `ca=None` and rejected with explicit PEM credentials. A scratch build disabling hostname verification failed the wrong-host check as intended. [TLS matrix and mutation logs](https://github.com/nabedra/container-apps/actions/runs/47735960649).
- Outstanding: none
- Performance: TLS verification happens before sending any HTTP request. No separate latency obligation.
