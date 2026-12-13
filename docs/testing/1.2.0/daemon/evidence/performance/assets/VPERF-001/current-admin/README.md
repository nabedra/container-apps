# VPERF-001 admin and SDK rerun

This rerun measures the admin API and ten-app SDK workloads on the optimized 1.2 candidate. The earlier candidate exceeded the 1.10 limit for leader app reads, follower app reads, and ten-app SDK deployments. The SDK ratio was 3.93. [Earlier comparison](../comparison.json)

The harness used `benchmark.py --stages admin sdk` in five alternating 1.1 and 1.2 pairs. The same four WSL2 Docker machines served every arm, with three voters, one worker, four CPUs and 4 GiB per machine, and the same cached image digests on an internal bridge. Each arm started with fresh enrollment and ended with a purge of its daemon state and workload containers. The baseline uses the 1.1 binary and matching SDK from `9b8f5b27d9ca80310ed6fdea6bd239395b627466`. The candidate uses the release binary with SHA-256 `5688cde54e59848f56b20a1ff78e80d4ec29ab7e4e448c9aca225468fdfa2d5f` and the repository Python SDK. [Provenance](provenance.txt) · [Frozen workload](../../../VPERF-001.md)

The six admin series use 100 measured requests each after 20 warm-ups, on persistent HTTPS connections at 20 requests per second. The SDK client makes 20 measured changed deployments of ten routed, zero-replica apps through the follower after 20 warm-ups. Each run uses the nearest-rank p95, and the ratio divides the candidate median of five run-level p95s by the corresponding 1.1 median. The VPERF-001 release gate also requires cached pod startup, rollout, DNS, manual run and schedule timings on the candidate. [Frozen rubric](../../../../../rubrics/performance.csv)

## Results

All ten arms completed between 16:49:56 and 17:00:28 UTC on 2026-12-12. All 6,200 measured samples and 1,400 warm-ups succeeded. The control accepted the unchanged baseline and rejected a 25% increase in the leader cluster-status series. The daemon and SDK source fingerprint matched before and after the measurements. [Complete comparison and control](comparison.json)

Both app-read series and the SDK deploy series met the 1.10 limit. Leader cluster status was the only series above the limit, at 1.5784× the 1.1 median of run p95s. Its candidate p95 exceeded the paired baseline by more than 10% in pairs 3, 4 and 5.

| Series | 1.1 median p95 (ms) | 1.2 median p95 (ms) | 1.2 / 1.1 | Budget |
|---|---:|---:|---:|---|
| Leader cluster status | 1.902 | 3.002 | 1.5784 | Fail |
| Follower cluster status | 3.615 | 2.526 | 0.6988 | Pass |
| Leader app read | 3.299 | 3.612 | 1.0947 | Pass |
| Follower app read | 4.818 | 3.712 | 0.7705 | Pass |
| Leader admin write | 19.984 | 18.019 | 0.9017 | Pass |
| Follower admin write | 20.155 | 19.264 | 0.9558 | Pass |
| Ten-app SDK deploy | 17.413 | 18.416 | 1.0576 | Pass |

The paired p95s below list 1.1 followed by 1.2 for each workload. The comparison JSON includes each arm's p95 and sample counts for all seven series.

| Pair | Run order | Leader status (ms) | Leader app read (ms) | Follower app read (ms) | SDK deploy (ms) | Samples | Setup |
|---|---|---:|---:|---:|---:|---|---|
| 1 | 1.1, 1.2 | 1.902 / 1.935 | 2.925 / 2.849 | 3.505 / 3.468 | 14.778 / 19.291 | [1.1](pair-1-1.1.ndjson) · [1.2](pair-1-1.2.ndjson) | [1.1](pair-1-1.1.setup.txt) · [1.2](pair-1-1.2.setup.txt) |
| 2 | 1.2, 1.1 | 1.855 / 1.894 | 3.055 / 2.874 | 8.539 / 4.938 | 14.273 / 16.893 | [1.1](pair-2-1.1.ndjson) · [1.2](pair-2-1.2.ndjson) | [1.1](pair-2-1.1.setup.txt) · [1.2](pair-2-1.2.setup.txt) |
| 3 | 1.1, 1.2 | 1.859 / 4.024 | 3.348 / 6.869 | 4.818 / 3.442 | 21.191 / 18.416 | [1.1](pair-3-1.1.ndjson) · [1.2](pair-3-1.2.ndjson) | [1.1](pair-3-1.1.setup.txt) · [1.2](pair-3-1.2.setup.txt) |
| 4 | 1.2, 1.1 | 2.182 / 5.556 | 3.800 / 6.623 | 6.883 / 9.136 | 17.413 / 16.313 | [1.1](pair-4-1.1.ndjson) · [1.2](pair-4-1.2.ndjson) | [1.1](pair-4-1.1.setup.txt) · [1.2](pair-4-1.2.setup.txt) |
| 5 | 1.1, 1.2 | 1.956 / 3.002 | 3.299 / 3.612 | 3.807 / 3.712 | 20.313 / 22.006 | [1.1](pair-5-1.1.ndjson) · [1.2](pair-5-1.2.ndjson) | [1.1](pair-5-1.1.setup.txt) · [1.2](pair-5-1.2.setup.txt) |

All 60 pre- and post-run controller snapshots agreed on four machines, voters `m1`, `m2` and `m4`, available quorum, and leader `m1`. The journal captured one term-2 election at enrollment in every arm. The benchmark role checks succeeded throughout the measured stages, and the journals showed no subsequent leader events before reset. [Controller status and journal events](health.ndjson)

## Reproduce

Run in WSL from the repository root. Start with the local cached images and an unused `nca-v3batch` fixture name. The original build directory contains `nca-1.1` and `legacy/sdk/python/src`. [Offline build instructions](../../../VPERF-001.md#reproduce)

```bash
suite=docs/testing/1.2.0/daemon/helpers/performance/VPERF-001
build=/tmp/nca-v3batch-build.Oq8Zqa8X
candidate="$HOME/.cache/nca120-cargo/release/nca"
digest=5688cde54e59848f56b20a1ff78e80d4ec29ab7e4e448c9aca225468fdfa2d5f
output="$build/current-admin"
bash "$suite/fixture.sh" prepare
bash "$suite/current-admin/run.sh" "$build" "$candidate" "$digest" "$output"
python3 "$suite/current-admin/report.py" "$output"
```

The runner records health snapshots and journal events before resetting each measured cluster. After the final arm, the four machines and cached registry remain available for reuse. [Runner](../../../../../helpers/performance/VPERF-001/current-admin/run.sh) · [Health collector](../../../../../helpers/performance/VPERF-001/current-admin/health.py) · [Comparator entry point](../../../../../helpers/performance/VPERF-001/current-admin/report.py)
