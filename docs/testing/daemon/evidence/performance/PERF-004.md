# PERF-004 — Time to init a cluster and join machines

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: `init` commits a one-voter bootstrap; `join` persists identity and activates the enrolled daemon before eligibility. [cluster/mod.rs](../../../../../daemon/src/cluster/mod.rs)
- Verification: Live step 1 initializes m1 and joins m2/m3 (3 ready) without measuring each command-to-eligibility latency. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Init ≤3 s median/5 s max, join ≤5/10 s, both ≤0.5x k3s medians.
- Hosted nca completed seven fresh CLI repetitions after warm-up with preloaded ingress images. Init ended at a token write and joins ended when the machine became joined, reachable and active, observed by 100 ms polling. Init median/min/max were 0.620828/0.613952/0.625161 s. First join median/min/max were 2.596407/2.592032/2.605785 s, and second join 2.597280/2.591351/2.607261 s. All three groups met the nca bounds. The job exited 1 when the EXIT trap tried to remove the already removed network after emitting the result. [Complete timings](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349802)
- Outstanding: Same-run k3s init/join measurements with images already imported and a clean teardown.
- The `review-daemon-perf-kube-bootstrap` job compares seven fresh nca CLI rounds to k3s `--cluster-init` and two sequential agents. It imports the release air-gap images into the exact K3s embedded containerd store before timing and uses a ConfigMap write to settle init. The first paired job completed all nca rounds, then a fresh k3s fixture tried stopping temporary machine services before its systemd bus accepted queries. The replay waits for a successful systemd manager query. [First paired job](https://github.com/nabedra/container-apps/actions/runs/47737392760/job/146360528064) [Corrected replay](https://github.com/nabedra/container-apps/actions/runs/47738161443) [Pinned runtime extraction](https://raw.githubusercontent.com/k3s-io/k3s/v1.33.6%2Bk3s1/cmd/k3s/main.go)
