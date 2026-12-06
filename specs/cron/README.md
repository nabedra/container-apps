# Cron

`Cron.tla` models crons and jobs (plan `plans/1.0.0.md`, Protocol rules "Time" and "Cron pass", register rows
C01–C09, liveness row C04). Status: NOT GREEN. The safety baseline does not finish within the size limit after
two abstraction passes; see "Status".

## Status (branch `dr/cron`, 2026-12-06)

No `tla_check.py` run was made (the brief allows it only when every single run is green), so there is no
`nabedra-tla-summary` verdict. Hand runs, TLC v1.8.0, two workers, default heap:

| Row | Property or goal | Kind | Baseline | Verdict | Mutant (trace length) or witness |
| --- | --- | --- | --- | --- | --- |
| C01 | `OccurrenceCompleted` | W | `Cron.cfg` constants | reached | `witnesses/occurrence_completed.cfg`: 9 states |
| C02, C03, C04 (S) | `G17_OneRunPerOccurrence` | S | `Cron.cfg` | no violation to depth 14 (not exhaustive) | `apply_no_recheck`: caught, 9 states |
| C05 | `ForbidNeverOverlaps` | S | `Cron.cfg` | no violation to depth 14 | `forbid_unknown_not_running`: not found within depth 14 (run cut at 2 min) |
| C06 | `ReplaceStopsBeforeStart` | S | `Cron.cfg` | no violation to depth 14 | `replace_no_wait`: caught, 14 states (after 5.3M distinct states) |
| C07 | `AttemptIdsDistinct` | S | `Cron.cfg` | no violation to depth 14 | `attempt_id_unchecked`: caught, 11 states |
| C07 | `AttemptsBounded` | S | `Cron.cfg` | no violation to depth 14 | `retry_off_by_one`: not found (run cut) |
| C08 | `CatchUpAtMostOne` | S | `Cron.cfg` | no violation to depth 14 | `fire_oldest_missed`: caught, 6 states |
| C09 | `NoOccurrenceWhilePaused` (action property) | S | `Cron.pause.cfg` | not run | `apply_ignores_pause`: caught, 6 states |
| C04, C02 (L) | `DueOccurrenceEventuallyRuns` | L | `Cron.live.cfg` | not run | `fire_on_exact_tick`, `new_leader_ignores_unstarted`: not run |

Mutant runs above have no passing control, because the baseline they share does not finish; they show only that
the property rejects the mutation.

## Baselines

| Baseline | Workload | Budgets | Result |
| --- | --- | --- | --- |
| `Cron.cfg` | c1 `forbid`, c2 `replace`; Sched `{1,2}`, MaxTime 2, MaxDrift 1, Retries 1, no pause | one leader change, one leader crash, one clock drift, one machine loss | Symmetry on machines, no constraint. After pass 2: 7,044,371 distinct states at depth 14 after 4 minutes, 5,080,299 states left on the queue and growing; stopped. Before pass 2: 13,312,888 distinct states at depth 15 after 9 minutes, stopped |
| `Cron.pause.cfg` | c1, c2 `allow`; one pause | as above | not run |
| `Cron.live.cfg` | c1 `allow`, c2 `forbid` | as above, no symmetry | not run; it will be larger than `Cron.cfg` |

Abstraction passes made: (1) `apply` consumes a proposal (a rejected one commits as a no-op), so channels shrink;
duplicates come from a leader proposing again. (2) A container's end and its status report commit are one step
taken while the machine reaches a voter; stamped clock readings are clamped to `0..MaxTime`. Neither changed the
growth much. What I would cut next (lead's call): place every attempt on a fixed machine choice per run instead of
any reachable machine, start the container in the same step as the attempt commit, drop `NoticeDeposed` (keep
stale leaders until the next crash), or split the four faults across baselines (not allowed by the brief as
written: every baseline keeps every fault).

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

## Interpretations of the plan

- "Started" in `DueOccurrenceEventuallyRuns` means an attempt of the run is committed (`RecordJobAttempt`). The
  machine starting the container is not in the C04 fairness list, so it is not part of the goal.
- The safety half of C04 ("no double fire") is checked by `G17_OneRunPerOccurrence`. The register names no other property for it.
- The forbid decision is made inside `apply(RecordCronOccurrence)` from committed state, not by the proposing
  leader, so a stale leader cannot record a run beside a running one. A run is "running or unknown" while it waits
  for an attempt, has one active, or has an attempt that no report has confirmed ended (its machine may be lost
  and still run it).
- `replace`: `apply` puts a stop intent on the cron's busy runs. The new run's attempt commits only once every
  other run of the cron is confirmed stopped. An unknown run (machine lost) blocks the new run until its machine
  is back. The plan does not say this; it is the reading that keeps `ReplaceStopsBeforeStart`. Liveness under
  `replace` would need fairness on the machine reconciler stopping a container and on its status report, which
  the C04 row does not list, so `Cron.live.cfg` uses `allow` and `forbid` only. Flagged for the lead.
- A retry after a lost machine is a new attempt with the next id, counted against the retry bound.
- Resume stores the proposing leader's clock reading as the cursor. The cursor and the newest recorded occurrence
  together are "after the cron's newest recorded occurrence".

## Design bugs

None found. No run reached a violation of the main design (up to depth 14 of `Cron.cfg`).
