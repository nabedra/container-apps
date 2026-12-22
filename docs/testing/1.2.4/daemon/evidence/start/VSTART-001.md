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
