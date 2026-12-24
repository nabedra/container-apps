# COR-318 expectations, fixed before the counted run

Product: `nca 1.2.3` at `be1fcf99` (binary `~/nca123/rel/nca-be1fcf99`, sha256 starts `9edad2e8`). Everything below is written before the counted
run of `check.py` and is not changed after a result. The harness is shaken out once before that on the smallest run (one event run, one case of
each change step), uncounted; the shake-out changes only harness mechanics, listed in the note.

## Reading of the names

`R` expectations are the 1.2 reading and set the exit code. `L` ("literal") expectations are the record's wording; they are printed and do not set
the exit code.

| The record says | Read as | Source |
|---|---|---|
| `Handler("capacity.needed", ...)` in the app `web` | `Job("h318", on=["capacity.needed"], infrastructure=True)`; a 1.1 handler ran on a controller with a key, which on 1.2 is a responder. A responder needs a `machine_scale` | README table (`Job(on=[...])`), "Readings settled later" (COR-317), `docs/api/v3.md` |
| the handler's timeout and image | `Job.timeout`, `Job.image` | README table (flat fields) |
| a second handler | `Job("h318b", on=["machine.joined"])`, an ordinary event job (no machine joins, so it never runs) | README table |
| `apps.deliveries(app_id, limit)` | `jobs.runs.list("h318", limit=...)` | handler deliveries are dropped (`plans/1.2.0/jobs.md`, "Drop `Pod.kind`, `apps.deliveries` and handler deliveries") |
| state `delivered` | `JobRun.state == "succeeded"`, `exit_code` 0 | "Readings settled later" (COR-317) |
| attempts 1 | `JobRun.attempt == 1` and one entry in `JobRun.attempts` | `status.py`, `JobRun` |
| `pod_id` of the last attempt, `last_attempt_at` | `attempts[-1]["pod_id"]`, `attempts[-1]["started_at"]` | `JobRun.attempts` |
| "one of kind handler" in `apps.pods` | the run's pod is listed by `machines.pods(machine)` with `job_id` and `run_id` and no `app_id`; `apps.pods("web")` lists the app's replicas only | "Drop `Pod.kind`" ("Readings settled later", COR-209), `jobs.md`: "`apps.pods` lists app replicas only" |

### What no table row covers (both texts, and what is run)

1. **`apps.logs(app_id, pod_id=...)` shows that run's output.** 1.2 has `jobs.runs.logs(run_id)`, whose records carry `pod_id` (`docs/api/v3.md`, "Run history").
   Run: `jobs.runs.logs` of each run (R), and `apps.logs("web", pod_id=<the run's pod>)` as the record words it (L).
2. **"Handler-only app: desired_pods 0".** `plans/1.2.0/jobs.md`: "No handler-only app." A job has no `AppStatus`. Run: an event job deployed with no app of its
   id; `apps.status` and `apps.pods` of that id, `apps.list`, `jobs.runs.list`, `machines.pods` of every machine, `docker ps -a` of every machine (R: no
   app, no run, no pod, no container). L: `apps.status(id).desired_pods == 0`.
3. **The handler's listener.** A 1.2 job "has no listener, probes, metrics port". Run: the run's program opens a TCP listener on 8080 (the port of
   `web`'s route) itself and counts every accepted connection; before it sleeps it connects once to its own pod address, which shows that the listener
   accepts there, and that one connection is counted apart.
4. **`Change.requires_rollout` of a removal.** `jobs.remove` returns nothing. The removal is sent as the raw `DELETE /v3/jobs/h318b` that the SDK sends,
   and its answer is read.
5. **A handler change is a deploy of the app on 1.1.** On 1.2 it is a deploy of the job. Each change step deploys `web` (unchanged) and the job together,
   so that a change of `web` would show in `changes`.

## Setup

Cluster of `live prepare` and `live enroll`: controllers `m1` `m2` `m4`, worker `m3` (the record says 3 machines; the fourth is what the tool makes).
The record says "in-process and live": the in-process part is run on this live cluster.

`web`: `scale=2`, `port=8080`, `Route("web318.test", https=False)`; answers every request with `web <slot> <hostname>`, and samples `web.internal`
from inside each pod every 0.5 s (a raw A query to the pod's nameserver, and `getaddrinfo`).
`h318`: prints `NCA_EVENT`'s id, listens on 8080, tests itself once, sleeps 10 s, prints the counts.
`MachineScale(min=0, max=64)`; each event is made by `min=12`, its run is waited for, then `min=0` closes the shortage.

A run's window is from the time the run's program prints that it listens to the time it prints its counts (one host clock).

## Expectations

- S0 (R) 3 controllers and 1 worker, all active.
- S1 (R) `web` has 2 ready pods and the route answers 200 from a `web` pod through both ingress machines before any event.
- E1 (R) 5 `capacity.needed` events are committed and `h318` has one run for each.
- D1 (R) in every poll that lies wholly inside a run's window: `apps.pods("web")` is the same 2 pod ids as before the events, both with `app_id` web and
  no `job_id`; `machines.pods` of the 4 machines lists exactly one pod of a job, with `job_id` h318, that window's `run_id` and no `app_id`. Each window has
  at least 5 such polls. L D1: `apps.pods("web")` lists 3 pods, 2 of kind "app" and 1 of kind "handler".
- D2 (R) every `apps.status("web")` poll from before the first event to after the last run has `desired_pods` 2 and `ready_pods` 2.
- D3 (R) 20 instants, fixed as window start + 1, 3, 5 and 7 s: at each, the first sample of each `web` pod at or after it lies inside the window and both
  its sources give exactly the 2 app pod addresses. All other samples inside the windows are counted and must be the same. The run pod's address is in none.
- D4 (R) 200 requests (40 in each window, alternating between the two ingress machines): each lies inside its window, is answered 200 by a `web` pod; both
  `web` pods answer.
- D5 (R) each run's listener: 0 connections besides the one from itself, and that one arrived.
- A1 (R) `jobs.runs.list("h318")` has exactly 5 runs, one for each of the 5 events, each `succeeded`, exit 0, `attempt` 1, one attempt entry with a `pod_id`.
- A2 (R) the logs of each run contain its event's id, and every log record has the `pod_id` of the attempt. L A2: `apps.logs("web", pod_id=...)` gives the
  run's output.
- C1 change of the handler's timeout, C2 change of its image, C3 a second handler added, C4 the second handler removed. Each (R): the pod ids of `web`,
  the generation of `apps.status` and of each pod, and the ids of `web`'s containers are the same before and 30 s and more after; every `Change` of the
  step's answer has `requires_rollout` false; the step really changed the job (C4: the job is gone).
- W1 (R) from the start of the event phase to the end of C4 the machines' Docker reports no create, start, die or destroy of a `web` container.
- H1 (R) the job deployed alone makes no app, no pod and no container. L H1: `apps.status(id).desired_pods == 0`.

## Negative control (mutant `mut-COR-318`)

`bump-generation-on-handler-change.patch`: in `daemon/src/state/decl_cron.rs`, a committed change or removal of a job with `on` bumps the generation of
every app pod (the call `apps.restart` uses). The same `check.py` with 5 runs on a cluster of this build must fail C1 to C4 (pod ids or generation
change). It runs on the laptop.
