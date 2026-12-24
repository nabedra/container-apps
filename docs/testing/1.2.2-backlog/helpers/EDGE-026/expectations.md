# EDGE-026: reading and expectations (written before the first run)

## Reading of the record

From the table of names in `../../README.md`: `Cron(...)` is a `Job` with a schedule, `CronRun` is `JobRun`, `crons.runs.trigger()` is `cluster.jobs.run()`, `CronRun.attempt` is `JobRun.attempt`.

What no table covers:

1. "Simulated cluster, 3 voters, simulated clock" is the live cluster with its 3 controllers. The daemon has no clock to drive, so the "30 simulated minutes" are 30 real minutes, waited out once for all seeds together, counted from the end of the last run.
2. "The fake runtime records one start per run" is the `create` and `start` events of the inner Docker of each of the 4 machines, told apart by the container label `nca.alloc` (`_crons/<job>.<run>/<attempt>`).
3. "Live cluster of 3 VMs: the first case" is the same cluster: 3 controller machines and 1 worker, Docker containers and not virtual machines. The first case is the cell `a`.
4. "A scheduled occurrence" is one of a calendar schedule `M H * * *` (UTC) that names one minute of the day, so each job has one occurrence during the check. One job is started both ways: once by `jobs.run` and once by its schedule, never both active at once (`overlap` is `skip` by default).
5. "A cron with `retries` left out" is a deploy whose job spec has no `retries` member. The spec is what the SDK serialises, with that member removed. What the SDK itself sends for a `Job` without `retries` is read too.

## Setup

- Seeds 26001 to 26020. Per seed 3 jobs `e26-<seed>-<case>`, `reserved_cpu` 0.05, `reserved_memory` 64 MiB, image `busybox:stable` of the fixture registry.
  - `a`: `retries=0`, command exits 1.
  - `b`: `retries` left out, command exits 1.
  - `c`: `retries=0`, `timeout` 5 s, command sleeps 60 s (it leaves at once with status 143 on SIGTERM).
- The seed (`random.Random(seed)`) chooses the controller of each call, the order of the three jobs in the deploy, and which one or two of the three are triggered before the scheduled occurrence (the others after it ended).
- The occurrences are spread over 3 minutes (`(seed - 26001) mod 3`), the first at least 75 s after the deploys begin.
- 20 x 3 cases x 2 triggers = 120 runs.

## Expectations

For each of the 120 runs, judged at the final read, at least 1800 s after it finished:

- E1 the job has exactly one run with this trigger (`manual` or `schedule`);
- E2 its state is `failed`;
- E3 `JobRun.attempt` is 1 and `attempts` has one entry, number 1;
- E4 it failed for the case's reason: `a` and `b` exit code 1; `c` the message `the run timed out after 5000 ms`;
- E5 the 4 machines record exactly one `create` and one `start` for the run, on one machine, with attempt 1;
- E6 the container ended as the case says: `a` and `b` with status 1; `c` after at least 5 s and less than 60 s;
- E7 at least 1800 s passed from its end to the final read, and then there is still no attempt 2;
- E8 the event log has exactly one `run.failed` for the run, with attempt 1, and no `run.*` event with another attempt;
- E9 the run reads the same through all 3 controllers.

Over the whole cluster:

- P0 3 voters and 4 active machines;
- P1 every job reads back with `retries` 0, its `timeout` and its schedule; the deploy body of `b` had no `retries` member;
- P2 a `Job` of the SDK without `retries` has `retries` 0 and sends 0;
- P3 each run triggered before the occurrence had ended before the job's scheduled minute;
- G1 there are exactly 120 runs in the cluster;
- G2 no container of a job `e26-` exists that is not attempt 1 of one of the 120 runs;
- G3 the recorder of each machine saw a sentinel container at the start and another after the wait (it recorded the whole time);
- G4 every poll during the wait (every 60 s) saw 120 runs, none with an attempt above 1.

## Negative control

`treats-0-as-one-retry.patch`: in `daemon/src/state/decl_cron.rs` the engine job of a manual or scheduled job takes `max(retries, 1)`. The same check must fail: E3 and E5 for every run (2 attempts, 2 containers), with E7, E8, G2 and G4.
