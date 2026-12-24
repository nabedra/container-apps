# COR-317 expectations, fixed before the counted run

Product: `nca 1.2.3` at `73ec2a73` (binary `~/nca123/rel/nca-73ec2a73`, sha256 starts `136cf95e`). Everything below is written before the counted
run of `check.py` and is not changed after a result. The harness was shaken out once before that on the smallest run (N = 2 events of each type,
uncounted); the shake-out changed only harness mechanics, listed in the note.

The record (frozen): "Each matching event starts one run with the event in its environment". Its pass criteria name handlers inside apps
(`Handler("volume.create", pod_a)` and so on). On 1.2 a handler is `Job(on=[...])` and its runs are `JobRun`s.

## Reading of the names (README table, "How a 1.1 record is read on 1.2.2") and the gaps it does not cover

| The record says | Read as | Source |
|---|---|---|
| `Handler(event, ...)` in an app, `App infra` with three handlers | one `Job(on=[event])` each: `c317-a` (`volume.create`, pod_a), `c317-vol` (`volume.*`, pod_b), `c317-cap` (`capacity.needed`, pod_c) | table: `Handler(event, ...)` is `Job(on=[...])` |
| "a second app with Handler("volume.*")" | the job `c317-second`, `on=["volume.*"]`, an ordinary job | table; there is no app that holds handlers on 1.2 |
| the PodSpec of a handler | the flat fields of the job (image, command, env, `reserved_cpu`, `reserved_memory`) | table |
| `NCA_ENDPOINT` and `NCA_API_KEY` in every run | only a job with `infrastructure=True` gets them; an ordinary event job gets `NCA_EVENT` only | `plans/1.2.0/jobs.md`, notes of SEC-302 and PYCOR-029 ("Readings settled later") |
| `Delivery.state` is `delivered` after exit 0 | `JobRun.state == "succeeded"` with `exit_code` 0 (handler deliveries are dropped: `apps.deliveries` is gone). The webhook's own `Delivery.state` is read as well | `plans/1.2.0/jobs.md` "Drop `Pod.kind`, `apps.deliveries` and handler deliveries" |
| `Pod.kind == "handler"`, "a pod on a controller" | the attempt's `machine_id` of the `JobRun` and the role of that machine. A responder job (`infrastructure=True`) is placed on controllers only (`daemon/src/scheduler/handler_rule.rs`); an ordinary event job runs on normal workload capacity (`plans/1.2.0/jobs.md`, "Event jobs") | `jobs.md` |
| "port, health and metrics_port of a handler's PodSpec are ignored" | a job has no such fields: a deploy that names one is refused `400 invalid ... unknown field` (PYCOR-026 reading) | `docs/api/v3.md`, `plans/1.2.0/jobs.md` |
| "the final campaign" and `NCA_FULL=1` | N = 20 events of each type; the shake-out and the control use fewer, said in the note | task |
| in-process 3-controller cluster with a fake runtime | the live cluster of `live enroll` (3 controllers m1 m2 m4, worker m3); the start counters are read from `docker events` of the four machines | `briefs/INPROCESS.md` |

### What no table row covers (both texts, and what is run)

1. **Exact beats pattern.** The record: "An exact event type handler wins over a `prefix.*` pattern handler in the same app (only the exact one runs)", pass
   criterion "volume.create runs only pod_a once per event (never pod_b)". Release 1.2 (`plans/1.2.0/jobs.md`): "One logical run per matching committed
   event" for each job, "Reject ... overlapping patterns within one job", and "Allow one configured responder per action cluster-wide across jobs ...
   Expand wildcards before conflict checks. Ordinary webhooks, jobs and `watch` may observe the same events." There is no precedence between jobs; the
   daemon admits an event to every job whose pattern matches (`daemon/src/state/event_jobs.rs`, `admit`). So an exact job and a pattern job are both run, and
   two responders for one action are refused at deploy. `check.py` runs both readings: `R` expectations are the 1.2 text, `L` ("literal") expectations are the
   record's sentence as worded; an `L` that is false is reported, it does not set the exit code and it is not changed.
2. **Where the pods run.** The record: "a pod ... on a controller". 1.2: only responder jobs. Both are evaluated (`R4a`, `L R4b`).
3. **The key and the endpoint.** The record: every run has `NCA_ENDPOINT` and `NCA_API_KEY`. 1.2: responder jobs only (`R5b`, `L R5b`).
4. **Events whose types the record lists but a cluster does not make by itself.** `volume.create` comes from an app with a `persistent` volume once a
   responder exists: the app `c317-vols` has N slots and `retain=True`, so N `volume.create` events. This script is the provider: it answers each create request
   after the run of `c317-vol` for that event has ended (a request that was answered is no longer "current", and a responder run for it would be skipped as
   obsolete), with `volumes.done(request_id, external_id=...)`. A `volume.attach` is asked only for a volume that is `detached`, so the app is removed (N
   `volume.detach` events, answered the same way, the volumes become `retained`) and deployed again adopting the N retained volumes (`adopt=[...]`): N
   `volume.attach` events. The detach events are `volume.*` events too, so the jobs for `volume.*` run for them and the check counts them (`R2-volume.detach`);
   the attach requests are not answered (they would be repeated after 10 minutes, `volume_repeat`, which is longer than the run). `capacity.needed` comes from
   closing the shortage (`MachineScale(min=0)`) and opening it again (`min=12`) N times, each after the run of the event before has ended: a raise of the
   minimum inside an open shortage made no new event in the shake-out. `machine.joined` comes from the worker `m3` leaving and joining N times
   (`nca machine leave`, a worker invite, `nca join`), each join a new machine ID. The logs of a run that was placed on `m3` go with `m3` when it leaves, so the
   runs and their logs are read after phases A and B and before phase C.

