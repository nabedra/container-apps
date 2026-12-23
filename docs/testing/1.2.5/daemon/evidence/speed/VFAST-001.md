# VFAST-001: a pod is ready in 200 ms when the image is on the machine

[Rubric](../../rubrics/speed.csv). First check, on the commit that ships, 2026-12-23. Expectations:
[EXPECTED.md](../../helpers/VFAST-001/EXPECTED.md), committed with the scripts in `6b75d705` before any run.

**The laptop was not quiet, and the control of this record was not run.** Other sessions ran compilers,
Java model checkers, database processes and up to about 70 containers while the samples were taken. The
1.2.4 control was stopped before it began (08:52 UTC): `C:` had 32 GB free, under the 35 GB the run's rules
ask for, the next timed check was due to go ahead at 09:12, and the control needs at least 25 minutes.

## What ran

| | Under test |
|---|---|
| Product commit | `release/1.2.5` at `982a4fc9` |
| Binary SHA-256 | `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` |
| Part (1) counted: `uptime` load | 7.41, 10.82, 12.80 (08:07:02) to 22.20, 15.75, 14.29 (08:10:42) |
| Part (1) 1-minute load, 5 s samples | 7.5 to 22.2, 41 of 42 at 8 or more; a compile process in 26 |
| Part (2) counted: `uptime` load | 7.75, 10.00, 11.91 (08:18:46) to 17.00, 11.79, 10.93 (08:32:30) |
| Part (2) 1-minute load, 5 s samples | 4.4 to 21.6, 78 of 155 at 8 or more; a compile process in 84 |

One cluster of 3 machine containers (4 CPUs, 4 GiB, all controllers, ingress on m1) started with
`nca setup` and `nca join`. Pods had their network from nca (`NetworkMode` `none`, label `nca.ip`).
Part (1) is the 210 samples of [VSTART-001](../../../../1.2.4/daemon/evidence/start/VSTART-001.md).

## Result (nearest rank, seconds)

| | samples | min | p50 | p95 | p99 | max | over 0.200 s | over 0.400 s |
|---|---|---|---|---|---|---|---|---|
| (1) first deploy | 210 | 0.338 | **0.713** | **5.716** | 9.025 | 9.044 | 210 | 185 |
| (2) one more pod | 70 | 0.243 | **0.359** | **1.695** | 2.965 | 2.965 | 70 | 34 |
| Control 1.2.4 | not run | | | | | | | |

No sample of either part is at or under 0.200 s. In part (2), the 11 counted repetitions that began below a
load of 6 had a minimum of 0.243 s and a median of 0.327 s. No part of the run was free of the other
sessions' work, so what 1.2.5 does on an idle laptop is not observed.

## Tester's reading, sentence by sentence

| Sentence of the pass criteria or specification | Observed |
|---|---|
| Healthy cluster of 3 machines with room, image on every machine, no health check | True: 3 active controllers before and after each part |
| (1) 5 warm-ups, 70 repetitions of `scale=3`, 210 samples | True |
| (1) p50 at most 0.200 s | **False: 0.713 s** |
| (1) p95 at most 0.400 s | **False: 5.716 s** |
| (2) an app ready for 10 s at `scale=1` goes to 2 and back, 5 warm-ups and 70 repetitions | True: at least 10.15 s at one ready pod before every one; the first pod's container was never replaced, one new container each time |
| (2) p50 at most 0.200 s | **False: 0.359 s** |
| (2) p95 at most 0.400 s | **False: 1.695 s** |
| The time includes the call and ends at the event's arrival | True by construction; the call took 27 ms (1) and 12 ms (2) at the median |
| An HTTP GET to every pod on receipt of Ready answers 200; never Ready before the port accepts | True: 210 of 210 and 70 of 70, warm-ups 15 of 15 and 5 of 5 |
| Before every repetition of (1) no container of the app exists | True, 75 of 75 |
| No container or network sandbox that belongs to no deployed app; nothing prepared | True apart from one over-count of the check, below: before the first deploy each machine held only the ingress's two containers (m1), no veth but its own and no pod directory, and none of the 75 observations showed another container, namespace file, veth or pod directory |
| At the end every pod has the CPU limit it declared, read from its cgroup | True: 5 of 5 pods `cpu.max` `25000 100000`, declared `max_cpu` 0.25 |
| Report min, p50, p95, p99, max of each part | Table above |
| Control reports p50 above 0.200 s in both parts | **Not observed** |
| Load below 8 at the start of each counted part | True: 7.41 and 7.75 |

