# EDGE-302: readings, expectations and definitions, fixed before the first counted run

Product: `nca-be1fcf99` (release build). Controls: two debug builds of `be1fcf99`, `drain-anyway.patch` and
`stuck-after-timeout.patch`.

## Readings

| The record says | Read as | Source |
|---|---|---|
| A pod with a local persistent volume; a stateful pod with a persistent volume | A volume of `type="local"` | Reading table of the 1.2.2 run |
| "Remove the app with retain=True" | The volume is declared with `retain=True` and the app is removed with `cluster.apps.remove(id)`, which takes no `retain` | `docs/api/v3.md`, `Volume.retain`. Not in the table |
| A pod with an external disk | `type="persistent"`, answered by a script that acts as the volume handler (loop devices of the machine), with a job on `volume.*` with `infrastructure=True` | As in REC-009. Not in the table |
| `nca machine leave ID` without force | `nca machine leave` on that machine (it takes no ID) | Reading settled for RES-004 |
| In-process 4-machine cluster, real clock | Live cluster of 4 Docker machines: controllers m1, m2, m4 (three voters), worker m3 | Run decision for in-process records |
| Live check on 3 Docker machines | A separate live cluster of 3 machines, all controllers; machine 2 is m2 | |
| Zone | A fake instance metadata service: m1 and m3 in `e302-a`, m2 and m4 in `e302-b` (4-machine cluster) | As in REC-009. Not in the table |
| Fake runtime start and stop counters | Docker's event stream of every machine | Run decision |
| A pod is "placed on" a machine that holds a label | `requires` of the app names a label that only that machine has while the pods are placed; the label is then set on the other machines that may take them | |
| 20 seeds of random machine and pod counts | 20 seeds. The "machine count" is the number of machines that may hold the seed's pods (1 to 4), the pod count comes from 1 to 3 apps of 1 or 2 pods | |

## Roles

A = m2 (controller), B = m3 (worker), C = m4 (controller), D = m3 (worker, after it was removed and joined again),
E = m1 (controller). A drain that completes leaves the machine `draining`; the machine is removed and joined again
before the next case that needs it.

## Expectations

