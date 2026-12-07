# PERF-004 — Time to init a cluster and join machines

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: PASS
- Source: `init` commits a one-voter bootstrap; `join` persists identity and activates the enrolled daemon before eligibility. [cluster/mod.rs](../../../../../daemon/src/cluster/mod.rs)
- Verification: At `7ecc94f`, the isolated paired run created fresh three-machine fleets through one warm-up and seven measured repetitions per product, checked empty local cluster storage and preloaded images, and timed the first accepted write or eligible Ready join. The runner used four logical CPUs over two SMT cores, Docker 28.0.4, and k3s `v1.33.6+k3s1`. The measurement step took 8 min 33 s. [Passing paired metrics and setup](https://github.com/nabedra/container-apps/actions/runs/47784866400/job/146512467761)
- Performance: Init ≤3 s median/5 s max, join ≤5/10 s, both ≤0.5x k3s medians.
- Hosted nca completed seven fresh CLI repetitions after warm-up with preloaded ingress images. Init ended at a token write and joins ended when the machine became joined, reachable and active, observed by 100 ms polling. Init median/min/max were 0.620828/0.613952/0.625161 s. First join median/min/max were 2.596407/2.592032/2.605785 s, and second join 2.597280/2.591351/2.607261 s. All three groups met the nca bounds. The job exited 1 when the EXIT trap tried to remove the already removed network after emitting the result. [Complete timings](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349802)
- Outstanding: none
- The `review-daemon-perf-kube-bootstrap` job compares seven fresh nca CLI rounds to k3s `--cluster-init` and two sequential agents. It imports the release air-gap images into the exact K3s embedded containerd store before timing and uses a ConfigMap write to settle init. The first paired job completed all nca rounds, then a fresh k3s fixture tried stopping temporary machine services before its systemd bus accepted queries. The replay waits for a successful systemd manager query. [First paired job](https://github.com/nabedra/container-apps/actions/runs/47737392760/job/146360528064) [Corrected replay](https://github.com/nabedra/container-apps/actions/runs/47738161443) [Pinned runtime extraction](https://raw.githubusercontent.com/k3s-io/k3s/v1.33.6%2Bk3s1/cmd/k3s/main.go)
- The corrected same-job `488c8e4` run completed seven measured samples per product. Init medians were 0.674421 s nca and 14.037689 s k3s, ratio 0.04804×. First join medians were 2.627324 s and 3.317142 s, ratio 0.79204×. Second join medians were 2.623755 s and 3.727663 s, ratio 0.70386×. Both joins missed ≤0.5×. Nca maxima were 0.680318/2.639349/2.628963 s, all within their respective 5/10/10 s bounds. [Paired bootstrap](https://github.com/nabedra/container-apps/actions/runs/47738161443/job/146362981967)

## Fresh-join repair

Fresh members no longer wait for a local Raft membership before starting the listener that receives it. The startup path retains the membership recovery wait when local Raft storage already has history. The first authenticated peer call still commits membership eligibility. [Startup fix](https://github.com/nabedra/container-apps/commit/282f3f63bdfb84304b305ada296994d3276f3d87) · [Tested integration](https://github.com/nabedra/container-apps/commit/7ecc94f9b074b48e5e913efaabf30c6ebf26a745)

The seven-trial local A/B ran the unchanged `773aa1b` and its clean two-file candidate on logical CPUs 0–3. First join median decreased from 3.020490 s to 0.709344 s and second join from 3.036103 s to 0.961656 s. Both local candidate maxima were below 1 s. The same-job hosted comparison supplied the full rubric measurements. [Local baseline](assets/PERF-004/laptop-ab/baseline/performance.log) · [Local candidate](assets/PERF-004/laptop-ab/candidate/performance.log)

| Step | Nca min / median / max | Pinned k3s min / median / max | Median ratio |
| --- | --- | --- | ---: |
| Init | 0.665919 / 0.775338 / 1.283852 s | 12.710577 / 15.547429 / 17.875978 s | 0.04987× |
| First join | 0.607159 / 0.619764 / 0.999082 s | 3.160093 / 3.361576 / 3.455299 s | 0.18437× |
| Second join | 0.610997 / 0.627456 / 1.131177 s | 3.254338 / 3.607567 / 3.810063 s | 0.17393× |