**The over-count.** As `EXPECTED.md` words it, 25 of the 75 observations show "something of no app". In each
it is one line: `lsns` lists namespace `4026531833` with 0 processes (on m1 25 times, on m3 once). That is
the laptop's own network namespace (the same inode as `/proc/self/ns/net` on the WSL host, the kernel's
fixed number for the first one), seen from inside a machine container. It is no sandbox. The raw data is
in `inventory.json.gz`.

**The observer can see a sandbox.** In VSTART-001's 1.2.3 control the same code reported namespace files of
removed containers under `/run/docker/netns` before 74 of 75 repetitions (`inventory-1.2.3.json.gz`).

## Also

- A pod is created without its CPU limit and gets it when Ready (`daemon/src/docker.rs:1268`,
  `daemon/src/machine/reconciler.rs`, `due_cpu_limit`), so the start itself runs unlimited. The record asks
  only for the limit at the end.
- In a trial before the counted run (not evidence, load 12 to 18) the leader moved from m1 to m3 with
  nothing done to the cluster.

## Not covered

The 1.2.4 control, and any sample on an idle laptop. One image. A client on a follower.

## Run it again

On Linux with Docker, `nca-live-machine:1`, `registry:2.8.3`, `caddy:2.11.3`, `caddy:2.10.2`,
`coredns/coredns:1.13.1`, `172.31.236.0/24` free and the three binaries under `~/nca127/rel/`:

```bash
bash docs/testing/1.2.5/daemon/helpers/VFAST-001/driver.sh <empty directory>
```

It runs 1.2.5 (parts 1 and 2), VSTART-001's 1.2.3 control and the 1.2.4 control, in that order.
Assets: [final](assets/VFAST-001/final/); part (1)'s samples, logs, Docker events and journals are with
[VSTART-001](../../../../1.2.4/daemon/evidence/start/assets/VSTART-001/final/under-test/).

## Second run, on a quiet laptop

2026-12-23, one run of each of the three builds, no part run twice. This is the rerun the rules allow and the
first used attempt of VFAST-001. Expectations and readings: [second/EXPECTED.md](../../helpers/VFAST-001/second/EXPECTED.md),
committed before the run (`8c36af64`; `5fa07c13` then removed an extra Windows CPU reading of mine that could
not work). One trial of part a (1 warm-up, 2 repetitions) ran between the two, under load: not evidence.

### Changes to the first run's check

1. A machine's own network namespace (PID 1) and those of the two ingress containers are excluded, and printed.
2. A strict wait before the first cluster and before every counted part (`second/quiet_wait.py`), in place of
   the load-below-8 wait at those points. A 5 s sampler replaces the old state dump at counted start and end.
3. More written down: journals checked for suppressed lines, wall times of part (2)'s counted part, a table of
   send and Ready times ([report.py](../../helpers/VFAST-001/second/report.py), run afterwards).

### The flagged namespace is not a machine's own

The correction was written for "a machine's own network namespace". The flagged one is `4026531833` with 0
processes: the laptop's own namespace. The machines' are `4026532346`, `4026532453` and `4026532560` in this
run, and the ingress containers use host networking, so theirs is their machine's. **The ordered exclusion
removes nothing that was flagged.** In this run the laptop's namespace was flagged before 2 of 75 repetitions of
1.2.5 (run.log index 39 and 67, both on m1). Nothing else was flagged in any of the 75.

### What ran

