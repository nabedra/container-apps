# EDGE-020: a pod larger than every machine is accepted and placed when a large machine joins

Observations only. First attempt, 2026-12-22.

## What was run, and where

- Product: `nca 1.2.3`, the release build of `dffcb3e0`, sha256
  `1634b1f4a24b1b24ae106b40d7e31ed963acc61711fefd9ca43a3bd2a7059389`, the same on all four machines. SDK: the branch's,
  at `41d4f2f8` (it differs from `dffcb3e0` only in how often its waits poll).
- Check: [`helpers/EDGE-020/`](../helpers/EDGE-020/) at `d74c0b1d`. Expectations, sizes, seeds and the start of the
  30 s are in [`expectations.md`](../helpers/EDGE-020/expectations.md), committed before the counted run.
- Where: on the laptop (16 CPUs, 24,033 MiB, kernel `6.18.58.1-microsoft-standard-WSL2`, Docker 29.1.3, Python
  3.14.4), not on a GitHub runner: the record has a bound of 30 s and needs a machine of 16 CPUs.
- Counted run: 2026-12-22, live part 23:00:01 to 23:00:28 UTC, then the 50 seeds and the disk case from 23:02:54 to
  23:33:24 UTC under `~/nca123/locks/timed.lock` (waited 146 s for it). 1-minute load 2.70 when the counted part
  started and 6.00 when it ended; at the joins 1.01 to 16.45, median 5.67.
- Control: 23:35:40 to 23:37:03 UTC, load 7.6 to 9.2.
- Cluster: Docker machines of the live fixture. `m1`, `m2`, `m3` are controllers, `m4` joins as a worker. Their
  `/var/lib/nca` is a tmpfs.

## Sizes: the record's cannot be made here

Capacity is measured from the machine's container limits and the host (`daemon/src/machine/facts.rs:109`), and the
laptop has 16 CPUs and 23 GiB. CPU was scaled by 1/2 and memory by 1/4, which keeps 1 : 4 : 8 between a small machine,
a large app and the joining machine.

| | Record | Run |
|---|---|---|
| 3 machines | 4 CPU, 8 GiB | 2 CPU, 2 GiB, 2 GiB disk (allocatable 1.75 CPU, 1,433 MiB, 1.8 GiB) |
| joining machine | 32 CPU, 64 GiB | 16 CPU, 16 GiB, 16 GiB disk (allocatable 15.75 CPU, 15,053 MiB, 14.4 GiB) |
| CPU app, memory app | 16 CPU, 32 GiB | 8 CPU (with 32 MiB), 8 GiB (with 0.1 CPU) |
| 6 small apps | | 1 pod each, 0.05 to 0.2 CPU, 32 to 128 MiB, per seed |

"Simulated cluster" and "3 VMs" were read as these Docker machines, `apps.deploy` as `cluster.deploy`, and `PodSpec`
CPU and memory as `reserved_cpu` and `reserved_memory`.

The record names no start for the 30 s. It was fixed before the run as the start of the `nca join` command. The
specification says "placed", the pass criteria say "ready"; "ready" is what was judged.

## Observations, sentence by sentence

Figures from [`assets/EDGE-020/product/`](assets/EDGE-020/product/); `summary.txt` there is the output of
`summarise.py`. 50 of 50 seeds, no seed stopped by an error, no call sent again.

**"a `cluster.deploy` with an app requesting 16 CPU, an app requesting 32 GiB and 6 small apps is accepted"** (at the
scaled sizes). Seen: 50 of 50 deploys returned a receipt, in 14 to 64 ms. 23 went to the leader (`m1` led in every
seed) and 27 to a follower. In all 1,977 samples from the deploy to the join both large pods had no machine and read
`pending`, with `no machine has room: needs 8 CPU, 32Mi memory, 0 disk on amd64` and
`no machine has room: needs 0.1 CPU, 8Gi memory, 0 disk on amd64`.

