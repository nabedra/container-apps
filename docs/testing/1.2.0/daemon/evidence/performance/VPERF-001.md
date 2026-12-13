# VPERF-001 · Paired release latency

## Final result

**FAIL on 2026-12-12** for release binary `1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153`. The [full comparison](assets/VPERF-001/final/README.md) covered all five alternating pairs on the mirrored fixture from 17:25:55 to 19:18:17 UTC. All ten runs completed with healthy proxy observations and 7,860 successful measured samples. The comparator accepted an unchanged series and rejected the injected 25% slowdown.

Eleven of twelve operations met the 1.10 limit. The leader app read took 3.886 ms at the median run p95, compared with 3.448 ms on 1.1. Its ratio of 1.127 exceeds the allowed 1.10. Ten-app SDK deployment reached 19.075 ms against 19.751 ms and leader cluster status reached 1.803 ms against 2.012 ms. Those improvements cannot offset another operation's regression. [Per-run results and control](assets/VPERF-001/final/comparison.json)

The [archive verification](assets/VPERF-001/final/verification.txt) reports late DNS sends on 124 of 500 baseline questions and 242 of 500 candidate questions. All observations remain in the calculation. The wrapper did not leave its separate exit marker. The ten workload exit records are intact, and recomputing from the compressed timing files reproduced the full comparison and its failing exit code.

This is the third measurement campaign. The earlier unmirrored results below explain the changes to image handling, status and read barriers. Only the final campaign measured the current release binary with healthy ingress on both versions. The next investigation should separate the leader app read's Raft barrier, declaration decoding and response serialization times under the same request pacing.

## Offline ingress regression

The [settled DNS diagnostic](assets/VPERF-001/counts/README.md) reproduced the missing service answers on both ingress machines. They kept trying to pull an already cached resolver image from an unreachable registry. Repeated retries extended the startup wait and held up the machine's network updates. The daemon now reuses the versioned images in Docker's local store and returns resolver startup errors to the network loop.

In the [offline rerun on build `1170c46d`](assets/VPERF-001/ingress/README.md), all 42 count comparisons passed. Every controller hosting a replica returned exactly the three ready addresses. Both ingress machines returned HTTP 200 with the expected body. This check ran before enabling the Docker mirror.

The [fixture mirror verification](assets/VPERF-001/mirror/README.md) records how the isolated network served the same two images to 1.1. The baseline requires working registry access even with images already in its Docker store. The final campaign uses the same internal registry on all four machines for both releases.

## Status consistency after the count optimization

On release build `2d2f953a`, status matched the listed apps, pods and machines in [42 checks across all three voters](assets/VPERF-001/counts/README.md). Each voter covered 14 phases including an app with three pending slots, zero scale, an active job, a held surge, draining, restart, stop and removal. The surge counted both the old pods and the unready replacement. An active job left the app count and app pod count unchanged. [Recorded lists and counts](assets/VPERF-001/counts/live.ndjson)

## Focused rerun after deploy and read changes

All 6,200 measured requests and 1,400 warm-ups succeeded in [five fresh admin and SDK pairs](assets/VPERF-001/current-admin/README.md) using the release binary starting with `5688cde5`. Ten-app deployment fell to 1.058 times the baseline. The leader and follower app reads reached 1.095 and 0.771 times baseline. Leader cluster status exceeded the limit at 3.002 ms against 1.902 ms (1.578 times baseline). The unchanged control passed and the comparator rejected a 25% slowdown. This subset does not establish a verdict for the other five operations.

## Initial full run

**FAIL** on 2026-12-12. Ten-app SDK deployment reached 3.928× the 1.1 median run-level p95. Leader and follower app reads reached 1.106× and 1.109×. Both releases supplied five complete runs with successful cluster-role checks for each of those series. In pair 4, those series finished before the rollout interruption. The budget was 1.10×.

The five pairs ran from 14:22:16 to 16:46:26 UTC. Eight arms finished cleanly. The two pair 4 arms preserved their failures and the suite recorded 7,856 measured observations. The matched rollout median is unavailable because the pair 4 candidate recorded one of its five required rollouts. Later DNS and job results from that arm are included for diagnosis. [Full calculation and arm counts](assets/VPERF-001/comparison.json)

| Series | 1.1 median run p95 | 1.2 median run p95 | 1.2 ÷ 1.1 | Assessment |
|---|---:|---:|---:|---|
| Admin cluster status, leader | 1.792 ms | 1.919 ms | 1.071× | Within budget |
| Admin app read, leader | 2.822 ms | 3.122 ms | 1.106× | Over budget |
| Admin changed write, leader | 22.253 ms | 19.745 ms | 0.887× | Pacing slipped |
| Admin cluster status, follower | 1.932 ms | 1.817 ms | 0.941× | Pacing slipped |
| Admin app read, follower | 3.491 ms | 3.870 ms | 1.109× | Over budget |
| Admin changed write, follower | 21.480 ms | 23.216 ms | 1.081× | Pacing slipped |
| Ten-app SDK deploy | 18.455 ms | 72.488 ms | 3.928× | Over budget |
| Cached pod start | 3.685 s | 3.730 s | 1.012× | Within budget |
| Six-replica rollout | — | — | — | Incomplete |
| Internal DNS A lookup | 0.303 ms | 0.363 ms | 1.199× | Diagnostic |
| Manual run start | 0.656 s | 0.712 s | 1.084× | Diagnostic |
| Firing delay for twenty schedules | 6.368 s | 6.554 s | 1.029× | Diagnostic |