| | Under test | VSTART-001's control | VFAST-001's control |
|---|---|---|---|
| Product commit | `release/1.2.5` `982a4fc9` | `main` `e7db1b6f` (1.2.3) | `release/1.2.4` `573ac3c5` |
| Binary SHA-256 | `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` | `e37f45a143efafdc87c49a6d68e70d4a1b56b6089fe4b33ceb55aa6fe0237273` | `33d38c52264dcb6ea986c9f5709dab88b1689d3fde3d10c2d64c1ab058fbaa0f` |

### Result (nearest rank, seconds)

| Build, part | samples | min | p50 | p95 | p99 | max | over 0.200 | over 0.400 | over 1.000 |
|---|---|---|---|---|---|---|---|---|---|
| 1.2.5 (1) | 210 | 0.235 | **0.259** | 0.308 | 0.367 | 0.374 | 210 | 0 | 0 |
| 1.2.5 (2) | 70 | 0.192 | **0.213** | 0.228 | 0.258 | 0.258 | 66 | 0 | 0 |
| 1.2.3 (1) | 210 | 0.664 | 0.879 | 2.821 | 2.852 | 3.584 | 210 | 210 | 88 |
| 1.2.4 (1) | 210 | 0.559 | 0.811 | 1.330 | 1.383 | 1.416 | 210 | 210 | 99 |
| 1.2.4 (2) | 70 | 0.391 | 0.494 | 0.590 | 0.631 | 0.631 | 70 | 68 | 0 |

### Load beside the counted parts

| Part | from, to | load at start, end | highest in 5 s samples | disturbed |
|---|---|---|---|---|
| 1.2.5 (1) | 11:05:01, 11:06:04 | 1.35, 10.45 | 10.58 | **yes**: above 8 from 11:05:39 to 11:06:04 |
| 1.2.5 (2) | 11:09:35, 11:22:23 | 1.57, 0.77 | 2.24 | no |
| 1.2.3 (1) | 11:25:50, 11:29:15 | 1.06, 7.91 | 4.67 | no |
| 1.2.4 (1) | 11:32:32, 11:35:08 | 0.78, 7.47 | 8.21 | **yes**: above 8 from 11:34:41 to 11:34:46 |
| 1.2.4 (2) | 11:38:13, 11:51:53 | 0.46, 1.10 | 2.77 | no |

No compiler or model checker appears in any sample of a counted part, and the only container of others (an idle
builder) stayed at or under 0.003 cores. The load above 8 is the check's own work: the one sample of 1.2.5 (1)
that names running processes shows 48 `nginx` (three pods, a worker for each of 16 CPUs).

Every strict wait ended quiet: 121 s before the first cluster, then 1,417 s (another project was compiling),
122 s, 122 s, 132 s and 122 s before the five counted parts.

### Tester's reading, sentence by sentence

| Sentence | Observed |
|---|---|
| Healthy cluster of 3 machines with room, image on every machine, no health check | True: 3 active controllers before and after each part, m1 leader throughout |
| (1) 5 warm-ups, 70 repetitions of `scale=3`, 210 samples | True |
| (1) p50 at most 0.200 s | **False: 0.259 s** |
| (1) p95 at most 0.400 s | True: 0.308 s |
| (2) an app ready for 10 s at `scale=1` goes to 2 and back, 5 warm-ups and 70 repetitions | True: at least 10.12 s before every one; one new container each time, the first never replaced |
| (2) p50 at most 0.200 s | **False: 0.213 s** (4 of 70 at or under 0.200 s) |
| (2) p95 at most 0.400 s | True: 0.228 s |
| The time includes the call and ends at the event's arrival | True by construction; the call took 15 ms (1) and 7 ms (2) at the median |
| GET to every pod on receipt of Ready answers 200; never Ready before the port accepts | True: 210 of 210 and 70 of 70, warm-ups 15 of 15 and 5 of 5 |
| Before every repetition of (1) no container of the app exists | True, 75 of 75 |
| No container or network sandbox that belongs to no deployed app | **Flagged in 2 of 75 with the ordered exclusion**, each time only the laptop's own namespace; anything else 0 of 75. The same observer flagged left-over namespace files before 73 of 75 repetitions of both controls |
| Nothing is prepared for an app that is not deployed | True as observed: baseline holds the two ingress containers only; 225 container creates, none before its send |
| At the end every pod has the CPU limit it declared | True: 5 of 5 `cpu.max` `25000 100000`, declared `max_cpu` 0.25 |
| Report min, p50, p95, p99, max of each part | Table above |
| Control p50 above 0.200 s in both parts | True: 0.811 and 0.494 s |
| Load below 8 at the start of each counted part, no compile job | True: 1.35 and 1.57 |

