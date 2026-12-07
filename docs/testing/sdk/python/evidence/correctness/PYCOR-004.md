# PYCOR-004

## Code and performance review

- Verdict: PASS
- Source: `transport.py#Transport.request and ListResult._fetch/__iter__`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: One connection lock serializes request/response exchanges and the repair adds a separate listing lock. Wire run passed 16 threads each reading 250 items of one shared result against exactly three page requests. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07): Sixteen threads sharing one installed SDK cluster performed 2,000 scheduled operations, including correlated status/app/scale/list observations, across two machine-1 daemon restarts with zero exceptions. The scripted HTTPS marker-echo campaign used all 10,000 calls across seeds 1–20 and reported zero mismatches. Rebuilding without connection serialization caused a `TransportError` before the first matching response. [Live fixture](../laptop-2026-12-07/concurrency-observations.jsonl), [scripted fixtures and seeds](../laptop-2026-12-07/concurrency-wire-observations.jsonl), [matched lock control](../laptop-2026-12-07/concurrency-wire-negative-observations.jsonl).
- Outstanding: none
- Performance: Live workload completed in 297.642 s. The full seeded wire run took 695.034 s within the 900 s cap. Concurrent iteration of one 250-item lazy list generated three page requests.
