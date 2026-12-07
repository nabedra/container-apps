# System code and performance review

**Review verdict — NOT ACCEPTED.** The daemon and Python SDK audit covers 446 of 446 rubric records. A reviewed record can still have outstanding acceptance criteria.

| Scope | Reviewed | PASS | FAIL | UNVERIFIED |
| --- | ---: | ---: | ---: | ---: |
| Daemon and CLI | 384 | 13 | 18 | 353 |
| Python SDK | 62 | 10 | 2 | 50 |
| **System total** | **446** | **23** | **20** | **403** |
| Daemon performance subset | 24 | 2 | 8 | 14 |

This snapshot comes from the evidence audit. The generated indexes own the current per-record roll-up. [Daemon status](daemon/STATUS.md) · [SDK status](sdk/python/STATUS.md) · [All 24 performance records](daemon/PERFORMANCE-REVIEW.md)

## Review history and release decisions

- Merged PR #1 closed its scoped contract repairs and passed the canonical hosted T5 on `4c7b0fb`. Local fixed-seed runs on four logical CPUs measured 332 ms and 942 ms admin p99. The hosted job verified the strict subsecond assertion and autoscaler phase. The hosted successful log suppresses exact T5 latency values. [PR #1](https://github.com/nabedra/container-apps/pull/1) · [Benchmark history](../benchmarks.md) · [Hosted T5 and install smoke](https://github.com/nabedra/container-apps/actions/runs/47713408064)
- The wider `SCA-007` rubric remains failed. Its three seeded runs measured 4.874, 5.349 and 1.459 s p99 against a 1 s ceiling. A controlled view-routing test improved one seed from 3.420 to 3.156 s, with 500 answers in each arm. The review retained the failure because no measured request-level critical path supported another product change. [SCA-007 evidence](daemon/evidence/scalability/SCA-007.md) · [Repair rounds](daemon/evidence/scalability/REPAIR_ROUNDS.md)
- Merged PR #3 records the bounded design review, model evidence and unresolved design obligations. Draft PR #4 adds code and performance evidence, fixes backed by directed tests and controls, and the remaining acceptance gaps. [PR #3](https://github.com/nabedra/container-apps/pull/3) · [PR #4](https://github.com/nabedra/container-apps/pull/4)
- The Python SDK has deployed error-equivalence, TLS/failover and registry authorization evidence, installed-wheel and sdist coverage, and a damaged-profile negative control. Strict installed mypy still reports one overload error in `ConnectionCollection.delete` after the three typing rounds. `PYCOR-012` tracks full source reference and scoped-cell behavior, including the hosted verification state of the latest server-side change. [SDK review](sdk/python/CODE-PERFORMANCE.md) · [Typing evidence](sdk/python/evidence/compatibility/PYCMP-007.md) · [Surface conformance](sdk/python/evidence/correctness/PYCOR-012.md)

## Formal evidence for PR #4

