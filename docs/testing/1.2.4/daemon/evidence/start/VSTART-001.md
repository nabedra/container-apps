# VSTART-001: a pod ready within 1 second when the image is on the machine

[Rubric](../../rubrics/start.csv). First check, one full run and one control run on 2026-12-21/22 (UTC).
Expectations: [EXPECTED.md](../../helpers/VSTART-001/EXPECTED.md), committed with the script in `ede3061d`
before the first counted run.

## What ran

| | Under test | Control |
|---|---|---|
| Product commit | `release/1.2.4` at `7844ffaf` (1.2.4) | `main` at `e7db1b6f` (1.2.3) |
| Binary SHA-256 | `bdbfed920e6858b33983b1a96d9071bd7e3fee92eddd47ea67e33db092c1ffaa` | `e37f45a143efafdc87c49a6d68e70d4a1b56b6089fe4b33ceb55aa6fe0237273` |
| `uptime` load at start of counted part | 7.78, 5.40, 4.90 (23:53:26) | 5.06, 5.80, 5.36 (00:00:38) |
| `uptime` load at end of counted part | 8.40, 6.46, 5.35 (23:55:36) | 5.81, 6.43, 5.74 (00:04:13) |

The same `run.sh` and `measure.py` at the same commit, the same parameters, and the SDK of this branch
(it talks to the 1.2.3 daemon). Each part: a fresh cluster of 3 machine containers (4 CPUs, 4 GiB,
all controllers), 5 warm-ups, 70 counted repetitions, image `nginx@sha256:0616b208…b1c5` (the manifest
of PERF-011) from a registry on the cluster's network.

## Result (210 samples each, nearest rank, seconds)

| | min | p50 | p95 | p99 | max | over 1.000 s |
|---|---|---|---|---|---|---|
| 1.2.4 | 0.506 | 0.684 | **0.968** | 1.078 | 1.126 | 7 of 210 |
| 1.2.3 control | 0.691 | 1.043 | **3.219** | 3.625 | 3.658 | 107 of 210 |

The margin under the bound is 32 ms. The p95 is rank 200, so 10 samples may exceed the bound and 7 did.
They come from 4 repetitions (counted 5, 56, 61, 65 from 0).

## Tester's reading, sentence by sentence

| Sentence of the pass criteria or specification | Observed |
|---|---|
| 3 machine containers, 4 CPUs and 4 GiB, release build | True |
| Load below 8 at the start of each counted part | True: 7.78 and 5.06 |
| Nothing else running on the laptop | **False, strictly.** See "What else ran" |
| Image present and no app container before every repetition | True, 75 of 75 in each part (no app container of any app) |
| 5 warm-ups, 70 counted, watch opened before the deploy, remove, wait until gone | True |
| 210 samples from send to event arrival on a monotonic clock in one process | True |
| p95 at most 1.000 s (95% of pods Ready within it, the deploy call included) | True: 0.968 s; 203 of 210 are at most 1.000 s |
| Report min, p50, p95, p99, max | Table above |
| No sample discarded, a pod not Ready within 30 s counts as 30 s | True; none reached 30 s |
| An HTTP GET on receipt of each Ready answers 200 | True, 210 of 210 (warm-ups 15 of 15); control the same |
| A pod is never reported Ready before its port accepts connections | True as far as the GET sees: it left 3.8 ms (p50), 27 ms (p95), 76 ms (max) after the event and was answered 13 ms (p50), 89 ms (max) after it. A shorter gap than that is not observed |
| No image pull event on any machine during the counted part | True: 0 (also 0 during warm-ups). The recorder saw the `docker pull` made afterwards on each machine |
| No container created for the app before the deploy arrives | True: 225 creates, 3 per app, the earliest 81 ms after its send; no other container was created |
| Pods spread over the machines, no health check, healthy cluster with room | True: 3 machines in every counted repetition; 3 active machines before and after |
| Control reports p95 above 1.000 s | True: 3.219 s |
| Commit hashes, binary SHA-256, load, 210 samples of each build, script and log | [assets](assets/VSTART-001/) |
| Whole check under 45 minutes | True: 23:52:32 to 00:04:16 UTC plus teardown, under 12 minutes (22 counting from the first launch) |

