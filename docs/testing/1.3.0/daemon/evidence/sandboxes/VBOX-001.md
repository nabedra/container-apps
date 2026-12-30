# VBOX-001 · twenty at once miss the limit by 27 ms

On 2026-12-30 all 120 starts gave the right reply, and the contents and the
control were as required. One after another the 95th percentile was 493 ms.
With 20 at the same time it was **1,027 ms, above the limit of one second**.
It ran on one EC2 machine at `f630af204`, whose product code is that of
`b21858253`. This was attempt 1 of 3 in this round. The status table holds
the verdict.

[Samples, boot IDs, hashes and requests](assets/VBOX-001/second.txt) ·
[Fixture and commands](../../helpers/VBOX-001/README.md)

| Group | Replies | Load before | Median | p95 (rank) | Slowest | Limit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| In sequence, each removed after use | 100 of 100 | 5.07 | 468 ms | 493 ms (95) | 519 ms | 1,000 ms |
| Together, requests within 3.1 ms | 20 of 20 | 1.93 | 965 ms | **1,027 ms (19)** | 1,035 ms | 1,000 ms |

Four of the 20 replies took longer than a second.

- **Size.** Each guest asked for 1 CPU, 3 GiB of memory and an 8 GiB disk, so
  the 20 asked for 20 CPUs and 60 GiB. The machine offers 31.75 CPUs and 117
  GiB to workloads. With all 20 running, 107.5 GiB of its memory was free.
- **What is timed.** From the create call of the Python SDK to the complete
  reply of a command that printed a unique marker as root. The default image
  was already on the machine, and all boot IDs differ from each other and
  from the host's.
- **Contents**, in one guest of each group: Ubuntu 24.04, systemd as PID 1, a
  service that root enabled and started, Git, Python, Node, a page rendered
  in Chromium, the marker of a cron job and Docker's hello-world.
- **Negative control.** Docker did not have the image. The registry held its
  layer back for 2.000 s inside the call. The command then read the file from
  that layer, 2.791 s after the call. The log shows the manifest, the
  configuration and the layer being fetched.

## Where the time goes

From the times at which systemd started each engine, compared with the
guests that started alone, a middle guest of the 20 lost about

- 200 ms before systemd began to start its engine,
- 75 ms while systemd started it (127 ms instead of 52 ms),
- 240 ms from there to the reply, which is the boot and the first command.

The run of 2026-12-29 at `46e0a0fa0` gave 471 ms and 938 ms on the same type
of machine. Since then the engine has its own user and device nodes, handed
over by an extra program at each start, new memory limits and a changed
hypervisor, and the default image changed. This run does not show which of
them costs the time, nor how much of the difference is chance: each run has
one group of 20.

The control of that first run failed on its own registry, which Docker 29
could not read. [Output](assets/VBOX-001/run.txt), [result](assets/VBOX-001/done.json)
and [machine](assets/VBOX-001/ec2.json) of that run.

## Machine

One m8i.8xlarge with nested KVM (Intel Xeon 6975P-C, 32 vCPUs, 128 GB), Linux
7.0.0-1021-aws, systemd 259, Docker 29.1.3, a 210 GiB XFS volume on gp3. The
controller used integration doubles for the app runtime and the ingress and a
temporary release key, and was built with optimization. The machine sent
nothing while it measured. The check took 138 s, the machine 6.3 minutes and
$0.19. It ended, with no disk or object left.
