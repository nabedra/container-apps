# PERF-018 — Ingress overhead against the proxy alone

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: PASS
- Source: Caddy is the request data path. The daemon only supplies local config and reconciles proxy availability. [proxy/mod.rs](../../../../../daemon/src/proxy/mod.rs)
- Verification: Baseline step 4 serves both ingress endpoints without high concurrency or fixed-rate traffic. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: ≥5,000 rps at 64 connections, p99≤10 ms at 2,000/s, ≥0.95x and ≤1.1x matched Caddy rates/latency.
- Outstanding: none
- The three hosted attempts reached successive fixture boundaries. The first stopped at a Docker configuration read/write race. After that fix, the second exposed a per-pod spread override. The third confirmed the two separate backends and valid 1 KiB response, then the pinned oha v1.9.0 rejected the old `-j` argument. The fixture now uses `--output-format json`. Those hosted attempts produced no timed traffic. [Attempt 1](https://github.com/nabedra/container-apps/actions/runs/47730356642/job/146338080752) · [Attempt 2](https://github.com/nabedra/container-apps/actions/runs/47731176495/job/146340663043) · [Attempt 3](https://github.com/nabedra/container-apps/actions/runs/47731855652/job/146342831345)

## December 7 laptop replay

The first three maximum-rate samples completed with correct 1 KiB data and approximately 50% of requests per backend. Their min, median and max were 624.93, 646.53 and 647.10 requests/s. The request percentile was 295.5014 to 499.8905 ms p99 in those saturation samples. Both workload cgroups inherited hard 50 mCPU quotas and were throttled in more than 96% of active periods. The full fixed-rate and standalone populations were stopped after identifying that saturation at the fixture endpoints. The controlled stop occurred after 202.94 s. The planned watchdog was 1,775 s. The incomplete results record that resource setting and the earlier command-line repair. [Initial run](assets/PERF-018/laptop-attempt-1/run.txt) · [Three Oha populations](assets/PERF-018/laptop-attempt-1/oha-outputs.json) · [Endpoint cgroups](assets/PERF-018/laptop-attempt-1/backend-cgroups.txt)

The paired retry fixed one CPU and 256 MiB on each of the same two backends across both arms. Three 4-CPU/4-GiB machine containers ran on the Ryzen 9 8945HS WSL2 host, with a fourth pinned oha 1.9.0 client. The daemon served cleartext HTTP with Caddy 2.10.2. The control stopped all three daemons and used the same Caddy digest on the ingress machine with host networking and a hand-written route to the same backend addresses. Both arms measured after their warm-ups. Each fixed-rate trial returned 60,000 successful 1,024-byte bodies. Both backends served approximately half of the responses in every measured trial. The twenty Oha outputs retained no transport or HTTP errors. [Reviewed runtime source](../shared/laptop-review-candidate/freeze.json) · [Resolved binaries and images](assets/PERF-018/laptop-attempt-2/provenance.txt) · [Trial log](assets/PERF-018/laptop-attempt-2/run.txt) · [Raw Oha results](assets/PERF-018/laptop-attempt-2/oha-outputs.json) · [Trial data](assets/PERF-018/laptop-attempt-2/trials.csv)

| Metric | Daemon min / median / max | Standalone Caddy min / median / max | Median ratio | Strict criterion |
| --- | ---: | ---: | ---: | --- |
| Maximum requests/s at 64 connections | 9,319.80 / 9,520.66 / 9,598.95 | 9,211.16 / 9,503.45 / 9,646.50 | 1.00181× | ≥5,000 rps and ≥0.95× |
| Per-trial request p99 at 2,000 requests/s | 1.6315 / 1.6531 / 1.6877 ms | 1.6263 / 1.6471 / 1.7128 ms | 1.00362× | ≤10 ms and ≤1.1× |

The timed driver completed and removed its fleet in 744.78 s within a 1,775 s watchdog. Its log records exit 0. Editing the launcher while it was open caused a trailing shell parse error after the frozen driver finished and the complete result was written. [Driver completion](assets/PERF-018/laptop-attempt-2/run.txt) · [Host activity samples](assets/PERF-018/laptop-attempt-2/vmstat.txt)
