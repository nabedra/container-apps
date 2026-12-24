# EDGE-026: a cron run with retries 0 runs one attempt

Result in short: on the 1.2.3 daemon at commit `8f44f7a7` (daemon source of `be1fcf99`), one counted run on a GitHub runner judged 62 lines and none failed. 20 seeds made 60 scheduled jobs (`retries=0` exiting 1, `retries` left out exiting 1, `retries=0` with a 5 s timeout sleeping 60 s), each run once by `jobs.run` and once by its schedule. All 120 runs ended `failed` at attempt 1 with one `create` and one `start` of a container each, and 30 real minutes after the last run there was still no second attempt. The control build that treats 0 as one retry fails 26 of its 62 lines: all 120 runs have 2 attempts and 2 containers.

## What was tested

| Item | Value |
|---|---|
| Tree | branch `bl/EDGE-026` on `backlog/1.2.2` (`35847027`). The counted run built and checked `8f44f7a7`; `git diff be1fcf99 8f44f7a7 -- daemon sdk aws-handler` is empty. |
| Counted run | GitHub Actions `record.yml`, run 50906557904, https://github.com/nabedra/container-apps/actions/runs/50906557904, conclusion success (created 21:45:20Z, completed 22:24:38Z). Release binary built by the job from `8f44f7a7` (`cargo build --release --locked`, 201 s), sha256 `34d4046b3c7ee2d2fb4c6ab97ea6b7603b469acc2e8407cab8f9fb9f8c511d28`, `nca 1.2.3`. Images 23 s. Check 2,083 s (34 min 43 s), cluster start included. Load at the start of the check 2.63 2.12 0.93, at its end 0.32 0.09 0.13. |
| Runner | kernel `7.0.0-1021-aws`, 4 CPUs, 15700 MiB, Docker 29.4.2, cgroup v2 (`assets/EDGE-026/runner/runner-host.txt`). |
| Cluster | `~/nca123/bin/live`: prefix `nca-bl-edge026`, subnet `172.31.252.0/24` (checked free before), controllers `m1`, `m2`, `m4`, worker `m3`, fixture registry at `<subnet>.29:5000`. `m1` led. |
| Seeds | 26001 to 26020 (`random.Random`): each picks the controller of every call, the order of its three jobs in the deploy, and which of them are run by `jobs.run` before the occurrence. |
| Shake-out (uncounted) | On the laptop, own cluster, one seed, a 90 s wait: 62 lines, 0 failed (`assets/EDGE-026/shake-out/check.log`). See "Harness faults and reruns". |
| Control | `helpers/EDGE-026/treats-0-as-one-retry.patch` (sha256 `b0dd71c077258c63bc1768078df311a9925a68faef24c7b990ec010dd2cacc90`) on `be1fcf99`, built with `~/nca123/bin/mutant` (debug build, sha256 `5784b4d2a7c0da7a73adb2555497c65bf336fcfb26b4bf5dc5c0179bf7657c09`). Run on the laptop on the same prefix, once, with all 20 seeds and the full 1800 s wait, as `run.sh OUT start` and then `run.sh OUT finish`. `uptime` at the start of `start` 10.03 12.44 9.27, at its end 9.83 12.09 9.99; at the start of `finish` 4.14 6.60 8.05, at its end 1.09 1.42 3.12. The binary was removed afterwards. |

Where the counted run went and why, point by point of `RUNNER.md`: no bound in time is judged (the 30 minutes are a window of observation, the 5 s a setting of the job); the check needs the 4 machines of `live prepare && live enroll`; it was estimated from the shake-out at about 38 minutes with the cluster's start (about 5 minutes of runs and 30 of waiting), inside the 40, and took 34 min 43 s; it needs `~/nca123/bin/live`, `rel/CURRENT`, the clone link and only the `busybox:stable` image that `live prepare` loads; it sends nothing between machines (no route, no connection, no logs read through a controller). The shake-out and the control stayed on the laptop.

