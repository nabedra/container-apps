# PERF-019 on the isolated 1.2.6 rollout candidate

**PASS**, 2026-12-24, attempt 2 of 2. By median time, k3s took 13.0 times as long as NCA to give its first
new response and 11.5 times as long to give its last old response.
[Attempt 1 on shipping 1.2.6](../../../1.2.6/daemon/evidence/recheck/PERF-019.md)

- This run used GitHub's isolated merge preview ff1fd60929f83d86145d8def10083f9b9e8d429c,
  from head a36b9ea993526be7de08ca2c908345be8fe035c1
  and base 54ee92f87b48aa6387c620ef097d082d2ddd40dc. NCA 1.2.6 binary SHA-256
  6d930dab41a34241325239878bee6654c920d1208c70136f01a16d3e241aeb51. k3s was pinned to
  v1.33.6+k3s1 (b5847677), with its bundled Traefik. [PR #804](https://github.com/nabedra/container-apps/pull/804)
- One dedicated AWS m7i.2xlarge, 8 CPUs and 30 GB reported by the host. NCA's three controller containers
  were removed before k3s started with one server and two agents. Each node had 4 CPUs and 4 GiB. A fourth
  container sent 50 requests/s. The run lasted about 10.5 minutes from allocation to collection (11:55–12:05 UTC),
  under the 30-minute bound. Maximum sampled one-minute host load was 1.2 during the repetitions. No other timed
  check was active at launch.
- Both ran a two-replica HTTP app with the same preloaded images and health endpoint. The fixture labels the two
  digests a and b in the response body and includes the responding instance. k3s used maxSurge 1,
  maxUnavailable 0 and minReadySeconds 10. Each side ran one warm-up and seven measured alternations.
  All eight changes per side followed 10 seconds of only the old image answering, with at least two instances
  observed. In every measured change the first new answer came before the last old one.
- The clock starts when the client receives the successful NCA deploy API reply or when kubectl set image
  returns successfully. It measures the first new and last old answers from that point. VROLL-001 starts its
  clock at the SDK call and uses three pods.

| Response | NCA min / median / max | k3s min / median / max | NCA median ÷ k3s median | Frozen limits |
|---|---:|---:|---:|---|
| First from the new image | 0.198 / 0.213 / 0.221 s | 2.470 / 2.776 / 3.380 s | 0.077× | PASS, NCA median ≤16 s and max ≤20 s, ratio ≤1.5× |
| Last from the old image | 2.178 / 2.194 / 2.199 s | 25.070 / 25.254 / 25.958 s | 0.087× | PASS, NCA median ≤40 s and max ≤50 s, ratio ≤1.5× |

The seven measured windows had zero failed responses on both systems, out of 5,250 for NCA and 12,601 for k3s.
The warm-ups also had zero, out of 750 and 1,800. The full timelines show zero failures on NCA and 71 HTTP 503s
on k3s before its first successful answer during fixture startup. The row has no negative control.
[Frozen PERF-019 rubric](../../../daemon/rubrics/performance.csv)

The check's legacy INFO line subtracts a 10 s traffic hold. This candidate starts routing to the new version
as soon as it is ready, so that subtraction has no meaning here. The verdict uses the measured times.
[1.2.6 readings](../../../1.2.6/READINGS.md)

The first launcher invocation ran from an extracted tree under the tester's checkout. The harness resolved
the candidate commit but looked for the helper relative to that subdirectory. It fell back to the generic
non-timed runner. Its host was terminated before the PERF-019 workload started, with no results collected.
The timed fixture started once, from the checkout root of harness commit 7dd29dcde.

## Command and evidence

    scripts/aws/check run PERF-019 --ref ff1fd60929f83d86145d8def10083f9b9e8d429c --out .run/perf019-rollouts-paired

[Sanitized measurement log](assets/PERF-019/measurement-log.txt) ·
[Measured pairs and failure counts](assets/PERF-019/results.json) ·
[NCA response timeline](assets/PERF-019/timeline-nca.txt.xz) ·
[k3s response timeline](assets/PERF-019/timeline-k3s.txt.xz)

The timelines preserve each request's send and response timestamps, status, image label and anonymized instance.