## What else ran

- A `rustc` compiling the `nca` crate (about 500% CPU) was running while the 1.2.4 cluster was set up
  and at the start of its counted part: seen at 23:52:32 and 23:53:25, gone at 23:53:30. It started
  before `quiet on`, which stops new builds only, and the script waits for the load, not for compilers.
  It overlapped at most the first seconds of the counted part. No compiler was seen in the rest of that
  part or in the control (samples every 5 s). It could add time to the build under test, not remove it.
- The cluster `nca-bl-edge022-*` of another run was up in both parts, its three machines at 7 to 13%
  CPU each before the start, with its `check.py` running. An idle `buildx` container too.
- The load rose above 8 inside the counted parts (41 of 70 repetitions of 1.2.4, 19 of 70 of the
  control; highest 9.80 and 9.63). The record bounds the load at the start only.

## What in the harness could add or hide time

Could add time:

- After a pod's Ready, the client reads the app's pods from the API and a `curl` runs on the machine,
  while the other pods of the app may still be starting.
- `docker events` ran on each machine; the host was sampled with `ps` every 5 s.
- Repetitions run back to back, so a deploy can meet the end of the previous removal.

Could hide time, against what a user may see:

- The client's connection was already open and its version check done: no sample holds a TCP and TLS
  connect of a new process. With a 32 ms margin this matters.
- The client talked to the leader (m1), on the same host as the cluster: no forwarding by a follower and
  no network delay.
- The checks before each repetition (`docker image inspect`, which the record asks for, and `docker ps`)
  run just before the send.

## Not covered

One image (nginx) on one laptop. No GET from a machine other than the pod's. No client on a follower,
no first connection of a new client. The 30 s cap was never reached, so that path of the script did not
run.

## Harness events

- The trial before `EXPECTED.md` had 3 repetitions. Two earlier trial launches ended before any
  repetition (wrong machine image name).
- The first launch of the counted run at 23:42 never started: the launching shell ended before the
  detached process did. No cluster, no sample, empty log. Launched again at 23:52. No counted part was
  run twice.

## Run it again

On Linux with Docker, with `nca-live-machine:1`, `registry:2.8.3`, `caddy:2.10.2` and
`coredns/coredns:1.13.1` present and `172.31.236.0/24` free, from the repository root:

```bash
h=docs/testing/1.2.4/daemon/helpers/VSTART-001
bash $h/run.sh a <release binary under test> <out>/a
bash $h/run.sh c <release binary of 1.2.3> <out>/c
bash $h/cluster.sh host-images-down
```

Each part writes `metrics.json`, `samples.csv`, `repetitions.json`, `run.log`, the Docker events and the
journals to its directory. The host snapshots in `assets` (`host-before.txt`, `host-during.txt`) were
taken beside the script.

## Second run: the same check with nothing of this run active

One run of the build under test and one of the control on 2026-12-22 (UTC), no part run twice. The
record's attempt 1 of 2. The first run above stands as it was. `run.sh`, `cluster.sh` and `measure.py`
are unchanged since `ede3061d`; `EXPECTED.md` has one added line, committed in `41ac99a2` before the run.

| | Under test | Control |
|---|---|---|
| Product commit | `release/1.2.4` at `12af2d56` (1.2.4) | `main` at `e7db1b6f` (1.2.3) |
| Binary SHA-256 | `6ba54ef68f5c433d6ab952a57ed2867e584afde9163713dc26b5cbfd494565a7` | `e37f45a143efafdc87c49a6d68e70d4a1b56b6089fe4b33ceb55aa6fe0237273` |
| `uptime` load at start of counted part | 3.67, 4.24, 4.18 (00:31:15) | 5.35, 5.48, 4.75 (00:34:55) |
| `uptime` load at end of counted part | 8.99, 6.03, 4.84 (00:33:31) | 10.18, 7.10, 5.47 (00:37:59) |
| Repetitions that began at a load of 8 or more | 16 of 70 (highest 9.92) | 19 of 70 (highest 10.19) |

### Result (210 samples each, nearest rank, seconds)

