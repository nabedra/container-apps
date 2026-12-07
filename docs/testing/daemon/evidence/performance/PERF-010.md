# PERF-010 — SDK apply round trip from a laptop

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Server apply reaches the same blueprint commit through a plain-member relay. SDK `cluster.py` builds and sends the wire document. [api/client.rs](../../../../../daemon/src/api/client.rs)
- Verification: Hosted live SDK passed its end-to-end operations. Benchmark prescribes a specific native laptop client; remote runs exercise a substitute client only. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Warm SDK p50 ≤40 ms/p99 ≤80 ms, first apply ≤300 ms.
- The hosted workflow checked 20 warm-ups, 300 timed alternating applies and ten fresh processes with every returned revision previous+1. The 10-app payload was 20,474 serialized bytes. CPython 3.13.5 was recorded on Linux x86_64 with nca 1.0.0. Four machines through the standby measured 8.384042/25.787253 ms warm p50/p99 and 25.554853 ms cold max. Six machines through the plain endpoint measured 12.239303/28.040875 ms and 35.331247 ms. [Four nodes](https://github.com/nabedra/container-apps/actions/runs/47734826120/job/146352317457) · [Six nodes](https://github.com/nabedra/container-apps/actions/runs/47734826120/job/146352317392)
- Outstanding: Native laptop CPython with the specified three voters and one plain member. The laptop workload remains paused by request, and stock placement fills standby slots before allowing a plain node. Both hosted rows are qualified diagnostics.
