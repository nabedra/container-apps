# Cron

`Cron.tla` models crons and jobs (plan `plans/1.0.0.md`, Protocol rules "Time" and "Cron pass", register rows
C01–C09, liveness row C04). Status: work in progress, see "Status" below.

## Model

- Three machines (model values `m1 m2 m3`) can lead or run jobs; two crons; scheduled times `{1, 2}`; true time
  `now` runs to `MaxTime + MaxDrift`; each machine's clock is `now + skew[m]`, `|skew| <= MaxDrift`.
- Raft is one linearizable log. `RecordCronOccurrence` and `RecordJobAttempt` proposals travel in set channels,
  are consumed by `apply` (a rejected one commits as a no-op), and can be proposed again by the same or another
  leader (duplicates). `apply` re-checks pause, the cursor (`scheduled_at` after the newest recorded occurrence or
  the resume cursor), the forbid rule, the attempt id, the retry bound, the machine and the replace wait.
- The leader's cron pass proposes the latest scheduled time at or before its own clock and after the cursor,
  stamped with that clock reading. Under `forbid` with a running or unknown run, `apply` records the occurrence as
  skipped (`run = 0`). Under `replace`, `apply` puts a stop intent on the cron's other busy runs, and an attempt of
  the new run commits only when every other run of the cron is confirmed stopped.
- The job reconciler (any believing leader) proposes the next attempt for a run that has none, whose last attempt
  failed with retries left, or whose attempt's machine is committed unreachable.
- Machines start the attempt their view lists, end it (`ok`, or `failed` for a non-zero exit or timeout), remove
  containers their view no longer lists, and report; reports apply only while the machine reaches a voter.
- A run is busy (running or unknown) while it waits for an attempt, has one active, or has an attempt no report has
  confirmed ended (its machine may be lost and still run it).

Faults, each with a budget of one in every baseline: `LeaderChange` (the old leader stays stale until
`NoticeDeposed`), `Crash` (a leader daemon loses its volatile state, e.g. between commit and start),
`ClockDrift` (`MaxDrift = 1`), `MachineLoss` (with `MachineReturn` as unfair healing).

## Fairness (`LiveSpec`)

| Fair action | Mechanism |
| --- | --- |
| `CronPass(l, c)` | the leader's cron pass (schedule timer) |
| `CommitOcc(c)`: apply of a current-term occurrence proposal | the cron pass ends with its entry's commit (OpenRaft, quorum exists) |
| `\E m : StartRun(l, i, m)` | job reconciler starting a recorded run that has no container (cluster reconciler loop) |
| `CommitAtt(i)`: apply of a current-term attempt proposal | commit of the job reconciler's entry (OpenRaft) |
| `\E n : Elect(n)` | election timer |
| `Tick` | the model clock advancing |

The two commit conjuncts are not listed word for word in the frozen table for C04; they are the commit half of the
two listed mechanisms. Flagged for the lead.
