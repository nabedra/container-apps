# PYSEC-001

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport.__init__/_new_conn and _parse_endpoint`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At `df59650`, the real HTTPS fixture checked another CA, a self-signed leaf, an expired leaf, a valid wrong-IP leaf, and a valid matching leaf on connect, failover and watch reconnect. Rejected peers received zero HTTP requests. All three stages passed with the interpreter overrides enabled together and with default settings. A second root installed in the fixture process trust store was trusted with `ca=None` and rejected with explicit PEM credentials. A scratch build disabling hostname checks failed the wrong-host test as required. [TLS matrix and mutation log](https://github.com/nabedra/container-apps/actions/runs/47735285442/job/146353790570).
- Outstanding: Repeat the two interpreter overrides independently in the current hosted test. The earlier workflow failed later in a separate error-mapping scratch test.
- Performance: TLS verification happens before sending any HTTP request. No separate latency obligation.
