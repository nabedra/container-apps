# IDM-011 expectations (written and committed before the counted run and the control run)

Record: "Repeated pause or resume loses no occurrence" (`python3 ~/nca123/bin/show.py IDM-011`). The record is binding; an earlier reading of it (3 voters in a simulation, 30 seeds, pass timer 30 s, second resume 5 s after an occurrence falls due, a resume-as-new mutant) agrees with it.

## Names (README reading table, and what it does not cover)

| Record | Read as |
|---|---|
| `crons.pause(cron_id)`, `crons.resume(cron_id)` | `cluster.jobs.pause(job_id)`, `cluster.jobs.resume(job_id)` (`POST /v3/jobs/{id}:pause`, `:resume`) |
| `crons.runs.list(cron_id)` | `cluster.jobs.runs.list(job_id)` (`GET /v3/runs?job_id=`), a `JobRun` per occurrence |
| an every-minute cron | `Job(schedule="1m")`, an interval schedule whose occurrences are the full minutes of UTC (COR-205) |
| "cron pass" timer | `NodeConfig.cron_interval` (default 1 s), set to 30 s in `/etc/nca/config.json` of every machine before the first start of the daemon (`helpers/IDM-011/up.sh`); the clock is never changed |
| simulated cluster, 3 voters, 30 seeds | the live cluster (3 controllers m1, m2, m4 as voters, worker m3), seeds 1 to 30 (`INPROCESS.md`) |
| "a run starts or stops" | a run of the job in the list changes state because of the call; a job run's state read through the API |

Not covered by a table: `crons.pause`, `crons.resume` and `crons.runs.list` have no row of their own in the README; the readings above follow the evidence notes of RES-019, COR-124, COR-205 and the IDM-20x records. The record's sentence about `usage`, prices or price sheets: it has none, so nothing is left out for release 1.2.3.

## What the daemon does (read before the run, product commit `acee3f27`)

