# COR-210: reading and expectations, fixed before any run

The record's text is unchanged. This file was written before the first run of the check, the uncounted
shake-out included. Product: `nca-be1fcf99` (`daemon/src` and `sdk/python/src` of the branch are identical
to `be1fcf99`).

## The pass criteria, sentence by sentence

| Id | Sentence | Part of the check |
|---|---|---|
| S0 | In-process cluster with fake runtime that records mounts, real clock, timers shortened where a seeded run needs it; plus a live run | all |
| S1 | (1) 3-pod stateless app v1 to v2, sampled every 100 ms: ready pods with traffic at least 3 at every sample, pods in total at most 4 | `p1` |
| S2 | (1) each new pod receives traffic no earlier than its first `ready` pass plus 10 s | `p1` |
| S3 | (2) the same for a 1-pod app | `p2` |
| S4 | (2) live, 20 requests per second through a route during the rollout of a 1-pod and a 3-pod app: 0 failed requests | `p1`, `p2` |
| S5 | (3) 3-slot app, one persistent volume per slot: at most 1 container per slot volume at any instant | `p3` |
| S6 | (3) each slot's old pod has a confirmed stop before its replacement is created | `p3` |
| S7 | (3) at most 1 slot is down at a time | `p3` |
| S8 | (4) ephemeral-only and shared-volume apps use surge | `p4` |
| S9 | negative control: a build that creates the replacement before stopping the old pod on a persistent slot fails (3) | `control-overlap` |
| S10 | (5) live, 4 pods over 3 VMs, `health` passing 5 s after start, exit within 2 s of SIGTERM, image v2, polled every 200 ms: at most 5 pods, at most 1 extra, ready count never below 4 | `p5live` |
| S11 | (5) every old pod stops at least 10 s after its replacement became ready | `p5live` |
| S12 | (5) within 180 s all 4 run the new generation with v2's digest | `p5live` |
| S13 | (5) the history gains exactly one revision | `p5live` |
| S14 | (5) no VM lists an old container | `p5live` |
| S15 | (5) in-process: 3 nodes, 50 seeds, `scale` 1 to 6, the same bounds at every commit | `p5seeds` |
| S16 | negative control: a build that starts every new pod at once exceeds 5 pods and fails | `control-burst` |
| S17 | (6) live, `scale=3`, persistent volume, no volume handler, new image tag, pods polled every 200 ms and containers listed every 1 s: never two containers for one slot | `p6live` |
| S18 | (6) never more than 3 | `p6live` |
| S19 | (6) at most 1 slot not ready | `p6live` |
| S20 | (6) every slot on the same VM before and after (`volumes.status`) | `p6live` |
| S21 | (6) within 180 s all 3 at the new generation | `p6live` |
| S22 | (6) in-process: 3 nodes, 50 seeds, the same checks at every commit | `p6seeds` |
| S23 | evidence: commit hash, test names, seeds, the command and the run log | the note |

## Readings

1. **In-process cluster** is the live cluster with 3 controllers (decided for the run): `live prepare` and
   `live enroll`, then the worker `m3` leaves, so the cluster is 3 machines, all controllers and voters,
   `m1` and `m2` with ingress. These are also the "3 VMs" of the live parts. The runtime is the machines'
   own Docker. "Records mounts": the Docker event stream of each machine, and `docker inspect` of every
   container's mounts when its `create` event arrives.
2. **Each seed a fresh cluster**: each seed is a fresh app id on the one cluster, several seeds at once
   (6). This differs from the text and is named in the note.
3. **Timers shortened**: the daemon has no configuration that shortens the healthy hold
   (`HEALTHY_HOLD_MS`, a constant of 10 s) or the probe periods. Every run uses the real 10 s hold.
4. **At every commit**: SQLite triggers on each controller's `state.db` write every change of
   `allocation`, `pod_detail` and `rollout_traffic_hold`, and every advance of `applied.log_idx`, to a
   table of the check. Replaying it gives the committed state after every Raft entry. The triggers only
   record. The bounds are judged on the leader's record; the followers' records are compared with it.