| | min | p50 | p95 | p99 | max | over 1.000 s |
|---|---|---|---|---|---|---|
| 1.2.4 | 0.491 | 0.676 | **1.055** | 1.192 | 1.195 | 16 of 210 |
| 1.2.3 control | 0.750 | 0.907 | **2.975** | 3.187 | 3.241 | 70 of 210 |

The p95 of 1.2.4 is 55 ms over the bound: 10 samples may exceed it and 16 did, in 7 repetitions
(counted 5, 33, 37, 43, 45, 46, 56 from 0).

### Tester's reading, sentence by sentence

| Sentence of the pass criteria or specification | Observed |
|---|---|
| 3 machine containers, 4 CPUs and 4 GiB, release build | True |
| Load below 8 at the start of each counted part | True: 3.67 and 5.35 |
| Nothing else running on the laptop | True of this run; false if read literally (below) |
| Image present and no app container before every repetition | True, 75 of 75 in each part |
| 5 warm-ups, 70 counted, watch opened before the deploy, remove, wait until gone | True |
| 210 samples from send to event arrival on a monotonic clock in one process | True |
| p95 at most 1.000 s | **False: 1.055 s**; 194 of 210 are at most 1.000 s |
| Report min, p50, p95, p99, max | Table above |
| No sample discarded, a pod not Ready within 30 s counts as 30 s | True; none reached 30 s |
| An HTTP GET on receipt of each Ready answers 200 | True, 210 of 210 (warm-ups 15 of 15); control the same |
| A pod is never reported Ready before its port accepts connections | True as far as the GET sees: it left 3.7 ms (p50), 25 ms (p95), 48 ms (max) after the event and was answered 13 ms (p50), 58 ms (max) after it |
| No image pull event on any machine during the counted part | True: 0 (also 0 during warm-ups). The recorder saw the `docker pull` made afterwards on each machine |
| No container created for the app before the deploy arrives | True: 225 creates, 3 per app, the earliest 82 ms after its send; no other container was created |
| Pods spread over the machines, no health check, healthy cluster with room | True: 3 machines in every counted repetition; 3 active machines before and after |
| Control reports p95 above 1.000 s | True: 2.975 s |
| Commit hashes, binary SHA-256, load, 210 samples of each build, script and log | [assets](assets/VSTART-001/run2/) |
| Whole check under 45 minutes | True: 00:30:19 to 00:38:11 UTC, teardowns included (builds were waited for before that) |

### What else ran

- No `cargo`, `rustc`, `clippy-driver` or `sccache` compile process: none before either part, at the
  start and end of either counted part, or in any of the samples taken every 5 s. A compile shorter than
  5 s between samples would not have been seen.
- No container named `nca-u*`, `nca-tf*` or `nca-st*` before either part or at the start and end of
  either counted part.
- The other run's cluster `nca-bl-edge022-*` was up in both parts (machines at 9 to 14% CPU each before
  each part, registry and client idle), with its `check.py` (started 00:22, 1.4% CPU). An idle `buildx`
  container too. This is what a literal "nothing else running on the laptop" is not met by.

### Also observed

- The slow samples of 1.2.4 are not explained by the load: 15 of the 16 are in repetitions that began
  below 8. In the 7 slow repetitions the median time from send to the last container create was 0.293 s
  (0.104 s in the other 63), and from that create to the first Ready 0.699 s (0.533 s). The check does
  not show why.
- The two runs of 1.2.4 gave a p95 of 0.968 s and 1.055 s with about the same median (0.684 and 0.676 s):
  the tail moves across the bound between runs. The builds differ (`7844ffaf`, `12af2d56`; the changes
  are in `daemon/src/update/machine.rs`, `daemon/src/install.rs`, documents and test helpers), and this
  check does not separate that from run-to-run spread.
- Each 1.2.4 daemon logged one `WARN ... pod interface guard incomplete ... is not running` at
  00:32:19, during the counted part. The 1.2.3 daemons logged no warning.

### How it was run

