# PERF-010 — SDK apply round trip from a laptop

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Server apply reaches the same blueprint commit through a plain-member relay. SDK `cluster.py` builds and sends the wire document. [api/client.rs](../../../../../daemon/src/api/client.rs)
- Verification: Hosted live SDK passed its end-to-end operations. Benchmark prescribes a specific native laptop client; remote runs exercise a substitute client only. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Warm SDK p50 ≤40 ms/p99 ≤80 ms, first apply ≤300 ms.
- Outstanding: Pinned CPython on laptop host OS and 4-node fleet, 300 alternated 20 KiB revisions and ten fresh process samples. Laptop workload remains paused by request.