**"then join a machine with 32 CPU and 64 GiB: both large pods are ready within 30 s"** (16 CPU, 16 GiB). Seen in 50 of
50 seeds, each with `m4` removed before and joined anew (50 different machine ids):

| Seconds, over 50 seeds | min | median | max |
|---|---:|---:|---:|
| both large pods ready, from the start of `nca join` | 5.17 | 6.27 | **12.24** |
| the same, from the first sample that read `m4` `active` | 3.89 | 5.13 | 10.90 |
| `m4` first read `active`, from the start of `nca join` | 1.09 | 1.11 | 3.70 |
| both large pods read with a machine | 1.95 | 2.78 | 4.57 |
| committed `pod.ready` of the last one minus `machine.joined` | 4.03 | 5.11 | 10.87 |

The slowest were seed 1 (12.24 s, load 4.85 at the join), seed 13 (10.78 s, 2.14), seed 34 (9.39 s, 11.53) and seed 41
(8.00 s, 5.67). Samples were 0.2 s apart, the longest gap 0.39 s. In every seed both large pods ran on `m4`, with no
restart. No command but the join was sent; the check only read.

**"and no small pod changes machine or container."** Seen: all 300 small pods had the same pod id, machine, container
id, container `StartedAt` and restart count before the join and at the end of the window, and were still ready. No
Docker `create`, `start`, `die`, `stop`, `kill`, `restart`, `destroy` or `oom` event for a container of a small app on
any of the four machines inside any window. The windows, from the baseline before the join, lasted 16.1 to 23.2 s after
the join started, and 126.4 s in seed 49. The same streams hold the 300 creates and starts of the small pods before the
baselines and the 100 of the large pods inside the windows. **All 300 small pods ran on `m1`**: the scheduler packed
them on one machine in every seed, so no seed had small pods on `m2` or `m3`.

**"Live cluster of 3 VMs: an app requesting more memory than any VM is accepted by `apps.deploy`."** Seen: with the 3
machines alone (2 GiB each), an app asking 8 GiB was accepted (`d-1`); its pod had no machine and read `pending` in 73
samples over 15 s.

**"Negative control: a build that refuses pods larger than the largest machine at deploy fails."** Seen.
[`refuse-larger-than-largest.patch`](../helpers/EDGE-020/refuse-larger-than-largest.patch) on `dffcb3e0`, sha256
`3ae03dd8499779ba5dda614752f1b1e8cc99e313e59d992e05ac83b2ad35c10f`. Same check, same cluster, the live case, seed 0 and
the disk case. All three deploys were answered
`ValidationError: invalid: resources[..].reserved_memory: the pod is larger than every machine of the cluster`;
`live_accepted`, `accepted` and `disk_accepted` fail ([`assets/EDGE-020/control/`](assets/EDGE-020/control/)) and the
run exits 1. Seed 0's 8 apps had no pod afterwards.

**"Evidence: commit hash, seeds, command, and ... local run log."** Binary `dffcb3e0`, seeds 0 to 49, the commands under
"Rerun", logs in `assets/EDGE-020/`.

## The specification beyond the pass criteria

One run of each, not 50.

- **Disk** (`size` of local volumes). A machine's disk is the size of the filesystem of `/var/lib/nca`, so it can be
  smaller than a volume. An app with an 8 GiB local volume, more than the 1.8 GiB allocatable of each machine, was
  accepted; its pod stayed `pending` with no machine in 55 samples, `needs 0.1 CPU, 32Mi memory, 8Gi disk`. It was ready
  on `m4` 5.26 s after `nca join` started (load 5.68), and the 2 small pods did not move.
- **Capacity is no reason to refuse.** With 20 pods of 0.5 CPU on the 3 machines (9 ready, 11 without a machine,
  0.25 CPU free on each), one more 0.5 CPU app and an app of 8 CPU were both accepted and stayed `pending`.
