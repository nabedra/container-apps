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