### The 10 slowest samples of each part of 1.2.5 (UTC, the machines' journal time)

`rep` is the counted repetition (as in `samples.csv`); in `run.log` it is `rep` + 5, and in part (1) the app is
`vs-` that number.

| (1) rep | sent | Ready | s | machine | | (2) rep | sent | Ready | s | machine |
|---|---|---|---|---|---|---|---|---|---|---|
| 11 | 11:05:12.940 | 11:05:13.314 | 0.374 | m3 | | 45 | 11:17:58.863 | 11:17:59.121 | 0.258 | m2 |
| 11 | 11:05:12.940 | 11:05:13.310 | 0.370 | m2 | | 12 | 11:11:57.122 | 11:11:57.352 | 0.230 | m2 |
| 11 | 11:05:12.940 | 11:05:13.307 | 0.367 | m1 | | 69 | 11:22:22.292 | 11:22:22.520 | 0.229 | m2 |
| 0 | 11:05:02.214 | 11:05:02.553 | 0.339 | m3 | | 46 | 11:18:09.866 | 11:18:10.094 | 0.228 | m2 |
| 0 | 11:05:02.214 | 11:05:02.536 | 0.322 | m1 | | 31 | 11:15:24.798 | 11:15:25.024 | 0.226 | m2 |
| 0 | 11:05:02.214 | 11:05:02.530 | 0.316 | m2 | | 61 | 11:20:54.734 | 11:20:54.960 | 0.226 | m2 |
| 8 | 11:05:09.536 | 11:05:09.851 | 0.315 | m2 | | 29 | 11:15:02.928 | 11:15:03.154 | 0.225 | m2 |
| 8 | 11:05:09.536 | 11:05:09.850 | 0.314 | m3 | | 35 | 11:16:09.139 | 11:16:09.364 | 0.225 | m2 |
| 2 | 11:05:04.017 | 11:05:04.331 | 0.314 | m3 | | 8 | 11:11:13.434 | 11:11:13.658 | 0.224 | m2 |
| 2 | 11:05:04.017 | 11:05:04.326 | 0.309 | m1 | | 1 | 11:09:56.995 | 11:09:57.219 | 0.223 | m2 |

**The journals say nothing about them**: `nca` at its default log level wrote no line on any machine inside any
counted part, of any build. None was suppressed by journald. The Docker events give one split, at the median:

| | send to (last) container create | create to (last) Ready |
|---|---|---|
| 1.2.5 (1) | 0.082 s | 0.184 s |
| 1.2.5 (2) | 0.053 s | 0.158 s |
| 1.2.4 (1) | 0.228 s | 0.668 s |
| 1.2.4 (2) | 0.070 s | 0.425 s |

### Also, and not covered

- One `failed to send a heartbeat` warning on the 1.2.5 leader at 10:58:40, during a wait while others compiled.
- Not covered: a runner, another image, a client on a follower. Load outside WSL (Windows) is not observed.

Assets: [second](assets/VFAST-001/second/); part (1)'s samples, events and journals of 1.2.5 and 1.2.3 are with
[VSTART-001](../../../../1.2.4/daemon/evidence/start/assets/VSTART-001/second/). To run it again:
`bash docs/testing/1.2.5/daemon/helpers/VFAST-001/second/driver.sh <empty directory>`.
