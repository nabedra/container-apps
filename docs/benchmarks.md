# Benchmarks

The 1.0.0 plan declared the criteria for these four benchmarks before measurement. PR1
follow-up runs use the same T5 thresholds. [Original plan](../plans/1.0.0.md#unattended-run-of-2026-12-06)

| ID | Measures | Source | Criterion |
|---|---|---|---|
| P1 | Control plane under load and churn | T5 | T5's pass criteria |
| P2 | Scheduler: time to place 5,000 instances on 200 machines | Printed by T5 | Under 60 s |
| P3 | SWIM at 2,000 members: periods to detect a crash everywhere, and messages per member per period | Printed by T2 | T2's bounds |
| P4 | Admin API on the live cluster: p50 and p99 of 200 `GET /v1/status` and of 200 small `PUT /v1/blueprint`, one after another; daemon resident memory when idle; binary size | A step of the live check | p99 under 1 s; the rest recorded |

T5's pass criteria (P1): no invariant violation at any sampled commit; observed state equals
desired state within 60 s of the last mutation; admin API p99 under 1 s, not counting requests
answered `unavailable` during an election; the autoscaler stays inside
`min_replicas..max_replicas` and changes replicas no more often than once per cooldown.

T2's bounds (P3): a crash is detected everywhere within a bounded number of periods, 20 % loss
causes no false removal, and messages per member per period stay under a fixed bound that does
not depend on size.

## P1 historical baseline

T5 failed in the original 1.0.0 runs. The numbers below are from three local attempts (commits
`5f6fb0c` plus the scheduler fix, `443d7a8`, `4d98002`), each pinned to four cores with
`taskset -c 0-3` to match the CI machine, with the test profile optimised (`[profile.test]
opt-level = 2`). They are not CI numbers. At gate run 2 (commit `3f2573f`, CI run 47639763322,
unoptimised) T5 did not get past its first wait and measured nothing.

```text
bench: P1 churn_seconds=52.5 mutations=500
bench: P1 api_p99_ms=1720 requests=499 settled_after_last_mutation_seconds=1.9 samples=8
bench: P1 churn_seconds=56.2 mutations=500
bench: P1 api_p99_ms=3905 requests=496 settled_after_last_mutation_seconds=2.2 samples=11
bench: P1 churn_seconds=54.6 mutations=500
bench: P1 api_p99_ms=1859 requests=494 settled_after_last_mutation_seconds=2.0 samples=11
```

| Criterion | Result (three runs) | Verdict |
|---|---|---|
| No invariant violation at any sampled commit | None in 8, 11 and 11 samples during churn | Pass |
| Observed equals desired within 60 s of the last mutation | 1.9 s, 2.2 s, 2.0 s | Pass |
| Admin API p99 under 1 s (excluding `unavailable` during an election) | 1.72 s, 3.91 s, 1.86 s | Fail |
| Autoscaler inside `min_replicas..max_replicas`, at most one change per cooldown | Never reached: the test stops at the p99 assertion | Not measured |

## P2

From the same three local runs.

```text
bench: P2 place_5000_instances_on_200_machines_seconds=7.87
bench: P2 place_5000_instances_on_200_machines_seconds=7.82
bench: P2 place_5000_instances_on_200_machines_seconds=7.50
```

| Measure | Result | Criterion | Verdict |
|---|---|---|---|
| Time to place 5,000 instances on 200 machines | 7.87 s, 7.82 s, 7.50 s | Under 60 s | Pass |

At gate run 2 the same wait timed out after 120 s.

### PR1 T5 measurements

The local candidate was built from `89372e036de6fd46e8377b27a81b51040556ed8b` with Rust 1.94.1
under WSL2 on an AMD Ryzen 9 8945HS. T5 ran on logical CPUs 0–3, the two SMT siblings of each
of two physical cores. The optimised test ran 203 daemons in one process with fake workload
runtimes. Three nodes voted in Raft and up to two other nodes served as warm standbys. It
placed 5,003 instances, then ran eight clients with
500 seeded scale, cordon, uncordon and label requests. The harness killed the leader and
restarted twenty members. The test binary used the existing assertions, fault schedule and
pacing.

```bash
cd daemon
export CARGO_TARGET_DIR=/home/dev/.cache/nabedra-pr1-target
taskset -c 4-15 cargo test --locked --no-run -j 4 --test t5_load_and_churn \
  --test t1_cluster_lifecycle --test t3_blueprint_and_scheduling \
  --test t4_workload_lifecycle --test t6_jobs_crons_events_webhooks
ulimit -n 65536
NCA_PROBE=1 timeout 900 taskset -c 0-3 \
  "$CARGO_TARGET_DIR/debug/deps/t5_load_and_churn-d86b4ebfbe0c3ad2" \
  --exact load_and_churn --nocapture
```

| Local run | Change | P2 placement | P1 admin API p99 | Counted requests | Invariant samples | Settlement |
|---|---|---:|---:|---:|---:|---:|
| `807ecea` | Bounded peer credential reads and scoped admin queries | 14.54 s | 5.837 s | 373 | 7 | 3.2 s |
| `58dbbae` | Moved bounded leader placement work off the Raft runtime | 40.90 s | — | — | — | — |
| `89372e0` | Reused per-machine reservations within placement entries and shortened view builds | 9.88 s | **2.074 s** | 494 | 13 | 1.6 s |

The `58dbbae` run ended before emitting P1. Its Raft trace shows repeated elections and leader
task failures through term 62. The `89372e0` run recorded intermittent heartbeat failures
and leader task warnings in terms 2 and 3. The trace shows no sustained sequence of escalating
terms. The harness killed the leader at 5.252 s, completed the restarts at 54.442 s, and
finished the 500 requests in 54.4 s from the start of churn.

On `89372e0`, 493 requests succeeded, one returned `UnknownOutcome` and six returned
`Unavailable`. The test counted the unknown outcome and excluded the six unavailable replies.
It observed no capacity, ownership or isolation violation in 13 samples. Placement met the
60 s threshold, and the fleet settled 1.6 s after the last mutation. The test failed on the
strict p99 threshold of 1 s and exited before the autoscaler phase. This single run is partial
evidence for the scalability rubric, which requires three seeds, per-run preconditions and
negative controls.

The 31 counted requests at or above 1 s spanned all eight client endpoints and all four
mutation routes (13 scales, 7 cordons, 3 uncordons and 8 label updates). The five slowest
requests all succeeded.

| Latency | Seconds after churn began | Member index | Route |
|---:|---:|---:|---|
| 2,742 ms | 23.955 s | 6 | scale |
| 2,416 ms | 24.335 s | 7 | cordon |
| 2,098 ms | 5.458 s | 3 | uncordon |
| 2,081 ms | 5.495 s | 5 | label |
| 2,074 ms | 5.498 s | 4 | uncordon |

Hosted CI produced separate measurements. The `40b7541` run reported 12.51 s for placement and
4.713 s p99 over 310 counted requests. [Product tests](https://github.com/nabedra/container-apps/actions/runs/47691443786/job/146214616715)

The hosted `807ecea` run reported 14.16 s for placement and 2.603 s p99 over 423 counted
requests, with seven invariant samples and 2.1 s to settlement. [Product tests](https://github.com/nabedra/container-apps/actions/runs/47692841911/job/146219040610)

### Request-stage diagnosis

The following local runs used the original T5, the same four logical CPUs and temporary
request-stage tracing. Each line attributes one request through its serving endpoint,
Raft proposal and, for committed writes, the durable log position on the leader.

| Candidate | Placement | API p99 | Success / unknown / unavailable | Settled | Samples |
|---|---:|---:|---:|---:|---:|
| `d7bbf98` with diagnostics | 13.67 s | 2.959 s | 405 / 6 / 89 | 4.9 s | 7 |
| `ce34df9` indexed feed with diagnostics | 11.79 s | 1.156 s | 498 / 1 / 1 | 1.9 s | 16 |
| Indexed feed and scratch consensus executor with separate transport pools, all timers enabled | 29.70 s | 1.880 s | 496 / 2 / 2 | 1.2 s | 16 |
| Same scratch executor with idle timers parked | 43.60 s | 3.622 s | 451 / 6 / 43 | 1.3 s | 10 |

On the traced `d7bbf98` run, 142 counted requests took at least 1 s. The median leader append
for those requests took 0.6 ms and the median state transaction took 5.3 ms. For the 141 slow
requests with a known log position, the median wait between the leader's durable append and
its committed-index notification was 495 ms. On `ce34df9` only six counted requests exceeded
1 s. All began near the injected leader kill. The 338 requests started between the first
new-term reply and 20 s into churn all succeeded at p99 167 ms.

The scratch executor run already reported leader activity in term 33 before the injected
kill. For its 32 slow requests, the first observed successful follower append began a median
54 ms after leader durability. The median time from socket send to follower HTTP ingress
was 60 ms. Warm connection acquisition took a median 0.02 ms and the follower durable write
took 0.52 ms. The second successful append began a median 112 ms after leader durability.

A separate idle diagnostic counted actual ticks in the pinned OpenRaft runtime, using
198 fresh handles with peer identities and empty Raft memberships. With timers enabled,
those handles ran 158,407 ticks in 8.001 s, with busy time equivalent to 50.68% of one consensus worker
over that window.
With the same handles' timers parked, they ran zero ticks in 8.001 s. The idle fixture
measures timer work in isolation.

The timer-only candidate `c13105e` uses the original executor and pools. A read-only check
during 98 real daemon enrollments found no Raft log rows or metadata keys on any of the
93 ordinary members. The five active handles each had log and recovery metadata. T1, T2,
T7 and peer admission passed, including voter replacement, backup/restore and permissions.
An isolated check linked against the same production library confirmed that vote and empty
heartbeat messages leave a fresh timer parked, a sender mismatch is rejected, a valid
nonempty append enables the timer, and both log and term-only restart recoveries enable it.

The unchanged four-CPU T5 on `c13105e` placed the fleet in 17.20 s and reported 1.634 s
admin p99 over 499 counted requests, with 496 successes, three `UnknownOutcome` replies
and one excluded `Unavailable`. It sampled 17 commits and settled in 1.3 s. The harness
killed the leader at 5.055 s and completed the restarts at 61.394 s. The p99 assertion
failed before the autoscaler phase.

Hosted T5 on `c13105eb18b725fbb471c39125c797ac356eb360` placed the fleet in 14.66 s and
reported 1.109 s admin p99 over 499 counted requests. It killed the leader at 5.082 s,
completed the restarts at 52.969 s and ran all 500 mutations in 53.0 s. The fleet settled
in 1.6 s with 18 invariant samples. The p99 assertion failed before the autoscaler phase.
[Hosted product tests](https://github.com/nabedra/container-apps/actions/runs/47705216112/job/146258108122)

Twenty-one of the 25 counted requests at or above 1 s started before the injected kill.
The first eight scale requests began around 96 ms into churn and took 1.586–1.634 s.
Three cordon requests started about 3.2 s after churn began and completed after the kill.
The four remaining slow requests began within 322 ms of the kill. The early flood also
affected quorum traffic. In one two-second interval, append RPCs averaged 698 ms outbound
and 168 ms from follower ingress, peer read permits averaged 1.063 s of wait, and the
runtime scheduling probe averaged 135 ms of delay. There were 168 client view response
decodes larger than 64 KiB in that interval. Later intervals recovered to about 10–16 ms
outbound append latency.

A scratch build combined `c13105e` with the leader-watch forwarding change before the final
leader-wait boundary guard. Using the same original four-CPU T5, it placed the fleet in
13.34 s and reported 1.138 s admin p99 over 494 counted requests, all successful. Six
requests returned `Unavailable`; none returned `UnknownOutcome`. It sampled 16 commits and
settled in 1.6 s. The harness killed the leader at 5.049 s and completed the last restart
at 52.073 s. The p99 assertion stopped the run before the autoscaler phase. The nine counted
requests that took 1 s or longer all began after the injected kill. Two scales began at
5.207 s, and the other seven (four labels and three scales) began at 21.963–23.585 s during
the restart phase. This clean scratch run used the regular production probes with the
canonical `integration-faults` test build feature. T5 did not invoke any extra test hooks.

Adding the large peer view codec change from `dd81f0d` to that forwarding build passed
the unchanged T5. Placement took 13.89 s. API p99 was 230 ms across 494 successful
requests. Six requests returned `Unavailable`, and zero returned `UnknownOutcome`.
The leader kill occurred at 5.054 s, and the restarts completed at 52.837 s. The fleet
settled in 1.9 s with 18 invariant samples. The autoscaler recorded four changes, and
the test exited successfully. The two slowest requests were successful scales at 832 ms
that began about 144 ms after the leader kill. This diagnostic preceded the final
forwarding deadline guard in `7b2019e` and ran with the aggregate probe enabled.

A separate local SQLite fixture ran the actual status persistence method on 200 independent
files with SQLite WAL and `synchronous=FULL`. Each node wrote two sets of 25 reports, with
one unchanged repeat of each set. The 400 unchanged attempts averaged 161 µs, while the 400
changed attempts averaged 187 µs. Running the same replay alongside machine-local endpoint
patches raised those averages to 191 µs and 279 µs. The fixture isolates local persistence
from the RPC and membership traffic in T5.

### Guarded forwarding and peer view codec

Commit `7b2019eb5acbe5edd6daf780c5ec15001e3aec04` includes the indexed network policy
feed, idle Raft timer parking on the original runtime and pools, large peer view codec
offload, and forwarding retry on a changed Raft leader observation before HTTP handoff.
The forwarding change preserves the original transport timeout and checks the leader
selection budget before opening a replacement connection. [Timer design](../plans/pr1-consensus-isolation.md) · [Forwarding design](../plans/pr1-forward-watch.md)

| Environment | Exact source | P2 placement | P1 admin API p99 | Counted requests | Invariant samples | Settlement | Autoscaler |
|---|---|---:|---:|---:|---:|---:|---|
| Local, four logical CPUs | `7b2019e` | 13.44 s | 771 ms | 494 | 18 | 2.0 s | Passed, four changes |
| Hosted product gate | `7b2019e` | 21.61 s | 1,432 ms | 484 | 17 | 1.1 s | Run stopped at p99 |

The exact local test ran on logical CPUs 0–3 with a 65,536 open-file limit and the
aggregate probe disabled. The SHA-256 of the test executable was
`f2b5b93a6da15bbe0b8df2d6a760a914e8a3ae753693e65d2705716aabd0e0b1`. The raw log SHA-256
was `dbe01714b6b188d5da5572a2f8e0c9a6cf8f90d871cc0b15ac11ac9606430000`.

```bash
cd daemon
export CARGO_TARGET_DIR=/home/dev/.cache/nabedra-pr1-target
taskset -c 4-11 cargo test --offline --locked --features integration-faults -j 4 \
  --test forward_watch --test t5_load_and_churn --no-run
cp "$CARGO_TARGET_DIR/debug/deps/t5_load_and_churn-3d54539ebdfcffee" \
  "$CARGO_TARGET_DIR/t5-park-forward-view-fixed-binary"
ulimit -n 65536
env -u NCA_PROBE timeout 900 taskset -c 0-3 \
  "$CARGO_TARGET_DIR/t5-park-forward-view-fixed-binary" \
  --exact load_and_churn --nocapture
```

All 500 responses were recorded. There were 494 successes, zero `UnknownOutcome` replies
and six `Unavailable` replies. All six unavailable scales began 119–128 ms after the
injected leader kill at 5.035 s and were excluded by the existing T5 calculation. The
restarts completed at 51.810 s. T5 passed placement, convergence, the invariant samples,
the 24 s autoscaler phase and shutdown in 530.67 s. One counted request took at least 1 s.

| Latency | Seconds after churn began | Member index | Route | Response |
|---:|---:|---:|---|---|
| 1,013 ms | 5.154 s | 4 | scale | Success |
| 993 ms | 5.154 s | 3 | scale | Success |
| 877 ms | 22.034 s | 6 | scale | Success |
| 816 ms | 22.095 s | 5 | scale | Success |
| 771 ms | 22.036 s | 7 | scale | Success |

The hosted run on the same commit reported 480 successes, four counted `UnknownOutcome`
replies and 16 excluded `Unavailable` replies. Of the 21 counted requests at or above 1 s,
12 were scales that started before the injected leader kill. Two labels began during the
leader transition and seven slower requests began during member restarts. Four unavailable
scales began 1.275–1.491 s into churn and finished before the kill at 5.105 s. The hosted
test ran all 500 requests, completed the restarts at 69.432 s and failed the strict p99
assertion before the autoscaler phase. The other product test targets and the webhook
acceptance step passed. [Hosted product run](https://github.com/nabedra/container-apps/actions/runs/47708245602) · [Test output artifact](https://github.com/nabedra/container-apps/actions/runs/47708245602/artifacts/16014485610)

### PR1 selected implementation

The final tested commit, `4c7b0fb211fc4703060dae3ac18d1777e50d5c85`, includes the guarded
forwarding and view codec changes above, the peer view snapshot change from `248f6a6`,
and read-only CPU reporting in hosted CI. The snapshot reads each member's machine record,
settings, allocations and referenced app and pod specs in one SQLite transaction. It
decodes the specs after releasing the shared reader. A separate replay of 1,000 polls
against the same 203-machine, 5,000-allocation state reduced elapsed time from 1.21–1.25 s
to 409–415 ms and reduced reader transactions from 41,000 to 4,000. Full reply bytes
matched for all 200 requested members. Focused T4, T7, peer-admission and private-view
snapshot regressions passed.

| Environment | Exact source | P2 placement | P1 admin API p99 | Counted requests | Invariant samples | Settlement | Autoscaler |
|---|---|---:|---:|---:|---:|---:|---|
| Local, four logical CPUs | `4c7b0fb` | 12.26 s | 332 ms | 494 | 18 | 2.2 s | Passed, four changes |
| Local fixed-seed repeat, four logical CPUs | `4c7b0fb` | 11.82 s | 942 ms | 500 | 18 | 2.1 s | Passed, four changes |
| Hosted product gate | `4c7b0fb` | <60 s | <1 s | — | ≥5 | Passed 60 s wait | Passed |

The first local run recorded 494 successes, zero `UnknownOutcome` replies and six
`Unavailable` replies across 500 requests. The six unavailable scales started 194–293 ms
after the leader kill at 5.033 s. The two slowest counted replies were successful scales at
763 and 679 ms, also during the leader transition. During startup the next three slowest
counted scales took 389, 349 and 332 ms. Restarts finished at 54.521 s, and the whole test
passed in 528.87 s. The executable SHA-256 was
`3fc87acc5701c83aca6bf2e4264b2d542ea66a139c6f0f814e618fa5dff49d94` and the raw log SHA-256
was `1f39f9f58b7ad2c986a648f54be1bafe216d5c21231633b0b3f2c318d7d374c5`.

One predeclared repeat ran the same executable and fixed workload in a fresh process
on CPUs 0–3, with probe output disabled and a 65,536 open-file limit. All 500 requests
succeeded. The eight slowest scales took 932–1,000 ms and began 124–153 ms after the
leader kill at 5.020 s. Every other request reported at most 140 ms. The leader and
twenty members finished restarting at 54.713 s. The full test passed in 529.78 s. The repeat log
SHA-256 was `07842ad856f04fbcd90f962260293f4cdea17ae19063fc26ead136e170bdcee6`.

The build command was `taskset -c 12-15 cargo test --offline --locked --features
integration-faults -j 4 --test t5_load_and_churn --no-run`. Both local runs used the invocation
above with `t5-4c7b0fb-binary` as the executable name.

Hosted T5 passed in 524.39 s on Ubuntu 24.04 with four allowed logical CPUs (0–3),
two cores with two threads each on one socket, and no CPU quota in the reported cgroups.
The test reached its placement, churn, settlement, invariant and autoscaler assertions.
Cargo suppressed successful T5 stdout, so the hosted row records the test thresholds.
Exact times, response classes, sample counts and autoscaler change counts came from the
local logs. Formatting, the full Cargo suite, both webhook acceptance cases and
the systemd install and deployment smoke test all passed. [Hosted product run](https://github.com/nabedra/container-apps/actions/runs/47713408064) · [Test job](https://github.com/nabedra/container-apps/actions/runs/47713408064/job/146284133497) · [Runner and test logs](https://github.com/nabedra/container-apps/actions/runs/47713408064/artifacts/16016021425)

The SCA-007 rubric remains UNVERIFIED. It requires three qualifying seeds with its
specified mutation mix, per-request route, endpoint, answer and latency evidence, a
histogram and five slowest requests per seed, and a matched 2 s voter-relay delay
control that pushes p99 to at least 1 s. The canonical T5 script uses a fixed seed family
and excludes all `Unavailable` replies. Rubric verification must check election-only
exclusions against the fault timeline.
[Scalability rubric](testing/daemon/rubrics/scalability.csv) · [Daemon status](testing/daemon/STATUS.md)

## P3

T2 passes on commit `3f2573f` in CI run 47639763322. `cargo test` does not show the output of a
passing test, so the numbers below are from the one local run of T2 on `ee68291` (branch
`fix/fixc`), whose SWIM code is the code of `3f2573f`.

```text
bench: P3 swim members=2000 crash_detected_everywhere_periods=22 bound=44
bench: P3 swim messages_per_member_per_period n=200:12.60 n=2000:12.65 bound=14
```

| Measure | Result | Criterion | Verdict |
|---|---|---|---|
| Periods to detect a crash at every member (2,000 members) | 22 | At most 44 | Pass |
| False removals at 20 % loss | 0 | None | Pass |
| Messages per member per period | 12.60 at 200 members, 12.65 at 2,000 | At most 14, the same at both sizes | Pass |

Before the fix round the same test measured 16 periods, and 16.84 and 20.06 messages (fail).

## P4

Written by `scripts/live/run.sh` (step P4): it appends one block per run below, with the
`bench:` lines it printed. Machines are containers limited to 2 CPUs and 3 GB each on one
laptop; the measurement is m1's admin endpoint over HTTPS with one keep-alive connection.

| Measure | Result | Criterion | Verdict |
|---|---|---|---|
| `GET /v1/status` p50 / p99 (200 sequential) | 0.3 ms / 0.5 ms | p99 under 1 s | Pass |
| `PUT /v1/blueprint` p50 / p99 (200 sequential, small) | 9.7 ms / 14.2 ms | p99 under 1 s | Pass |
| Daemon resident memory when idle | 56,304 KiB (m1) | Recorded | — |
| Binary size (`nca`, release) | 26,591,312 bytes | Recorded | — |

### 2026-12-06T10:47Z, commit 3f2573f

```text
bench: P4 get_status n=200 p50_ms=0.3 p99_ms=0.5 errors=0
bench: P4 put_blueprint n=200 p50_ms=9.7 p99_ms=14.2 errors=0
bench: P4 criterion p99<1000ms worst_p99_ms=14.2 errors=0 PASS
bench: P4 daemon_idle_rss_kib=56304 machine=m1
bench: P4 binary_size_bytes=26591312
```

### 2026-12-06T14:18Z, commit 216e6ef

```text
bench: P4 get_status n=200 p50_ms=0.3 p99_ms=1.1 errors=0
bench: P4 put_blueprint n=200 p50_ms=10.8 p99_ms=14.9 errors=0
bench: P4 criterion p99<1000ms worst_p99_ms=14.9 errors=0 PASS
bench: P4 daemon_idle_rss_kib=57352 machine=m1
bench: P4 binary_size_bytes=27150176
```

### 2026-12-07T21:04Z, commit caa64ba

```text
bench: P4 get_status n=200 p50_ms=1.1 p99_ms=3.3 errors=0
bench: P4 put_blueprint n=200 p50_ms=20.1 p99_ms=24.2 errors=0
bench: P4 criterion p99<1000ms worst_p99_ms=24.2 errors=0 PASS
bench: P4 daemon_idle_rss_kib=84912 machine=m1
bench: P4 binary_size_bytes=301691536
```

### 2026-12-07T21:14Z, commit d3b78f4

```text
bench: P4 get_status n=200 p50_ms=1.1 p99_ms=2.7 errors=0
bench: P4 put_blueprint n=200 p50_ms=19.6 p99_ms=24.5 errors=0
bench: P4 criterion p99<1000ms worst_p99_ms=24.5 errors=0 PASS
bench: P4 daemon_idle_rss_kib=84576 machine=m1
bench: P4 binary_size_bytes=301691544
```
