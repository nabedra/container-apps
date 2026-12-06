# Cron

`Cron.tla` models crons and jobs (plan `plans/1.0.0.md`, Protocol rules "Time" and "Cron pass", register rows
C01–C09, liveness row C04). Status: NOT GREEN. After the lead's split (one cron per baseline) and the approved
abstractions, the safety baseline `Cron.cfg` still does not finish; see "Baselines".

## Status (branch `dr/cron`, 2026-12-06)

No `tla_check.py` run was made: the brief allows it only when every single run is green. So there is no
`nabedra-tla-summary` verdict. Hand runs, TLC v1.8.0, two workers, default heap. Every mutant and the witness
below fail on exactly the named property, but none has a passing control, because no baseline finishes.

| Row | Property or goal | Kind | Baseline | Verdict | Mutant (trace length) or witness |
| --- | --- | --- | --- | --- | --- |
| C01 | `OccurrenceCompleted` | W | `Cron.cfg` constants | reached | `occurrence_completed`: 8 states |
| C02, C03, C04 (S) | `G17_OneRunPerOccurrence` | S | all three | no violation to depth 17 of `Cron.cfg` (not exhaustive) | `apply_no_recheck` (`Cron.replace.cfg` constants): 9 states |
| C05 | `ForbidNeverOverlaps` | S | `Cron.cfg` | no violation to depth 17 | `forbid_unknown_not_running`: 14 states |
| C06 | `ReplaceStopsBeforeStart` | S | `Cron.replace.cfg` | not run | `replace_no_wait`: 12 states |
| C07 | `AttemptIdsDistinct` | S | `Cron.cfg`, `Cron.pause.cfg` | no violation to depth 17 of `Cron.cfg` | `attempt_id_unchecked` (`Cron.pause.cfg` constants): 10 states |
| C07 | `AttemptsBounded` | S | `Cron.cfg`, `Cron.pause.cfg` | no violation to depth 17 of `Cron.cfg` | `retry_off_by_one` (`Cron.pause.cfg` constants): 13 states |
| C08 | `CatchUpAtMostOne` | S | `Cron.cfg`, `Cron.pause.cfg` | no violation to depth 17 of `Cron.cfg` | `fire_oldest_missed` (`Cron.pause.cfg` constants): 6 states |
| C09 | `NoOccurrenceWhilePaused` (action property) | S | `Cron.pause.cfg` | not run | `apply_ignores_pause`: 6 states |
| C04, C02 second half | `DueOccurrenceEventuallyRuns` | L | `Cron.live.cfg` (one cron, `allow`) | not run (the control will not fit) | `fire_on_exact_tick`: lasso, 8 states; `new_leader_ignores_unstarted`: lasso, 11 states (both found by TLC's liveness check on the partial graph within 150 s) |

Every safety baseline checks every invariant and `NoOccurrenceWhilePaused`; each property's mutant runs on the
baseline whose workload exercises it. With a pause in the workload, `apply_no_recheck` breaks the resume cursor
(`NoOccurrenceWhilePaused`) first, so its cfg uses the constants of `Cron.replace.cfg`.

## Baselines

All: one cron, three machines (model values), scheduled times `{1, 2}` (the two concurrent requests), `MaxTime 2`,
`MaxDrift 1`, `Retries 1`, and a budget of one for each fault (leader change, leader crash, clock drift, machine
loss). Safety baselines use symmetry on machines and no constraint.

| Baseline | Workload | Result |
| --- | --- | --- |
| `Cron.cfg` | `forbid`, no pause | stopped after 8 minutes: 10,067,592 distinct states, depth 17, 6,320,190 states left on the queue and growing (about 1.4M distinct states a minute) |
| `Cron.replace.cfg` | `replace`, no pause | not run (same shape as `Cron.cfg`) |
| `Cron.pause.cfg` | `allow`, one pause and resume | not run (larger: adds the pause) |
| `Cron.live.cfg` | `allow`, no symmetry | not run |

History: with two crons, before pass 2, 13,312,888 states at depth 15 after 9 minutes; after pass 2, 7,044,371 at
depth 14 after 4 minutes. Going to one cron and using the approved abstractions barely changed the rate, so the
number of crons is not what drives the size.

Abstractions in the model: (1) `apply` consumes a proposal; a rejected one commits as a no-op. (2) A container's
end and the commit of its status report are one step, taken while the machine reaches a voter. Stamped clock
readings are clamped to `0..MaxTime`. (3) Approved by the lead: there is no `NoticeDeposed`, so a deposed leader acts
on stale state until it crashes. The commit of an attempt starts its container in the same step when the machine
reaches a voter. The occurrence commit and the attempt commit stay separate steps (C02).

What I think drives the size, for the lead: the proposal channels are sets of records
(`[run, n, m, term]` for attempts, `[at, clk, term]` for occurrences). With up to three leaders that believe
they lead (stale leaders never notice), each proposing an attempt for any reachable machine, TLC explores
every subset of in-flight proposals. A cut that would likely make it fit is one in-flight proposal per
(leader, run) and per (leader, cron): the leader's in-memory "proposed" marker, cleared when the entry is applied
or rejected. That cut reduces behaviour, so it needs the lead's approval. Other options are placing an attempt on
a single chosen machine, or making the occurrence clock stamp coarser.

## Model

- Three machines can lead or run jobs. True time `now` runs to `MaxTime + MaxDrift`. Each machine's clock is
  `now + skew[m]`, with `|skew| <= MaxDrift`.
- Raft is one linearizable log. `RecordCronOccurrence` and `RecordJobAttempt` proposals travel in set channels,
  so they can be delayed. A leader can propose the same entry again (duplicate). `apply` re-checks the pause, the
  cursor (`scheduled_at` after the newest recorded occurrence or the resume cursor), the forbid rule, the
  attempt id, the retry bound, the machine and the replace wait.
- The leader's cron pass proposes the latest scheduled time at or before its own clock and after the cursor,
  stamped with that clock reading.
- The job reconciler (any leader that believes it leads) proposes the next attempt for a run that has none,
  whose last attempt failed with retries left, or whose attempt's machine is committed unreachable.
- Machines start the attempt their view lists, end it (`ok`, or `failed` for a non-zero exit or the timeout),
  remove containers their view no longer lists, and report.

Faults, each its own action with a budget: `LeaderChange` (the old leader stays stale), `Crash` (a leader daemon
loses its volatile state, for instance between the commit of an occurrence and the start of its run),
`ClockDrift`, and `MachineLoss`, with `MachineReturn` as healing that has no fairness.

## Fairness (`LiveSpec`)

| Fair action | Mechanism |
| --- | --- |
| `CronPass(l, c)` | the leader's cron pass (schedule timer) |
| `CommitOcc(c)`: apply of a current-term occurrence proposal | commit while a quorum exists (OpenRaft); approved by the lead |
| `\E m : StartRun(l, i, m)` | the job reconciler starting a recorded run that has no container (cluster reconciler loop) |
| `CommitAtt(i)`: apply of a current-term attempt proposal | commit while a quorum exists (OpenRaft); approved by the lead |
| `\E n : Elect(n)` | election timer |
| `Tick` | the model clock advancing |

Liveness under `replace` is out of scope (lead decision). It would need fairness on the machine reconciler
stopping a container and on its status report, which the C04 row does not list.

## Interpretations, and proposed plan sentences (accepted by the lead)

- **Forbid.** Add to "Cron pass": "The forbid check is made inside `apply(RecordCronOccurrence)` from committed
  state. A run counts as running or unknown while it waits for an attempt, has an active attempt, or has an
  attempt whose end no status report has confirmed, including an attempt on a machine committed unreachable."
- **Replace.** Add to "Cron pass": "Under `replace`, `apply(RecordCronOccurrence)` records a stop intent on every
  other running or unknown run of the cron, and an attempt of the new run is committed only once every other run of
  the cron is confirmed stopped. An unknown run, whose machine is unreachable, blocks the new run until its machine
  reports."
- "Started" in `DueOccurrenceEventuallyRuns` means an attempt of the run is committed (`RecordJobAttempt`).
- The safety half of C04 ("no double fire") is checked by `G17_OneRunPerOccurrence`.
- A retry after a lost machine is a new attempt with the next id, counted against the retry bound.
- Resume stores the proposing leader's clock reading as the cursor.

## Design bugs

None found. No run reached a violation of the main design (up to depth 17 of `Cron.cfg`).
