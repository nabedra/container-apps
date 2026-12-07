# System code and performance review

**Review verdict — NOT ACCEPTED.** The daemon and Python SDK audit covers 446 of 446 rubric records. The laptop execution ledger records the new test activity and its evidence alongside the canonical verdicts. [Execution ledger](EXECUTION-LEDGER.csv) · [Daemon status](daemon/STATUS.md) · [SDK status](sdk/python/STATUS.md) · [Combined publication verification](PUBLICATION-VALIDATION.md)

## Strict and provisional performance

The strict daemon performance review records **9 PASS, 4 FAIL and 11 UNVERIFIED**. Provisional latency profile v1 yields **11 PASS, 1 FAIL and 12 UNVERIFIED**, including the one-time 5% tolerance. The fresh laptop ingress test passed both profiles. The full scale pair on the frozen `166c5622` laptop runtime failed both profiles. The canonical scale pass comes from the qualifying hosted replay at the later `0a60544` source. Exact SCA-007 and the latest laptop canonical T5 still miss the effective provisional 2.1 s p99 boundary. [Provisional performance report](daemon/PERFORMANCE-PROVISIONAL-V1.md) · [Versioned thresholds](daemon/rubrics/performance-provisional-v1.json) · [Paired scale evidence](daemon/evidence/performance/PERF-012.md)

## Laptop execution ledger

- `planned_order` follows the daemon rubric files alphabetically, then the Python SDK rubric files alphabetically, with numeric order inside each file. `first_local_attempt_utc` includes retained local runs and `first_fresh_attempt_utc` covers this review session. Both use the earliest recorded stage start. Cases can be timed in a common fixture and their starts can overlap.
- `planned_full_cap_s` is the proposed time allowance for the full rubric record. It includes the specified fixture, witness or seeded matrix, controls, observation windows and evidence collection. `cap_basis` records the rubric's deadline where provided and itemizes the estimate otherwise. A deadline specified per seed applies to individual seed runs. The combined allowance also accounts for the required control.
- `local_attempts` is a JSON list sorted by recorded start time, with undated stages listed last. `elapsed_s` measures a specific stage when an elapsed time was retained. `enforced_cap_s` records its watchdog. `planned_attempt_cap_s` records a narrower monitored stage allowance. `enclosing_suite_cap_s` describes the driver or suite containing that stage. A process stopped by its watchdog gives a censored elapsed observation. Blank timing values indicate an unavailable measurement or watchdog.
- `local_status` records a qualifying local result when one exists and a documented partial or blocked stage otherwise. Candidate stages take precedence after a repair and each baseline result remains in `local_attempts`. A full pass requires the complete rubric. An eligible failed assertion can establish a rubric failure. `partial_observed` identifies narrower runs whose linked traces were preserved without a row-level stage outcome. `not_started` records no fresh local stage.
- `fresh_coverage` distinguishes a fresh product assertion from setup blockers and stage traces without a confirmed assertion. `fresh_attempt_count` excludes runs marked `retained_prior_local`. A failed assertion counts as reached. Earlier verdicts and retained traces do not count as fresh execution.
- `previous_review_revision` identifies the kickoff snapshot `e78e7e9`. `previous_verdict` comes from the evidence at that exact revision. `current_verdict` comes from the linked per-record evidence in this worktree. Each local attempt links to its own evidence and identifies the observed scope. Source hashes in the logs identify interim code and configuration, including separately staged fixes.

The clean daemon runtime `c80848af` used source at `773aa1b6068120b966e78ffa87f97745f909cc19`. The first dispatch runtime `b07d0184` added six runtime files on that same base. The integration tests and installed SDK artifacts have separate manifests. The isolated paired laptop performance driver used the later reviewed `166c5622` runtime. [Runtime input manifest](daemon/evidence/shared/laptop-review-results/runtime-inputs.json) · [Integrated source manifest](daemon/evidence/shared/laptop-review-candidate/freeze.json)

Latency percentiles in the performance evidence describe the sampled population for that workload. Seven-trial comparisons report observed minimum, median and maximum. Whole-test completion times, timeouts and planning allowances are separate measurements.

Run a prepared whole-record driver from WSL with the ledger budget as its watchdog. The driver should perform the complete scope and write its evidence before exiting. [Budget launcher](../../scripts/testing/run_with_ledger_budget.py)

```bash
python3 scripts/testing/run_with_ledger_budget.py PERF-018 -- bash /absolute/path/to/record-driver.sh
```

