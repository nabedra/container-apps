# PERF-002 — Idle member memory and CPU versus agents

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Plain-member view sync, runtime reconciliation and SWIM are active around hosted workloads. Parked Raft handles avoid idle consensus timers. [machine/view.rs](../../../../../daemon/src/machine/view.rs)
- Verification: The pinned Nomad paired job completed the nca 300-sample measurement, then bootstrapped one Nomad 1.10.5 server and three clients. The cached 10-task workload did not reach running within 100 seconds. [Paired first attempt at 686548a](https://github.com/nabedra/container-apps/actions/runs/47735394965/job/146354140548)
- Performance: nca m4 standby RSS p95 56,064 KiB and one-core CPU 0.38580% over 300 seconds. This shape does not exercise a plain member. No Nomad task or comparator sample qualified.
- Hosted diagnostics held ten Ready allocations on each measured node and completed all 300 one-second samples. At four nodes a standby used p95 55,304 KiB and mean 0.40238% of one core. At six nodes a plain member used p95 53,416 KiB and mean 0.17959%. Both diagnostics met the absolute bounds. The measurement sums service-process RSS and uses cumulative service cgroup CPU. [Four nodes](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349828) · [Six nodes](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349523)
- Stock voter management fills two standby slots with eligible nonvoters. An eligible fourth machine becomes a standby, so the exact four-machine, three-voter and one-plain-member precondition is unavailable in the stock deployment. [Standby selection](../../../../../daemon/src/cluster/mod.rs)
- Outstanding: Fresh nca four-machine plain role precondition, Nomad Docker workload readiness and per-task helper sample, matched k3s and Nomad ratios.
- The `review-daemon-perf-kube-resources` wave runs each nca shape then fresh k3s VMs on the same job. It checks the k3s main process, counts running non-ingress addon cgroups on the target, excludes containerd and workload processes, and uses the same pinned BusyBox workload with ten Ready responses. The voter comparator requires 1,000 committed ConfigMap versions and checks a stable etcd leader across all 300 samples. [Hosted comparator](https://github.com/nabedra/container-apps/actions/runs/47736466934)
