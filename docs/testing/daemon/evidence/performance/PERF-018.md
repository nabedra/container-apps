# PERF-018 — Ingress overhead against the proxy alone

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Caddy is the request data path. The daemon only supplies local config and reconciles proxy availability. [proxy/mod.rs](../../../../../daemon/src/proxy/mod.rs)
- Verification: Baseline step 4 serves both ingress endpoints without high concurrency or fixed-rate traffic. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: ≥5,000 rps at 64 connections, p99≤10 ms at 2,000/s, ≥0.95x and ≤1.1x matched Caddy rates/latency.
- Outstanding: Pinned oha, 64 client connections, identical proxy-alone comparison with same backends each serving ≥40%, five 30 s runs per traffic mode.
- The three hosted attempts reached successive fixture boundaries. The first stopped at a Docker configuration read/write race. After that fix, the second exposed a per-pod spread override. The third confirmed the two separate backends and valid 1 KiB response, then the pinned oha v1.9.0 rejected the old `-j` argument. The fixture now uses `--output-format json`. There is no throughput or p99 result and no fourth attempt was run. [Attempt 1](https://github.com/nabedra/container-apps/actions/runs/47730356642/job/146338080752) · [Attempt 2](https://github.com/nabedra/container-apps/actions/runs/47731176495/job/146340663043) · [Attempt 3](https://github.com/nabedra/container-apps/actions/runs/47731855652/job/146342831345)
