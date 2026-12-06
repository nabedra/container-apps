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

Commit: `3f2573f`. CI run: 47639763322. Not measured: T5 fails before it reaches these criteria.

T5 stops at its first wait, `timed out after 120s waiting for: 5,003 instances placed`
(`tests/support/mod.rs:45`), after 646 s. The 203 nodes start and join; when the 5,000 instances
are applied the three voters lose their leader again and again (the log ends at term 155), so the
scheduler never finishes a pass.

| Criterion | Result | Verdict |
|---|---|---|
| No invariant violation at any sampled commit | Not reached | Not measured |
| Observed equals desired within 60 s of the last mutation | Not reached | Not measured |
| Admin API p99 under 1 s (excluding `unavailable` during an election) | Not reached | Not measured |
| Autoscaler inside `min_replicas..max_replicas`, at most one change per cooldown | Not reached | Not measured |

## P2

Commit: `3f2573f`. CI run: 47639763322. Not measured: T5 prints this number only after the
placement wait succeeds, and it did not.

| Measure | Result | Criterion | Verdict |
|---|---|---|---|
| Time to place 5,000 instances on 200 machines | More than 120 s (the wait timed out) | Under 60 s | Fail |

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
