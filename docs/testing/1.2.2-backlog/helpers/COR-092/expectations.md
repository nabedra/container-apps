# COR-092: expectations, fixed before the counted run

## Reading of the record

Reading table of the backlog ("How a 1.1 record is read on 1.2.2"): `cluster.crons.runs.trigger(cron_id)` is
`cluster.jobs.run(job_id)`, `nca cron trigger ID` is `nca job trigger ID`, a cron with `schedule=None` is a manual
`Job`, `CronRun` is `JobRun`, `runs.get`, `runs.wait` and `runs.logs` are `cluster.jobs.runs.get`, `.wait` and `.logs`,
`pod_spec.x` is the flat field `x`, `cpu` and `memory` are `reserved_cpu` and `reserved_memory` (with `max_cpu` and
`max_memory`, which are what Docker enforces).

Not covered by a table:

- "Simulated cluster, 3 nodes" and "the fake runtime exiting 0 after 2 s": run on a live cluster of 3 machines, all
  controllers, with real containers that run `sleep 2`. The repository's in-process harness does not run on 1.2.
  The worker of the standard fixture leaves the cluster before the run.
- "Fake runtime start and stop counters": Docker's event stream on every machine.
- "Its attempt starting": the Docker `start` event of the attempt's container. The run record's
  `attempts[0].started_at` is judged as well; both must hold.
- "Completion" (for `runs.wait`): the run record's `finished_at`, the commit of the terminal state. The clocks of the
  client, the machines and Docker are one kernel clock. The time after the container's `die` is reported too.
- "Exactly 1 attempt" and "no further attempt": the run record lists one attempt numbered 1, and Docker shows one
  container create and one start for the run. The record's negative control ("runs attempts with the pod restart
  policy") starts a container again inside an attempt, so an attempt is judged at both places.
- "A cron, including one with `schedule=None`": odd seeds use a job with `schedule=None`, even seeds a job with a
  yearly schedule and `overlap="allow"` (the default `skip` refuses a second manual run while one is unfinished).

## Seeded part: seeds 1 to 20, 5 runs each, one seed after the other

Per seed, `random.Random(seed)` draws for each of the 5 runs the controller that is triggered through, the one that is
polled, the one that is waited on and a pause of 0 to 0.5 s before the trigger, and then which run's container is
inspected. The job: `command=["sleep", "2"]`, `env={"COR092": "seed-N"}`, `reserved_cpu=0.1`, `max_cpu=0.25`,
`reserved_memory="32Mi"`, `max_memory="64Mi"`. Each run has a thread that calls `runs.get` every 100 ms (start to
start) until 2 s after a terminal state, and a thread that calls `runs.wait(run_id, timeout="30s")` as soon as the
trigger has answered. A run that is not `succeeded` when its seed ends is cancelled.

Each tag holds only if it holds for all 100 runs.

| Tag | Expectation |
|---|---|
| S1 | State `succeeded`; `finished_at` minus the Docker start, `finished_at` minus `attempts[0].started_at` and the first poll that reads `succeeded` minus the Docker start are each at most 10 s |
| S2 | `attempt` 1, `attempts` is one entry numbered 1, one create and one start, no container of another attempt number |
| S3 | Trigger answer and polls: states only `pending`, `running`, `succeeded`, never going back; `attempt` never goes down and is never above 1; no poll error; at least 10 polls |
| S4 | The states seen are `pending`, `running`, `succeeded`, each at least once |
| W1 | `runs.wait` returned at most 1.0 s after `finished_at` |
| W2 | `runs.wait` returned `succeeded`, not before `finished_at` (5 ms for millisecond rounding) |
| T1 | The trigger returned a `JobRun` in state `pending`, trigger `manual`, before the container ended (the answer time is reported; the record gives no number) |
| R1 | Every container of the run was destroyed |
| P1 | The attempt ran on one of the 3 machines |
| X1 | One container exit, code 0 |
| E1 | The finished run reads the same through the 3 controllers |
| I1 | The inspected container (one per seed): the job's image, command and env, a CPU limit of 0.25 and a memory limit of 64 MiB |