Overlay on the runner: each machine's journal holds more than 400 lines `wg could not configure the local WireGuard identity and port` (last 3,000 lines), so the overlay was not set up there. This check needs no traffic between machines, so it has no guard for that line and ran to the end. Attempts ran on all four machines, 23 of 120 on the worker.

## Reading of the record

The names of the table in the README apply: a `Cron` is a `Job(schedule=...)`, `CronRun` is `JobRun`, `crons.runs.trigger()` is `jobs.run()`. What no table covers is written in [expectations.md](../helpers/EDGE-026/expectations.md), before the first run: the simulated cluster with its simulated clock is the live cluster with 3 controllers and real time; the fake runtime's counters are the Docker events of each of the 4 machines; "3 VMs" are 3 controller containers and 1 worker container; a scheduled occurrence is that of a calendar schedule naming one minute of the day, so each job has one occurrence during the check; "`retries` left out" is a deploy whose job spec has no `retries` member.

## Sentences of the criteria

Numbers are from the counted run (`assets/EDGE-026/runner/`: `check.log`, `results.json`, `runs.jsonl.gz`, `calls.jsonl.gz`, `container-events.jsonl.gz`, `cluster-events.jsonl.gz`, `polls.jsonl`).

1. "Simulated cluster, 3 voters, 20 seeds, simulated clock." 3 voters and 4 active machines, 20 seeds: observed. Not a simulated cluster and not a simulated clock: the live cluster and real time.
2. "A cron with `retries=0` exiting 1, one with `retries` left out exiting 1, and one with `retries=0` and `timeout="5s"` sleeping 60 s." 60 jobs. All read back `retries` 0 and their schedule; the timeout cases read back 5,000 ms, the others one hour. The 20 deploy specs of the second case had no `retries` member, the 40 others had `retries` 0.
3. "Each started by `crons.runs.trigger()` and by a scheduled occurrence." Observed. 60 runs with trigger `manual` and 60 with trigger `schedule`, 20 for each case and trigger, no other run. 20 `jobs.run` calls went through each of the 3 controllers, none was refused. 28 manual runs ended before their job's occurrence, 32 were made after the scheduled run ended. The scheduled runs were created 0.99 to 1.05 s after their instant (21, 21 and 18 at three consecutive minutes).
4. "Each run ends `failed` with exactly one attempt." Observed true for 120 of 120: state `failed`, `attempt` 1, `attempts` holds only number 1, the same through all 3 controllers. The 80 runs of the exit cases have exit code 1 (`container exited with code 1`). The 40 timeout runs have `the run timed out after 5000 ms` and no exit code; their containers lived 5.25 to 6.43 s and left with status 143.
5. "The fake runtime records one start per run." Observed true on the Docker events: 120 `create`, 120 `start`, 120 `die`, one of each per run, every label with attempt 1, and no other container of these jobs on any machine. Each recorder saw a sentinel container before the first job and after the wait.
6. "No further attempt appears in the next 30 simulated minutes." Observed true in real time: at the final read 1,813.6 to 2,046.7 s had passed since each run ended, each still had one attempt, and 32 polls during the 1,806 s of waiting each saw 120 runs with a highest attempt of 1. The event log has 120 `run.failed`, all with attempt 1, and no `run.*` event with another attempt.
7. "Live cluster of 3 VMs: the first case." Observed on the cluster above: the first case is 40 of the 120 runs (20 by each trigger). The machines are Docker containers, 3 controllers and 1 worker, not 3 VMs.
8. "Negative control: a build that treats 0 as one retry records a second attempt and fails." Observed, see below.
9. "Evidence: commit hash, seeds, command, and Actions run URL or local run log." Commit `8f44f7a7`; seeds 26001 to 26020; the command is the Rerun section; the run URL is above and the logs are in `assets/EDGE-026/`.

The specification's sentences: a run that exits non-zero or exceeds its timeout ends `failed` at attempt 1 with no second attempt, by either trigger (items 4 to 6); "`retries=0` is the default" (item 2: the daemon stores 0 for a spec without the member; a `Job` of the SDK without `retries` has `retries` 0 and sends 0).

