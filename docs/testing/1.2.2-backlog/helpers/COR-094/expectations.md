# COR-094: readings and expectations, fixed before the counted run

## Readings

| The record says | What was run |
|---|---|
| "A cron" | A job with a `schedule` (the README table: `Cron(...)` is `Job(schedule=...)`, or a manual `Job`). Seeds divisible by 5 fire by a calendar schedule naming the next minute; the other seeds declare the yearly schedule `0 0 1 1 *` and are started by `jobs.run`. |
| "Simulated cluster, 3 nodes" (not in a table) | The live cluster of `~/nca123/bin/live`: 3 controllers and 1 worker, real containers, real time. |
| "20 seeds" (not in a table) | 94001 to 94020. A seed (`random.Random`) picks the controller of the deploy, of each `jobs.run` and of the reads, the order of the three jobs and the pauses (0 to 0.6 s) between their `jobs.run` calls. |
| "the cron pass interval" (not in a table) | `cron_interval`, 1 s: `daemon/src/lib.rs:498`; the job pass runs on it (`daemon/src/jobs/mod.rs:1201-1202`) and is also woken by commits. |
| "after its own start (SIGTERM)" and "killed 30 s later" | The `timeNano` of that attempt's container in the machine's `docker events`: `start`, `kill` with `signal=15`, `kill` with `signal=9`. |
| "`timeout="5s"`", "`retries=1`" | As written. `stop_timeout` is left out (the product default, 30 s). |
| "A cron without `timeout`" | A job whose declaration leaves `timeout` out. The record also says "A cron without `timeout` never has an attempt stopped for its duration"; `docs/api/v3.md` says "`timeout` defaults to one hour per attempt" and refuses `null`. So on 1.2 there is no job without a timeout: the 120 s case runs under the default of 1 h, and an attempt that outlives 1 h is not run. |
| "has no container left" | At start + 53 s, `docker ps -a` on each of the 4 machines lists no container of the run, and the `destroy` event of the container is not later than start + 53 s. |

## Order and concurrency

Seeds run one after another. Within a seed the three jobs run at the same time. The next seed starts when the runs of the
`sleep 600` and the `sleep 3` job have ended; the 120 s sleeps of the two seeds before may still be running (idle
containers). The live part runs after the seeds, alone.

Before each of the two parts the check waits for a 1-minute load below 8 (every 30 s, at most 30 minutes, then runs and
says so). A call answered `unavailable` (no leader) is sent again for up to 30 s; every such retry is counted.

## Expectations

Per seed, job `a` (`sleep 600` with SIGTERM ignored, `timeout="5s"`, `retries=1`):

- E1: one run, attempts numbered 1 and 2 and no more; one container created, started and dead per attempt.
- E2: in each attempt, `kill 15` minus `start` is at least 5.0 s and at most 5 + 1 + 2 = 8.0 s.
- E3: in each attempt, `kill 9` minus `kill 15` is between 29.9 s and 31.0 s (the record says "30 s later").
- E4: each container dies with status 137, not before its `kill 9`.
- E5: both attempts read `failed`; the run reads `failed` with the message `the run timed out after 5000 ms`.
- E6: attempt 2 starts after attempt 1's container has died.

Job `b` (`sleep 3`, `timeout="5s"`):

- E7: one run, one attempt, `succeeded`, exit 0, one container, no `kill` event, alive at least 3 s.

Job `c` (`sleep 120`, no `timeout`):

- E8: one run, one attempt, `succeeded`, exit 0, one container, no `kill` event, alive at least 120 s.

Each seed:

- E9: each run reads the same through the 3 controllers.
- E10: the declarations read back `a` 5,000 ms and 1 retry, `b` 5,000 ms and 0, `c` 3,600,000 ms and 0.

Live part (`sleep 600`, `timeout="10s"`, `retries` left out):

- L1: no container left at start + 10 + 1 + 42 = 53 s.
- L2: one run, one attempt, `failed` with the message `the run timed out after 10000 ms`.

Whole check:

- G1: no run and no job container other than the ones above.
- G2: every machine's recorder saw a sentinel container before the first job and after the last.

## Negative control

`timeout-from-run-creation.patch` makes the job pass measure the timeout from the run's `created_at` instead of the
attempt's start. The same seeds on that build (the seed part only). Expected: in job `a` the second attempt gets `kill 15`
less than 5.0 s after its start, so E2 fails for attempt 2 in every seed.
