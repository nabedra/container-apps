# Benchmarks

The four benchmarks of 1.0.0 (plans/1.0.0.md, "Unattended run of 2026-12-06", Benchmarks). The
criteria were declared before any measurement. Each benchmark is measured once; a number with
no criterion is recorded only. Results also go in the pull request.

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

## P1

T5 fails. The numbers below are from three local runs after the three attempts at T5 (commits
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
