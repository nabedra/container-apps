# PERF-016 — Overlay throughput and latency versus host

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: VXLAN peer routes are installed by the view plan; traffic still crosses rendered policy rules in `net/policy.rs`. [net/overlay.rs](../../../../../daemon/src/net/overlay.rs)
- Verification: Baseline proves real cross-machine allowed traffic but records neither throughput nor packet counters. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Overlay ≥0.6/0.7x host throughput at 1/4 streams, p50≤host+50µs/p99≤host+150µs, ≥Swarm throughput and ≤Swarm p99.
- Outstanding: Pinned Swarm comparator, a packet-by-packet counter match to the transmitted workload, and investigation of the measured host throughput miss.
- Matched same-run host/overlay diagnostic: MTU 1500 on both paths. Five 30 s runs per stream count yielded overlay medians of 1.081/0.876 Gbit/s and host-path medians of 46.728/124.739 Gbit/s for 1/4 streams. Ratios were 0.0231/0.0070 against ≥0.6/0.7. Overlay TX and receiving overlay RX packet deltas matched for each throughput trial. Median per-run ping-pong p50/p99 differences were +31.736/+109.129 µs (within +50/+150 µs). The fast host path is the VM-container bridge on a shared kernel. A physical-network claim and the pinned Swarm comparison remain open. [Same-run wire evidence](https://github.com/nabedra/container-apps/actions/runs/47731176495/job/146340663031)