`assets/VSTART-001/run2/driver.sh` waited for the builds, took the quiet hold, recorded the conditions
and ran `run.sh a` and `run.sh c` once each. It set `run.sh`'s own `VSTART_QUIET` to `/bin/true`, because
`run.sh` begins with `quiet wait`, which would have waited on the driver's hold. The hold was taken when
the builds of this run had ended, not earlier, because those builds wait on it too.

## Third run: `start/tail` at `da12b62c`

One run of the build under test and one of the control on 2026-12-22 (UTC), no part run twice. It closes
the record's attempt 2 of 2. The two runs above stand as they were. `run.sh`, `cluster.sh` and
`measure.py` are unchanged since `ede3061d`; `EXPECTED.md` has one more line, committed in `473b1610`
before the run.

| | Under test | Control |
|---|---|---|
| Product commit | `start/tail` at `da12b62c` (1.2.4, not merged when run) | `main` at `e7db1b6f` (1.2.3) |
| Binary SHA-256 | `e1584a275a36559166dee9e7caa0987926e0e37dd7447ce8848ffdc60715392c` | `e37f45a143efafdc87c49a6d68e70d4a1b56b6089fe4b33ceb55aa6fe0237273` |
| `uptime` load at start of counted part | 4.22, 2.36, 4.70 (09:54:13) | 4.91, 4.40, 5.08 (09:57:57) |
| `uptime` load at end of counted part | 7.23, 4.48, 5.17 (09:56:38) | 4.76, 4.70, 5.09 (10:01:01) |
| Repetitions that began at a load of 8 or more | 5 of 70 (highest 8.24) | 0 of 70 (highest 7.28) |

### Result (210 samples each, nearest rank, seconds)

| | min | p50 | p95 | p99 | max | over 1.000 s |
|---|---|---|---|---|---|---|
| 1.2.4 (`da12b62c`) | 0.487 | 0.797 | **1.180** | 1.220 | 1.235 | 71 of 210 |
| 1.2.3 control | 0.749 | 0.915 | **2.893** | 3.080 | 3.730 | 71 of 210 |

The p95 of the build under test is 180 ms over the bound: 10 samples may exceed it and 71 did.

### Tester's reading, sentence by sentence

| Sentence of the pass criteria or specification | Observed |
|---|---|
| 3 machine containers, 4 CPUs and 4 GiB, release build | True |
| Load below 8 at the start of each counted part | True: 4.22 and 4.91 |
| Nothing else running on the laptop | No compile job in a counted part and no container of another run or session seen; other agents and sessions were editing files and running short scripts, so false if read literally (below) |
| Image present and no app container before every repetition | True, 75 of 75 in each part |
| 5 warm-ups, 70 counted, watch opened before the deploy, remove, wait until gone | True |
| 210 samples from send to event arrival on a monotonic clock in one process | True |
| p95 at most 1.000 s | **False: 1.180 s**; 139 of 210 are at most 1.000 s |
| Report min, p50, p95, p99, max | Table above |
| No sample discarded, a pod not Ready within 30 s counts as 30 s | True; none reached 30 s |
| An HTTP GET on receipt of each Ready answers 200 | True, 210 of 210 (warm-ups 15 of 15); control the same |
| A pod is never reported Ready before its port accepts connections | True as far as the GET sees: it left 3.1 ms (p50), 20 ms (p95), 38 ms (max) after the event and was answered 13 ms (p50), 69 ms (max) after it. A shorter gap than that is not observed |
| No image pull event on any machine during the counted part | True: 0 (also 0 during warm-ups). The recorder saw the `docker pull` made afterwards on each machine |
| No container created for the app before the deploy arrives | True: 225 creates, 3 per app, the earliest 77 ms after its send; no other container was created |
| Pods spread over the machines, no health check, healthy cluster with room | True: 3 machines in every counted repetition; 3 active machines and 3 voters before and after |
| Control reports p95 above 1.000 s | True: 2.893 s |
| Commit hashes, binary SHA-256, load, 210 samples of each build, script and log | [assets](assets/VSTART-001/run3/) |
| Whole check under 45 minutes | True: 09:53:20 to 10:01:13 UTC, teardowns included (6 minutes of waiting before that) |

### How the slow samples of 1.2.4 fall

