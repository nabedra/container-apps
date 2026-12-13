# VPOD-001 placement campaign

**PASS for the recorded runs.** The simulated placement campaign passed all 20 seeds, 1 through 20, in 88.41 seconds. The focused volume-locality test and the terminating-reservation replay control also passed. The live Docker campaign on 2026-12-12 confirmed exact reservations, continued readiness through 12 minutes at full capacity, recovery in 45.412 seconds, delayed release, label rechecks and two distinct capacity demands.

The 1.2.0 candidate is the workspace based on `9b8f5b27d9ca80310ed6fdea6bd239395b627466`. The WSL fixture starts three Raft voters and four workers over loopback. It injects profiles with one exact fit and three independent resource shortfalls. The workers use an in-process container engine, and the fixture can hold container creation and delay container stops. The daemon executes its scheduler, Raft apply, worker reconciliation and v3 API paths.

| Worker | CPU (millicores) | Memory (MiB) | Disk (bytes) | Architecture | Zone |
| --- | ---: | ---: | ---: | --- | --- |
| `0000000000000004` | 500 | 512 | 134,217,728 | amd64 | west |
| `0000000000000005` | 499 | 512 | 134,217,728 | amd64 | east |
| `0000000000000006` | 500 | 511 | 134,217,728 | amd64 | |
| `0000000000000007` | 500 | 512 | 134,217,727 | arm64 | west |

- The three controllers had zero allocatable CPU, memory and disk during the campaign. Across the four worker profiles, the leader rejected 140 stale allocation proposals. Forty independently omitted a required label, 20 were for an incompatible architecture, 60 failed one of the one-unit resource boundaries, and 20 targeted capacity held by a terminating pod.
- Pod reads reported 0.5 core and 512 MiB reserved against caps of 2 cores and 1 GiB. The Raft replay verified 500 millicores, 536,870,912 memory bytes and 134,217,728 disk bytes per allocation. It checked the allocation ledger and machine totals after all 1,605 contiguous commits from index 120 through 1724, with zero invalid placements and zero reservation overruns. All three voters matched the replay ledger at each seed's fence.
- In seed 1, the leader changed from controller index 0 in term 2 to index 2 in term 3 while creation was held. The original allocation at index 142 survived the election. Each seed kept the running pod on the relabeled worker, verified a replacement could not reuse unsettled capacity during the delayed stop, and placed the waiting app after confirmed release.

The focused volume-locality test took 22.50 seconds. It used the same worker topology and assigned the controllers enough capacity for the simulated volume responder.

- The fake provider completed a volume creation request in `west`. When only the `east` worker satisfied the selector, the leader rejected that worker's allocation because the disk required `west`. The pending pod named the same zone and the capacity request carried `required_zone=west` and `zoned=yes`. Making the `west` worker eligible again restored readiness there at allocation index 183.
- After the pinned local disk's worker became unreachable, the leader rejected the otherwise eligible alternate because the disk remained on machine `0000000000000004`. While the pinned workload stayed pending, the fixture observed exactly two capacity requests through a further grace interval. One requested `pool=blue` as `sh-2` and the other requested `pool=red` as `sh-3`. The pinned disk generated no request. Restarting its original worker restored readiness there at allocation index 285.
- The independent control replayed one rejected allocation per seed from the recorded commit ledger. Omitting the stopping allocation made the same request appear to fit. The full reservation check rejected all 20 hypothetical admissions at 1,000 millicores, 1 GiB memory and 256 MiB disk against the worker's 500 millicores, 512 MiB memory and 128 MiB disk. The control changed the admission calculation in the replay and ran against the recorded candidate trace.

The initial build reported `E0609` for the use of `NodeConfig::fake_block_devices` without its Cargo feature and a `rust-lld` hidden-symbol error during incremental linking. The fixture now guards the simulated-device configuration and uses the v3 routes to wait for enrollment and observe machine profiles. It supplies the amd64 platform under the normalized image reference, holds a successful create reply to delay startup, and uses the v3 ephemeral-volume request shape. The corrected fixture compiled with default features in a separate `--no-run` check.

