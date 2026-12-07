# PERF-017 — Pod DNS lookup latency

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: DNS projection answers internal services/ordinals from current view and forwards external lookups. [net/dns.rs](../../../../../daemon/src/net/dns.rs)
- Verification: Live step 3 demonstrates pod DNS across two machines without measuring response distributions. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: A lookup p50≤0.5 ms/p99≤2 ms, no losses or SERVFAIL, p99 ≤ each comparator.
- Outstanding: Pinned dnsperf at 200 qps for 12,000 samples per name form, exact 100 answer checks, same-run k3s CoreDNS and Swarm.
