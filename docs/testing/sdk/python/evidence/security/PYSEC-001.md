# PYSEC-001

## Code and performance review

- Verdict: PASS
- Source: `transport.py#Transport.__init__/_new_conn and _parse_endpoint`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At `5520195`, the HTTPS fixture checked five certificates (another CA, self-signed, expired, wrong IP, matching IP) against independently set `PYTHONHTTPSVERIFY=0`, process-global unverified SSL context, both settings and neither. Each certificate/configuration pair was exercised on connect, failover and watch reconnect. Rejected peers received zero HTTP requests. A root added to the fixture's process trust store was trusted with `ca=None` and rejected with explicit PEM credentials. A scratch build disabling hostname verification failed the wrong-host check as intended. [TLS matrix and mutation logs](https://github.com/nabedra/container-apps/actions/runs/47735960649).
- Outstanding: none
- Verification (2026-12-07): Installed fixed wheel verified the fixture CA on normal requests and kept request counts at zero for the untrusted and wrong-host certificate cases. Strict leaf validation on installed WSL CPython 3.13 and 3.14 stayed enabled during the initial T8 runs. [Fixture trust and request counts](../laptop-2026-12-07/final-wire-observations.jsonl), [CPython 3.13 strict-mode witness](../laptop-2026-12-07/python3.13-strict-leaf.txt).
- Performance: TLS verification happens before sending any HTTP request. No separate latency obligation.
