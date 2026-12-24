# PERF-019 on the corrected 1.2.6 rollout build

**PASS**, 2026-12-24. NCA gave its first new response in 0.209 s median and its last old response in
2.190 s median after the deploy acknowledgement. k3s took 12.94 and 11.79 times as long by those medians.
[Earlier isolated rollout result](PERF-019.md) ·
[Earlier shipping 1.2.6 result](../../../1.2.6/daemon/evidence/recheck/PERF-019.md)

- Tested merge `0fd97afe0d76cec84b36d80cf70103fcea797f96`, with base
  `b768847ae044252954866b7464f944db367585cf` and corrected product
  `6c7c8590dd5b7fe8e8bf6ddc88ade1952a120bae`. Daemon tree
  `2b8dced1fbc37e0dc6a4566c4b8cd60af1919f02`. The cached binary and the copy installed on the timed host
  both had SHA-256 `14edcd0c2f597b45dbfd5dbf923322774ae84299efc06440ed4159ababeba0ec`.
  [PR #804](https://github.com/nabedra/container-apps/pull/804) ·
  [GitHub build](https://github.com/nabedra/container-apps/actions/runs/51586887040)
- One dedicated AWS m7i.2xlarge, with 8 CPUs, 30 GB reported by the host and kernel `7.0.0-1021-aws`.
  Three controller containers provided 4 CPUs and 4 GiB each. A fourth container sent 50 requests/s. The check
  removed the NCA cluster before running k3s `v1.33.6+k3s1` (`b5847677`) with one server, two agents and its
  bundled Traefik ingress on that host. No other timed host was active at launch. Peak sampled one-minute
  host load was 1.2. Allocation to collection took 10 min 16 s (14:02:17–14:12:33 UTC), under 30 min.
- Both systems ran the same two-replica HTTP app and health endpoint with two preloaded images. The fixture
  labeled their digests `a` and `b` in the response and identified the responding instance. The k3s Deployment
  used `maxSurge: 1`, `maxUnavailable: 0` and `minReadySeconds: 10`. Each system ran one warm-up and seven
  measured alternations. The precondition held in all eight changes per system. For 10 s before each change,
  only the old image answered, and both instances answered. In all seven measured changes on each system, the
  first new answer came before the last old answer.
- The timing starts when the client receives a successful NCA deploy API reply or `kubectl set image` returns
  successfully. It ends when the client receives the corresponding response. The check still prints an `INFO`
  line subtracting a 10 s traffic hold from the first-new time. The corrected build routes to a new pod when
  it is ready, so that subtraction is obsolete. The verdict uses elapsed times from the acknowledgement.
  [1.2.6 readings](../../../1.2.6/READINGS.md)

| Criterion | NCA min / median / max | k3s min / median / max | NCA median ÷ k3s median | Verdict |
|---|---:|---:|---:|---|
| First new response, median ≤16 s and max ≤20 s, median ratio ≤1.5× | 0.147 / 0.209 / 0.214 s | 2.533 / 2.707 / 3.245 s | 0.077× | PASS |
| Last old response, median ≤40 s and max ≤50 s, median ratio ≤1.5× | 2.127 / 2.190 / 2.196 s | 25.712 / 25.825 / 26.046 s | 0.085× | PASS |

The seven measured windows had zero failed responses on both systems, out of 5,251 for NCA and 12,654 for k3s.
The warm-ups also had zero, out of 751 and 1,850. Across the full timelines NCA had zero failures and k3s had
97 HTTP 503s during initial startup, before its first successful answer. The frozen row has no negative control.
[Frozen PERF-019 rubric](../../../daemon/rubrics/performance.csv)

## Command and evidence

Run from the root of the harness checkout at `7dd29dcde63b7559a3c5d25233e5c39db934b919`.

```bash
AWS_PROFILE=nca-test scripts/aws/check run PERF-019 --ref 0fd97afe0d76cec84b36d80cf70103fcea797f96 --out .run/perf019-final-0fd97afe
```

[Sanitized measurement log](assets/PERF-019-final/measurement-log.txt) ·
[Measured pairs and failure counts](assets/PERF-019-final/results.json) ·
[NCA response timeline](assets/PERF-019-final/timeline-nca.txt.xz) ·
[k3s response timeline](assets/PERF-019-final/timeline-k3s.txt.xz)

The timelines retain send and response timestamps, HTTP status, image label and anonymized instance.
