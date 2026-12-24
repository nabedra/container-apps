# RES-019 expectations (written before the counted run)

## Second attempt (written and committed before its runs): changes to the check, the only ones

Product: `nca` 1.2.2, release binary `~/nca123/rel/nca-d5f7f1a8` (sha256 starts `db38ee04`), source at commit `d5f7f1a8` of `backlog/1.2.2`, merged into this branch (`89388b8b`). The product changed since the first attempt (#488): every machine deletes the stored job logs past the age limit every 30 s (`PRUNE_INTERVAL`, `daemon/src/machine/joblogs.rs`) and once at start, and the limit is `job_log_retention` in `/etc/nca/config.json` (`{"secs": 60, "nanos": 0}`), 7 days when absent (`daemon/src/lib.rs`, `docs/api/v3.md`). Everything else below that is not named here stays as written for the first attempt, including the rows of "Reading of the record" and sections A, L, B, S, S2, M.

Changes, with their reason:

1. **Part (c) (section C) is replaced.** It runs on the product binary itself (no patched build), on a fresh cluster of the same shape (m1 init, m2 controller and ingress, m3 worker, m4 controller), with `{"job_log_retention": {"secs": 60, "nanos": 0}}` written to `/etc/nca/config.json` on every machine before `nca install` starts its daemon for the first time. Reason: the record says "the age limit shortened through the daemon's configuration to 60 s" and "after 60 s plus one housekeeping interval", and the fixed product has both. The rows 15 and 16 of the reading table below ("there is no such configuration", "the code has no housekeeping interval") and the expectations C1 to C4 of the first attempt, `age-60s.patch` and its 70/130/190/310 s no-write listings are superseded and are not run. The housekeeping interval is the product's 30 s. The sampling step is stated below.
2. **Sections A, L, B (and S, S2) run on a daemon with the default limit (7 days), as before**, on a separate cluster (not the one of section C), with the three jobs of 100 runs for B that the first attempt settled. The only addition is S1a below, an extra reported apart.
3. **The negative control** is built from `d5f7f1a8` (`no-count-limit.patch` regenerated against that file: the same one line, `JOB_LOG_MAX_FILES` 256 to `usize::MAX`; the context lines moved). It runs sections A, L, B as before.
4. The binary is `nca-d5f7f1a8` everywhere (`run.sh`), the debug-build mutant of the age limit is gone.

### Section C (second attempt)

Fixture: image and command as in the first attempt, N = 160 lines (10,240 bytes). Job `res019c` pinned to m2 (label `res019=m2`), plus one extra job on each other machine (`res019c1` on m1, `res019c3` on m3, `res019c4` on m4), same command. The config is read back from every machine (`docker exec cat /etc/nca/config.json`) before the first run.

Timeline: t0 is when the first run is submitted. Runs of `res019c` are submitted through m1's SDK at t0, t0+13, t0+26, t0+39 and t0+52 s (five files on m2 whose ages pass 60 s at different phases of the 30 s tick); the three extra runs (m1, m3, m4) are submitted at t0. **No run is submitted on any machine after t0+52 s until the section ends.** Reason for the 13 s spacing: with a 30 s interval, five spaced files test several phases of the timer instead of one.

Observation: one sampler thread per machine (m1, m2, m3, m4), a sample about every 0.5 s: one `docker exec` into the machine that runs `stat -c '%n %s %.9Y'` over the job-logs directory. The sample's time is the midpoint of the exec's start and end on the host clock (the machine containers share the host's clock); a file's age at a sample is that time minus the file's mtime, which is when the daemon stored it. The sampling step is the time between two consecutive samples of a machine; it is expected to be under 1 s and is reported (largest, and the one straddling each deletion). The allowance for the sampling step in C3 is fixed here as 2.0 s.

Expectations:

- C0: on all four machines `/etc/nca/config.json` holds `job_log_retention` equal to `{"secs": 60, "nanos": 0}`, and the four machines are active.
- C1: the 5 runs on m2 and the 3 extra runs succeed; each run's file appears on its machine (seen by the sampler); `jobs.runs.logs(run_id)` read at once through a machine that is not the run's machine (m1 for runs on m2, m3, m4; m4 for the run on m1) returns 160 lines, numbers 1..160, last line 160, while the file exists and is younger than 60 s.
- C2 (no file is deleted before it is 60 s old): for each of the 8 files, no sample finds the file absent when the file's age at that sample is below 60.0 s; that is, the age at the first sample that finds it absent is at least 60.0 s. The bracket of the deletion (age at the last sample that found it present, age at the first sample that found it absent) is reported for every file.
- C3 (age bound): for each of the 8 files, the age at the first sample that finds it absent is at most 60 s + 30 s + 2.0 s = 92.0 s (the limit, one housekeeping interval, the sampling allowance), with no run submitted on the machine after the last submission at t0+52 s. Read as the record reads: "after 60 s plus one housekeeping interval, no file older than 60 s remains".
- C4: after the last file is gone and 5 s more, the directory of each machine holds no entry at all (no `*.log`, no `*.tmp`), and `jobs.runs.logs` raises `NotFoundError` with code `not_found` for each of the 8 runs (through m1 for runs on m2, m3, m4 and through m4 for the run on m1); a raw `GET /v3/runs/{id}/logs` of one of them through m1 answers 404 with `not_found`. (The runs stay in the job's run history, 1 to 5 runs per job, far under the 100 kept, so a `not_found` can only come from the deleted file.)
- The load average is recorded at the start and the end; if C3 is missed by little at a load above 14, that is said with the numbers. The bound is not changed.

### S1a (extra, reported apart; section S of the first attempt, before its S1)

On the default-limit cluster, after B: the three oldest files of m2 are set back to 8 days ago and the fourth to 6 days ago with `touch -d` (clock untouched). **Before** the extra run of S1 is made, the directory is polled every second for up to 40 s. Expected from the documentation (a file is deleted within 30 s after its age passes the limit, whether or not another log is stored): the three files of 8 days are absent within 30 s + 2.0 s of the set-back, with no run submitted, the file of 6 days is present, and the directory then holds 253 files. S1 as written follows unchanged (one more run: 254 files).

---

## First attempt (history)

Record: "Cron run logs bounded in size and age", first attempt. Product: `nca` 1.2.2, release binary `nca-f9505e7c`, source at commit `f9505e7c`.
Everything below is fixed before the counted run. A failed expectation is reported as it is; none is loosened afterwards.

## Reading of the record

| The record says | Read here as | Covered by the reading table? |
|---|---|---|
| cron run, `crons.runs.logs(run_id)`, "manual cron run" | job run, `cluster.jobs.runs.logs(run_id)` (`GET /v3/runs/{id}/logs`), a `Job` without schedule started by `cluster.jobs.run(id)` | yes (`Cron` -> `Job`, `crons.runs` -> `jobs.runs`) |
| `not_found` | `NotFoundError`, HTTP 404, code `not_found` | yes (error names unchanged) |
| "Simulated cluster of 3 nodes", "live cluster of 3 machines" | the live cluster of `live prepare` + `live enroll`: controllers m1, m2, m4 (3 voters) and worker m3; a run is placed on the machine named by a machine label (`res019=mN`, set with `nca machine label`) that the job `requires` | `INPROCESS.md` (decided for this run); the placement label is a device of this check, not of the record |
| "its machine" | the machine of the attempt: `attempts[-1].machine_id` of the run | no table; read from the API |
| "the kept file is 1 MiB (within one line)" | the file the machine stores under `/var/lib/nca/job-logs/` (one JSON line per log line: `timestamp`, `stream`, `message`); size S in bytes with `1048576 - L < S <= 1048576`, L the longest line of the file including its newline | no table. The code (`daemon/src/machine/joblogs.rs`, `JOB_LOG_CAP = 1 << 20`) keeps whole encoded lines |
| "the age limit shortened through the daemon's configuration to 60 s" | **there is no such configuration**: `JOB_LOG_MAX_AGE` is a constant of 7 days (`joblogs.rs` line 26) and `NodeConfig` has no field for it. The record itself names 60 s, so part (c) runs on a build whose only change is that constant (`age-60s.patch`, binary `mut-RES-019-age60`, a debug build). Nothing else of the record is run on it | no table; stated here |
| "After 60 s plus one housekeeping interval" | **the code has no housekeeping interval**: files older than the limit are deleted only inside `store`, that is, when another attempt's log is written (`prune` is called from `store` only). Part (c) is run as: write files, wait 60 s plus 10, 70, 130 and 250 s more with no write, list; then write one more file and list | no table; stated here |
| "Cron run log disk use per machine is therefore at most 256 MiB" | derived from the file bound and the count bound; not observed at the limit (that would need 256 files of 1 MiB each) | -- |
| "The logs of a run are lost when its machine is removed" (specification only, not in the PASS text) | extra row S2: after the machine that holds a log is drained and removed, `jobs.runs.logs(run)` raises `NotFoundError` | -- |
| `usage.query`, `usage.costs`, prices | no sentence of the record mentions them | -- |

## Fixture

- Image: the fixture registry's busybox (`<subnet>.29:5000/live/busybox:stable`). Command: `awk` writes N lines `NNNNNNNN` + space + 54 `x` (63 bytes, 64 with the newline) to standard output and exits 0. Numbers are 1..N, 8 digits, so a line number is read from the first 8 bytes of the message.
- Job: `reserved_cpu=0.05`, `reserved_memory=16Mi`, `stop_timeout=1s`, `requires={"res019": "mN"}`.
- Inner Docker log driver of the machines: json-file, 10 MB, 2 files (so 5 MiB is held whole by Docker while the container exists).
- A file counts as "kept" only after the attempt's container has been removed (the API answers from the container while one exists).
- The kept file is read from the machine with `docker exec <machine> cat`; the API is read through the SDK (`jobs.runs.logs`) and through one raw `GET` per run (body bytes).
- Every timing is recorded with the load average (`uptime`).

## Expectations

### A: one run writes 5 MiB of numbered lines (real binary, run on m1, N = 81,920 lines = 5,242,880 bytes)

- A1: the run succeeds (exit code 0), its attempt's machine is m1, and after the capture the machine holds one file named for the run.
- A2: file size S satisfies `1048576 - L < S <= 1048576` (L the longest line in bytes, newline included).
- A3: the file holds whole lines only (ends with a newline, every line a JSON object), the numbers are consecutive, the last number is 81,920, the first number is greater than 1 (earlier output dropped), the first number equals `81920 - lines + 1`.
- A4: `jobs.runs.logs(run_id)` through m2, through m4 and through m1 (the machine of the run) each return exactly the lines of the file (same count, same numbers, same messages), the last line included.
- A5: raw `GET /v3/runs/{id}/logs` through m2 answers 200 and the body holds the same number of lines; the body size is recorded.

### L: live cluster, a manual run writing 3 MiB (N = 49,152 lines = 3,145,728 bytes), real binary

- L1: run on m3 (the worker, not a voter): succeeds; the file on m3 satisfies A2 and A3 with last number 49,152.
- L2: `jobs.runs.logs(run_id)` through m1, m2 and m4 (each a voter that is not the machine of the run) each return exactly the lines of the file, the last included; the number of lines returned times the encoded line length is at most 1 MiB and S minus one line at least.
- L3: the same for a run on m4 (a voter) read through m1 and m2.
- The leader is named in the log (read from `cluster status`).

### B: 300 runs each writing 10 KiB on one machine (real binary, machine m2, N = 160 lines = 10,240 bytes)

- Submission: one run every 3.0 s (so about three overlap, which is cheap), the submitting controller rotating m1, m2, m4. The machine's directory is sampled every 0.5 s with `stat` (name, size, mtime in nanoseconds) so that the order in which files were stored is known by mtime even when two runs overlap. "The 44 oldest runs" is read as the 44 runs whose files have the 44 smallest mtimes; whether they are also runs 1..44 in submission order is reported.
- B1: all 300 runs succeed.
- B2: at no sample are there more than 256 `*.log` files; at some sample there are exactly 256.
- B3: after the last file is stored and the directory has not changed for 15 s, exactly 256 `*.log` files remain, and nothing else is in the directory (no `*.tmp`).
- B4: at every sample, every file that was seen before and is now absent has a smaller mtime than every file present (the oldest is deleted first).
- B5: the 44 files with the smallest mtimes are the ones absent, the other 256 are the ones present, and every one of the 300 files was seen at least once by the sampler.
- B6: `jobs.runs.logs(run_id)` raises `NotFoundError` (code `not_found`) for each of those 44 runs, through m1 or m4 (alternating); one raw `GET` of one of them is 404 with code `not_found`.
- B7: for each of the 256 other runs `jobs.runs.logs(run_id)` through m1 or m4 returns 160 lines, numbers 1..160, last line 160.

### S: age limit on the real binary (7 days), after B, product only

The limit cannot be waited out without moving the clock, which is not done. The files' modification times are set back with `touch -d` inside the machine (the clock is untouched), which is what the code reads (`prune` compares `modified()` with the limit).

- S1: three files are set to 8 days ago, one to 6 days ago, and one more run is made (the 301st). After its file appears: the three files of 8 days are absent, the file of 6 days is present, the new file is present, and the directory holds 254 files (256 - 3 + 1).

### C: age limit 60 s (build `age-60s.patch`, debug build, machine m2 on a new cluster)

- C1: 5 runs of 160 lines one after another (each file stored, then the next run); the 5 files are present, each younger than 60 s when the 5th is stored.
- C2: with no further write, the directory is listed at 70, 130, 190 and 310 s after the mtime of the 5th file. **Expected from the code: all 5 files are still present at all four times**, so the record's sentence "no file older than 60 s remains after 60 s plus one housekeeping interval" is expected to be observed false for the interval of up to 250 s without a write.
- C3: then one more run (6th). After its file appears, none of the 5 old files is present, the 6th is; no file is older than 60 s by the machine's own clock.
- C4: a 7th run made at once (within 60 s of the 6th): both the 6th and the 7th file are present (a file younger than the limit is not deleted).

### M: negative control (build `no-count-limit.patch`, binary `mut-RES-019`; limit of files `usize::MAX`)

- The same `check.py` with `--control`: sections A, L and B run as on the product; S, C and S2 are not run. Expected: A and L as on the product (all true); B2, B3, B5 and B6 false: 300 files remain, no `not_found`. The control must fail the way the record names ("keeps 300 files").

### S2: the logs of a run are lost with its machine (product only; specification sentence)

- S2: after `machines.drain` and `machines.remove` of m3 (the worker that holds the 3 MiB log of L1), `jobs.runs.logs` of that run through m1 raises `NotFoundError` whose message says the machine was removed.

## Change after the first attempt of section B (a fault of the harness; written before the rerun)

The first run of section B (one job, `res019b`) stopped at the end of the submissions: `jobs.runs.wait` of run 1 raised `NotFoundError` for the run itself. The daemon keeps only the newest 100 finished runs of a job in its run history (`RUNS_KEPT = 100`, `daemon/src/state/decl_cron.rs` line 20, `trim_runs` when a run ends), and `GET /v3/runs/{id}/logs` answers `not_found` for a run that left the history whatever its file. With one job, `not_found` for the 44 oldest runs could not tell a deleted file from a trimmed run. Its log (sections A and L true, 20 of 20; B up to the submission of run 300, 256 files present at the sample after submission 276) is kept in `assets/RES-019/run-attempt1/`.

The rerun changes only this: the 300 runs are spread over 3 jobs (`res019b1`, `res019b2`, `res019b3`, 100 runs each, the run of index k goes to job k mod 3 + 1), all pinned to m2, so every run stays in the history (100 per job) and a `not_found` can only come from a deleted file. Every expectation of B stays as written. Section S's extra run goes to `res019b1`. Nothing else changes. Because the history keeps 100 runs per job, a record run through one job can read the logs of at most 100 runs through the API, whatever the files hold.

## Not tested and why

- Anything about `usage.query`, `usage.costs`, prices, price sheets: not in this record's sentences.
- 256 files of 1 MiB each (the 256 MiB total): derived, not observed.
- The 7 days by waiting: not done (clock is not changed); S1 is the substitute and is labelled as such.
- A configuration key for the age: does not exist.