```bash
set -o pipefail
export CARGO_TARGET_DIR=/home/dev/.cache/nca120-cargo CARGO_INCREMENTAL=0
assets=docs/testing/1.2.0/daemon/evidence/resource_management/assets/VPOD-001
helper=docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-001
cargo test --manifest-path daemon/Cargo.toml --offline --locked --jobs 2 \
  --features integration-faults --test v3_placement placement_campaign -- --nocapture --test-threads=1 \
  2>&1 | tee "$assets/placement.log"
cargo test --manifest-path daemon/Cargo.toml --offline --locked --jobs 2 \
  --features integration-faults --test v3_placement placement_volume_locality -- --nocapture --test-threads=1 \
  2>&1 | tee "$assets/volume-locality.log"
python3 "$helper/placement-control.py" "$assets/placement.log" \
  | tee "$assets/terminating-control.jsonl"
```

- [Integration fixture](../../../../../../daemon/tests/v3_placement.rs)
- [Raw Cargo output and placement trace](assets/VPOD-001/placement.log)
- [Volume locality, pod diagnostics, and capacity requests](assets/VPOD-001/volume-locality.log)
- [Independent reservation replay helper](../../helpers/resource_management/VPOD-001/placement-control.py)
- [Terminating-reservation control results](assets/VPOD-001/terminating-control.jsonl)
- [Build provenance](assets/VPOD-001/provenance.txt)

## Live Docker fixture

The local WSL Docker fixture used m1 as its controller and only Raft voter, with m2, m3 and m4 enrolled as workers. All four machines ran executable SHA-256 `3afa569c0006c47ec0207fe65a8f78d97b1081666d797e6fc015a4fc6c5cc3a3` built from the 1.2.0 workspace. The daemon resolved the workload image to `sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f`. Each worker exposed 1,750 millicores and 2,523,293,287 bytes of allocatable memory. The controller had neither of the test placement labels.

The candidate-manifest hash prefix at the Docker executable build was `1fd35145de`. The current manifest has prefix `5d9e6006b0` and includes subsequent deployment performance changes in `daemon/src/v3.rs`, `daemon/src/state/batch.rs` and `daemon/src/api/v2/batch.rs`. The earlier simulation's separate source fingerprint remains in its [build provenance](assets/VPOD-001/provenance.txt). The manifest recipe and current release-artifact verification scope are in [candidate inputs](../../../CANDIDATE.md).

The initial fillers left exactly 500 millicores free on each worker so the first generation placed one replica per worker. The driver removed those fillers before measuring the steady and surge totals. Each steady pod reported a 500-millicore and 512-MiB reservation against a 2-core and 1-GiB cap. Before the monitor released generation 2's HTTP readiness gate, the fourth pod had a live Docker container and remained unready. The public cluster read and the sum of pod reservations reported exactly 1.5 cores and 1,536 MiB at steady state and 2 cores and 2,048 MiB with the surge.

The second set of fillers reserved each eligible worker's remaining CPU and memory. Each filler ran one sleeping process. A Docker statistics snapshot during the saturated observation showed all six test containers at 0.00% CPU and 432–476 KiB memory use. Generation 3 requested 375 millicores and 384 MiB per pod with the same caps. Its first surge waited with the diagnostic `no machine has room: needs 0.375 CPU, 384Mi memory, 0 disk`. The first run reached this state and exited on a test-driver assertion that expected a different diagnostic. The repeat matched the server's actual capacity diagnostic.

On the repeat, 136 samples over 720.350 seconds showed the identical three generation 2 Docker container IDs, each ready, and one unallocated generation 3 surge. Every eligible worker reported zero available CPU and memory in every sample. The longest sample gap was 5.945 seconds. The Docker event audit found zero creates, starts, exits or removals for the service during the hold.

After filler removal began, generation 3 settled in 45.412 seconds. All three slots had a ready pod in every one of the 142 recovery samples. The read-only allocation snapshots retained the resources of each generation, including copies that were stopping.