The launcher reserves up to 15 seconds of the cap for TERM, then kills the driver's process group at the hard deadline. Its JSON line records elapsed wall time, enclosing watchdog, actual exit and timeout classification. It allows up to 0.25 seconds after killing the group to reap the driver. `--cap-s` before the record ID sets a documented narrower attempt budget. Detached Docker fixtures and separately spawned services can outlive the driver process group. Include their normal teardown in the driver and record any watchdog-triggered external cleanup separately. The launcher checks on December 7 returned `exited` for a 0.008 s driver and `timed_out` with exit 124 after 0.751 s for a TERM-ignoring parent and its child under a 0.75 s watchdog. These are launcher measurements.

## Review totals

| Scope | Reviewed | PASS | FAIL | UNVERIFIED |
| --- | ---: | ---: | ---: | ---: |
| Daemon and CLI, strict | 384 | 29 | 36 | 319 |
| Python SDK, strict | 62 | 34 | 3 | 25 |
| **System total, strict** | **446** | 63 | 39 | 344 |
| **System total, provisional performance overlay** | **446** | 65 | 36 | 345 |
| Strict change since kickoff | 446 | +39 | +21 | -60 |
| Provisional change since kickoff | 446 | +41 | +18 | -59 |

### Triage of strict UNVERIFIED records

The per-record triage catalog splits the 344 strict UNVERIFIED results into **307 PARTIAL_PASS, 37 BLOCKED, and 0 PENDING**. No strict-unverified record lacks an attempt in this review's ledger. These labels describe evidence progress; they do not promote partial assertions to canonical PASS or erase the original `current_verdict=UNVERIFIED`, which remains auditable in the execution ledger. See [the triage catalog](UNVERIFIED-TRIAGE.csv), the [daemon status](daemon/STATUS.md), and the [SDK status](sdk/python/STATUS.md).

The provisional system total replaces the strict verdicts for the 24 daemon performance records with their profile counterparts. Canonical totals combine evidence across the revisions named in the linked record. [Daemon status](daemon/STATUS.md) · [SDK status](sdk/python/STATUS.md)

The follow-up reached a product assertion for **177** of its **194** target records. **6** stopped at setup or tooling and **0** were not started. The linked report separates measured baselines and capture failures. [Follow-up result and source attribution](LAPTOP-FOLLOWUP-RESULTS.md)

## First laptop pass

Fresh laptop execution reached a product assertion for **227** distinct records. Setup blocked **8** before a product assertion. **1** have a recorded stage with the product assertion unconfirmed. **210** records have no fresh attempt, including **3** with retained prior local traces. Of the fresh records, **27** have a complete local pass and **18** have a qualifying local failure. The linked ledger states the exact scope of partial observations and the separate canonical verdict for each record.

| First two rubrics in planned order | IDs | Fresh attempts by ID | Product assertions by ID | Full local pass | Qualifying local failure | Canonical PASS / FAIL / UNVERIFIED |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Concurrency | 21 | 21 | 20 | 2 | 3 | 2 / 3 / 16 |
| Coordination | 19 | 15 | 15 | 0 | 0 | 0 / 0 / 19 |

Later rubrics used parallel fixtures and in-process tests where the recorded preconditions permitted overlap. The isolated performance pairs ran sequentially. The logged attempt count includes separate phases, versions and controls. A repeat within the same fixture objective is identified by its retry family where recorded. Each indexed laptop retry family stayed within three attempts.

### Kickoff at `e78e7e9`

| Scope | Reviewed | PASS | FAIL | UNVERIFIED |
| --- | ---: | ---: | ---: | ---: |
| Daemon and CLI | 384 | 14 | 17 | 353 |
| Python SDK | 62 | 10 | 1 | 51 |
| **System total** | **446** | **24** | **18** | **404** |
| Daemon performance subset | 24 | 2 | 8 | 14 |

The kickoff table preserves the verdicts at `e78e7e9`. The following hosted results explain those verdicts and any earlier release decision retained alongside a local result. [All 24 performance records](daemon/PERFORMANCE-REVIEW.md)

## Review history and release decisions

