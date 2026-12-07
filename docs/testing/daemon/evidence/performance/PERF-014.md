# PERF-014 — Rolling update duration for six replicas

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: Replica replacement proceeds through committed generation rollouts and places at most one stateless surge while the next container starts. [reconciler/mod.rs](../../../../../daemon/src/reconciler/mod.rs)
- Verification: The hosted rollout completed seven tag alternations and recorded six new Ready replicas and disappearance of the old Docker IDs. The 17.989918 s median and 24.316901 s maximum met the time bounds. The tags were present at setup, their imported Docker records lacked repository digests, and Docker emitted 18 image pull events. The fixture did not verify both tags at the start of each repetition or distinguish manifest access from fresh layer transfer. [Rollout job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327040895)
- Performance: New six-replica generation and old containers gone ≤30 s median/45 s max, ≤1.5x k3s rollout median.
- Hosted tag repeat: Verified both preloaded tags and six prior Ready replicas before each update. The median/max were 20.913164/25.502093 s. Nine Docker pull events occurred on the leader and zero on other nodes. The measured operation used ordinary mutable tags. The fixture keeps their freshness path and does not infer a layer transfer from each pull event. [Hosted tag repeat](https://github.com/nabedra/container-apps/actions/runs/47731018033/job/146340172897)
- With ordinary mutable tags verified present on every host, matched run `e5d36ab` completed seven measured updates with one surge. nca min/median/max were 22.309203/24.698556/29.550947 s. K3s with the same tags, 1 s readiness and maxSurge 1/maxUnavailable 0 measured 7.083354/7.959578/8.278260 s. The ratio was 3.102998× against ≤1.5×. Nca recorded nine leader image pull events and zero on the other nodes, with no layer-transfer measurement. [Matched rollout](https://github.com/nabedra/container-apps/actions/runs/47733138373/job/146346914656)
- Outstanding: The tested absolute gates passed and the paired k3s median ratio failed. The evidence times the complete image-tag path, without isolating runtime start, readiness and generation replacement within each rollout.
