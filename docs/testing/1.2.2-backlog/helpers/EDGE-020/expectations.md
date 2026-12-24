# EDGE-020: expectations, written before the first run

## How capacity is measured, and the sizes

At `dffcb3e0` a machine's capacity is measured, not set (`daemon/src/machine/facts.rs`, `measure_local`): CPU is the
smallest of the online CPUs, the CPUs the process may run on and the cgroup `cpu.max`; memory is the smaller of
`MemTotal` and the cgroup `memory.max`; disk is the size of the filesystem of `/var/lib/nca`. No setting raises it.
`allocatable` is that minus 250m CPU, 512 MiB + 5 % of memory and 10 % of disk.

So a Docker machine has the size its container is given, up to the laptop (16 CPUs, 23 GiB). A machine of 32 CPU and
64 GiB cannot be made. The sizes are scaled, one factor per dimension, so that every ratio of the record inside a
dimension is kept (small machine : large app : joining machine = 1 : 4 : 8):

| | The record | Run here | Factor |
|---|---|---|---|
| 3 machines | 4 CPU, 8 GiB | 2 CPUs (`--cpus 2`), 2 GiB (`--memory 2g`), `/var/lib/nca` a 2 GiB tmpfs | CPU 1/2, memory 1/4 |
| joining machine | 32 CPU, 64 GiB | 16 CPUs, 16 GiB, 16 GiB tmpfs | the same |
| the CPU app | 16 CPU | `reserved_cpu=8`, `reserved_memory="32Mi"` | 1/2 |
| the memory app | 32 GiB | `reserved_memory="8Gi"`, `reserved_cpu=0.1` | 1/4 |
| 6 small apps | (not said) | 1 pod each, CPU 0.05 to 0.2, memory 32 to 128 MiB | |
| the local volume (SPEC only) | (not said) | `size="8Gi"`: 4 times a small machine's tmpfs, half the joining one's | |

The check reads `capacity` and `allocatable` of every machine from the API and fails if the CPU app does not exceed the
allocatable CPU of each of the three, the memory app their allocatable memory, the volume their allocatable disk, or if
the joining machine cannot hold them.

## Names of the record on 1.2

From the reading table of `docs/testing/1.2.2-backlog/README.md`: `PodSpec` CPU and memory are `reserved_cpu` and
`reserved_memory` of `App`; `apps.deploy` is `cluster.deploy`; a persistent volume local to a machine is `Volume` of
type `local`. Not covered by any table: "simulated cluster" and "3 VMs" (Docker machines of the live fixture, 3
controllers, as `briefs/INPROCESS.md` of this run decides), and the machine sizes (above).

## Seeds

50 seeds, 0 to 49. For seed `s`, `random.Random("edge020-s")` chooses:

1. the CPU (0.05, 0.1, 0.15, 0.2) and memory (32, 64, 96, 128 MiB) of each of the 6 small apps;
2. the order of the 8 apps inside the one `cluster.deploy`;
3. the controller the deploy is sent to (m1, m2, m3);
4. the wait between "6 small pods ready" and the join (0 to 10 s);
5. the controller that issues the join token and is named by `--peer` (m1, m2, m3).

The joining machine is always `m4`, a worker, removed after each seed (drain, remove) and joined again in the next; its
copy of the pod image is removed between seeds.

## The 30 s

Counted **from the start of the `nca join` command** on the joining machine (the earliest instant that can be meant;
the token is issued before it) until the first sample in which both large pods read `ready` on `m4`. Samples every
0.2 s. Also reported: the same instant counted from the first sample that reads `m4` as `active`. No command other than
the join is sent between the deploy and the end of the seed's observation.

Window of observation: from the baseline (read just before the join, with both large pods still without a machine) to
the later of 10 s after both large pods are ready and 15 s after the join started. Seed 49, the last, is held 120 s
after ready. A large pod not ready after 90 s ends the seed's wait.

## Checks

| Check | Holds when |
|---|---|
| `sizes` | the sizes read from the API give the relations above |
| `accepted` | each of the 50 `cluster.deploy` calls (2 large + 6 small apps) returns a receipt; no `invalid`, no other error |
| `pending` | in every sample from the deploy to the join, both large pods have no machine and state `pending` |
| `small_ready` | the 6 small pods are ready on m1 to m3 before the join |
| `ready_30s` | both large pods are ready on `m4` at most 30.0 s after the join command started, in each of the 50 seeds |
| `no_move` | for each small app: same pod id, machine, container id, container `StartedAt` and restart count at the baseline and at the end of the window, still ready at the end, and no Docker `create`, `start`, `die`, `stop`, `kill`, `restart`, `destroy` or `oom` event for a container of a small app on any of the four machines inside the window |
| `events_seen` | the event streams are alive: each seed has a `create` for every small app before the baseline and one for every large app on `m4` inside the window |
| `live_accepted` | 3 machines only: `cluster.deploy` of an app that asks for 8 GiB (more than the capacity of any of them) returns a receipt |
| `live_pending` | its pod has no machine and reads `pending` for 15 s |

SPEC only (not in the pass criteria, reported beside them):

| Check | Holds when |
|---|---|
| `full_accepted` | on a cluster with no room left (20 pods of 0.5 CPU), a further deploy is accepted, and so is one of an app with `reserved_cpu=8` |
| `disk_accepted`, `disk_pending` | an app with an 8 GiB local volume is accepted and its pod stays without a machine |
| `disk_ready_30s`, `disk_no_move` | after `m4` joins it is ready there within 30 s of the join command, and 2 small pods do not move |

An answer `503` that names no leader, or an `UnavailableError` of the SDK, is sent again for up to 30 s; every such
retry is counted and reported.

## Negative control

`refuse-larger-than-largest.patch`: apply refuses (`invalid`) a pod whose CPU, memory or local volume size is above the
largest allocatable of the cluster's machines. Same cluster, the `live` part, seed 0 and the disk case. Expected:
`live_accepted` and `accepted` fail.

## Where and load

On the laptop: the record bounds a time (30 s) and needs a machine of 16 CPUs, more than a runner has. The seeds and the
disk case run under `flock ~/nca123/locks/timed.lock`, after a wait (inside the lock, at most 30 minutes) for a 1-minute
load below 8.