| Scope | Hosted result and release boundary |
| --- | --- |
| Admin cursor provenance and paging | The original five suites supplied passing baselines and matched mutations. A focused rerun at `6ac14c3` passed the corrected stale-voter witness and its blocked control. Older listeners retain their existing cursor format. [Baseline suites](https://github.com/nabedra/container-apps/actions/runs/47722757004) · [Corrected witness](https://github.com/nabedra/container-apps/actions/runs/47726298889/job/146325348429) · [Cursor evidence](daemon/evidence/edge_cases/EDGE-008.md) |
| Committed lifecycle events | The app, worker receipt and cell formal suites passed. The final focused pod-volume runtime run and all three matched controls passed on `41eff51`. Job-mounted volume receipts remain a code gap. The complete event multisets and real three-machine volume and ingress witness remain unverified. [Hosted formal suites](https://github.com/nabedra/container-apps/actions/runs/47730319608) · [Hosted volume runtime](https://github.com/nabedra/container-apps/actions/runs/47749403952) · [COR-103](daemon/evidence/correctness/COR-103.md) · [COR-104](daemon/evidence/correctness/COR-104.md) · [COR-105](daemon/evidence/correctness/COR-105.md) |
| Compact membership join and rollback | The bounded `SwimJoin` proof passed at `4fc53dc`. The implementation is unshipped after six seeded misses and a convergence regression. The restored released UDP path passed its focused rollback verification at `446229cc`. [Formal proof](https://github.com/nabedra/container-apps/actions/runs/47732878730/job/146346127457) · [Rollback verification](https://github.com/nabedra/container-apps/actions/runs/47745163047) · [SCA-004](daemon/evidence/scalability/SCA-004.md) |
| Scoped role binding and effects | Binding passed 39 checks at `5066f88`. The identical effects model and configuration passed 22 checks at `4ddf5fd`. Scoped protocol activation assumes a supported cohort rollout. The complete route and five-second load criteria remain open. [Binding artifact](https://github.com/nabedra/container-apps/actions/runs/47747173928/artifacts/16028677391) · [Effects artifact](https://github.com/nabedra/container-apps/actions/runs/47744801441/artifacts/16026629769) · [SEC-030](daemon/evidence/security/SEC-030.md) · [SEC-034](daemon/evidence/security/SEC-034.md) |

## Qualifying performance results

| Record | Result | Measured acceptance boundary |
| --- | --- | --- |
| [PERF-001](daemon/evidence/performance/PERF-001.md) | PASS | The 27.15 MiB nca binary met the 32 MiB absolute cap and the k3s and Nomad size ratios. The 149.8 MB ready footprint was 0.135× k3s. |
| [PERF-022](daemon/evidence/performance/PERF-022.md) | PASS | Verified 300 consecutive deliveries at 2/s with immediate p50/p99 of 21.290/24.373 ms. The two-second delayed-receiver control also crossed its required latency floor. |
| [PERF-004](daemon/evidence/performance/PERF-004.md) | FAIL | Both nca joins met their absolute limits. First and second join median ratios were 0.79204× and 0.70386× k3s against ≤0.5×. |
| [PERF-007](daemon/evidence/performance/PERF-007.md) | FAIL | The exact seven-kill nca replay observed a 3.301791 s median against ≤3 s. Median kill-to-successor-term was 3.234 s and term-to-new-success was 11.316 ms. The subsequent paired Nomad ratio 1.120917× met ≤1.5×. |
| [PERF-008](daemon/evidence/performance/PERF-008.md) | FAIL | Paired leader write p99 was 26.692 ms against ≤25 ms and 1.56313× k3s against ≤1.0×. |
| [PERF-012](daemon/evidence/performance/PERF-012.md) | FAIL | The serial control measured 6.680 s median and 20.349 s max. Four-way cached starts passed directed safety controls and measured 4.483 s median against 4.409 s k3s, but reached 32.586 s against ≤30 s max. The candidate does not qualify as a performance repair. |
| [PERF-014](daemon/evidence/performance/PERF-014.md) | FAIL | Six-replica rollout median was 24.699 s nca versus 7.960 s k3s, or 3.102998× against ≤1.5×. The nca absolute rollout times passed. |
| [PERF-019](daemon/evidence/performance/PERF-019.md) | FAIL | The last old response medians were 6.016 s nca and 2.743 s Traefik. The resulting 2.193119× exceeded 1.5×. The first-new ratio and both nca absolute gates passed. The seven measured runs recorded 20 failed responses for nca and 177 for Traefik. |
| [PERF-020](daemon/evidence/performance/PERF-020.md) | FAIL | In the zero-pull matched run, nca p50 was 1.604873 s against ≤1.5 s. P99 was 1.856330 s nca versus 0.728263 s Nomad, or 2.548983× against ≤1.5×. |
| [PERF-023](daemon/evidence/performance/PERF-023.md) | FAIL | Host cgroup samples confirmed approximately 20.8 mCPU low and 199 mCPU high on a 200 mCPU request. First-added Ready median was 25.048691 s against ≤25 s. The max passed at 25.741584 s. The k3s stimulus command failed before comparator timing. |

## Outstanding performance evidence

| Records | Observed outcome and missing witness |
| --- | --- |
| [PERF-002](daemon/evidence/performance/PERF-002.md), [PERF-005](daemon/evidence/performance/PERF-005.md), [PERF-006](daemon/evidence/performance/PERF-006.md), [PERF-010](daemon/evidence/performance/PERF-010.md), [PERF-015](daemon/evidence/performance/PERF-015.md), [PERF-024](daemon/evidence/performance/PERF-024.md) | Stock nca fills two standby positions before an ordinary node remains plain. Four- and five-node diagnostics preserve the requested node count. Six- and seven-node diagnostics exercise real plain members. PERF-005 missed three of seven standby and five of seven plain suspicion events even though all corresponding loss events arrived. PERF-006 lacks a valid fast-period counter witness. PERF-010 also requires the native laptop host, which was paused. PERF-015 met the replacement bounds in both diagnostic shapes. PERF-024 preserved the source revision and rows and added two enrollment credentials and one event. The capped k3s comparator stopped at Event admission before snapshot timing. |
| [PERF-003](daemon/evidence/performance/PERF-003.md) | Nca met both absolute limits. The k3s window counted two ingress helper containers, and the Nomad run lost stable leadership. Exact competitor ratios require the specified process set and measurement window. |
| [PERF-009](daemon/evidence/performance/PERF-009.md) | The final warm-up completed 50 writes and converged in 27.272 s. The next cohort never reached 100 Ready. K3s image preload stopped at an HTTP 429 before its timed stream. |
| [PERF-011](daemon/evidence/performance/PERF-011.md) | The 210-sample nca and k3s comparison met its latency ratio. Only the nca arm retained a no-pull event count. |
| [PERF-013](daemon/evidence/performance/PERF-013.md) | Nca completed 2,500 constrained placements for all five seeds, with a conservative median 1,947.5 placements/s in the last run. KWOK started, then simulated-Node creation exited before the binding timer. |
| [PERF-016](daemon/evidence/performance/PERF-016.md), [PERF-017](daemon/evidence/performance/PERF-017.md) | The measured controls had higher endpoint CPU and memory ceilings than the nca workloads. The parity-correct fixtures add cgroup, throttling and wire observations. Both campaigns reached their run limits before an equal-quota measurement. |
| [PERF-018](daemon/evidence/performance/PERF-018.md) | The final attempt reached the correct two backends, then the pinned load tool rejected the output flag. The corrected flag is in source. No throughput or p99 samples qualified within the cap. |
| [PERF-021](daemon/evidence/performance/PERF-021.md) | K3s completed all 200 scheduled cached occurrences. The nca series also completed 200 occurrences and recorded image pulls, leaving the cached paired gate open. |

The native laptop timing and a stock five-node deployment with two plain members require their stated operating conditions. Comparator setup problems such as image rate limiting, KWOK node admission, and failed runtime commands are runnable evidence gaps. Each run records its hardware topology. The hosted machine containers share runner CPUs, and their configured four-CPU limits do not provide four dedicated physical cores per machine. Provider-independent runtime behavior remains a separate daemon guarantee. Source inspection found no cloud bootstrap requirement, while the ten-minute deny-and-log run with the metadata sink control is still outstanding. [Provider record](daemon/evidence/correctness/COR-006.md)
