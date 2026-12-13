# VPERF-001 final paired release-latency run

**FAIL.** Leader app reads took 3.886 ms at the candidate median run p95 versus 3.448 ms on 1.1, or 1.1270 times the baseline. The other eleven series met the 1.10 release limit. All ten arms finished between 17:25:55 and 19:18:17 UTC on 2026-12-12, with 7,860 successful measured samples and 2,850 successful warm-ups. [Comparison](comparison.json) · [Runner log](runner.log) · [Rubric](../../../../../rubrics/performance.csv)

## Calculation

For each arm and series, sort the measured samples and take rank `ceil(0.95 × sample count)`, starting at rank one. Take the median of five arm p95s separately for each release. The gate requires the 1.2 median to be at most `1.10 ×` the 1.1 median for every series. The comparison JSON includes each arm's sample count and p95 in nanoseconds. [Raw timing archive](timings.tar.gz) · [Comparator](../../../../../helpers/performance/VPERF-001/compare.py)

| Series | 1.1 median run p95 | 1.2 median run p95 | 1.2 ÷ 1.1 | Budget |
|---|---:|---:|---:|---|
| Leader cluster status | 2.012 ms | 1.803 ms | 0.8964× | Met |
| Follower cluster status | 1.955 ms | 1.795 ms | 0.9179× | Met |
| Leader app read | 3.448 ms | 3.886 ms | 1.1270× | Exceeded |
| Follower app read | 3.805 ms | 3.399 ms | 0.8932× | Met |
| Leader admin write | 19.452 ms | 17.626 ms | 0.9061× | Met |
| Follower admin write | 20.412 ms | 20.205 ms | 0.9899× | Met |
| Ten-app SDK deploy | 19.751 ms | 19.075 ms | 0.9658× | Met |
| Cached pod start | 3.614 s | 3.600 s | 0.9960× | Met |
| Six-replica rollout | 81.201 s | 81.420 s | 1.0027× | Met |
| Internal DNS A lookup | 0.367 ms | 0.365 ms | 0.9927× | Met |
| Manual run start | 0.804 s | 0.851 s | 1.0590× | Met |
| Firing delay for twenty schedules | 5.912 s | 6.003 s | 1.0153× | Met |

The comparator accepted an unchanged copy of the 1.1 leader-status series at 1.000×. It rejected the same series after adding 25% to every measured latency in the copy, producing 1.250×. The archived samples reproduced the comparison JSON byte for byte with comparator exit status 1. The wrapper's separate exit marker was absent. The runner log and raw records show exit status 0 for each workload arm. [Control and arm checks](comparison.json) · [Archive verification](verification.txt)

Every measured admin request was sent within one 50 ms interval of its target. Measured DNS sends fell at least one 5 ms interval behind the target on 124 of 500 baseline questions and 242 of 500 candidate questions. All DNS responses matched the expected addresses. The DNS ratio reflects the observed pacing, and the archive retains each send's lateness. [Raw timings](timings.tar.gz)

## Fixture

The two builds used the same internal WSL2 Docker bridge, local registry mirror, workload image digests, and four machines with four CPUs and 4 GiB each. Each arm enrolled three voters and a worker from a clean state. After enrollment and before timing, the runner allowed up to 30 seconds for Caddy and CoreDNS to report running on each ingress. All forty observations recorded the expected cached image IDs on `m1` and `m2`. [Offline mirror verification](../mirror/README.md) · [Fixture provenance](provenance.txt) · [Runner](../../../../../helpers/performance/VPERF-001/run.sh)

| Build | SHA-256 |
|---|---|
| 1.1 at `9b8f5b27d9ca80310ed6fdea6bd239395b627466` | `93473f948270800860438c69840cbc844707b45c33c290805c5b3d830b59721f` |
| 1.2 release candidate | `1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153` |

The baseline used the SDK at the 1.1 commit. The candidate used the working-tree SDK. The daemon and SDK source fingerprint and benchmark helper hashes matched before and after the measurements. [Hashes, toolchain, hardware, and image digests](provenance.txt) · [Post-run verification](verification.txt)

| Pair | Run order | Leader app p95 1.1 / 1.2 | Baseline setup | Candidate setup |
|---|---|---:|---|---|
| 1 | 1.1, 1.2 | 2.992 / 3.450 ms | [1.1](pair-1-1.1.setup.txt) | [1.2](pair-1-1.2.setup.txt) |
| 2 | 1.2, 1.1 | 3.810 / 3.886 ms | [1.1](pair-2-1.1.setup.txt) | [1.2](pair-2-1.2.setup.txt) |
| 3 | 1.1, 1.2 | 3.448 / 3.364 ms | [1.1](pair-3-1.1.setup.txt) | [1.2](pair-3-1.2.setup.txt) |
| 4 | 1.2, 1.1 | 3.475 / 9.654 ms | [1.1](pair-4-1.1.setup.txt) | [1.2](pair-4-1.2.setup.txt) |
| 5 | 1.1, 1.2 | 2.540 / 4.861 ms | [1.1](pair-5-1.1.setup.txt) | [1.2](pair-5-1.2.setup.txt) |

The fixture cleanup removed the four machines, registry, internal bridge and five attached volumes. The fixture API-key file was absent after the last arm reset and after cleanup. The original measurements remain in `/tmp/nca-v3batch-build.s2NN5wJo/final` in WSL. [Teardown checks](teardown.txt)

## Reproduce the comparison

From the repository root in WSL, extract the ten NDJSON files and run the checked-in comparator. Exit status 1 reproduces the release-gate failure. [Measurement instructions](../../../VPERF-001.md#reproduce)

```bash
suite=docs/testing/1.2.0/daemon/helpers/performance/VPERF-001
evidence=docs/testing/1.2.0/daemon/evidence/performance/assets/VPERF-001/final
timings=$(mktemp -d)
tar -xzf "$evidence/timings.tar.gz" -C "$timings"
python3 "$suite/compare.py" "$timings"
```
