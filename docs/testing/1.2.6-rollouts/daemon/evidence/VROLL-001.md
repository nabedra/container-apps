# VROLL-001 evidence

**FAIL**, 2026-12-24, on the isolated PR #804 candidate. The candidate met all seven product criteria.
The 1.2.5 control failed (1) and met (6). The frozen row requires the control to fail both. [Approved reading](../../README.md#vroll-001)

- Product was PR #804 head `a36b9ea99` tested with base `54ee92f87` in candidate
  `ff1fd60929f83d86145d8def10083f9b9e8d429c`. The `nca 1.2.6` binary was 37,428,240 bytes.
  Its SHA-256 was `6d930dab41a34241325239878bee6654c920d1208c70136f01a16d3e241aeb51`. [GitHub build](https://github.com/nabedra/container-apps/actions/runs/51567471954)
- Control was the release build of `5deee38c9`, `nca 1.2.5`, SHA-256
  `963fdb31d44f769350f47ca3b09485e07d525cefb509152490ffa4e54580485a`.
- One timed AWS `m7i.2xlarge` hosted three machines as Linux containers, two with ingress, with both
  images pre-pulled. Each ingress received 50 requests/s per app. The run lasted 636 s.
- Attempt 1 of 2. One counted run for this correction round. Full logs and request streams are retained
  in the tester's run directory. The linked assets are sanitized extracts.

## Product criteria

| # | Result | Observation |
|---|---|---|
| 1 | PASS | First new answer within 0.040 s of the first new pod's primary timestamp across all eight changes, against a 1 s limit. Median 0.026 s across the seven warm changes, against a 0.5 s limit. |
| 2 | PASS | New answers were 9.9% to 10.0% in the second second, within 3% to 25%. From 4 s after the last new pod was ready, 0 of 15,637 observed answers were old. |
| 3 | PASS | The other two pods were ready 5.04 s and 5.13 s after the first. The largest share with one ready pod was 34.3% over 808 one-second windows, within 45%. |
| 4 | PASS | All 24 old containers ran at least 11.43 s after their replacements were ready, above 9.5 s. The earliest stop signal was 10.12 s after readiness. |
| 5 | PASS | Zero failures in 20,682 requests to the three-pod app, including while the volume app deployed. |
| 6 | PASS | The one-pod volume app answered after 0.020, 0.019 and 0.019 s, within 1 s each time. Every request that started at least 1 s after readiness and before the next deploy was answered by the new pod. The old pod had exited 0.348, 0.341 and 0.342 s before the primary probe. The outage from the first failed request's start to the last failed request's end was 1.68, 1.74 and 1.86 s. |
| 7 | PASS | All 13 deployments, including two initial deploys, returned `ready`. The longest took 17.6 s. |

The primary timestamp is the first successful startup probe. The subsequent readiness probe
triggered the daemon's ready report. Rejudging the same requests from that second probe left every
verdict unchanged on both builds. [Check readings](../helpers/VROLL-001/EXPECTED.md) · [Product measurements](assets/VROLL-001/product-judgment.txt)

## Negative control

1.2.5 failed (1) as required. Its first new answer came after a median 10.153 s across seven warm
changes. It met (6), answering in 0.105, 0.057 and 0.095 s. The 1.2.5 traffic hold applies from two
replicas, so the one-pod workload has no hold. The helper preserved the one-pod fixture, the release
build and both required failures. The missing control failure is the reason for the record verdict.
[Control measurements](assets/VROLL-001/control-judgment.txt)

## Timing from deploy start

These medians cover the seven warm alternating-image changes. Start is the timestamp just before the
SDK deploy call. The first and last answers are successful responses to a visitor on either
ingress. SDK success is when its separate `wait_ready` call returns, after the rollout completes.
Visitors can see the new version while the deploy still reports in progress. These descriptive
measurements use a different starting point from the criteria above and do not change PERF-019.
[Per-change measurements](assets/VROLL-001/deploy-start-timings.csv)

| Measurement | PR #804 candidate | 1.2.5 control |
|---|---:|---:|
| First new answer | 0.421 s | 10.552 s |
| Last old answer | 2.407 s | 10.557 s |
| SDK returns `ready` | 12.569 s | 12.566 s |

The recorded command used AWS harness `7dd29dcde`.

```bash
scripts/aws/check run VROLL-001 --ref ff1fd60929f83d86145d8def10083f9b9e8d429c
```