5. **Persistent volume** (README table): a volume local to a machine is `Volume(type="local")`. The
   record's `Volume("data", type="persistent", size="1Gi")` with no volume handler is read as
   `Volume("data", type="local", size="1Gi")`, because 1.2 refuses `persistent` without a handler. That
   refusal is observed once, as information.
6. **`NCA_FULL=1`**: the repository suite's switch for the whole campaign. Here all 50 seeds always run.
7. **The history** is `apps.history(app_id)`.
8. **Ready pods with traffic**, for a routed app: the addresses under the route's name in the hosts file
   that the ingress proxy resolves (`/var/lib/nca/caddy/upstreams/hosts`), on each of `m1` and `m2`; at
   commit level, slots with an allocation that is active, ready and not held from traffic.
9. **First `ready` pass**: the pod's own time of its first 200 answer to `?probe=ready`.
10. **Receives traffic**: the earlier of the first sample of a hosts file that holds the pod's address and
    the first load request the pod answered.
11. **Pods in total**: the entries of `apps.pods` (pending ones included) in every sample; the allocation
    rows at every commit (a stopping one counts until its machine confirmed the removal); the containers
    of the app on all machines, from the event stream.
12. **Confirmed stop** (S6): the old container's `die` is before the new one's `create`, and the old
    allocation row is deleted (the machine confirmed the removal) in an earlier commit than the one that
    inserts the new row.
13. **Mounts** (S5): for one host directory mounted at `/data`, the intervals from `create` to `destroy`
    of the containers that mount it do not overlap. The intervals from `start` to `die` are reported too.
14. **A slot is down** (S7): "the other slots keep serving" (specification). `p3`'s app has a route with
    `https=False`, so a slot is down while it has no pod that is ready and receives traffic (reading 8).
    The narrower reading, no pod with `ready: true`, is measured beside it and reported separately.
    **Not ready** (S19, S22): the record's live app has no route and is run without one; a slot is not
    ready while it has no pod with `ready: true` (committed `ready`).
15. **Stops** (S11): the `kill` event with signal 15 of the old container. **Became ready**: the
    `ready_since` the cluster committed for the replacement in the same slot. The difference is at least
    10.0 s. The pod's own probe pass is earlier than `ready_since` and is reported too.
16. **Surge** (S8): for every slot, the new container is created before the old one gets SIGTERM; SIGTERM
    is at least 10 s after the replacement's `ready_since`; containers never exceed `scale + 1`; slots
    ready with traffic never fall below `scale`.
17. **Shared volume**: 1.2 needs a volume handler for it. A job with `infrastructure=True` on the volume
    events is declared, the check answers it (`volumes.done`) with an NFSv4 export of a server container
    at `<subnet>.40`. The NFS kernel modules are already loaded on the host; the check loads none.

## Where it runs

On the laptop. `p1` to `p4` send requests through a route and reach pods on other machines, which a
GitHub runner cannot do (no WireGuard overlay there). The parts stay together on one cluster.

## Load

The run starts when the 1-minute load is below 12; each of `p1`, `p2`, `p3`, `p4`, `p5live` and `p6live`
starts when it is below 8 (checked every 30 s, at most 30 minutes, then it runs and says so). `uptime` is
written at the start and the end of every part. A bound missed is reported, not rerun.

## Retries

A call answered `503` that names no leader is sent again for up to 30 s; every such retry is counted and
written to the part's result. The load generator never retries: each request counts as it was answered.

## Seeds

Seeds 1 to 50 for `p5seeds` and for `p6seeds`; `random.Random(seed)` for every choice.
`p5seeds`: `scale = (seed - 1) % 6 + 1`; the controller that takes the deploy of v1 and of v2; whether the
app has a route (`https=False`); a pause of 0 to 1 s before v2. Pods: busybox, `health` passing 5 s after
start, exit on SIGTERM at once. `p6seeds`: `scale=3`, one local volume per slot (16 MiB), no route, the
controllers and the pause as above.

## What fails

A part fails when one of its judged lines is false. Lines marked `info` are reported and fail nothing.
The control `control-overlap` is `p3` on a build with `overlap.patch`: it must fail S5 and S6 (two
containers on one slot volume at once; the replacement created before the old one stopped). The control
`control-burst` is `p5live` on a build with `burst.patch`: it must fail S10 (more than 5 pods).