- 27 of the 70 counted repetitions hold the 71 samples over 1.000 s: 19 repetitions with 3, 6 with 2,
  2 with 1. All 27 are between counted repetition 9 and 40 (from 0), sent 09:54:29 to 09:55:43. The
  repetitions before and after that stretch have none over.
- They fall on all 3 machines alike (22, 25, 24 samples on m1, m2, m3).
- By tens of repetitions, median sample and samples over: 0.630 s and 3; 1.105 and 29; 1.040 and 17;
  1.034 and 20; 0.620 and 2; 0.619 and 0; 0.761 and 0.
- Load does not line up with it: the stretch began at a load of 4.34 and repetitions 41 to 69 ran at
  6.7 to 8.2 without a sample over.
- Medians of the 27 slow repetitions against the other 43: send to last container create 0.355 s against
  0.103 s; that create to first Ready 0.680 s against 0.509 s; deploy call 0.033 s against 0.017 s. The
  check does not show why.
- The control's 71 are in 29 repetitions spread from the first to repetition 66.

### What else ran

- Before the first part: the cluster `nca-bl-cor107-*` of another session was up at 09:47:17 (7
  containers) and gone by 09:49:18. Then only an idle `sccache` server, no compile job, which the driver
  waited to see exit (it matches the `pgrep` pattern). The first part started at 09:53:20.
- No `cargo`, `rustc`, `clippy-driver` or `sccache` process in the samples taken every 5 s from the start of
  each part until the control's counted part had ended. At 10:01:04, 3 s after that end, a
  `cargo-fmt fmt --check` appeared (a build of another session, script written at 10:01:01).
- No container of another run or session was in `docker ps` before a part or at the start or end of a
  counted part (one idle `buildx` container apart); the 5 s samples saw no `nca-bl-*` one.
- Other agents of this run were not idle: files of two of them were written while the parts ran
  ([list](assets/VSTART-001/run3/other-activity.txt)), among them a Python model and source-editing scripts
  between 09:54:03 and 09:55:39, around the first part's slow stretch. One,
  `u5fix/.run/lab.sh` (09:54:03), would start containers `nca-x5-lab*`; none was seen and it left no output
  directory, so whether it ran is not known. No build or cluster of theirs was seen. The samples record
  compile processes, not every host process, so what CPU or disk those scripts took is not known.

### How it was run

`assets/VSTART-001/run3/driver.sh`, the second run's driver with the new names: it took the quiet hold once
the build was over (09:47:17), waited, recorded the conditions and ran `run.sh a` and `run.sh c` once each
with `VSTART_QUIET=/bin/true`, and released the hold at 10:01:13. No daemon of either build logged a `WARN`
or `ERROR`.

## On the commit that ships

One run of `release/1.2.5` at `982a4fc9` and one of the 1.2.3 control on 2026-12-23, no part run twice.
**The laptop was not quiet**: other sessions ran compilers, Java model checkers, database processes and up
to about 70 containers through most of it. Each counted part started below a load of 8 and climbed far
above it. No attempt of the record is used.

Changes to the committed check, fixed before the run ([final/EXPECTED.md](../../helpers/VSTART-001/final/EXPECTED.md),
`6b75d705`): `final/cluster.sh` starts 1.2.5 with `nca setup` (1.2.5 removed `nca install` and `nca init`)
and 1.2.3 as before; `final/run.sh` has two hooks so that VFAST-001 reads the same 210 samples;
`measure.py` is byte for byte the committed one, run through a subclass that adds one observation of each
machine before the send ([VFAST-001](../../../../1.2.5/daemon/evidence/speed/VFAST-001.md)); the 1.2.3
control loads `caddy:2.10.2`.

