# PYCOR-004

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport.request and ListResult._fetch/__iter__`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: One connection lock serializes request/response exchanges and the repair adds a separate listing lock. Wire run passed 16 threads each reading 250 items of one shared result against exactly three page requests. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Live 16-thread 2,000-call daemon-restart exercise plus 10,000 delayed echo calls over 20 seeds and the lock mutation.
- Performance: Three page requests for concurrent 250-item lists observed. Five-minute live and 10,000-call stress timings unmeasured.
