# PERF-017 — Pod DNS lookup latency

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: DNS projection answers internal services/ordinals from current view and forwards external lookups. [net/dns.rs](../../../../../daemon/src/net/dns.rs)
- Verification: Live step 3 demonstrates pod DNS across two machines without measuring response distributions. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680) Laptop follow-up: Five ordinary DNS replies per service/ordinal form matched the exact ready IP set. Fixed-rate dnsperf and paired CoreDNS/Swarm comparisons remain open. [Measured trace](../laptop-followup/assets/PERF-017-direct-2026-12-07T105818.375-0000.json)
- Performance: A lookup p50≤0.5 ms/p99≤2 ms, no losses or SERVFAIL, p99 ≤ each comparator.
- In the paired run at `2a6f677`, every series completed 12,000 successful 200 qps answers, with 100 exact Ready-address checks for each name form. The nca p50/p99/max for the pooled and ordinal names were 0.380/0.545/6.207 ms and 0.389/0.523/6.338 ms. Pinned K3s `v1.33.6+k3s1` bundled CoreDNS p99s were 0.232/0.230 ms. The two ratios 2.34914× and 2.27391× exceeded 1.0×. Swarm DNSRR p99s were 0.222/0.203 ms, yielding 2.45495× and 2.57635×. [Paired DNS samples](https://github.com/nabedra/container-apps/actions/runs/47734633474/job/146351691008)
- Source review: Docker puts `127.0.0.11` in the fixture pod, and the runtime configures nca’s gateway resolver as that local service’s upstream. Both benchmark names are served by nca’s in-memory table and require neither an external upstream request nor a state-store query inside nca. The extra Docker-to-nca resolver hop is a source difference. Per-hop latency was not measured, so the recorded ratio does not attribute the excess to that hop, container scheduling or reply construction. [Container DNS settings](../../../../../daemon/src/docker.rs) [Local lookup](../../../../../daemon/src/net/dns.rs)
- Outstanding: The eligible laptop cohort exceeds both strict median ceilings and the paired p99 ceilings. Its CoreDNS ratios exceed the effective provisional ceiling for both name forms.
- The hosted nca driver used the resolver listed in each querying container, `127.0.0.11`, and asserted exact Ready addresses in 100 separate checks per name. It received 12,000 NOERROR responses for each form at 200 qps. Pod name p50/p99/max were 0.400/0.751/98.910 ms; ordinal name 0.368/0.602/4.508 ms. Both absolute p50/p99 bounds passed in that first run. [DNS job](https://github.com/nabedra/container-apps/actions/runs/47731176495/job/146340662917)

## Isolated laptop comparison

The clean daemon `f510c3d5a2e4`, Docker Swarm `26.1.5+dfsg1-9+deb13u1+b1`, and CoreDNS `1.13.1` bundled with k3s `v1.33.6+k3s1` ran sequentially in fresh three-machine fleets. The measured machines had 4 CPUs and 4 GiB each. Every query and target endpoint used a verified 1 CPU and 256 MiB cgroup. The querying containers recorded zero throttling during their windows. The same pinned application image contained dnsperf `2.14.0-5` for all three products.

Each name form passed 100 exact-address checks and a ten-second warm-up. All six 60-second windows completed 12,000 NOERROR replies at 200 queries/s with zero loss and zero error responses.

| Product | Name form | p50 | p99 | Maximum |
| --- | --- | ---: | ---: | ---: |
| Nca | Service | 0.613 ms | 1.193 ms | 4.702 ms |
| Nca | Ordinal | 0.606 ms | 1.167 ms | 6.086 ms |
| Swarm | Service | 0.273 ms | 0.568 ms | 1.796 ms |
| Swarm | Ordinal equivalent | 0.255 ms | 0.539 ms | 1.762 ms |
| CoreDNS | Service | 0.232 ms | 0.505 ms | 5.739 ms |
| CoreDNS | Ordinal | 0.227 ms | 0.494 ms | 1.709 ms |

The Nca median exceeded the strict 0.5 ms ceiling for both names. The CoreDNS paired p99 ratios were 2.362376× and 2.362348×, above both the strict 1.0× and the effective provisional 2.1× ceilings. The corresponding Swarm ratios were 2.100352× and 2.165121×. The complete isolated attempt took 715.731 s with a 711.080 s driver run under its 1,795 s watchdog. [Qualified result](../laptop-followup/assets/PERF-017-paired-attempt-1/result.json) · [Selected setup and sample log](../laptop-followup/assets/PERF-017-paired-attempt-1/selected-log.txt) · [Raw sample archive manifest](../laptop-followup/assets/PERF-017-paired-attempt-1/evidence-sha256.json) · [Hardware and input hashes](../laptop-followup/assets/PERF-017-paired-attempt-1/provenance.txt)
