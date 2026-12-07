# PERF-003 — Idle voter memory and CPU versus servers

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Leader tasks for reconciliation, placement, capacity, events and renewal only run with current term ownership; Raft polling is separate. [leader.rs](../../../../../daemon/src/leader.rs)
- Verification: The pinned Nomad paired job placed 10 Ready replicas on the nca leader and verified 1,000 committed writes and a stable leader for the entire 300-sample measurement. The fresh 3-server and 3-client Nomad quorum formed, but the cached 10-task workload did not reach running within 100 seconds. [Paired first attempt at 686548a](https://github.com/nabedra/container-apps/actions/runs/47735394965/job/146354140791)
- Performance: Leader nca RSS p95 62,692 KiB and one-core CPU 0.74450% over 299.999 seconds, both under absolute bounds. No Nomad process samples qualified.
- Outstanding: A stable Nomad leadership window and a k3s sample with ingress helper processes excluded.
- The hosted nca driver verified a 1,000-revision increase and ten Ready allocations on the leader, then measured after a two-minute warm-up. It completed 300 one-second samples and confirmed stable leadership via the service journal. p95 RSS was 61,956 KiB and mean CPU was 0.77781% of one core, both within the absolute bounds. [Hosted leader measurement](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349830)
- The `review-daemon-perf-kube-resources` wave runs each nca shape then fresh k3s VMs on the same job. It checks the k3s main process, counts running non-ingress addon cgroups on the target, excludes containerd and workload processes, and uses the same pinned BusyBox workload with ten Ready responses. The voter comparator requires 1,000 committed ConfigMap versions and checks a stable etcd leader across all 300 samples. [Hosted comparator](https://github.com/nabedra/container-apps/actions/runs/47736466934)
- The k3s pairing completed 300 stable-etcd-leader observations. Nca measured 62,600 KiB/0.59349% vs k3s 883,776 KiB/4.64759%, ratios 0.07083/0.12770. The measured k3s total included CoreDNS, metrics-server and local-path-provisioner and also counted two `svclb-traefik` ingress helper containers. Their individual process data were not retained, so the exact non-ingress totals remain open. The source now excludes them. [Leader pair](https://github.com/nabedra/container-apps/actions/runs/47736466934/job/146357567053)
- In the final pinned Nomad comparison, nca measured 62,824 KiB and 0.83603% of one core. Nomad changed leadership during the sample and failed its stable-leader gate. No qualifying Nomad ratio can be derived. [Final paired resource job](https://github.com/nabedra/container-apps/actions/runs/47740458892/job/146370225602)