- `POST /v3/jobs/{id}:pause|resume` proposes `SetCronPaused` (`daemon/src/api/v2/crons.rs`), applied by `set_paused` (`daemon/src/state/jobs.rs`): `if was == paused { return Ignored }`, otherwise a resume stores `cursor = max(cursor, entry time)`.
- The cron pass (`daemon/src/jobs/mod.rs` `cron_pass`, run by `CronTask` every `cron_interval`, first pass at the start of the leader's term) proposes `RecordCronOccurrence` for the latest due occurrence that is after the newest recorded one and after the cursor. `record_occurrence` ignores an occurrence that is committed more than `LATE_OCCURRENCE_MS` = 10 s after its time.
- So with a 30 s pass timer an occurrence at time T is recorded at the pass that falls in [T, T+30); it becomes a run only if that pass falls in [T, T+10]. The window of the record, "after the second resume and before the cron pass records it", is therefore (T+5, T+10) for a pass at T+k with 5 < k < 10. The pass phase k is the second of the 30 s period in which the leader's term started; it is made the same for every occurrence by choosing the second at which `nca init` is typed on m1 (`helpers/IDM-011/init.sh`: target k = 7.6 s, accepted 7.0 to 8.3 s, read from the daemon log "became leader" of m1). The cluster is built once; the leader must stay m1 and in the same term (read at the start and at the end from the status and from the daemon logs).

## Plan of the counted run (`helpers/IDM-011/check.py`)

30 seeds in 3 waves of 10 (seeds 1 to 10, 11 to 20, 21 to 30; waves 180 s apart; the waves overlap in time). Each seed has two jobs of its own (`idm011-aNN`, `idm011-bNN`). A probe job `idm011-probe` (every minute, never paused) runs throughout and gives the pass phase of every minute.

Part A of seed s (T is the full minute of its wave, `T_w = T_0 + 180 w`):
1. At T-280 s (second 20 of a minute): deploy `idm011-aNN` (`schedule="1m"`, busybox `sh -c "echo tick"`), then `pause` at once through controller `c_p1`.
2. `pause` again through a different controller `c_p2`, `g1` seconds after the first answer (`g1` uniform in [0, 120]).
3. `resume` through controller `c_r1` at `R1 = T + 5 + j2 - g2` (`g2` uniform in [5, 120], redrawn while `R1` is within 3 s of a full minute), so the first resume is 115 s to 0 s before T.
4. `resume` again through a different controller `c_r2` at `R2 = T + 5 + j2` (`j2` uniform in [0, 0.4] s), that is 5.0 to 5.4 s after the occurrence T falls due.
5. Wait until T+45 s, read `runs.list`, delete the job.
Every draw is `random.Random(f"IDM-011/A/{seed}")`; the draws and every call's send and answer times are written to `results.json`.

Part B of seed s (the pause-twice variant): deploy `idm011-bNN` at T-122 s (`schedule="1m"`, busybox `sh -c "sleep 150"`, so its occurrence at T-120 is the first; the job is not paused before it). When its run is seen `running`, wait `r1` seconds (uniform in [3, 10]), `pause` through `c_b1`, wait `gB` seconds (uniform in [0, 120]), read the run, `pause` through a different controller `c_b2`, read the run at once and again 1.5 s later. Wait until the run ends, read the run and `runs.list`, delete the job. Draws: `random.Random(f"IDM-011/B/{seed}")`.

## Expected, every line is a `CHECK` line of the log and required unless said otherwise

Setup and phase (once):
- S1. The daemons run with `cron_interval` 30 s: the pass phase measured from the probe job is the same at every minute (spread under 1.0 s) and the gap between two passes is 30 s: the probe's runs have `created_at - scheduled_at` between 7.0 and 8.5 s for every minute boundary seen before the first seed, and for the boundary of every wave.
- S2. The leader (m1) and its term did not change between the start and the end of the check (`became leader` lines of the machines' daemon logs count the same).

Part A, per seed:
- A1. `pause` answered success (2xx) and the job reads `paused` true on all three controllers. Pause 2 (different controller) answers success; the job's read before and after it is equal (`paused`, `version`, `incarnation` and the declaration); `runs.list` is empty after it.
- A2. While paused (from the first pause to the first resume) the run list stays empty: read at the second pause, at R1 - 1 s, with at least 2 full minutes passing between the first pause and R1 in seeds where `g2` is short. (Occurrences fall at full minutes T-240, T-180 and T-120 while every job is paused.)
- A3. `resume` 1 answers success and the job reads `paused` false on all three controllers (the job `version` is read and recorded, not judged: it may not move on a pause).
- A4. Resume 2 (different controller from resume 1) is sent between T+5.0 and T+5.4 s, answered success before the occurrence T is recorded (answer time earlier than the `created_at` of the run of T: the non-vacuous precondition), and the job's read before and after it is equal (`paused` false, `version`, `incarnation`, declaration).
- A5. The occurrence T appears exactly once in `runs.list(job)` (`scheduled_at` = T, trigger `schedule`), its `created_at` is within 10 s of T (not late), and its run is `succeeded` with exit code 0 at T+45 s.
- A6. Nothing else is in the list: the only other run allowed is the occurrence T-60 when resume 1 was before T-60 (`R1 < T-60`); it must then also be there exactly once and `succeeded`. No run is `skipped`. No run for a full minute before R1.
- A7. No occurrence while paused: no run has `created_at` before the answer of resume 1.

Part B, per seed:
- B1. The run of the occurrence T-120 appears once, `running` before the first pause; pause 1 answers success and the job reads `paused` true.
- B2. Pause 2 (different controller) answers success after the run is already `running` and before it finishes (the answer time is before the run's `finished_at`: non-vacuous); the job's read before and after is equal; the run is `running` (same attempt 1) when read before, at the answer and 1.5 s later.
- B3. The run ends `succeeded` with exit code 0, one attempt, and ran at least 148 s from `started_at` to `finished_at` (the `sleep 150` was not cut short).
- B4. `runs.list(job)` holds exactly this one run; no occurrence appeared while the job was paused.

Aggregate (the record's PASS): A1 to A7 and B1 to B4 hold in all 30 seeds; in all 30 seeds the second resume was answered after T+5.0 and before the occurrence was recorded (A4); the seeds used distinct controller pairs as drawn.

## Negative control

The binary of `helpers/IDM-011/resume-always-new.patch` (one line: `if was == paused && paused` in `set_paused`, so a resume of a job that is not paused stores the cursor again) built from `acee3f27` as `~/nca123/rel/mut-IDM-011`. The same `check.py`, the same seeds, on a fresh cluster brought up the same way (same phase). It must fail A5 in every seed (the occurrence T is lost, because the second resume moved the cursor to T+5 s) and must pass the parts that do not involve the second resume (B1 to B4, A1 to A3). If it does not fail A5 the control is reported as not failing.

## What is not run as written

- The simulated cluster with a fake runtime; the live cluster of 3 controllers and a worker stands in (INPROCESS.md). The cron pass timer is lengthened as the record says; no clock is changed.
- A leader change between the two requests is in the specification, not in the pass criteria; it would also move the pass phase that the record's window depends on, so it is not run.
- The requests of the pairs go through different controllers by the SDK, not through the CLI.