Cloning the leader status series produced a 1.000× ratio and passed. Increasing every sample in the clone by 25% produced a 1.250× ratio and failed the same comparison. [Control calculation](assets/VPERF-001/comparison.json)

| Pair | Baseline | Candidate |
|---|---|---|
| 1 | [1.1 NDJSON](assets/VPERF-001/pair-1-1.1.ndjson) | [1.2 NDJSON](assets/VPERF-001/pair-1-1.2.ndjson) |
| 2 | [1.1 NDJSON](assets/VPERF-001/pair-2-1.1.ndjson) | [1.2 NDJSON](assets/VPERF-001/pair-2-1.2.ndjson) |
| 3 | [1.1 NDJSON](assets/VPERF-001/pair-3-1.1.ndjson) | [1.2 NDJSON](assets/VPERF-001/pair-3-1.2.ndjson) |
| 4 | [1.1 NDJSON](assets/VPERF-001/pair-4-1.1.ndjson) | [1.2 NDJSON](assets/VPERF-001/pair-4-1.2.ndjson) |
| 5 | [1.1 NDJSON](assets/VPERF-001/pair-5-1.1.ndjson) | [1.2 NDJSON](assets/VPERF-001/pair-5-1.2.ndjson) |

The fixed pacing targets were 20 requests/s for admin and 200 queries/s for DNS. Both app-read series sent all 1,000 measured requests within one 50 ms interval of their target send time. Send lateness reached at least one interval on 14 follower status requests, 90 leader writes, 100 follower writes, and 271 DNS questions. The raw samples retain those observations. The host's one-minute load ranged from 0.75 to 23.44 at stage boundaries. A concurrent Rust compilation overlapped the first baseline arm.

Docker event-reader processes remained in the fixture after their outer streams closed. Teardown removed the four machines, registry, internal bridge and five attached volumes. Both fixture API-key files were absent after cleanup. [Teardown checks](assets/VPERF-001/teardown.txt)

## Fixture and workload

The test uses the 1.1 daemon and SDK from `9b8f5b27d9ca80310ed6fdea6bd239395b627466` and the working 1.2 candidate. Both daemon builds use the locked offline release profile. The same four Docker machines on a WSL2 host provide three controllers and one worker. Each machine has a 4-CPU quota and a 4 GiB memory limit. Each arm starts from a newly enrolled cluster while retaining the same cached image digests on all four machines. The registry and machine bridge are local, and the bridge is internal. The WSL host runs the matching SDK through ordinary verified HTTPS. The concurrent local SDK verifier shares the host, so the raw records include host load averages at each stage boundary. [Fixture versions and hashes](assets/VPERF-001/provenance.txt)

The measured workload follows the NCA cases specified in [PERF-008, PERF-010, PERF-011, PERF-014, PERF-017, PERF-020 and PERF-021](../../../../daemon/rubrics/performance.csv).

| Series | Observation |
|---|---|
| Admin status, app read and changed write | 100 responses per operation at each of the leader and follower, after 20 warm-ups per series. Requests use persistent HTTPS connections at 20/s. Timing ends at the last body byte. Each write changes one environment value on an app with zero replicas, and the receipt must advance the revision once. |
| SDK deploy | 20 changed deployments of ten zero-replica apps through the follower after 20 warm-ups. Each app has a route. Payloads are within 9 bytes of 20 KiB, and the full SDK call must return the next revision. |
| Cached pod start | 21 Ready watch arrivals from seven three-replica deployments after five warm-up deployments. The digest-pinned HTTP workload uses TCP readiness. Timing starts at each deploy response. Every repetition requires three distinct machines and removal of the prior workload. |
| Six-replica rollout | Five alternations between two preloaded nginx tags, starting with six Ready pods on the previous generation. Timing runs from the deploy response to six Ready watch arrivals and destruction of all six old Docker containers. Both releases use their standard HTTP readiness and healthy hold. |
| Internal DNS | 100 measured A questions after 100 warm-up queries at 200/s. The sampler runs in the worker-hosted replica of the three-spread HTTP backend and targets that machine's authoritative `nca0` gateway. Every response must match the three Ready IPv4 addresses. |
| Manual run start | 20 runs after ten warm-ups. One cached one-shot job is triggered each second. Delay runs from each trigger response to Docker's nanosecond `StartedAt`. Each run must have one Docker attempt and exit zero. |
| Schedule firing | Twenty `* * * * *` jobs fire together on the real UTC clock after a warm-up minute. Delay runs from the scheduled minute to Docker's `StartedAt`. Each schedule requires one successful first attempt and no early start. |