| | Under test | Control |
|---|---|---|
| Product commit | `release/1.2.5` at `982a4fc9` (1.2.5) | `main` at `e7db1b6f` (1.2.3) |
| Binary SHA-256 | `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` | `e37f45a143efafdc87c49a6d68e70d4a1b56b6089fe4b33ceb55aa6fe0237273` |
| `uptime` load at start of counted part | 7.41, 10.82, 12.80 (08:07:02) | 7.59, 10.87, 11.89 (08:46:27) |
| `uptime` load at end of counted part | 22.20, 15.75, 14.29 (08:10:42) | 10.16, 11.20, 11.85 (08:51:44) |
| 1-minute load in the 5 s samples | 7.5 to 22.2, 41 of 42 at 8 or more | 7.6 to 13.9, 60 of 63 at 8 or more |
| 5 s samples that saw a compile process | 26 of 42 | 50 of 63 |

### Result (210 samples each, nearest rank, seconds)

| | min | p50 | p95 | p99 | max | over 1.000 s |
|---|---|---|---|---|---|---|
| 1.2.5 | 0.338 | 0.713 | **5.716** | 9.025 | 9.044 | 74 of 210 |
| 1.2.3 control | 0.748 | 2.657 | **3.935** | 6.234 | 6.292 | 195 of 210 |

Earlier runs on 1.2.4 builds, for comparison: p95 0.968, 1.055 and 1.180 s.

### Tester's reading, sentence by sentence

| Sentence of the pass criteria or specification | Observed |
|---|---|
| 3 machine containers, 4 CPUs and 4 GiB, release build | True (the shipping binary) |
| Load below 8 at the start of each counted part | True: 7.41 and 7.59 |
| Nothing else running on the laptop | **False**, read literally or as 1.2.4 read it for compilers: compile processes of other sessions ran inside both counted parts |
| Image present and no app container before every repetition | True, 75 of 75 in each part |
| 5 warm-ups, 70 counted, watch opened before the deploy, remove, wait until gone | True |
| 210 samples from send to event arrival on a monotonic clock in one process | True |
| p95 at most 1.000 s | **False: 5.716 s**; 136 of 210 are at most 1.000 s |
| Report min, p50, p95, p99, max | Table above |
| No sample discarded, a pod not Ready within 30 s counts as 30 s | True; none reached 30 s |
| An HTTP GET on receipt of each Ready answers 200 | True, 210 of 210 (warm-ups 15 of 15); control the same |
| A pod is never reported Ready before its port accepts connections | True as far as the GET sees: it left 7 ms (p50), 165 ms (max) after the event and was answered 24 ms (p50), 175 ms (max) after it |
| No image pull event on any machine during the counted part | True: 0. The recorder saw the `docker pull` made afterwards on each machine |
| No container created for the app before the deploy arrives | True: 225 creates, 3 per app, none before its send, no other container created |
| Pods spread over the machines, no health check, healthy cluster with room | True: 3 machines in every counted repetition; 3 active controllers before and after |
| Control reports p95 above 1.000 s | True: 3.935 s |
| Commit hashes, binary SHA-256, load, 210 samples of each build, script and log | [assets](assets/VSTART-001/final/) |
| Whole check under 45 minutes | **Not as wall time: 48 minutes** from the start of the first part (08:03:40) to the end of the control (08:51:58). 22 minutes of that are VFAST-001's part (2) on the same cluster and 11 are a wait for load before the control; the two parts of this check took 7 and 7 minutes |

### How the samples fall

- 25 of the 70 counted repetitions have a sample over 1.000 s, on the 3 machines alike (25, 24, 25).
- Only 1 counted repetition began below a load of 8 (3.96 s). By tens of repetitions, median and samples
  over 1.000 s: 2.11 s and 21; 0.73 and 12; 0.65 and 6; 0.58 and 12; 0.74 and 12; 0.63 and 3; 0.69 and 8.
- From the send to the last container create in `docker events`: 0.376 s at the median; from there to
  Ready 0.318 s. In the fastest tenth the first create came 0.119 s after the send.
- The check cannot separate the product from the laptop's load here.

### Also observed

- The leader (m1) logged 75 `failed to send a heartbeat ... Elapsed` in the 1.2.5 part and stayed leader.
- Each 1.2.5 daemon logged one `WARN ... pod interface guard incomplete ... is not running`.
- `C:` had less than the 35 GB free that the run's rules ask for at times (34 GB at 08:17, 34 to 32 GB
  from 08:40 to 08:52, `df -BG`). The control's cluster started by itself at 08:44 in that state and was
  let finish. This check's own clusters take under 1 GB and are removed.

