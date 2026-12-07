# PERF-017 — Pod DNS lookup latency

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: DNS projection answers internal services/ordinals from current view and forwards external lookups. [net/dns.rs](../../../../../daemon/src/net/dns.rs)
- Verification: Live step 3 demonstrates pod DNS across two machines without measuring response distributions. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: A lookup p50≤0.5 ms/p99≤2 ms, no losses or SERVFAIL, p99 ≤ each comparator.
- In the paired run at `2a6f677`, every series completed 12,000 successful 200 qps answers, with 100 exact Ready-address checks for each name form. The nca p50/p99/max for the pooled and ordinal names were 0.380/0.545/6.207 ms and 0.389/0.523/6.338 ms. Pinned K3s `v1.33.6+k3s1` bundled CoreDNS p99s were 0.232/0.230 ms. The two ratios 2.34914× and 2.27391× exceeded 1.0×. Swarm DNSRR p99s were 0.222/0.203 ms, yielding 2.45495× and 2.57635×. [Paired DNS samples](https://github.com/nabedra/container-apps/actions/runs/47734633474/job/146351691008)
- Source review: Docker puts `127.0.0.11` in the fixture pod, and the runtime configures nca’s gateway resolver as that local service’s upstream. Both benchmark names are served by nca’s in-memory table and require neither an external upstream request nor a state-store query inside nca. The extra Docker-to-nca resolver hop is a source difference. Per-hop latency was not measured, so the recorded ratio does not attribute the excess to that hop, container scheduling or reply construction. [Container DNS settings](../../../../../daemon/src/docker.rs) [Local lookup](../../../../../daemon/src/net/dns.rs)
- Outstanding: Both nca absolute bounds passed. The observed ratios exceeded 1.0× on an unequally provisioned comparison. The nca query container and workload endpoints had 50 mCPU and 32 MiB caps. The k3s and Swarm manifests imposed no explicit endpoint caps, and no throttling counters were captured. The Swarm package also lacked an exact predeclared pin in that run. Commit `7c7b451` applies parity before testing and records throttling. Its three earlier scheduled workload rounds are `47730356642`, `47731176495` and `47734633474`. There is no parity-correct verdict.
- The hosted nca driver used the resolver listed in each querying container, `127.0.0.11`, and asserted exact Ready addresses in 100 separate checks per name. It received 12,000 NOERROR responses for each form at 200 qps. Pod name p50/p99/max were 0.400/0.751/98.910 ms; ordinal name 0.368/0.602/4.508 ms. Both absolute p50/p99 bounds passed in that first run. [DNS job](https://github.com/nabedra/container-apps/actions/runs/47731176495/job/146340662917)
