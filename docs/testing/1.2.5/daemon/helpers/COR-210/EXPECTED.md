# COR-210: what is expected

Fixed on 2026-12-23, before the first run. The record is the row in
`docs/testing/daemon/rubrics/correctness.csv` as it stands today (changed by the owner on 2026-12-22: a rollout
starts every new pod that fits at once). The product under test is release/1.2.5 at `982a4fc9`; its release
binary has SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`.

## The runs

| Run | Command | What |
| --- | --- | --- |
| Live | `run.sh live` | parts `p1` `p2` `p3` `p5live` `p6live` on three machine containers, the release binary |
| In-process 1 | `run.sh inprocess p1,p2,p3,p4e,p4s,four,room,s5` | one rollout each, and the 50 stateless seeds |
| In-process 2 | `run.sh inprocess s6` | the 50 persistent-volume seeds |
| Control | `run.sh control` | the two patched sources, in-process |

## Parts

| Part | Where | What | Sentence |
| --- | --- | --- | --- |
| `p1` | both | 3 pods behind a route, v1 to v2; live with 20 requests a second | 1, 2 |
| `p2` | both | the same with 1 pod | 2 |
| `p3` | both | 3 slots, one persistent volume each, behind a route | 3 |
| `p4e`, `p4s` | in-process | ephemeral-only and shared-volume app, 3 pods, routed | 4 |
| `four` / `p5live` | in-process / live | 4 pods over 3 machines, no route | 5 |
| `room` | in-process | 4 pods, room for exactly 5 in the cluster (2 + 2 + 1 cores, 1 core a pod) | 5 |
| `s5` | in-process | 50 seeds, fresh 3-node cluster each, `scale` 1 to 6, routed or not by the seed | 5 |
| `p6live` | live | 3 slots, persistent volume, no route, no volume handler | 6 |
| `s6` | in-process | 50 seeds, fresh 3-node cluster each, 3 slots, persistent volume | 6 |

## Readings

- **In-process cluster with fake runtime that records mounts.** The repository's test harness
  (`daemon/tests/support`): three real `Node`s with real Raft, SWIM, SQLite and API, its fake Docker wrapped so
  that each creation (with mounts), start, SIGTERM, end, removal and first passed readiness probe is recorded,
  and a proxy that records every route load. Test-profile build (optimised level 2, debug assertions) of the
  product source with the feature `integration-faults`, not the release binary. `inprocess.rs` is copied into
  `daemon/tests/` on the runner only; it is not a repository test.
- **Timers.** The harness's shortened timers, with calmer SWIM and Raft ones (period 200 ms, probe 100 ms,
  10 suspicion periods, heartbeat 100 ms, election 600 to 1200 ms, reschedule delay 10 s) so that four clusters
  on four CPUs do not lose a member by load. No setting shortens the 10 s hold, so every run has the 10 s.
- **Persistent volume.** A volume of type `local`. A volume of type `persistent` needs a volume handler on
  this version and the record names none for (6): its declaration is read as `local` with 1Gi. What the
  preview says to `persistent` without a handler is recorded once. Sizes in-process are 16Mi.
- **VMs, live cluster.** Three machine containers with systemd and their own Docker (the 1.2.5 fixture) on one
  GitHub runner, all three controllers, `m1` and `m2` ingress.
- **Sampling.** `apps.pods` every 100 ms (200 ms where the record says so), listings every 1 s, the live
  upstream hosts file every 100 ms; in-process, every proxy load. The intervals achieved are reported. A bound
  is judged on every sample, every commit (SQLite triggers on each controller) and every container event.
- **Ready pods with traffic.** The addresses in an ingress machine's upstreams (live: its hosts file;
  in-process: its last route load); per commit, pods that are active, ready and not held from traffic. An app
  with no route has no traffic: its ready pods are counted.
- **Receives traffic.** The earlier of the address first appearing in an ingress's upstreams and, live, the
  first request it answered.
- **First `ready` pass.** Live: the pod's own first 200 to `?probe=ready`. In-process: the first successful
  readiness probe the fake answered. A pod passes from 5 s after its container starts.
- **Total.** Pods in `apps.pods`, allocation rows at each commit and containers. "At most 1 extra for each old
  pod": at most 2 in a slot and at most twice `scale` in all.
- **All new pods exist before the first old one stops.** The last new container's creation is before the first
  old container's SIGTERM. Judged where the machines have room for all.
- **Old pod stops at least 10 s after its replacement became ready.** Old SIGTERM minus the replacement's
  committed `ready_since`, per slot, at least 10.000 s.
- **Confirmed stop.** The old container has ended before the new one is created, and the old pod's row is
  deleted at an earlier log index than the new one is inserted.
- **One slot at a time.** Each next old pod gets SIGTERM after the previous replacement is committed ready.
  **A slot is down** when it has no ready pod, and on a routed app when it is not in the upstreams.
- **Within 60 s, within 180 s.** From the deploy call to the first poll with every slot new, ready and on v2's
  digest, and every old container removed. 60 s for `four`, `p5live` and every `s5` seed; 180 s for `p6live`
  and every `s6` seed and `p3`; for `p1`, `p2`, `p4e`, `p4s` and `room` the time is reported only.
- **Room for only 1 extra pod.** "The same bounds" are the bounds on pods, ready pods and the 10 s; the 60 s
  cannot apply, since four waves of 5 s health and 10 s hold take 60 s before anything else. "In waves": the
  k-th new pod is created only after k-1 old containers have ended; never more than 5 pods or running
  containers.
- **One new generation.** All pods after the rollout carry one generation above v1's, and the app's history
  gains one revision. Only image changes are run: the pass criteria name no other change.
- **"plus a live run".** `p1`, `p2`, `p3` live for (1) to (3), with 0 failed requests judged on `p1` and `p2`
  only; (4) is judged in-process; (5) and (6) have their own live parts.

## Lines that must hold

Every judged line of `analyze.py` in the Live and both In-process runs. A live part is not rerun for a failed
line; a harness fault is said as such.

## Controls

| Control | Patch | Runs | Lines that must FAIL |
| --- | --- | --- | --- |
| The replacement is created before the old pod stops on a persistent slot | `overlap.patch` | `p3` | `p3.one-per-volume`, `p3.confirmed-stop` |
| An old pod stops as soon as its replacement is ready, without the 10 s | `nohold.patch` | `p1`, `four`, `s5` seeds 1 to 6 | `p1.hold-drain`, `p1.hold-traffic`, `four.hold-drain`, `s5.bounds` |

The control of (5) is read from where the record puts it, after the in-process sentences: in-process.