To run it again: [VFAST-001/driver.sh](../../../../1.2.5/daemon/helpers/VFAST-001/driver.sh) `<empty directory>`
runs this check, its control and VFAST-001.

## On the commit that ships, second run

2026-12-23, `release/1.2.5` at `982a4fc9` and the 1.2.3 control, once each, on a quiet laptop. The record has no
attempt left: this is what was observed. The run also answers VFAST-001, whose
[second section](../../../../1.2.5/daemon/evidence/speed/VFAST-001.md#second-run-on-a-quiet-laptop) has the
changes to the check, the load samples, the VFAST-001 control and how to run it again.

`measure.py`, `final/run.sh` and `final/cluster.sh` are unchanged; the subclass and the driver around them are
[VFAST-001/second](../../../../1.2.5/daemon/helpers/VFAST-001/second/EXPECTED.md) (`8c36af64`, `5fa07c13`).

| | Under test | Control |
|---|---|---|
| Binary SHA-256 | `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` | `e37f45a143efafdc87c49a6d68e70d4a1b56b6089fe4b33ceb55aa6fe0237273` |
| `uptime` load at start of counted part | 1.35, 4.50, 5.12 (11:05:01) | 1.06, 1.36, 2.35 (11:25:50) |
| `uptime` load at end of counted part | 10.45, 6.58, 5.80 (11:06:04) | 7.91, 3.41, 2.91 (11:29:15) |
| Highest 1-minute load in the 5 s samples | 10.58 | 4.67 |
| Compiler in a 5 s sample | none | none |

The part under test ended above a load of 8 (from 11:05:39) through its own work: no compiler and no busy
container of others ran.

| (210 samples each, seconds) | min | p50 | p95 | p99 | max | over 0.200 | over 0.400 | over 1.000 |
|---|---|---|---|---|---|---|---|---|
| 1.2.5 | 0.235 | 0.259 | **0.308** | 0.367 | 0.374 | 210 | 0 | 0 |
| 1.2.3 control | 0.664 | 0.879 | **2.821** | 2.852 | 3.584 | 210 | 210 | 88 |

### Tester's reading, sentence by sentence

| Sentence of the pass criteria or specification | Observed |
|---|---|
| 3 machine containers, 4 CPUs and 4 GiB, release build | True (the shipping binary) |
| Nothing else running on the laptop | True as the final round reads it (no compiler, no other cluster of this run). Literally, one idle builder container of another project and an idle `sccache` server existed |
| Load below 8 at the start of each counted part | True: 1.35 and 1.06 |
| Image present and no app container before every repetition | True, 75 of 75 in each part |
| 5 warm-ups, 70 counted, watch opened before the deploy, remove, wait until gone | True |
| 210 samples from send to event arrival on a monotonic clock in one process | True |
| p95 at most 1.000 s | True: 0.308 s |
| Report min, p50, p95, p99, max | Table above |
| No sample discarded, a pod not Ready within 30 s counts as 30 s | True; none reached 30 s |
| An HTTP GET on receipt of each Ready answers 200 | True, 210 of 210 (warm-ups 15 of 15); control the same |
| A pod is never reported Ready before its port accepts connections | True as far as the GET sees: it left 4 ms (p50), 8 ms (max) after the event |
| No image pull event on any machine during the counted part | True: 0. The recorder saw the later `docker pull` on each machine |
| No container created for the app before the deploy arrives | True: 225 creates, 3 per app, none before its send, no other container created |
| Pods spread over the machines, no health check, healthy cluster with room | True: 3 machines in every counted repetition; 3 active controllers before and after |
| Control reports p95 above 1.000 s | True: 2.821 s |
| Commit hashes, binary SHA-256, load, 210 samples of each build, script and log | [assets](assets/VSTART-001/second/) |
| Whole check under 45 minutes | **Not as wall time: 48 min 40 s** from the first part (10:40:39) to the end of the control (11:29:19). 23.6 min of it are the wait for quiet before part (1) and about 15 min VFAST-001's part (2) on the same cluster; the control took 6.5 min |
