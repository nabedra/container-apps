# PERF-023 — Autoscaler reaction to a CPU spike

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: Autoscaling uses observed utilization and configured cooldown before committed replica changes; Ready follows separately at runtime. [scaling/mod.rs](../../../../../daemon/src/scaling/mod.rs)
- Verification: T5 uses a fake square wave and shortened autoscale cooldown. It asserts bounds, not real cgroup usage-to-Ready latency. [Canonical T5 at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621590)
- Performance: First added Ready ≤25 s median/40 s max and median ≤k3s.
- All five repetitions used the preloaded digest, two original Ready replicas and 60 one-second observations below 100 mCPU. The load generator targeted 20 and 200 mCPU. Measured cgroup means were 35.2–35.6 mCPU (17.6–17.8% of the 200 mCPU request) in the low phase and near 200 mCPU in the high phase. First added Ready min/median/max were 11.577638/25.022216/26.078528 s. The measured median exceeded 25 s without rounding. [Hosted cgroup samples](https://github.com/nabedra/container-apps/actions/runs/47733142168/job/146346927096)
- Outstanding: The matched fixture passed the k3s median ratio. The nca median of 25.26288 s exceeded its 25 s absolute gate.
- The initial real warm-up measured the first new Ready replica 18.737727 s after measured workload cgroup usage crossed the target. The Python PID 1 warm-up process did not terminate on fixture deletion. The recheck adds a SIGTERM handler to that fixture while keeping the default autoscale interval and requests. [Warm-up](https://github.com/nabedra/container-apps/actions/runs/47731855652/job/146342831349) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733142168)
- The matched HPA replay samples CPU cgroups from the machine rather than executing the sampler inside the workload cgroup. Both products begin with two replicas and the same pinned CPU step fixture, with the k3s arm using bundled metrics-server and default HPA timing. It retains each raw usage observation and first added Ready time. [Paired HPA](https://github.com/nabedra/container-apps/actions/runs/47743320678)
- The host-side replay verified 60 one-second low samples in every repetition. Observed low means were 20.80–20.83 mCPU (about 10.4% of the 200 mCPU request), and high means were 198.38–199.52 mCPU. This removed the earlier sampler overhead from the workload measurements. Each recreated pod spent over the default 60 s cooldown in setup and its low phase before the crossing. The five measured first-added Ready times had min/median/max 11.158154/25.048691/25.741584 s, missing the 25 s median and meeting the 40 s max. K3s reached two Ready initial pods at low CPU, but `kubectl exec` for the first step failed on the agent-hosted Pod. [Terminal paired HPA](https://github.com/nabedra/container-apps/actions/runs/47743320678/job/146379350236)

## Matched HPA follow-up

The paired run at `1d1da6a` issued the k3s CPU step from its server, which has the authenticated kubeconfig. Both systems completed six trials including warm-up. Nca minimum/median/maximum were 11.04586/25.26288/25.75998 s. K3s measured 28.205859/28.342854/43.291766 s, giving a median ratio of 0.891332× against ≤1.0×. The nca median remained above its 25 s absolute limit. [Full matched HPA timing and cgroup trace](https://github.com/nabedra/container-apps/actions/runs/47788133719/job/146523385364)

The isolated physical-start readiness candidate at product revision `d269ac1` returned a median/max of 26.62680/26.75748 s against k3s 28.567909/43.561939 s. It still missed the nca median gate. The worker's CPU sampling timer and the leader's evaluation timer run independently at 15 s by default. Delays before a scaling decision can therefore consume most of the latency budget before a new container's readiness probe starts. [Readiness-wake comparison](https://github.com/nabedra/container-apps/actions/runs/47793781062/job/146542330420)