- Not run, seen in the source while the run went on: a redeploy that **grows** an existing local volume beyond the free
  disk of the machine that holds it is refused with `conflict` (`daemon/src/state/deploy.rs:1150`). That is EDGE-024
  ("for a local volume, a size larger than the free disk of the machine that stores it (`conflict`)"), and reads against
  EDGE-020's "`apps.deploy` never rejects a deployment because of the cluster's current capacity".

## Harness faults and reruns

- The counted run and the control were each made once.
- The first start of the shake-out stopped before any check: `up.sh` named a variable `HERE`, which the sourced
  `live.sh` overwrites, so `nca init` was not called. Renamed; then the one shake-out (live case, seed 0, disk case,
  uncounted, no lock) passed every check.
- The first build of the control did not start: `~/nca123/bin/cg` refuses below 40 GB free on `C:` (23 GB then). It was
  built later, with the tools unchanged, when 52 GB were free.

## Not covered

- The record's sizes, and a simulated cluster.
- Small pods on more than one machine (see above).
- A joining controller; `m4` joined as a worker.
- A large or remote image: the pod image is a few MB from a registry on the same host, and its busybox layer was on
  `m4` already. The image itself was removed from `m4` between seeds.
- GPUs, which the specification does not name.

## Seen on the way

- On `m4` after it was removed and joined again, 21 times in 51 joins: `WARN network metering table was missing
  (unavailable: nft -j: exit 1: Error: No such file or directory ...); installed again`
  (`daemon/src/net/mod.rs:393`). What it means for the metering of that machine was not examined.

## Rerun

The product run (about 36 minutes; the script makes and removes its own cluster):

    export LIVE_PREFIX=nca-bl-edge020 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t8 NCA_BIN=$HOME/nca123/rel/nca-dffcb3e0
    bash docs/testing/1.2.2-backlog/helpers/EDGE-020/run.sh OUT_DIR
    python3 docs/testing/1.2.2-backlog/helpers/EDGE-020/summarise.py OUT_DIR

The negative control:

    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-020/refuse-larger-than-largest.patch ~/nca123/rel/mut-EDGE-020 dffcb3e0
    NCA_BIN=$HOME/nca123/rel/mut-EDGE-020 bash docs/testing/1.2.2-backlog/helpers/EDGE-020/run.sh OUT_DIR control

## Verdict

PASS. Every sentence of the pass criteria was observed, on live machines of the record's proportions:

- 50 of 50 seeds: a deploy of an app asking for more CPU than any machine, an app asking for more memory than any machine and 6 small apps is accepted (in 14 to 64 ms, through the leader and through followers), and both large pods read `pending` with no machine in 1,977 of 1,977 samples before the join;
- after a larger machine joins, both large pods are ready 5.17 to 12.24 s after the start of `nca join` (bound 30 s), with no command in between;
- 300 of 300 small pods keep their machine, container id, start time and restart count, and no machine has a Docker event for them;
- live, 3 machines: an app asking for more memory than any machine is accepted and stays `pending`;
- the build that refuses a pod larger than the largest machine answers `invalid` to the live case, to seed 0 and to the disk case, and fails.

Also run once: a local volume larger than any machine's disk is accepted, stays pending and is ready 5.26 s after the join.

Named: the laptop has 16 CPUs and 23 GiB, so the sizes are the record's scaled by 1/2 in CPU and 1/4 in memory (3 machines of 2 CPU and 2 GiB, a joining machine of 16 CPU and 16 GiB, apps of 8 CPU and of 8 GiB); a machine's capacity on 1.2 is what its container limits and the host give, and there is no simulated cluster. All 300 small pods were on one machine, where the scheduler packs them. The 30 s are counted from the start of the join command. Read from source, not run: growing an existing local volume beyond its machine's free disk is refused with `conflict` (`daemon/src/state/deploy.rs:1150`), which EDGE-024 asks for and this record's last sentence does not foresee.
