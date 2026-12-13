# VPOD-002 CPU quota, contention and rollout measurements

## Quota and rollout

The local candidate passed the quota, sustained-usage, throttling, held-rollout and uncapped control checks on 2026-12-12. The candidate was built from base commit `9b8f5b27d9ca80310ed6fdea6bd239395b627466` plus the 1.2.0 workspace changes. Its binary SHA-256 was `353aa9b9c14c9e7f221977aedb93f5b598e1e37ad2cafe1464a3a8c4cc418c03`. Each measured machine had a 2-CPU outer quota with 16 effective cpuset CPUs, cgroup v2 and Linux 6.18.58.1 under WSL2. BusyBox ran from the fixture-local registry.

Four apps covered default 0.25 core, explicit 0.375 reserve with omitted cap, the same reserve with null cap, and 0.25 reserve with 0.5 cap and independent memory cap. A manual job also used 0.25 reserve and 0.5 cap. All 30 windows were approximately 10 s. Every observed average stayed within 80–105% of the case's exact measured quota. Throttling increased in every window, and all containers remained running with zero Docker restarts. The app and job pod reads exposed their expected reservations, effective caps and observed usage. Three samples from a held rollout matched both generations to their own Docker registry digest, cgroup quota and share settings. A standalone uncapped burner achieved 0.994531 core over 10 s, above the 0.525-core bound.

```bash
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
helper=docs/testing/1.2.0/daemon/helpers/resource_management/pod_limits.py
python3 "$helper" cpu
python3 "$helper" cpu-rollout
```

- [Quota, raw cgroup counters and runtime pod reads](assets/VPOD-002/windows.jsonl)
- [Held generations and no-quota control](assets/VPOD-002/rollout.jsonl)

## One-core contention

The separate contention run used the 2026-12-12 candidate with binary SHA-256 `cdbd37939e74843e800c3d74e7689b0a6d1ed71d55c7da1678cc649ab54e5d5b`, built from the same base commit plus the 1.2.0 workspace changes. A controller and worker ran on the disposable internal Docker network `172.31.231.0/24` under WSL2. The worker ran Linux 6.18.58.1 and Docker 26.1.5 with cgroup v2. Its cpuset contained only logical CPU 15 and its outer CPU quota was `100000 100000`. The worker joined with `--reserve-cpu 0` and reported 1.0 core of capacity and allocatable CPU. The two pods allocated the entire 1.0 core and ran in sibling cgroups, each with a cap of 1.0 core.

The solo trials paused one container at a time so its peer could use idle CPU with its original weight and cap. The equal-weight control set both containers to 512 Docker CPU shares using `docker update`. Each trial allowed eight seconds of warmup, then sampled worker and pod cgroups for a full 60-second window.

| Trial | Window, seconds | Kernel weights, low/high | Average cores, low/high |
|---|---:|---:|---:|
| Weighted contention | 60.14 / 60.15 | 10 / 30 | 0.247079 / 0.743732 |
| 0.25-core reservation alone | 60.14 / 60.14 | 10 / 30 | 0.990893 / 0 |
| 0.75-core reservation alone | 60.13 / 60.14 | 10 / 30 | 0 / 0.991492 |
| Equal-weight control | 60.16 / 60.14 | 20 / 20 | 0.495424 / 0.495560 |

Both weighted averages stayed within 0.10 core of the reservations, and both solo averages exceeded the 0.9-core floor. Equal weights pushed both averages outside the reservation bounds. Both pod reads showed `ready` and exposed usage during weighted contention.

The deliberate Docker pause caused NCA to report the affected pod as `failed` with a Docker 409 response to starting a paused container. That diagnostic remained visible in the final equal-weight samples at least 136 seconds after the 0.75-core pod resumed and at least 68 seconds after the 0.25-core pod resumed. Docker reported the same running containers with exit code 0 and zero restarts at every sample. The final control confirmed both had resumed consuming CPU.

```bash
fixture=docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-002/fixture.sh
NCA_SHA=cdbd37939e74843e800c3d74e7689b0a6d1ed71d55c7da1678cc649ab54e5d5b \
  bash "$fixture" prepare
bash "$fixture" measure > contention.jsonl
bash "$fixture" clean
```

- [Reproduction helper](../../helpers/resource_management/VPOD-002/fixture.sh)
- [Counter sampling and assertions](../../helpers/resource_management/VPOD-002/contention.py)
- [Worker allocation, raw cgroup counters and runtime pod reads](assets/VPOD-002/contention.jsonl)

## Pause and resume verification

The corrected candidate, SHA-256 `1210b1c15509dac6131bdd539efc1d62a90c70de27e08e3ef441faa70f91d2dd`, ran the same four windows on a recreated fixture with the same one-core allocation. The replay also queried authoritative DNS at the worker's bridge gateway alongside the API pod reads. These portless apps expose their traffic eligibility through Ready state and DNS.

The 0.25-core and 0.75-core pods withdrew readiness and their DNS A answers within 1.293 s and 1.353 s after pause. The actively spinning peer kept its Ready state and DNS answer. After resume, the two pods recovered readiness and their original DNS addresses within 1.354 s and 1.933 s, respectively. Neither pod reported `failed` at any sampled transition or window boundary.

| Trial | Window, seconds | Kernel weights, low/high | Average cores, low/high |
|---|---:|---:|---:|
| Weighted contention | 60.15 / 60.15 | 10 / 30 | 0.246833 / 0.742762 |
| 0.25-core reservation alone | 60.15 / 60.15 | 10 / 30 | 0.990795 / 0 |
| 0.75-core reservation alone | 60.15 / 60.16 | 10 / 30 | 0 / 0.988883 |
| Equal-weight control | 60.22 / 60.23 | 20 / 20 | 0.494832 / 0.495086 |

All CPU assertions passed. Both pods remained Ready and resolvable at the final checkpoint after the equal-weight window. Their Docker container IDs, PIDs and start times matched the initial readings, with zero exits and restarts. The fixture and keys were removed after the run.

```bash
fixture=docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-002/fixture.sh
NCA_SHA=1210b1c15509dac6131bdd539efc1d62a90c70de27e08e3ef441faa70f91d2dd \
  bash "$fixture" prepare
bash "$fixture" measure --verify-pause-readiness > contention-replay.jsonl
bash "$fixture" clean
```

- [Corrected CPU windows, pause and resume observations, raw DNS responses and container identities](assets/VPOD-002/contention-replay.jsonl)