- Merged PR #1 closed its scoped contract repairs and passed the canonical hosted T5 on `4c7b0fb`. Local fixed-seed runs on four logical CPUs measured 332 ms and 942 ms admin p99. The hosted job verified the strict subsecond assertion and autoscaler phase. The hosted successful log suppresses exact T5 latency values. [PR #1](https://github.com/nabedra/container-apps/pull/1) · [Benchmark history](../benchmarks.md) · [Hosted T5 and install smoke](https://github.com/nabedra/container-apps/actions/runs/47713408064)
- The two standard hosted T5 runs for PR #4 measured admin p99 of 3.633738482 s and 3.662088473 s against the same strict subsecond gate. [Earlier hosted run](https://github.com/nabedra/container-apps/actions/runs/47745252776) · [Final hosted run](https://github.com/nabedra/container-apps/actions/runs/47750820739/job/146403001788)
- The wider `SCA-007` rubric remains failed. Its three seeded runs measured 4.874, 5.349 and 1.459 s p99 against a 1 s ceiling. A controlled view-routing test improved one seed from 3.420 to 3.156 s, with 500 answers in each arm. The review retained the failure because no measured request-level critical path supported another product change. [SCA-007 evidence](daemon/evidence/scalability/SCA-007.md) · [Repair rounds](daemon/evidence/scalability/REPAIR_ROUNDS.md)
- Merged PR #3 records the bounded design review, model evidence and unresolved design obligations. Draft PR #4 adds code and performance evidence, fixes backed by directed tests and controls, and the remaining acceptance gaps. [PR #3](https://github.com/nabedra/container-apps/pull/3) · [PR #4](https://github.com/nabedra/container-apps/pull/4)
- The Python SDK has deployed error-equivalence, TLS/failover and registry authorization evidence, installed-wheel and sdist coverage, and a damaged-profile negative control. The repaired installed wheel passed both strict typing tools and their marker control. Native Windows installations succeeded while the live HTTPS step stalled when local Web Shield substituted a leaf outside the fixture CA. The earlier scoped-cell authorization run passed through a plain member. The installed read fixture brought all four named-cell instances to Ready and its no-cell control remained Scheduled with no Docker container after 90 seconds. [SDK review](sdk/python/CODE-PERFORMANCE.md) · [Typing evidence](sdk/python/evidence/compatibility/PYCMP-007.md) · [Surface conformance](sdk/python/evidence/correctness/PYCOR-012.md)

## Final hosted replays