## What is built

Image `c317-handler:1`: the fixture's client image (python 3.11) plus the SDK of this clone plus `handler.py`. The pod writes `NCA_EVENT` (as received) to
its log, `Event.from_env()` as JSON, the names of the `NCA_*` variables (never values), the machines `Cluster.from_env().machines.list()` returns (only when both
variables are set; a volume run's key is limited to its own action and `GET /v3/machines` is refused to it, so a volume run lists the volumes instead), and its listening TCP sockets. Jobs: `c317-cap` (responder, `capacity.needed`), `c317-vol` (responder, `volume.*`), `c317-a` (`volume.create`),
`c317-second` (`volume.*`), all `reserved_cpu` 0.05, `reserved_memory` 32Mi, `timeout` 3m; webhook `c317-w` on `capacity.needed`, `volume.*` and `machine.joined`,
an HTTPS receiver in the client container with a throwaway CA that the four machines trust; `MachineScale(min=0, max=64)`. Phases A (capacity.needed) and B
(volume.create, volume.detach, volume.attach) run at the same time on separate clients; phase C (machine.joined) after both. Events committed up to the deploy (id `c1`) are
not counted. A `cluster.watch()` from `c1` and a `docker events` tap on each machine run through all phases.

## Expectations (R: required, 1.2 reading; L: the record's wording, reported)

- S0 3 controllers and a worker, all active. The leader and the binary sha256 of each machine are written.
- P1 (R) two infrastructure jobs for `volume.create` and `volume.*` are refused at deploy: `409 conflict`. L P1: they can both be deployed (expected false).
- P2 (R) one job with `volume.create` and `volume.*`: `400 invalid` at `on[1]`.
- P3 (R) a job with `port`, `health` or `metrics_port`: `400` for each; the same job without them `200` (dry run). L P3: accepted and ignored (expected false).
- C-`<type>` (R) at least N committed events of each of `capacity.needed`, `volume.create`, `volume.detach`, `volume.attach`, `machine.joined` after `c1`.
- R1 (R) for every committed event after `c1`, of every type, each of the four jobs has exactly one run with that `event_id` if one of its patterns matches the type
  (exact, or `prefix.*`), and none otherwise. R1b: every run of the four jobs names an event after `c1`.
- R2-`<type>` (R) `capacity.needed`: `c317-cap` once per event and no other job; `volume.create`: `c317-a`, `c317-vol` and `c317-second` once per event; `volume.detach` and `volume.attach`:
  `c317-vol` and `c317-second` once per event, `c317-a` never; `machine.joined`: no run of any job.
- S-a (R) `volume.create` starts pod_a once per event. S-b (L) `volume.create` runs only pod_a, never pod_b (expected false: pod_b runs once per event).
  S-c (R) `volume.attach` starts pod_b once per event and pod_a never. S-d (R) `capacity.needed` starts pod_c once per event and no other job.
  S-e (R) `machine.joined` starts zero runs. S-f (R) the second job runs once per volume event (create and attach).
- R3 (R) every run ends `succeeded`, `exit_code` 0, one attempt. R3b (R) every event the webhook subscribes to has a webhook `Delivery` in state `delivered`.
- R4a (R) every run of `c317-cap` and `c317-vol` is on a controller (the machine of its attempt has role `controller`). L R4b: every run of the four jobs is on a controller.
- R5a (R) every run's log has exactly one `C317-EVENT` line and one `C317-SDKEVENT` line, no `C317-ERROR`. R5b (R) responder runs have `NCA_EVENT`, `NCA_ENDPOINT` and `NCA_API_KEY`
  set, ordinary runs have `NCA_EVENT` and neither of the other two. L R5b: all runs have all three. R5c (R) every `capacity.needed` run's `Cluster.from_env().machines.list()` returned at
  least 3 machines. R5d (R) every volume responder run's `Cluster.from_env().volumes.list()` returned (a `GET /v3/machines` from a volume run is refused: written, not judged).
- R6a (R) `NCA_EVENT`, parsed and re-serialized with sorted keys, equals the item of `GET /v3/events` with the same id, in every run. R6b (R) equals a body the webhook receiver
  got for the same id (a body is an event, or a list or an `events` list of events), for every run of an event the webhook subscribes to. R6c (R) the JSON of `Event.from_env()`
  in the pod equals the JSON of the `Event` that `cluster.watch()` delivered for the same id. R6d (R) all runs of one event saw the same `NCA_EVENT`.
- R7 (R) no run has a listening socket on an address other than loopback, and the runtime reports no `health_status` event for any handler container.
- R8 (R) the runtime created and started exactly one container per run: for every run, one `create` and one `start` event with the label `nca.alloc` =
  `_crons/<job>.<run>/1`, on the machine container of the run's attempt; no container with a `_crons/c317-` label without a run; the totals equal the number of runs.
- R9 (R) no handler container is created or started during phase C (the window in which the `machine.joined` events are made).

No expectation names a time.

## Negative control (mutant `mut-COR-317`)

`pattern-wins-over-exact.patch`: in `admit` (`daemon/src/state/event_jobs.rs`) a job whose patterns are all exact types is skipped for an event when another job's
`prefix.*` pattern also matches that event ("the pattern wins"). The same `check.py` on the mutant must fail R1, R2-volume.create and S-a (pod_a never runs for
`volume.create`). The control runs on the laptop with N = 3 events of each type (a mutant needs no 20 to show that the exact job is skipped).

## Rules of the run

`uptime` at the start and the end; one counted run on a GitHub runner (`record.yml`) when `RUNNER.md` allows; the control and the shake-out on the laptop.
A failed part is rerun once, only for a fault of the harness, and said so.
