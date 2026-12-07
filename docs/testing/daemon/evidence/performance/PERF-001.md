# PERF-001 — Binary size and install footprint

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Release size captures combined daemon/CLI. Installer writes a stock systemd unit and local config/data and never invokes a package manager. [install.rs](../../../../../daemon/src/install.rs)
- Verification: Baseline release measured 28,469,648 bytes (27.15 MiB). `perf001.sh` provisions one ready nca node with package-manager stubs and compares matched pinned binary and ready disk sizes. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680) [Footprint job at b95da29](https://github.com/nabedra/container-apps/actions/runs/47719714568/job/146304281971)
- Performance: ≤32 MiB absolute, ≤0.5x each of k3s and Nomad binaries, ≤0.5x k3s ready disk. Absolute size passes.
- Outstanding: Complete hosted matched-disk and binary output, including Caddy started and k3s normal addons Ready.