The driver checks the three-voter roles and inspects the image cache. The raw record includes fixture digests, runtime observations, sample timings and failed attempts. Each run's p95 is the sample at rank `ceil(0.95 × sample count)`. The comparison uses the median of those five p95s for each release and series.

The candidate in pair 4 completed one rollout, then failed the check for unchanged leadership, quorum and four-machine membership. The guard still failed at the end of the arm. The rollout app remained during the later DNS and job stages, so those timings from this arm are diagnostic. The retained election logs did not identify a cause. The late controller snapshot overlapped the fixture reset. [Pair 4 candidate raw record](assets/VPERF-001/pair-4-1.2.ndjson) · [Final guard traceback](assets/VPERF-001/pair-4-1.2.stderr) · [Controller diagnostics](assets/VPERF-001/pair-4-1.2-raft.txt)

The pair 4 baseline recorded seven starts in the schedule warm-up minute and thirteen verification timeouts. Its twenty measured occurrences started successfully in the following minute. Both cohorts remain in the raw record. [Pair 4 baseline raw record](assets/VPERF-001/pair-4-1.1.ndjson)

## Preflight

The initial baseline preflight showed Ready pods but slow teardown because the BusyBox service lacked a SIGTERM handler. The corrected workload terminates gracefully. The next baseline preflight also exposed a Python HTTP connection-lifecycle error. The fixed HTTPS sampler succeeded on both releases. [Initial timing rows](assets/VPERF-001/preflight/preflight-1.1.ndjson) · [Interrupted preflight traceback](assets/VPERF-001/preflight/preflight-1.1.stderr) · [Baseline preflight](assets/VPERF-001/preflight/driver-1.1.ndjson) · [Candidate preflight](assets/VPERF-001/preflight/driver-1.2.ndjson)

Both releases returned NXDOMAIN for initial DNS probes from a controller-hosted query pod, first through Docker's stub and then through the controller's authoritative gateway. In the baseline diagnostic, the m1 and m2 resolvers still returned NXDOMAIN with all three Ready endpoints present in their local views, while the m3 worker's gateway returned all three addresses. Both releases passed the worker preflight with the source pod on m3 and the resolver confirmed against `nca0` and Docker's configured DNS address. The measured DNS series uses that worker path. [Baseline controller gateway](assets/VPERF-001/preflight/gateway-1.1.ndjson) · [Candidate controller gateway](assets/VPERF-001/preflight/gateway-1.2.ndjson) · [Diagnostic attempt](assets/VPERF-001/preflight/dns-diagnostic.ndjson) · [Local endpoint rows and standard resolver replies](assets/VPERF-001/preflight/controller-dns-diagnostic.txt) · [Baseline worker](assets/VPERF-001/preflight/worker-1.1.ndjson) · [Candidate worker](assets/VPERF-001/preflight/worker-1.2.ndjson)

## Reproduce

Run from the repository root in WSL with Docker, CPython, and an unused `nca-v3batch` fixture on `172.31.237.0/24`. The [fixture helper](../../helpers/performance/VPERF-001/fixture.sh) expects `nca-live-machine:1`, `registry:2.8.3`, `caddy:2.10.2`, `coredns/coredns:1.13.1`, `busybox:stable`, `nginx:stable-alpine`, `nginx:mainline-alpine`, and `python:3.11-slim-bookworm` already in the local Docker store. Build both versions from the inputs in the provenance record with the offline cached Rust dependencies.

```bash
suite=docs/testing/1.2.0/daemon/helpers/performance/VPERF-001
build=$(mktemp -d)
mkdir "$build/legacy"
git -c safe.directory="$PWD" archive 9b8f5b2 | tar -xf - -C "$build/legacy"
export CARGO_TARGET_DIR="$HOME/.cache/nca120-cargo"
(cd "$build/legacy/daemon" && cargo build --offline --locked --release --jobs 3 --bin nca)
install -m 700 "$CARGO_TARGET_DIR/release/nca" "$build/nca-1.1"
(cd daemon && cargo build --offline --locked --release --jobs 2)
install -m 700 "$CARGO_TARGET_DIR/release/nca" "$build/nca-1.2"
bash "$suite/fixture.sh" prepare
bash "$suite/fixture.sh" mirror
result=0
bash "$suite/run.sh" "$build" "$build/measured" || result=$?
bash "$suite/fixture.sh" clean
printf 'Benchmark exit %s\n' "$result"
```

The [paired runner](../../helpers/performance/VPERF-001/run.sh) alternates which release goes first in each pair. A nonzero runner exit preserves all output. The [comparator](../../helpers/performance/VPERF-001/compare.py) can regenerate the comparison from the ten NDJSON files with `python3 "$suite/compare.py" "$build/measured"`.