## Negative control (`assets/EDGE-026/control/`)

The patch changes one line of `job_of` in `daemon/src/state/decl_cron.rs`: the engine job of a manual or scheduled job takes `spec.retries.max(1)`. The stored declaration is unchanged, so the jobs still read back `retries` 0. Same `check.py` and seeds, on a fresh cluster of that build: 62 lines judged, 26 failed.

- All 120 runs ended `failed` at attempt 2, `attempts` 1 and 2. The machines recorded 240 `create` and 240 `start`, 120 of each with attempt 2. The second attempt was created 0.05 to 9.2 s after the first ended.
- Failed lines: for each of the 6 case and trigger cells, "attempt 1, one entry in attempts", "one create and one start", "no attempt 2 in the 1800 s after its end" and "one run.failed, attempt 1" (0 of 20 each); "no container but attempt 1" (480 events of second attempts); "no poll saw an attempt above 1" (22 of 22 polls did).
- Lines that held on the control: one run per trigger, state `failed`, the reason of the failure, how the container ended, the same through 3 controllers, 120 runs, the recorders, and the lines on the setup.

The product tree was not changed: `git diff be1fcf99 HEAD -- daemon sdk aws-handler` is empty.

## Harness faults and reruns

In the shake-out the finish phase stopped while reading the event log: the check asked for `job.*` events, which `GET /v3/events` refuses as unknown. A job run emits `run.*` events (`docs/api/v2.md` section 12) with no `final` member. The event types and the expectation E8 were corrected before any counted run (E8 lost the words about `final`), and only the finish phase was rerun, on the same cluster: 62 lines, 0 failed. No counted run and no control run was repeated.

## Not observed, and limits

- No simulated clock: the 30 minutes were waited once, for all runs together.
- The machines are Docker containers, not VMs.
- No leader change, lost machine, drain or daemon restart during or after a run.
- Only the calendar form of `schedule`; no interval. `overlap` stayed at its default.
- The failures were exit code 1 and the timeout. No other exit code, no out-of-memory kill, no image pull or start failure. The sleeping command leaves at once on SIGTERM with status 143; a process that ignores SIGTERM, or exits 0 after its timeout, was not run.
- A job with `retries` left out was written as a raw spec. The CLI's `nca deploy -f` without `retries` was not run.
- One cluster, one run of the check on the product and one of the control.

## Seen on the way, not judged

- One of the 120 runs (seed 26008, case b, manual) has a `run.failed` event and no `run.started`: its container lived 0.04 s, and the attempt's `started_at` equals its `finished_at`. `docs/api/v2.md` section 12 lists `run.started` for an attempt that starts running (`sync_run` in `daemon/src/state/decl_cron.rs`).

## Rerun

The first block is the run on the product (about 36 minutes, 30 of them waiting).

    export LIVE_PREFIX=nca-bl-edge026 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3
    ~/nca123/bin/live prepare && ~/nca123/bin/live enroll
    bash docs/testing/1.2.2-backlog/helpers/EDGE-026/run.sh OUT_DIR
    # control: ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-026/treats-0-as-one-retry.patch ~/nca123/rel/mut-EDGE-026 be1fcf99
    # then `live clean` and the same commands with NCA_BIN=~/nca123/rel/mut-EDGE-026 (exit 1)
    # where one command may not run for 36 minutes: run.sh OUT_DIR start, then 25 minutes later run.sh OUT_DIR finish

## Verdict

PASS, first attempt. Counted on a GitHub runner: 62 lines, 0 failing. 120 runs, 60 started by hand and 60 by the schedule, each end `failed` with exactly one attempt, Docker shows one create, one start and one die per run, and no further attempt appears in at least 1,813 s. The control with `retries.max(1)` fails 26 of 62 lines, with every run at attempt 2.

Named: real time stands in for the simulated clock. 1 of the 120 runs committed `run.failed` with no `run.started`; its container lived 0.04 s.
