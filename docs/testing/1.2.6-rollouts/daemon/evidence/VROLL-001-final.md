# VROLL-001 final PR #804 evidence

**FAIL**, 2026-12-24. The final candidate met all seven product criteria. The 1.2.5
control failed (1) and passed (6). The frozen row requires the control to fail both.
[Approved reading](../../README.md#vroll-001) · [Earlier candidate evidence](VROLL-001.md)

- This was the single final verification after the two correction rounds. It tested PR #804
  head `6c7c8590dd5b7fe8e8bf6ddc88ade1952a120bae` with base `b768847ae` in candidate
  `0fd97afe0d76cec84b36d80cf70103fcea797f96`. The daemon tree was
  `2b8dced1fbc37e0dc6a4566c4b8cd60af1919f02`. The `nca 1.2.6` binary was 37,414,160 bytes
  and had SHA-256 `14edcd0c2f597b45dbfd5dbf923322774ae84299efc06440ed4159ababeba0ec`.
  [GitHub build](https://github.com/nabedra/container-apps/actions/runs/51586887040)
- The control was the `nca 1.2.5` release build at `5deee38c9`, SHA-256
  `963fdb31d44f769350f47ca3b09485e07d525cefb509152490ffa4e54580485a`.
- One timed AWS `m7i.2xlarge` hosted three Linux containers as machines. Two machines served
  incoming requests, 50 per second per app on each. Both images were pulled on all machines
  before the first deploy. The check ran for 639 s.

## Product criteria

| # | Result | Observation |
|---|---|---|
| 1 | PASS | First new answer within 0.038 s of the first startup probe across all eight changes, against a 1 s limit. The seven warm changes had a 0.033 s median, against a 0.5 s limit. |
| 2 | PASS | New answers were 9.9% to 10.0% in the second second, within 3% to 25%. From 4 s after the last new pod reached startup readiness, 0 of 16,040 answers were old. |
| 3 | PASS | The other two pods passed startup 5.091 s and 5.161 s after the first. The largest share with one ready pod was 34.3% over 822 one-second windows, within 45%. |
| 4 | PASS | All 24 old containers ran 11.38 to 16.74 s after their replacements passed startup, above 9.5 s. The earliest stop signal was 10.14 s after startup readiness. |
| 5 | PASS | Zero failures in 21,071 requests to the three-pod app, including while the volume app deployed. |
| 6 | PASS | The local-volume app answered in 0.020, 0.021 and 0.021 s. Every request that started at least 1 s after startup readiness and before the next deploy was answered by the new pod. The old pod had exited 0.343, 0.342 and 0.342 s before the new pod passed startup. The request outage, from the first failed request’s start to the last failed request’s end, was 1.78, 1.49 and 1.57 s. |
| 7 | PASS | All 13 deploys, including two initial deploys, returned `ready`. The longest took 17.6 s. |

The primary timestamp is the first successful startup probe. The subsequent readiness probe
triggered the daemon's ready report. From that second probe the product median and worst first
answer were 0.032 s and 0.037 s. The volume answers came after 0.019, 0.021 and 0.021 s.
Rejudging the same requests from the second probe left all verdicts unchanged on both builds.
[Check readings](../helpers/VROLL-001/EXPECTED.md) · [Product measurements](assets/VROLL-001-final/product-judgment.txt)

## Negative control

1.2.5 failed (1) as required. Its first new answer came after a median 10.148 s and a worst
10.184 s from startup. It passed (6), answering in 0.064, 0.040 and 0.026 s. The 1.2.5 traffic
hold starts at two replicas, so the prescribed one-pod workload has no hold. The remaining
requirement is a control that fails both limits. [Control measurements](assets/VROLL-001-final/control-judgment.txt)

The 1.2.5 three-pod app had zero failures in 20,975 requests. Its 24 old containers stayed up
11.37 to 12.15 s after their replacements passed startup, with the earliest stop signal at
10.29 s. Its volume app outages were 1.95, 2.18 and 1.88 s, with the old pods exiting 0.337,
0.341 and 0.332 s before the new pods passed startup.

## Timing from the SDK deploy call

These medians use all seven warm alternating-image changes on each build. The clock starts
just before the SDK deploy call. The first new and last old answers are successful responses
on either ingress. The final row measures when the SDK's separate `wait_ready` call returns.
[Per-change measurements](assets/VROLL-001-final/deploy-start-timings.csv)

| Measurement | Final PR #804 candidate | 1.2.5 control |
|---|---:|---:|
| First new answer | 0.397302 s | 10.524728 s |
| Last old answer | 2.387497 s | 10.532315 s |
| SDK returns `ready` | 12.552696 s | 12.550447 s |

The raw results are retained in the tester's private output folder. The extracts linked above
contain the measured values. The recorded command used AWS harness `7dd29dcde` from the clone root
with `AWS_PROFILE=nca-test`.

```bash
AWS_PROFILE=nca-test scripts/aws/check run VROLL-001 --ref 0fd97afe0d76cec84b36d80cf70103fcea797f96 --out .run/vroll001-final-reproduction
```
