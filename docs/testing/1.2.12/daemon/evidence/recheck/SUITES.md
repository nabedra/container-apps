# Repository suites on the final commit

The suites of the repository, once, on 2026-12-29 at `7de534b09` of `release/1.2.12`, apart from
[a few](#what-did-not-run). The product sources are those of the final build, `ffa9b08fa`; since then only the test
`v3_usage_delivery.rs` changed. Run on one laptop, 17:52 to 19:08, and the repeats of what failed until 20:07. This is no
record and gives no verdict.

**Three tests did not pass, and none of the three is new in 1.2.12:** each does the same on 1.2.11. One shows a small fault
of the program, two are faults of the test or its helper.

| Suite | Passed | Failed | Ignored or skipped | Time |
| --- | --- | --- | --- | --- |
| Ledgers and frozen rubrics (1.2.0, 1.2.1, 1.2.3, 1.2.12), `cargo fmt --check` | all | 0 | 0 | 3 s |
| `cargo test --locked --features integration-faults` | **81** | 0 | 12 | 2,474 s, and 1,363 s to build |
| Tests that need their own clock, 7 of those 12 | **5** | **2** | 0 | 257 s |
| SDK, `unittest` with `NCA_SLOW=1`, Python 3.14 | **359** | **1** | 3, and a class of 4 | 214 s |
| SDK package on Python 3.11 to 3.14, and what an import does | all | 0 | 0 | 113 s |
| Installation of the final binary: setup twice, deploy, a client in a container, the package against it, purge, afresh | 7 steps | 0 | 0 | 94 s |

**`v3_usage_delivery` ran to its end: 3 passed in 1,140 s.** It had not since its correction in #979.

## The three that did not pass

### A label does not wake the leader's tasks: a fault of the program

`v3_run_failover`, `ordinary_event_dispatch_replayed_across_live_failovers`: "timed out after 60s waiting for: first
dispatched run starts". Always so: 8 of 8 more runs by itself, also as CI builds it, and 2 of 2 on 1.2.11.

20 runs wait for a machine with a label, and the test sets that label. The leader should look at once. A label write answers
`Replayed` also when it commits. `include_command` in [dispatch.rs](../../../../../../daemon/src/state/dispatch.rs) has a case
for that, but `include`, which calls it, drops every `Replayed` first. The case came with `bc088fffc` on 2026-12-21, the
check before it with the merge `85f065dea` a day later.

| Private copy, not in the repository | Result |
| --- | --- |
| Asks after the label what a pass would do | within 3 ms it would place all 20, every machine is alive, and no pass comes for 4 s |
| A pass every second, as in production, instead of every hour | passes, 3 of 3, in 7.5 s |
| The check lets a label through, the test unchanged | passes, 3 of 3, in 7 s |

**What it costs:** the leader's passes come every second by default. A run that waits for a label starts up to a second
later than it could. Pods wait for the same wake; that was read in the code and not measured.

### `metering` cannot start: a fault of its helper

`v3_scale_meter`, `metering`: aborted (`SIGABRT`) before its first step, also as CI builds it and on 1.2.11.
[clock.c](../../../../1.2.0/daemon/helpers/resource_management/VPOD-004/clock.c) wants five functions of the program and finds
four: `pod_removed` went with `e0a054041` on 2026-12-20. With four in a private copy the test passes, in 160 s, so the
metering it checks is right.

### One SDK test fails once in 16 runs: a fault of the test

`test_usage_webhook`, `test_a_signature_over_the_body_alone_or_another_timestamp_is_refused`: "AuthenticationError not
raised". The test makes a wrong signature by writing the right one in capitals and its last digit as `0`. When that digit is
`0` already, the signature is right, and the SDK takes capitals. The same test for 3,200 timestamps each:

| Last digit of the right signature | 1.2.12 | 1.2.11 |
| --- | --- | --- |
| `0` | 185 of 185 fail | 197 of 197 fail |
| any other | 3,015 of 3,015 pass | 3,003 of 3,003 pass |

No wrong signature was accepted.

## Each file of the Rust suite

| File | Passed | Ignored | Time |
| --- | --- | --- | --- |
| library | 31 | 0 | 0.1 s |
| `admin_cert_sans` | 1 | 0 | 0.1 s |
| `lifecycle_event_scope` | 1 | 0 | 0.1 s |
| `peer_view_source` | 2 | 0 | 0.2 s |
| `policy_materialization` | 3 | 1 | 0.1 s |
| `review_cpu_admission` | 2 | 0 | 0.2 s |
| `swim_review` | 1 | 4 | 0.0 s |
| `v3_activation` | 0, **2** with the clock | 2 | 34 s |
| `v3_certificates` | 6 | 0 | 35 s |
| `v3_machine_scale` | 3 | 0 | 135 s |
| `v3_placement` | 2 | 0 | 70 s |
| `v3_private_image` | 6 | 0 | 3 s |
| `v3_quota` | 3 | 0 | 184 s |
| `v3_run_failover` | 0, **1** with the clock, **1 failed** | 2 | 130 s |
| `v3_scale_meter` | 0, **1** with the clock, **1 aborted** | 2 | 16 s |
| `v3_usage_backlog` | 3 | 0 | 686 s |
| `v3_usage_delivery` | 3 | 0 | 1,140 s |
| `v3_usage_records` | 2 | 0 | 119 s |
| `v3_usage_removed` | 8 | 0 | 10 s |
| `v3_volume_callbacks` | 0, **1** with the clock | 1 | 76 s |
| `v3_wake` | 4 | 0 | 81 s |

The program and the documentation have no tests of their own. The clock tests used the programs of the main suite, built
with `integration-faults`. CI builds three of the four without it; the two that did not pass ran that way too.

## What did not run

- **Five ignored tests:** four of `swim_review` ("manual four-CPU membership review") and
  `fleet_policy_materialization_timing` ("isolated production-helper timing").
- **Skipped by the SDK suite itself:** two tests that need `mypy`, the live tests of `test_release_1_2_2` that need a
  cluster, and a control for Python below 3.13.
- **`review-encrypted-overlay` of CI:** its setup calls `nca install` and `nca init`, which 1.2.12 no longer has.
- **`aws-handler/tests`:** they need packages from PyPI that are not installed. The handler has not changed in 1.2.12.
- **The SDK import on macOS and Windows:** only Linux ran.
- **CI's single-threaded repeats** (`review-v3`, `review-1.2.3`): the same tests as above.

## Other work on the laptop

Another session compiled and started clusters during most of the run: at 18:17 to 18:55 almost without a break, load up to
10.4, so during all of `v3_usage_backlog` and `v3_usage_delivery`, and in parts of what followed. No test failed because of
it, so none was repeated for it. `v3_usage_backlog` took 686 s, against 571 s on a GitHub runner. Every other time is as in
earlier runs.
