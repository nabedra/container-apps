# VBOX-018 · every sentence observed

On 2026-12-30 every sentence and the control were observed in one run. The
three transfers finished and each counter grew by what was sent. All 14 signed
windows matched the events to the millisecond.

[Passing run and hashes](assets/VBOX-018/second.txt) ·
[Machine](assets/VBOX-018/second-machine.txt) ·
[Fixture and commands](../../helpers/VBOX-018/README.md)

The product is `63f97d169`, the helpers are `6823b919b`. One EC2 m8i.2xlarge
with nested KVM (Ubuntu 26.04, Linux 7.0.0-1021-aws, systemd 259, Docker
29.1.3) built the programs and ran one controller. It cost $0.05 and nothing
was left. The app runtime and ingress are integration doubles. The guest, the
Linux firewall and its counters, the webhook and its signatures are real.

## Reservations

| Between these events | ms | Reserved / maximum cores | RAM in MiB | Pods | Disk in MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Placement to resize request | 30,453 | 1 / 4 | 4,096 | 1 | 20,480 |
| Resize request to asleep | 46,868 | 2 / 8 | 8,192 | 1 | 40,960 |
| Asleep to next placement | 30,031 | 0 / 0 | 0 | 0 | 40,960 |
| Next placement to removal | 30,674 | 2 / 8 | 8,192 | 1 | 40,960 |

| Sum | From the events | In the signed records |
| --- | ---: | ---: |
| Reserved core-ms | 185,537 | 185,537 |
| Reserved MiB-ms | 759,959,552 | 759,959,552 |
| Pod-ms | 107,995 | 107,995 |
| Disk MiB-ms, sleep included | 5,029,867,520 | 5,029,867,520 |

- The windows had no gap and no overlap. The largest difference in one window
  was 0 ms, against 25 ms allowed.
- The quota and the signed holdings were right at each of the five settled
  steps: 1 of 4 cores, 2 of 8 cores, disk only, 2 of 8 cores, nothing.
- All 14 records name `sb_000000000001`, `team=red`, `work=meter` and the
  machine labels `ingress=true`, `pool=west`. The run prints each one.
- The second request stayed pending for 30,026 ms with no machine, no disk, no
  quota use and no record.
- No record of any kind has a price or an unknown field. Nothing was left to
  deliver.

Control: the SDK accepted all 15 deliveries, 15 different batches, and refused
the copy with one changed byte.

## Transfers

Each moved 10,485,760 bytes once. The allowed growth is 10,485,760 to 11,534,336.

| Transfer | Counter | Growth in the signed records | Packets | Sent again |
| --- | --- | ---: | ---: | ---: |
| Upload to the outside | egress | 10,884,858 | 7,673 | 0 |
| Upload to the granted app | private | 10,884,912 | 7,674 | 0 |
| Download from the outside | ingress | 10,495,662 | 188 | 0 |

The signed growth equals the growth of `nca_meter` in the kernel, read right
before and after each transfer. The rest above 10 MiB is packet and HTTP headers. The
guest and both listeners reported no error.

## What changed since the failed run

- **The app upload was a product defect**, repaired by `0e7398e45`. The kernel
  told the guest to skip its gateway, and the guard on its cable then dropped
  every later packet to that app.
- **The download was the fixture.** The outside sender runs on the same host
  as the guest. Several CPUs handled its one connection, packets overtook each
  other and TCP sent some again. The meter rightly counts bytes on the wire.
  The fixture now gives that link one CPU (`rps_cpus` of `outside` is 4), as a
  network card does for one connection. The bounds did not change. Without
  this, a diagnosis on EC2 saw up to 379 segments sent again in one download.
- **The expected labels were incomplete.** The first machine is an ingress too.

## Seen besides

- **One window lasted 30,005 ms instead of 10 s.** It covers the 16.1 s in
  which the guest's 8 GiB were saved. The batch numbers go on without a gap, so
  the daemon closed no window in that time. Its quantities are exact and the
  next windows were on time. The daemon's log was not kept, so the cause is not
  proven. The state and the saved memory share one disk.
- **The engine reached its memory limit 156 times during that sleep** and was
  not killed (`oom_kill` 0, unit result success).

## Earlier attempt

**2026-12-29, FAIL** at `ee860a6f6` on WSL Ubuntu. [Output](assets/VBOX-018/run.txt).
All 17 windows matched. The download counted 12,050,062 bytes, the app upload
stopped at 2,076,300, and the check expected only `pool=west`. Signatures, the
changed byte, prices, the pending request and the external upload passed.