After the part: G1, 10 s after the last seed the cluster lists exactly 100 runs of these jobs, 5 per job, each with one
attempt; G2, Docker on every machine shows 100 creates, starts, dies and destroys for them and none for another run or
attempt; G3, `docker ps -a` on every machine lists none of them; G4, every event recorder saw a marker container before
and after.

## Live part: one run

A job with `schedule=None`, `command=["sh", "-c", "echo $GREETING"]`, `env={"GREETING": <value of this run>}`.

| Tag | Expectation |
|---|---|
| L1 | The stored job has `schedule` null, the command and the env value |
| L2 | `nca job trigger` on m1 returns a run in state `pending`, trigger `manual` |
| L3 | `runs.wait` and `runs.get` read `succeeded`, exit code 0 |
| L4 | `runs.logs` holds the value |
| L5 | Within 30 s `docker ps -a` on the machine that ran it lists no container of the run |
| L6 | `runs.logs` still holds the value then |
| L7 | 15 s later: one attempt, one create, one start, one destroy |

## Negative control

The same `run.sh` with `--seeds 1,2,3` (15 runs) and the live part, on a fresh cluster whose daemon is built from the
product with `restart-policy.patch`: one condition in `daemon/src/machine/reconciler.rs` that keeps a job's exited
container from being started again is switched off, so an attempt's container is restarted as a pod's is.
Expected: S2 (more than one start of the run's container), S1 and W1 fail. The run record's `attempt` number is
reported as observed; the patch does not change how the leader numbers attempts.

## Waiting and faults

The counted part starts when the 1-minute load average is below 8 (checked every 30 s, at most 30 minutes). A `503`
that names no leader is sent again for up to 30 s and counted.

## Second attempt (written before its run)

The product changed: every wait of the Python SDK now polls every half second (`f72e0cd5`), where it slept 1 s after
each answer. The daemon's source is unchanged since `dffcb3e0`, so the binary is the same, `nca-dffcb3e0`; the SDK is
the one of this branch after the merge of `backlog/1.2.2`.

No change to `check.py`, `run.sh`, an expectation, a bound or the setup. Completion stays the run record's
`finished_at`.

The whole product run is made once: seeds 1 to 20 and the live part, on a fresh cluster of the same shape. The negative
control is not run again: it failed as the record names in the first attempt and it rests on the daemon, which has not
changed.

Only the start differs: the run takes the shared lock `~/nca123/locks/timed.lock` and, holding it, waits for a 1-minute
load below 8 for up to 60 minutes (30 minutes before `run.sh`, then the 30 minutes `run.sh` waits itself), after which
it starts anyway.

## Round of 2026-12-23 (written before its runs)

No expectation, bound, count or setup changes. Product: `b1995a73` (`backlog/1.2.2`). Changes to the check, each with its
reason:

1. `check.py` also records, for each run, when the end could first be read through the API (`end_read` in `runs.jsonl`
   and `live.jsonl`, two rows under `measured`, and the detail of a W1 failure): the first answer that read a terminal
   state and the send time of the last read that still answered pending or running, both after `finished_at`. It takes
   them from the reads the check already makes, the 100 ms polls and the requests of `runs.wait`, whose send and answer
   times a wrapper around the waiting client's transport notes. It adds no request and no expectation reads it. Reason:
   a miss of W1 then shows whether the client or the commit was late. A read is linearizable on the product
   (`read_barrier`), so a read sent after the commit cannot answer `running`.
2. The live part waits through a client of its own (again controller m1) so that its reads are recorded the same way.
3. `runner.sh` is new: it runs the unchanged `run.sh` on a GitHub-hosted runner, and for the control first builds
   `restart-policy.patch` there (a release build, where the first attempt used a debug build).

Where it runs: GitHub runners, one host per cluster, instead of the loaded laptop. One run has seeds 1 to 20 and the
live part, another the control (seeds 1 to 3 and the live part). The cluster, the SDK's half-second poll, the 1.0 s from
`finished_at` and the 100 of 100 are unchanged. An uncounted shake-out (seeds 1 and 2 and the live part) goes first.

