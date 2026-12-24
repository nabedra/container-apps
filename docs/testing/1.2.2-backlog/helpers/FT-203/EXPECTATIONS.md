# FT-203 expectations, fixed before the counted run

## The record

Specification: "For an app with two or more pods, the daemon never restarts every pod for failing health at once: when every pod of the app fails `probe=live` (or its TCP check) together, the pods are removed from traffic and left running, with unchanged container IDs, and return to traffic when the failure clears; when only a subset fails, only those pods are restarted and at least one pod of the app is never restarting for health at any instant. A one-pod app is the exception: its single pod is restarted on a failing live probe once the start-up grace has passed."

Pass criteria: "In-process cluster, fake runtime and probe controller, the cluster's real clock, apps of 3 pods. (a) After the grace, all 3 pods fail live for 10 minutes: 0 restarts, all 3 `ready == False`, container IDs unchanged, and within 30 s of the failure clearing all 3 are ready. (b) One pod fails live after the grace: it is restarted once within 2 minutes, the other 2 keep their container IDs. (c) 20 seeds of random failure sets over 2, 3 and 5 pods: the maximum number of pods restarting for health at the same instant is below the pod count in every seed. (d) A 1-pod app whose pod fails live after the grace: the pod is restarted once within 2 minutes. Negative control: a build that restarts every failing pod fails (a) and (c). Evidence: commit hash, test names, seeds, the command and the run log kept under the record's evidence folder."

## Readings

| The record says | Read as | Source |
|---|---|---|
| In-process cluster, fake runtime and probe controller | The live cluster of four Docker machines (controllers m1, m2, m4; worker m3) with real containers. The probe controller is an image whose health answers are switched per pod with `docker exec` (a flag file in the pod's container). Starts and stops are read from the Docker events of every machine | the reading of this backlog for records that name an in-process cluster; no reading table of the ledger covers it |
| `ready == False` | `ready` of `cluster.apps.pods` (`GET /v3/apps/{id}/pods`) | API v3 |
| restarting for health | A pod is restarting from the first `kill` or `die` event of its container until its new process passes its first ready probe (the container's own log line, with Docker's timestamp). The narrower reading, until Docker's `start` event, is computed beside it, and criterion (c) must hold under both. Every stop of a pod's container counts, whatever caused it. The count is taken at every endpoint of these intervals, so at every instant, not at samples | no table covers it; the record does not define it |
| after the grace | Every fault starts when the youngest container of the run is at least 330 s old: past this record's and COR-056's 2 minutes, and past the daemon's start check, which lasts until the first pass or 5 minutes. COR-056 (FAIL: the daemon's window is 5 minutes, not 2) therefore does not touch this record | `docs/api/v3.md` "Health checks", `evidence/COR-056.md` |
| all 3 `ready == False` | The first poll (every 0.5 s) in which all 3 read false comes within 60 s of the faults, and every poll from there until the clearing reads all 3 false, with no `pod.ready` event of the app in between (the polls are samples, the event stream is not) | the daemon needs three failed live probes 10 s apart to take a pod out of traffic; the record gives no bound, 60 s is this check's |
| within 30 s of the failure clearing | From the return of the last command that removes a flag to the first poll with all 3 ready, at most 30 s | |
| restarted once within 2 minutes | Docker's `start` event of the new process is at most 120 s after the flag was sent, and there is no second restart until the end of the run (more than 8 minutes later) | |
| failing `probe=live` | The fault is held by the pod's process: a restart of its container clears it. With a fault that survives the restart, "restarted once" could not be observed, as the new process would fail again | the usual wedged process |
| random failure sets | Seed `s` in 1..20: pods = (2, 3, 5)[(s-1) mod 3]; `random.Random(203000 + s)` draws the size of the set uniformly in 1..pods, then the slots. Even seeds: all members start to fail at once ("together"). Odd seeds: each member at its own time in the first 30 s. A full set may be drawn | |
| "(or its TCP check)" | In the specification only, not in the pass criteria: a fourth app without `health` whose 3 pods close their port while their containers keep running, at the same time as (a), for the same 10 minutes. It is reported apart | |

## The pods

busybox `httpd`, port 8080, `health="/cgi-bin/health"`, `reserved_cpu=0.02`, `max_cpu=0.5`, `reserved_memory="16Mi"`, `max_memory="64Mi"`, default `stop_timeout` (30 s). `probe=live` answers 503 while `/tmp/fail-live` exists; `probe=ready` passes once the process is 25 s old, whatever live does. A process takes 15 s to stop. So a restart lasts at least 40 s (25 s under the narrower reading is not reached: at least 15 s), longer than the 10 s period of the live probe: pods that are each restarted on their own third failure overlap. This makes the product's case harder, not easier: a restarting pod is away longer.

## The run

All apps are deployed in one call. `t0` is after every pod is ready and the youngest container is 330 s old, under the shared timed lock and with a 1-minute load below 8. At `t0` the faults of (a), of the TCP app, of (b) (one slot, drawn from `random.Random("ft203-b")`) and of (d) start. (a) and the TCP app are cleared 600 s after the last of their faults was switched on. The 20 seeds of (c) run during those 10 minutes in four batches of five, 150 s apart, each on its own app; every flag of a batch is removed 145 s after its start.

## What must hold

- The record is complete: a marker container created and removed on every machine shows in all four event streams at the start and at the end, the streams run throughout, and every container's log holds as many process starts as Docker shows `start` events.
- No pod container stops or starts between "all ready" and `t0`.
- (a): the 3 faults last at least 600 s; no `kill`, `die`, `start` or `stop` event of the 3 containers after `t0`; the same 3 container IDs with the same start times in every snapshot (every 10 s) and the same 3 pod IDs in every poll; `ready == False` as above; all ready within 30 s of the clearing.
- (b): exactly one restart of the failing pod, within 120 s; no event of the other two, their IDs and start times unchanged; 3 ready pods at the end.
- (c): in every seed the largest number of pods restarting at one instant is below the pod count. Also, from the specification: no pod outside the failure set stops or starts; with a proper subset each failing pod is restarted exactly once; a full set failing together is not restarted at all; every pod is ready after the faults are cleared.
- (d): exactly one restart, within 120 s; ready at the end.
- A `503` that names no leader is sent again for up to 30 s and counted.

## Negative control

`restart-every-failing-pod.patch`: in `daemon/src/machine/health.rs` the condition `settled && others_serving(..)` becomes `settled`, so every pod whose live probe keeps failing is restarted, whether or not another pod of the app serves. Run with the same script on a fresh cluster, cases (a) and (c) only. Expected: (a) fails (restarts, pods ready while the fault was to last) and (c) fails (a seed reaches its pod count).
