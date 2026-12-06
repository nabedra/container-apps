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

Commit: _pending_. CI run: _pending_.

| Criterion | Result | Verdict |
|---|---|---|
| No invariant violation at any sampled commit | _pending_ | _pending_ |
| Observed equals desired within 60 s of the last mutation | _pending_ | _pending_ |
| Admin API p99 under 1 s (excluding `unavailable` during an election) | _pending_ | _pending_ |
| Autoscaler inside `min_replicas..max_replicas`, at most one change per cooldown | _pending_ | _pending_ |

## P2

Commit: _pending_. CI run: _pending_.

| Measure | Result | Criterion | Verdict |
|---|---|---|---|
| Time to place 5,000 instances on 200 machines | _pending_ | Under 60 s | _pending_ |

## P3

Commit: _pending_. CI run: _pending_.

| Measure | Result | Criterion | Verdict |
|---|---|---|---|
| Periods to detect a crash at every member (2,000 members) | _pending_ | T2's bound | _pending_ |
| False removals at 20 % loss | _pending_ | None | _pending_ |
| Messages per member per period | _pending_ | T2's fixed bound | _pending_ |

## P4

Written by `scripts/live/run.sh` (step P4): it appends one block per run below, with the
`bench:` lines it printed. Machines are containers limited to 2 CPUs and 3 GB each on one
laptop; the measurement is m1's admin endpoint over HTTPS with one keep-alive connection.

| Measure | Result | Criterion | Verdict |
|---|---|---|---|
| `GET /v1/status` p50 / p99 (200 sequential) | _pending_ | p99 under 1 s | _pending_ |
| `PUT /v1/blueprint` p50 / p99 (200 sequential, small) | _pending_ | p99 under 1 s | _pending_ |
| Daemon resident memory when idle | _pending_ | Recorded | — |
| Binary size (`nca`, release) | _pending_ | Recorded | — |
