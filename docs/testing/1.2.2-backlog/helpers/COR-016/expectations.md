# COR-016: readings, expectations and definitions, fixed before the first counted run

Product: `nca-be1fcf99` (release build). Control: a debug build of `be1fcf99` with `keep-pods.patch`.

## Readings

| The record says | Read as | Source |
|---|---|---|
| `machines.drain(id)`, status `draining` | The SDK call with its default timeout; the `state` of the machine | Table of the 1.2.2 run (`.state`) |
| "Simulated cluster of 3 nodes, 50 seeds" | The live cluster with its 3 controllers, 50 drains, one per seed. No simulator | Run decision for in-process and simulated records. Not in the table |
| "the live cluster of 3 machines" | Three Docker machines, all controllers; machines 1, 2, 3 are m1, m2, m3 | Not in the table |
| A seed | `random.Random("cor016-<seed>")` picks: pods of app a (1 to 3) and b (so that the sum is 3 to 6), the exit delay of each app after SIGTERM (0, 0.25 or 0.5 s), the order of the deploys, the controller of the deploy, of the drain call and of the extra deploy, the pause before the call (0 to 5 s), the size (1 to 3 pods) and the offset (0 to 3 s after the drain is seen committed) of an extra app | Run decision |
| "machine 2 holding 0 pods (live: 0 nca containers in docker ps)" | 0 pod containers (label `nca.alloc`) in `docker ps` and `docker ps -a` of m2's inner Docker, and an empty `GET /v3/machines/{m2}/pods`. The daemon's own resolver and proxy containers (label `nca.op`, no allocation) are not pods; they are listed by name in the results | Not in the table |
| "machines 1 and 3 have room for them" | The apps `requires` a label that only m2 has while they are placed; the label is then set on m1 and m3 | Not in the table |
| "after the drain commits" | From the moment the call is sent (stricter): no `pod.scheduled` naming m2 after the last event before the call, no pod container created on m2 after the call was sent | Not in the table |

## The setup

Each app is a web server on port 8080 (ready means it answers), 0.02 CPU and 16 MiB a pod, default `stop_timeout`
(30 s), that exits with status 0 the chosen 0 to 0.5 s after SIGTERM. One drain per seed; after it the apps are removed,
m2 is removed with `machines.remove` and joined again as a controller.

An extra app without `requires` (it fits anywhere) is deployed during every drain, so that the scheduler has a pod to
place while m2 is draining. The live case also deploys one after the drain returned and reads m2 for 30 s more.

The uncounted shake-out (live case, seeds 0 and 1) first used delays of up to 1 s: Docker's events then showed an
exit up to 1.84 s after SIGTERM at a 1-minute load near 20, close to the record's 2 s. The delays were lowered to at
most 0.5 s before the counted run, so that the precondition does not depend on the load.

The shake-out also showed about 70 s a drain cycle, so the 50 seeds need a little over 60 minutes of cluster time.
Nothing is cut.

## Expectations, for the live case and for every seed

- precondition: right before the call m2 holds at least 3 ready pods of the 2 apps, as many pod containers as pods,
  and every machine is `active`.
- sigterm: each pod that was on m2 exits 0 within 2.0 s of its SIGTERM (Docker's `kill` signal 15 to `die` on m2),
  with no other signal.
- returns_90s: the call returns without error, at most 90 s after it was made.
- zero_pods: read right after the return, m2 holds 0 pods (both `docker ps` and the pod list).
- full_elsewhere: read right after the return, each app lists exactly its pod count, all `ready`, all on m1 or m3.
- draining: m2 reads `draining` right after the return and at the end of the cycle.
- nothing_lands: no `pod.scheduled` names m2 and no pod container is created on m2 from the call to the end of the
  cycle; at its end m2 has no pod; the extra app is ready on m1 and m3.

A call that has not returned after 90 s fails `returns_90s`, and the other readings are taken at the 90 s mark.
A `503` without a leader on a raw call is sent again for up to 30 s, counted and reported (the SDK retries its own).
An error that is not one of the checks above stops the part; the drains not made fail every expectation.

Read but not part of the pass criteria: the voter set before and after, m2 still enrolled, m2's machine container not
restarted, and whether by the committed events the ready pods of an app fell below its count.

## Added after the first counted run stopped at seed 30

The first counted run made the live case and seeds 0 to 29. The deploy that sets up seed 30, sent through m3, was
answered `503 unavailable: read barrier: this node lags the leader` for as long as the SDK retried it (the leader's
heartbeats to m3 were timing out; 1-minute load about 35). No drain was made for that seed. The check took that one
setup error as the end of the part, which is a fault of the check. Changed: a call of the setup or the teardown
(never the drain) that ends in `UnavailableError` is sent again for up to 30 s and counted; a seed stopped by an
error is cleaned up after and the next one runs; `run.sh OUT_DIR seeds` runs the seeds alone. No expectation, seed,
plan or bound changed. Seeds 30 to 49 are then run once on a fresh cluster: seed 30 again, 31 to 49 for the first time.

## Control

`keep-pods.patch`: the drain still commits `draining` and places the move copies, but no pod of a draining machine is
ever released. The live case alone, same check. It must fail `zero_pods`.