- The standard suite at `ab4fb70` passed native install smoke and both cluster webhook acceptance tests. `cargo test --locked` failed the T5 p99 gate, the earlier 12-route replay’s digest comparison at seed 4, and a SEC-031 seed 10 assertion that observed a 403 denial and expected 401. The unlabeled loop covered expired, revoked and wrapped-admin inputs, leaving the failing case unidentified in that run. The separate pinned formatter passed at `1f67691` after correcting the whitespace failure. [Standard suite](https://github.com/nabedra/container-apps/actions/runs/47750820739) · [Cargo and webhook log](https://github.com/nabedra/container-apps/actions/runs/47750820739/job/146403001788) · [Pinned formatter](https://github.com/nabedra/container-apps/actions/runs/47751214005)
- The broad core replay at `e345f35` passed both native install variants and the conditional-delete, error, enrollment and job-clock checks before broad integration was cancelled. The final focused replay at `068e9fb` replaced the digest comparison across separate SQLite reads with coherent authoritative snapshots. All 30 fresh three-voter seeds passed all 12 keyed-write routes. Job and cron kept their original identities through failover with two starts total, and the fabricated-ID control failed at the expected identity assertion. The enrollment checks also closed EDGE-025 for zero-use and expired tokens. [Broad replay](https://github.com/nabedra/container-apps/actions/runs/47747364191) · [Final focused replay and control](https://github.com/nabedra/container-apps/actions/runs/47755301667) · [EDGE-025](daemon/evidence/edge_cases/EDGE-025.md)
- The targeted SEC-031 fixture at `41823cf` passed all 20 seeds. The daemon that handled revocation returned 401 on the next request. Both remote voters observed revocation within 3 ms after the response and 5 ms after the request. Stamped expired and wrapped-admin credentials returned 401. A valid join credential received 403 on ordinary routes, retained its single use and could still enroll. SEC-031 remains unverified because the required independent altered-daemon control is missing. The broad standard suite was not rerun. [Focused authorization replay](https://github.com/nabedra/container-apps/actions/runs/47758997445/job/146428833469) · [SEC-031 evidence](daemon/evidence/security/SEC-031.md)

## Formal evidence for PR #4

| Scope | Hosted result and release boundary |
| --- | --- |
| Admin cursor provenance and paging | The original five suites supplied passing baselines and matched mutations. A focused rerun at `6ac14c3` passed the corrected stale-voter witness and its blocked control. Older listeners retain their existing cursor format. [Baseline suites](https://github.com/nabedra/container-apps/actions/runs/47722757004) · [Corrected witness](https://github.com/nabedra/container-apps/actions/runs/47726298889/job/146325348429) · [Cursor evidence](daemon/evidence/edge_cases/EDGE-008.md) |
| Committed lifecycle events | The app, worker receipt and cell formal suites passed. The three-voter fake-runtime pod-volume run on `41eff51` verified attachment after creation and exact late detach after confirmed removal. The three matched controls detected an omitted attach, a detach incorrectly inferred from worker loss and a close discarded after allocation retirement. Job-mounted volume receipts remain a code gap. The complete event multisets and real three-machine volume and ingress witness remain unverified. [Hosted formal suites](https://github.com/nabedra/container-apps/actions/runs/47730319608) · [Hosted volume runtime](https://github.com/nabedra/container-apps/actions/runs/47749403952) · [COR-103](daemon/evidence/correctness/COR-103.md) · [COR-104](daemon/evidence/correctness/COR-104.md) · [COR-105](daemon/evidence/correctness/COR-105.md) |
| Compact membership join and rollback | The bounded `SwimJoin` proof passed at `4fc53dc`. The implementation is unshipped after six seeded misses and a convergence regression. The restored released UDP path passed its focused rollback verification at `446229cc`. [Formal proof](https://github.com/nabedra/container-apps/actions/runs/47732878730/job/146346127457) · [Rollback verification](https://github.com/nabedra/container-apps/actions/runs/47745163047) · [SCA-004](daemon/evidence/scalability/SCA-004.md) |
| Scoped role binding and effects | Binding passed 39 checks at `5066f88`. The identical effects model and configuration passed 22 checks at `4ddf5fd`. The hosted authorization matrix classified 221 HTTP cases per role in each of 20 seeds. The required daemon variant that grants exec through `pods.read` did not run against that matrix, so SEC-034 remains unverified. Scoped protocol activation assumes a supported cohort rollout. The five-second load criterion remains open. [Binding artifact](https://github.com/nabedra/container-apps/actions/runs/47747173928/artifacts/16028677391) · [Effects artifact](https://github.com/nabedra/container-apps/actions/runs/47744801441/artifacts/16026629769) · [Hosted matrix](https://github.com/nabedra/container-apps/actions/runs/47749273946) · [SEC-030](daemon/evidence/security/SEC-030.md) · [SEC-034](daemon/evidence/security/SEC-034.md) |

## Qualifying performance results

| Record | Result | Measured acceptance boundary |
| --- | --- | --- |
| [PERF-001](daemon/evidence/performance/PERF-001.md) | PASS | The 27.15 MiB nca binary met the 32 MiB absolute cap and the k3s and Nomad size ratios. The 149.8 MB ready footprint was 0.135× k3s. |
| [PERF-022](daemon/evidence/performance/PERF-022.md) | PASS | Verified 300 consecutive deliveries at 2/s with immediate p50/p99 of 21.290/24.373 ms. The two-second delayed-receiver control also crossed its required latency floor. |
| [PERF-004](daemon/evidence/performance/PERF-004.md) | PASS | The latest paired seven-trial cohort passed the strict init and join cutoffs. The earlier cohort failed its two paired join ratios at 0.79204× and 0.70386× k3s against ≤0.5×. The local A/B isolates the commit-driven dispatch change. |
| [PERF-018](daemon/evidence/performance/PERF-018.md) | PASS | The December 7 isolated benchmark measured 9,520.66 rps and 1.6531 ms median fixed-rate request p99, with matched ratios of 1.00181× throughput and 1.00362× p99 against standalone Caddy. |
| [PERF-007](daemon/evidence/performance/PERF-007.md) | FAIL | The exact seven-kill nca replay observed a 3.301791 s median against ≤3 s. Median kill-to-successor-term was 3.234 s and term-to-new-success was 11.316 ms. The subsequent paired Nomad ratio 1.120917× met ≤1.5×. |
| [PERF-008](daemon/evidence/performance/PERF-008.md) | FAIL | Paired leader write p99 was 26.692 ms against ≤25 ms and 1.56313× k3s against ≤1.0×. |
| [PERF-012](daemon/evidence/performance/PERF-012.md) | PASS | The exact hosted `0a60544` replay passed at 6.626541 s median, 7.567057 s maximum, and 0.831200× k3s. The fresh laptop pair on the earlier reviewed runtime measured 11.028812 s median and 39.769260 s maximum. That maximum failed both profiles. |
| [PERF-014](daemon/evidence/performance/PERF-014.md) | FAIL | Six-replica rollout median was 24.699 s nca versus 7.960 s k3s, or 3.102998× against ≤1.5×. The nca absolute rollout times passed. |
| [PERF-019](daemon/evidence/performance/PERF-019.md) | FAIL | The last old response medians were 6.016 s nca and 2.743 s Traefik. The resulting 2.193119× exceeded 1.5×. The first-new ratio and both nca absolute gates passed. The seven measured runs recorded 20 failed responses for nca and 177 for Traefik. |
| [PERF-020](daemon/evidence/performance/PERF-020.md) | FAIL | In the zero-pull matched run, nca p50 was 1.604873 s against ≤1.5 s. P99 was 1.856330 s nca versus 0.728263 s Nomad, or 2.548983× against ≤1.5×. |
| [PERF-023](daemon/evidence/performance/PERF-023.md) | FAIL | Host cgroup samples confirmed approximately 20.8 mCPU low and 199 mCPU high on a 200 mCPU request. First-added Ready median was 25.048691 s against ≤25 s. The max passed at 25.741584 s. The k3s stimulus command failed before comparator timing. |

## Outstanding performance evidence

| Records | Observed outcome and missing witness |
| --- | --- |
| [PERF-002](daemon/evidence/performance/PERF-002.md), [PERF-005](daemon/evidence/performance/PERF-005.md), [PERF-006](daemon/evidence/performance/PERF-006.md), [PERF-010](daemon/evidence/performance/PERF-010.md), [PERF-015](daemon/evidence/performance/PERF-015.md), [PERF-024](daemon/evidence/performance/PERF-024.md) | Stock enrollment fills standby positions before an ordinary node remains plain. PERF-002 met absolute bounds in both tested shapes. PERF-005 missed required suspicion events. PERF-006 lacks the fast-period control. The PERF-010 laptop confirmed an enrolled and reachable cordoned plain member alongside three voters. Native Windows TLS certificate substitution blocked the client before any timed calls. PERF-015 met bounds in both diagnostic shapes. The PERF-024 k3s comparator stopped at event admission before timing. |
| [PERF-003](daemon/evidence/performance/PERF-003.md) | Nca met both absolute limits. The k3s window counted two ingress helper containers, and the Nomad run lost stable leadership. Exact competitor ratios require the specified process set and measurement window. |
| [PERF-009](daemon/evidence/performance/PERF-009.md) | The final warm-up completed 50 writes and converged in 27.272 s. The next cohort never reached 100 Ready. K3s image preload stopped at an HTTP 429 before its timed stream. |
| [PERF-011](daemon/evidence/performance/PERF-011.md) | The 210-sample nca and k3s comparison met its latency ratio. Only the nca arm retained a no-pull event count. |
| [PERF-013](daemon/evidence/performance/PERF-013.md) | Nca completed 2,500 constrained placements for all five seeds, with a conservative median 1,947.5 placements/s in the last run. KWOK started, then simulated-Node creation exited before the binding timer. |
| [PERF-016](daemon/evidence/performance/PERF-016.md), [PERF-017](daemon/evidence/performance/PERF-017.md) | The measured controls had higher endpoint CPU and memory ceilings than the nca workloads. The parity-correct fixtures add cgroup, throttling and wire observations. Both campaigns reached their run limits before an equal-quota measurement. |
| [PERF-021](daemon/evidence/performance/PERF-021.md) | K3s completed all 200 scheduled cached occurrences. The nca series also completed 200 occurrences and recorded image pulls, leaving the cached paired gate open. |

Comparator setup problems include image rate limiting, KWOK node admission and failed runtime commands. Each run records its hardware topology. The hosted machines' four-CPU limits share the runner's logical CPUs. Provider-independent runtime behavior remains a separate daemon guarantee. Source inspection found no cloud bootstrap requirement, while the ten-minute deny-and-log run with the metadata sink control is still outstanding. [Provider record](daemon/evidence/correctness/COR-006.md)
