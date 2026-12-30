# VBOX-001 · every first command answers within a second

On 2026-12-30 all 120 starts gave the right reply within the limit of one
second. One after another the 95th percentile was 443 ms, with 20 at the same
time **855 ms**. The contents and the control were as required. It ran on one
EC2 machine at `9c7416fbb`, whose product code is that of `791e33558`. This
was attempt 2 of 3 in this round; attempt 1, on older code, missed the limit
and is below. The status table holds the verdict.

[Samples, steps, boot IDs, hashes and requests](assets/VBOX-001/third.txt) ·
[Fixture and commands](../../helpers/VBOX-001/README.md)

| Group | Replies | Load before | Median | p95 (rank) | Slowest | Limit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| In sequence, each removed after use | 100 of 100 | 4.25 | 431 ms | 443 ms (95) | 461 ms | 1,000 ms |
| Together, requests within 3.6 ms | 20 of 20 | 2.53 | 792 ms | **855 ms (19)** | 859 ms | 1,000 ms |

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
  that layer, 2.790 s after the call. The log shows the manifest, the
  configuration and the layer being fetched.

## Where the time goes

Median time from the request to each step, in milliseconds:

| | Folder | Disk | systemd starts the engine | Engine started | Guest's kernel | Create answered | Reply |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Alone | 39 | 50 | 57 | 93 | 165 | 406 | 431 |
| Among 20 | 120 | 143 | 195 | 233 | 323 | 734 | 792 |

Most of what is left comes from the guest's own boot, between its kernel and
the answer to create: 241 ms alone and 411 ms among 20.

## How far chance goes

One run has one group of 20, so its p95 is one sample. The author of the
faster start measured six more groups of 20 on the same type of machine and
the same product code, with extra time marks built in: p95 868, 874, 890, 903,
921 and 934 ms. **These are scratch runs, not evidence**, and the figures come
from [pull request 1084](https://github.com/nabedra/container-apps/pull/1084).

## Attempt 1: 20 at once missed the limit by 27 ms

The same day at `f630af204`, whose product code is that of `b21858253`. All
120 replies, the contents and the control were as required, but four of the
20 replies took longer than a second. [Output](assets/VBOX-001/second.txt)

| Group | Replies | Load before | Median | p95 (rank) | Slowest |
| --- | ---: | ---: | ---: | ---: | ---: |
| In sequence | 100 of 100 | 5.07 | 468 ms | 493 ms (95) | 519 ms |
| Together | 20 of 20 | 1.93 | 965 ms | **1,027 ms (19)** | 1,035 ms |

A middle guest of the 20 waited about 200 ms longer than one alone before
systemd began to start its engine. The start inside systemd took 127 ms
instead of 52 ms. In attempt 2 it took 42 ms instead of 36 ms. Between the two
attempts, pull request 1084 stopped waiting for systemd and moved the wait for
the disk beside the boot.

The check changed in one way: its timed command now also reads the guest's
uptime, for the table of steps. That can only add time.

## Run of 2026-12-29

At `46e0a0fa0`, on the same type of machine, p95 was 471 ms and 938 ms. Its
control failed on its own registry, which Docker 29 could not read.
[Output](assets/VBOX-001/run.txt), [result](assets/VBOX-001/done.json) and
[machine](assets/VBOX-001/ec2.json).

## Machine

One m8i.8xlarge with nested KVM (Intel Xeon 6975P-C, 32 vCPUs, 128 GB), Linux
7.0.0-1021-aws, systemd 259, Docker 29.1.3, a 210 GiB XFS volume on gp3. The
controller used integration doubles for the app runtime and the ingress and a
temporary release key, and was built with optimization. The machine sent
nothing while it measured. The check took 114 s, the machine 6.1 minutes and
$0.18. It ended, with no disk or object left.