| Generation 2 copies | Generation 2 reserved cores and MiB | Generation 3 copies | Generation 3 reserved cores and MiB | Combined reserved cores and MiB |
|---:|---|---:|---|---|
| 3 | 1.500 and 1,536 | 0 | 0 and 0 | 1.500 and 1,536 |
| 3 | 1.500 and 1,536 | 1 | 0.375 and 384 | 1.875 and 1,920 |
| 2 | 1.000 and 1,024 | 2 | 0.750 and 768 | 1.750 and 1,792 |
| 1 | 0.500 and 512 | 3 | 1.125 and 1,152 | 1.625 and 1,664 |
| 0 | 0 and 0 | 3 | 1.125 and 1,152 | 1.125 and 1,152 |

The delayed-exit case filled m2 with a single reservation of 1,750 millicores and 2,523,293,287 bytes. Docker recorded a normal exit 9.162 seconds after SIGTERM. While the process was running, the contender stayed unallocated and m2 reported zero available CPU and memory. Suspending the m2 daemon just before allowing exit preserved the same allocation at index 668 for two observations after Docker exit. The second observation was 1.188 seconds after the exit event. After the daemon resumed and confirmed release, the contender acquired the identical reservation at index 682. Removing it returned the machine to zero allocated CPU and memory.

Changing an occupied m2's placement label left its original container and ready pod at allocation index 710. A new workload requiring the former label stayed pending with a label diagnostic while m2 still had room for its reservation. Giving m3 the required label admitted the new workload there at index 720. The incumbent's Docker ID remained fixed and its event trace recorded zero lifecycle changes during the relabel.

With m4 unreachable, its 16-MiB local disk kept the pinned pod pending, even though m3 satisfied the same label. The pending reason named the original host and its local volume. Two independent 0.1-core/32-MiB pods reported their missing blue and red labels. Exactly two `capacity.needed` events arrived after the configured 30-second grace. They carried shortage IDs `sh-5` and `sh-6` and were emitted 32.753 and 32.767 seconds after their reported pending times. Another full grace interval yielded the same two events and no demand for the pinned disk. Restoring m4 placed the pinned pod on its original host at index 784, with the same volume ID and canary. Final cleanup left the sole controller and all three workers active, with no apps, pods or workload allocations.

- [Live rollout driver](../../helpers/resource_management/VPOD-001/live.py)
- [Initial live probe with the diagnostic assertion mismatch](assets/VPOD-001/live-rollout-probe.jsonl)
- [Docker CPU and memory use during the saturated hold](assets/VPOD-001/live-footprint.txt)
- [Live rollout status, effective pod fields, allocation indices and events](assets/VPOD-001/live-rollout.jsonl)
- [Full-capacity and recovery samples](assets/VPOD-001/live-samples.jsonl.gz)
- [Live rollout replay helper](../../helpers/resource_management/VPOD-001/live-replay.py)
- [Recomputed rollout totals and timing](assets/VPOD-001/live-checks.json)
- [Delayed exit, held confirmation and exact release](assets/VPOD-001/live-release.jsonl)
- [Relabeling, pending diagnostic and the later placement](assets/VPOD-001/live-relabel.jsonl)
- [Pinned-disk recovery, capacity events and final fixture health](assets/VPOD-001/live-demands.jsonl)

Run from the repository root in WSL on the [shared local fixture](../../helpers/shared/README.md) with the [one-controller and three-worker enrollment](../../helpers/networking/VNET-002/enroll-workers.sh).

```bash
set -euo pipefail
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238
base=docs/testing/1.2.0/daemon
export PYTHONPATH=sdk/python/src:$base/helpers/coordination
export PYTHONDONTWRITEBYTECODE=1
helper=$base/helpers/resource_management/VPOD-001
assets=$base/evidence/resource_management/assets/VPOD-001
python3 "$helper/live.py" rollout "$assets/live-samples.jsonl.gz" \
  2>&1 | tee "$assets/live-rollout.jsonl"
for phase in release relabel demands; do
  python3 "$helper/live.py" "$phase" 2>&1 | tee "$assets/live-$phase.jsonl"
done
python3 "$helper/live-replay.py" "$assets" | tee "$assets/live-checks.json"
```