Every drain goes through the SDK's `machines.drain` of this tree unless it says "raw" (a `POST
/v3/machines/{id}:drain`). "Active" is the `state` of `GET /v3/machines/{id}`. "Container ids unchanged" means the
same running workload containers (those with the label `nca.alloc`) with the same ids, and no `die` event for them.
A `503` without a leader on a raw call is sent again for up to 30 s, counted and reported (the SDK retries its own).

(a) A = m2, `a-db` (1 pod, local volume `data`, `retain=True`) and `a-web` (2 pods) on it.
- a2 `drain(A, timeout="60s")` raises `ConflictError` within 5.0 s of the call.
- a3 The message contains the app id and the volume name.
- a4 A reads `active` in every reading from the call to 15 s after it.
- a5 Container ids on every machine unchanged 15 s after the call.
- a6 After `apps.remove("a-db")`, `volumes.list()` has the volume `retained` on A and A holds no pod of `a-db`.
- a7 `drain(A, timeout="60s")` raises `ConflictError` within 5.0 s, naming app and volume, and A stays `active`.
- a8 (specification sentence, retained only) `nca machine leave` on A exits non-zero within 5.0 s naming app and
  volume; A is `active` and listed.
- a9 No pod of `a-db` or `a-web` is listed as `pending` in any reading of the case.
The timeout of 60 s does not bear on the product's refusal; it keeps the control from waiting 10 minutes.

(live) the 3-machine cluster, no volume handler. `l-db` (1 pod, local volume `data`) and `l-web` (2 pods) on m2;
a 1 MiB random file in the volume, its SHA-256 recorded.
- l1 `drain(m2)` (default timeout) raises `ConflictError` in under 5.0 s, naming `l-db` and `data`.
- l2 `nca machine leave` on m2 exits non-zero in under 5.0 s, the error naming `l-db` and `data`.
- l3 m2 is `active` and listed in every reading of the watch.
- l4 For 120 s after the second refusal every pod container on m2 keeps its id (read every 1 s), no `die` event.
- l5 The file's SHA-256 is unchanged in every reading of the watch (every 5 s).
- l6 No pod of `l-db` (or `l-web`) is listed as `pending` in any reading (every 1 s).

(c) C = m4, `c-pin` (2 pods that fit only on C: their label is on no other machine) and `c-free` (2 pods on C that
also fit elsewhere).
- c1 `drain(C, timeout="30s")` raises.
- c2 C reads `active` at the latest 5.0 s after the raise.
- c3 A new app whose label only C has gets a ready pod on C within 60 s.
- c4 The containers of `c-pin` and `c-free` on C keep their ids (never stopped).

(e) E = m1, `e-never` (1 pod on E). Its server listens only if the container starts before a cut-off time, so every
later copy never becomes ready. The drain starts after the cut-off.
- e1 `drain(E, timeout="30s")` raises `WaitTimeoutError` between 30.0 and 35.0 s after the call.
- e2 E reads `active` at the latest 5.0 s after the raise (and at the latest 5.0 s after the deadline).
- e3 The original container on E keeps running with the same id.
- e4 A new app whose label only E has gets a ready pod on E within 60 s.
- e5 The ready count of `e-never`, sampled every 100 ms from the call to the raise, never falls below 1.
- e6 Within 60 s after the raise only the original container of `e-never` exists in the cluster.

(d) D = m3, `d-disk` (1 pod, external disk) on D; the other machines of D's zone: m1.
- d1 `drain(D, timeout="180s")` returns, D reads `draining`, its pod list is empty.
- d2 In the event log `pod.stopped` of the old pod comes before `volume.detach` of the volume, which comes before
  `pod.started` of the new pod.
- d3 On the host clock: the old container's `die` on D, then the disk's device leaves D's mount table, then the
  handler receives the `detach` request (and finds the device not mounted), then the new container's `start`.
- d4 The new pod is ready on m1 (another machine, same zone as the disk).
If `pod.stopped` is committed after the machine unmounted the disk, d3 still orders the actions; both orders are
reported.

(b) and (f) B = m3, `b-slow` (2 pods), `b-one` (1 pod), `b-proc` (1 pod) on B, and `b-off` (2 pods) not on B. The
servers of `b-slow` and `b-one` listen 8 s after their start, so the drain takes a while. None has a volume.
- b1 `drain(B)` (default timeout) returns within 120.0 s.
- b2 After it every pod of `b-slow`, `b-one`, `b-proc` is ready on another machine and B's pod list is empty.
- b3 `ready_pods` of each of the four apps, sampled every 100 ms from the call to the return, never falls below
  `desired_pods`.
- b4 No `pod.scheduled` event names B after the call and no workload container is created on B.
- b5 A 3-pod app without `requires`, deployed during the drain, gets 3 ready pods, none on B. After the drain a
  4-pod app without `requires` has its pods ready, none on B, and an app whose label only B has is not placed on B
  within 20 s. (The uncounted shake-out first deployed that last app during the drain; the product then ended the
  drain as unsafe, "pod is waiting for room that only this machine has". The setup was changed there, before any
  counted run, and the note records what was seen.)
- f1 3 raw drains in a row and 5 raw drains at once (their request and answer times overlap) while the drain is
  `running`: each answers 202 `running` with the same `deadline` as before.
- f2 One effect: one `pod.scheduled` per pod that was on B, one `pod.stopped` per old pod, exactly one
  `machine.drained`, and B is `draining` at the end.
- f3 3 SDK drains in a row and 5 at once on the drained B each return without error within 10 s.
- f4 Repeating drain on B changes nothing: machines (without `last_seen`), the pods of each app (without the live
  measurements `cpu_usage` and `memory_usage`), containers, the
  drain read, the cluster revision are equal before and after, and no event is added. In the stored state of each of
  the three controllers (`nca cluster backup`) the tables of machines, drain episodes and pod allocations are equal.

(seeds) 20 seeds, `random.Random("edge302-<seed>")`, kind = seed modulo 5:
0 `unsafe` (the pods fit nowhere else), 1 `timeout` (copies never ready, timeout 10 to 20 s), 2 `midway` (copies
never ready, timeout 40 s; 2 to 6 s after the call the label is taken from the other machines), 3 `volume` (one pod
has a local volume), 4 `success`. The drained machine is random for kinds 0 to 3 and m3 for kind 4.
- s1 No seed ends with a machine `draining` after a failed call: the drained machine reads `active` at the latest
  5.0 s after the raise, and 6 s later no machine is `draining`.
- s2 Each call ends as its kind says: `ConflictError` (unsafe, volume), `WaitTimeoutError` (timeout),
  `ConflictError` or `WaitTimeoutError` (midway), no error (success).
- s3 After a failed call the pods that were on the machine keep their container ids.

## Controls

- `drain-anyway.patch`: `machines.drain` is no longer refused for local volumes, and no drain is refused or ended as
  unsafe (the leave refusal is untouched). Case (a) alone, same check: it must fail.
- `stuck-after-timeout.patch`: a drain that times out is marked failed but the machine stays `draining`. Case (e)
  alone, same check: it must fail.
