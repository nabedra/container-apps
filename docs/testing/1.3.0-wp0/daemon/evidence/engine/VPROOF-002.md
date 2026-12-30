# VPROOF-002 · Start and copy on EC2

**PASS** · 2026-12-29 · base `9717a5c2d` · probe `731160dbe` · adapter `a81e0db15`

One on-demand m8i.large in us-east-1, Ubuntu 24.04, Linux 7.0.0-1021-aws,
Xeon 6975P-C, two logical CPUs, 7,776 MiB, 60 GiB gp3. Initial load 1.86.
[Boto3 1.45.8 sent and received](assets/VPROOF-002/ec2.json)
`CpuOptions.NestedVirtualization=enabled`. The [host](assets/VPROOF-002/host.json)
exposed VMX and returned KVM API version 12 through `/dev/kvm`.
After 23 minutes the runner reported $0.06 and EC2 confirmed one instance
in state `terminated`. The 90-minute shutdown timer did not have to fire.

The [EC2 observations](assets/VPROOF-002/proof.jsonl) match the
[laptop run](assets/VPROOF-001/results.jsonl) on all four SHA-256 digests,
for `cloud-hypervisor`, `ch-remote`, `vmlinux` and `rootfs.ext4`.
[Cloud Hypervisor v55.0](https://github.com/cloud-hypervisor/cloud-hypervisor/tree/v55.0/LICENSES)
uses Apache-2.0 and BSD-3-Clause. The static engine's SHA-256 was
`ce7133bf535ed5a4e2a63ea1f26025445a5b1241f73ddfb81ff2fbcb2e803a59`.

| Milliseconds, 20 each | First | p95 | Maximum | p95 limit |
| --- | ---: | ---: | ---: | ---: |
| New machine | 138.0 | 138.0 | 141.7 | 1000 |
| Wake, 1 GiB | 27.8 | 58.8 | 68.5 | 1000 |
| Parent pause, 1 GiB | 425.0 | 125.8 | 425.0 | 1000 |
| Sleep, 1 GiB | 7653.2 | 600.6 | 7653.2 | — |
| Wake, 4 GiB | 155.9 | 180.9 | 196.5 | 1000 |
| Parent pause, 4 GiB | 32306.5 | 224.0 | 32306.5 | — |
| Sleep, 4 GiB | 34169.4 | 832.6 | 34169.4 | — |

The [same probe](../../helpers/VPROOF-001/proof.py) timed disk cloning through
the reply to `/bin/uname -sr` (`Linux 7.2.8+`). The last guest ran systemd as PID 1
and Docker reported active. Its offline BusyBox container printed `WP0_DOCKER_OK`
and exited 0. A missing image returned 1 with ENOENT and created no disk.
Writing and syncing 256 MiB on file-backed XFS took 3697.9 ms. A block-sharing
clone took 1.3 ms and compared equal.

One process at each size marked every 4 KiB page, changing 1 or 4 MiB before
each copy and sleep. Sleep included snapshot and engine exit. Wake included
the process's reply. Parent pause included snapshot, disk clone, resume and
the parent's reply. The parent slept before the child ran. All 40 cycles
preserved the process ID and expected state through wake and in both branches.
The guest checked all tagged pages after each timed reply. The engine logged
[960 read warnings across 12 CPU registers](assets/VPROOF-002/msr.txt).
This workload verified process state. It did not check every CPU register.

The first 1 GiB copy saved memory in RAM. The first 4 GiB copy wrote a 4.5 GiB
snapshot on XFS and paused the parent for **32.31 seconds**. The next 19 copies
at each size followed a wake and could share unchanged blocks. These 95th
percentiles describe that mix of work.

To repeat in an isolated Linux checkout, prepare the same `stage` directory as
[VPROOF-001](VPROOF-001.md). Use Python 3.11+ with boto3 1.45.8, the AWS CLI,
the test stack and a new private output directory. Set `SETTINGS_ROOT` to the
parent of the two Nabedra repositories that provide the AWS settings. The
[adapter](../../helpers/VPROOF-002/ec2.py) verifies the caller, runs the test
and checks the recorded observations after termination.

```sh
h=docs/testing/1.3.0-wp0/daemon/helpers
tar --sparse --owner=0 --group=0 -czf stage.tgz -C stage \
    cloud-hypervisor ch-remote vmlinux rootfs.ext4 SHA256SUMS
python3 -I "$h/VPROOF-002/ec2.py" "$SETTINGS_ROOT" stage.tgz --out ../ec2-proof
```
