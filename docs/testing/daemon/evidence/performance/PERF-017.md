# PERF-017 — Pod DNS lookup latency

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: DNS projection answers internal services/ordinals from current view and forwards external lookups. [net/dns.rs](../../../../../daemon/src/net/dns.rs)
- Verification: Live step 3 demonstrates pod DNS across two machines without measuring response distributions. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: A lookup p50≤0.5 ms/p99≤2 ms, no losses or SERVFAIL, p99 ≤ each comparator.
- Outstanding: Same-run k3s CoreDNS and Swarm comparisons.
- The hosted nca driver used the resolver listed in each querying container, `127.0.0.11`, and asserted exact Ready addresses in 100 separate checks per name. It received 12,000 NOERROR responses for each form at 200 qps. Pod name p50/p99/max were 0.400/0.751/98.910 ms; ordinal name 0.368/0.602/4.508 ms. Both absolute p50/p99 bounds passed. Bundled CoreDNS and Swarm comparisons are outstanding. [DNS job](https://github.com/nabedra/container-apps/actions/runs/47731176495/job/146340662917)
