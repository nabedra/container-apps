# VFAST-002: what is expected, fixed before the first run

Record: "A rollout takes as long for 12 pods as for one" (`../../rubrics/speed.csv`). This file is committed before the check runs
and is not changed after a result was seen.

## Build, place, fixture

- Product under test: `~/nca127/rel/nca-125-6b8e39dc` (release build of F, `release/1.2.5` at `982a4fc9`), SHA-256
  `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`.
- Control: `~/nca127/rel/nca-124-573ac3c5` (release build of `release/1.2.4` at `573ac3c5`), SHA-256
  `33d38c52264dcb6ea986c9f5709dab88b1689d3fde3d10c2d64c1ab058fbaa0f`.
- The laptop, the shared fixture of 1.2.5 (`../shared/`), prefix `nca-f2`, subnet `172.31.172`: 3 machine containers, each
  4 CPUs and 4 GiB, all three controllers, ingress on `m1`, no worker, no link. F is set up with `nca setup` and `nca join`
  (`cluster.sh up`). 1.2.4 has no `nca setup`: the control uses `cluster.sh machines`, `nca install`, `nca init` and
  `cluster.sh join`.
- The check holds the laptop (`quiet on`) while it builds its clusters and measures. The fixture calls `quiet wait`, which
  would wait for the check's own hold, so `run.sh` gives the fixture's commands a `HOME` without `nca127/bin/quiet`. The
  fixture's files are unchanged.
- Before each of the two runs counts: 1-minute load below 8 (wait up to 30 minutes, then run and say so), no `cargo` or `rustc`
  process on the host. `uptime`, the `docker ps` names and the CPU use of containers that are not the check's are recorded.

## The app

`web`: the fixture's busybox image (on every machine before the first deploy), port 8080, route `web.test` without HTTPS,
`scale=12`, no health check, `reserved_cpu` 0.05, `max_cpu` 1, `reserved_memory` 32Mi, `max_memory` 64Mi, `stop_timeout` left
at its default of 30 s. The command serves `ok <version> <hostname>` with `busybox httpd` and ends the container on SIGTERM
(`trap "exit 0" TERM`). Versions 1, 2 and 4 differ in `STAMP` only; version 3's command is `exit 1`.

Traffic: the fixture's request client, 50 GETs a second to `m1:80` with `Host: web.test`, one connection per request, from
before version 2 is deployed until the last part ended. A request fails when it is not answered `200` within 2 s.

## What is observed

- The call: `cluster.deploy(...)` of the SDK of this clone, from the host. `t0` is taken just before it.
- Ready: `pod.ready` events at an event watch (their arrival), and `GET /v3/apps/web/pods` every 200 ms.
- Containers: `docker events` of each machine's Docker (start, kill, die, with the engine's own time) and `docker ps` on all
  machines before each call, 25 s after the call of versions 2 and 4, and at the end of each part.
- "The rollout is reported failed": `GET /v3/deployments/{id}` of the version 3 deploy says `failed`.

## Expected

Part (1), version 2:

1. The 12th `pod.ready` event of a pod of the new version arrives at most 5.000 s after `t0`.
2. No container that ran before the call runs on any machine 25 s after `t0`: none in the `docker ps` started at `t0 + 25 s`,
   and the last `die` of an old container is at most 25.000 s after `t0`.
3. 0 failed requests from `t0` to 5 s after the later of "deployment ready" and "last old container gone", and not earlier
   than `t0 + 30 s`.
4. Every poll of that window shows at least 12 ready pods.

Part (2), version 3, after version 2 has been ready for 20 s:

5. The deployment is reported `failed` (waited for at most 180 s; no bound in the record).
6. The 12 containers of version 2 have the same IDs and run from the call until 60 s after `failed` was reported: no `die` or
   `kill` of one in that window and all 12 in `docker ps` at its end.
7. 0 failed requests in that window.

Part (3), version 4, with room for only 2 extra pods:

8. The rollout ends: deployment ready, 12 pods of version 4 ready, 12 running `web` containers, none of them one that ran
   before the call (waited for at most 600 s; no bound in the record).
9. 0 failed requests from `t0` to 10 s after the end.
10. Never more than 14 pods: at no time more than 14 running `web` containers over the three machines (from `docker events`),
    and no poll with more than 14 pods that are on a machine.

Control: the same part (1) on the 1.2.4 build takes more than 100 s, from `t0` to the later of "12th new pod ready" and "last
old container gone".

Preconditions, not judged: before part (1), 12 pods and containers of version 1 are ready and the cluster reports free room for
at least 12 more (memory and CPU, by reservation). The SIGTERM to `die` time of every old container is under 1 s (the record's
image "exits within 1 s of SIGTERM").

## Room in part (3)

Memory is the dimension that binds (32Mi a pod). Each machine gets a label `fix=mN` and one filler app (`fill-mN`, `requires`
that label, no port, `sleep`) whose `reserved_memory` is `free - k * 32Mi - 16Mi`, so that the machine then has room for
exactly `k` more `web` pods; the `k` add up to 2. `free` is allocatable minus allocated as `GET /v3/machines` says, counting
the memory of the failed pod of version 3 as free (the cluster removes that pod when version 4 supersedes it). The machine that
holds that pod gets one of the two, the first other machine by name the other. Before version 4 is deployed the check reads
`GET /v3/machines` again: the slots must add up to 2, else part (3) is not run.

## Readings

- "polled every 200 ms at least 12 pods are ready": pods of any version with `ready: true` in one answer of the pods route.
  The polls are 200 ms apart, or back to back when an answer takes longer; the longest gap is reported.
- "keep their container IDs for 60 s": the 60 s are counted from the report of the failure; the window starts at the call,
  which is the wider of the two.
- "never more than 14 pods": pods on a machine. A pod that only waits for room holds no container and no room; rows without a
  machine are counted and reported beside, so that the other reading can be checked too.
- "room for only 2 extra pods in the cluster": room on the machines, by reservation, not a quota.
