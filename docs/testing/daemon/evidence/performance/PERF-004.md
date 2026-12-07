# PERF-004 — Time to init a cluster and join machines

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: `init` commits a one-voter bootstrap; `join` persists identity and activates the enrolled daemon before eligibility. [cluster/mod.rs](../../../../../daemon/src/cluster/mod.rs)
- Verification: Live step 1 initializes m1 and joins m2/m3 (3 ready) without measuring each command-to-eligibility latency. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Init ≤3 s median/5 s max, join ≤5/10 s, both ≤0.5x k3s medians.
- Hosted nca completed seven fresh CLI repetitions after warm-up with preloaded ingress images. Init ended at a token write and joins ended when the machine became joined, reachable and active, observed by 100 ms polling. Init median/min/max were 0.620828/0.613952/0.625161 s. First join median/min/max were 2.596407/2.592032/2.605785 s, and second join 2.597280/2.591351/2.607261 s. All three groups met the nca bounds. The job exited 1 when the EXIT trap tried to remove the already removed network after emitting the result. [Complete timings](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349802)
- Outstanding: Both matched join median ratio gates failed. The nca absolute times and paired init ratio passed.
- The `review-daemon-perf-kube-bootstrap` job compares seven fresh nca CLI rounds to k3s `--cluster-init` and two sequential agents. It imports the release air-gap images into the exact K3s embedded containerd store before timing and uses a ConfigMap write to settle init. The first paired job completed all nca rounds, then a fresh k3s fixture tried stopping temporary machine services before its systemd bus accepted queries. The replay waits for a successful systemd manager query. [First paired job](https://github.com/nabedra/container-apps/actions/runs/47737392760/job/146360528064) [Corrected replay](https://github.com/nabedra/container-apps/actions/runs/47738161443) [Pinned runtime extraction](https://raw.githubusercontent.com/k3s-io/k3s/v1.33.6%2Bk3s1/cmd/k3s/main.go)
- The corrected same-job `488c8e4` run completed seven measured samples per product. Init medians were 0.674421 s nca and 14.037689 s k3s, ratio 0.04804×. First join medians were 2.627324 s and 3.317142 s, ratio 0.79204×. Second join medians were 2.623755 s and 3.727663 s, ratio 0.70386×. Both joins missed ≤0.5×. Nca maxima were 0.680318/2.639349/2.628963 s, all within their respective 5/10/10 s bounds. [Paired bootstrap](https://github.com/nabedra/container-apps/actions/runs/47738161443/job/146362981967)
