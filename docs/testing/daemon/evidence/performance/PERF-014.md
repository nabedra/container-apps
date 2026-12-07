# PERF-014 — Rolling update duration for six replicas

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: Replica replacement proceeds through committed generation rollouts and places at most one stateless surge while the next container starts. [reconciler/mod.rs](../../../../../daemon/src/reconciler/mod.rs)
- Verification: The hosted rollout completed seven tag alternations and recorded six new Ready replicas and disappearance of the old Docker IDs. The 17.989918 s median and 24.316901 s maximum met the time bounds. The tags were present at setup, their imported Docker records lacked repository digests, and Docker emitted 18 image pull events. The fixture did not verify both tags at the start of each repetition or distinguish manifest access from fresh layer transfer. [Rollout job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327040895)
- Performance: New six-replica generation and old containers gone ≤30 s median/45 s max, ≤1.5x k3s rollout median.
- Hosted tag repeat: Verified both preloaded tags and six prior Ready replicas before each update. The median/max were 20.913164/25.502093 s. Nine Docker pull events occurred on the leader and zero on other nodes. The measured operation used ordinary mutable tags. The fixture keeps their freshness path and does not infer a layer transfer from each pull event. [Hosted tag repeat](https://github.com/nabedra/container-apps/actions/runs/47731018033/job/146340172897)
- With ordinary mutable tags verified present on every host, matched run `e5d36ab` completed seven measured updates with one surge. nca min/median/max were 22.309203/24.698556/29.550947 s. K3s with the same tags, 1 s readiness and maxSurge 1/maxUnavailable 0 measured 7.083354/7.959578/8.278260 s. The ratio was 3.102998× against ≤1.5×. Nca recorded nine leader image pull events and zero on the other nodes, with no layer-transfer measurement. [Matched rollout](https://github.com/nabedra/container-apps/actions/runs/47733138373/job/146346914656)
- Source review: `SchedulerTask::digests` resolves a mutable tag once per app, pod and generation in the current term and then uses the committed or cached digest. In the one-surge path the cluster reconciler must observe the new container Ready before asking to release the old allocation. The scheduler can only start a new surge after confirmation removes the old allocation row. Cluster reconciler and scheduler run independently on default one-second polls. The machine reconciler also wakes on view changes. These are potential serialized waits for each ordinal. [Scheduler](../../../../../daemon/src/scheduler/mod.rs) [Cluster reconciler](../../../../../daemon/src/reconciler/mod.rs) [Leader task loop](../../../../../daemon/src/leader.rs)
- Outstanding: The paired k3s median ratio failed. The local follow-up time series identifies which phases improved and still needs a same-run k3s comparison for the ratio.

## Committed dispatch follow-up

The paired local three-voter replay on WSL pinned the launcher and each Docker machine to logical CPUs 0–3, comprising two SMT cores. Both arms used Docker 29.1.3, both ordinary mutable nginx tags cached on each machine, and the same fixture. The fixture timed the first sample with six current-generation Ready records and all old Docker IDs gone. An earlier fixture run recorded six complete samples before its single postcheck raced the instance view on trial seven. The complete pair waits for both conditions and retains their timing.

| Seven measured rollouts | Minimum | Median | Maximum |
| --- | ---: | ---: | ---: |
| `773aa1b` before | 25.342097 s | 26.062924 s | 30.983648 s |
| `773aa1b` plus committed dispatch | 18.445921 s | 20.857559 s | 27.467585 s |

The local candidate reduced median rollout duration by 20.0%. Median prior removal-to-placement fell from 0.344 s to 0.044 s, and Ready-to-old-removal fell from 1.509 s to 0.719 s. Placement-to-Docker-start measured 1.070 s before and 1.215 s after. Docker-start-to-Ready measured 1.302 s before and 1.272 s after. Both arms recorded nine leader image pull events and zero on either other voter. The local pair supplies no k3s ratio. The prior same-job ratio still misses the required limit.

The focused three-voter and one-worker check passed in 21.72 s with the three periodic dispatch passes parked at ten minutes. It advanced all six surge replacements through leader loss, retained six running replicas while limiting the surge to one, and started the separately submitted job once. [Dispatch change](https://github.com/nabedra/container-apps/commit/9c879c4b22fd8a7b095d1d36f5458c2606416b1d) · [Integration correction](https://github.com/nabedra/container-apps/commit/7ecc94f9b074b48e5e913efaabf30c6ebf26a745)

The `1d1da6a` hosted replay completed a new matched seven-trial population. Nca minimum/median/maximum were 14.645054/15.754573/16.525825 s, compared with k3s at 6.520005/7.169668/8.152560 s. Both nca absolute gates passed and the median ratio 2.197392× remained above 1.5×. The leader recorded nine image pull events and the follower machines recorded zero. [Matched rollout after dispatch and status changes](https://github.com/nabedra/container-apps/actions/runs/47788135876/job/146523380946)

The isolated readiness-wake candidate at product revision d269ac1 used the same six-replica workload. Nca min/median/max were 17.777205/18.680245/19.078885 s and k3s were 6.925760/7.173176/8.089849 s. Nca met both absolute gates and missed the paired gate at 2.604180×. The complete app event fixture and two matched controls passed. This candidate remains isolated. [Rollout measurements](https://github.com/nabedra/container-apps/actions/runs/47792675663/job/146538588091) · [Event safety](https://github.com/nabedra/container-apps/actions/runs/47792680673)
