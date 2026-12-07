# PERF-001 — Binary size and install footprint

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: PASS
- Source: Release size captures combined daemon/CLI. Installer writes a stock systemd unit and local config/data and never invokes a package manager. [install.rs](../../../../../daemon/src/install.rs)
- Verification: On one GitHub-hosted Ubuntu runner, `perf001.sh` installed and initialized nca while apt, apt-get and snap were failing stubs. The cluster status endpoint answered and Caddy was running. The fixture purged nca, removed its Caddy container and image, and measured the k3s server on the same host after Node Ready, CoreDNS and Traefik. Both comparator archives were checked against their release SHA-256 files. [Footprint job at b95da29](https://github.com/nabedra/container-apps/actions/runs/47719714568/job/146304281971)
- Performance: nca release 28,465,936 bytes (27.15 MiB) vs 74,305,720 for k3s v1.33.6+k3s1 (0.383×) and 135,620,816 for Nomad v1.10.5 (0.210×). Ready nca disk use was 149,807,104 bytes vs 1,112,711,168 for k3s (0.135×). All four bounds held.
- Outstanding: none

## December 7 laptop replay

The Linux amd64 candidate from `773aa1b` plus six dispatch runtime files was 29,854,856 bytes and passed the 32 MiB absolute cap. The pinned k3s v1.33.6+k3s1 and Nomad 1.10.5 binary size ratios also passed. The hosted proof remains the source for install and ready disk usage. [Verified comparator sizes](assets/PERF-001/laptop-binary-sizes.txt) · [Runtime sources](../shared/laptop-review-results/runtime-inputs.json)
