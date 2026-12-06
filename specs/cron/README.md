# Cron

This directory records the original design and its results. The [PR 1 cron design](../../plans/pr1-cron.md) and [daemon cron model](../../docs/testing/daemon/helpers/shared/services/cron) cover ordered replay and explicit recovery cutoffs.

`Cron.tla` models crons and jobs (plan `plans/1.0.0.md`, Protocol rules "Time" and "Cron pass", register rows
C01–C09, liveness row C04). Status: NOT GREEN. After three rounds (one cron per baseline, the approved
abstractions, one proposal in flight per leader task) the safety baseline `Cron.cfg` still does not finish.
It stays in the tree unchanged as the all-faults baseline that does not finish (24,800,666 distinct states at
16 minutes is the record). The result is PARTIAL: exhaustive evidence comes from fault-split variants.

## Final round: fault-split variants (lead decision, a recorded deviation)

The lead allowed workload variants that split the fault budgets, with no `CONSTRAINT` (as decided for Allocation).
`Cron.tla` is unchanged; the variants only set the existing budget constants. All variants have one cron, three
machines, scheduled times `{1, 2}`, symmetry on machines, every invariant and `NoOccurrenceWhilePaused`. Runs
were made by hand through `tlc-slot`, two workers, default heap, with a 7-minute cap.

| Variant | Policy, retries | Faults at 1 | Faults at 0 | Distinct states | Depth | Wall time | Verdict |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `Cron.loss.cfg` | forbid, Retries 1 | machine loss, leader crash | leader change, drift (MaxDrift 0), duplicate | 1,446,876 | 29 | 94 s | pass, exhaustive |
| `Cron.clock.cfg` | allow, Retries 0 | drift (MaxDrift 1), leader change | crash, loss, duplicate | 1,017,159 | 21 | 84 s | pass, exhaustive |
| `Cron.replace.cfg` | replace, Retries 0 | leader change, machine loss | crash, drift, duplicate | 2,044,018 | 24 | 157 s | pass, exhaustive |
| `Cron.pause.cfg` | allow, Retries 0, one pause | leader change | crash, drift, loss, duplicate | 348,949 | 21 | 29 s | pass, exhaustive |
| `Cron.leader.cfg` | forbid, Retries 0 | leader change, leader crash, duplicate | drift, loss | 7,419,407 after 420 s (3,860,527 left on the queue) | 21 so far | 420 s cap | not finished |
| `Cron.cfg` | forbid, Retries 1 | all five | none | 24,800,666 after 16 min | 17 so far | stopped | not finished |
| `Cron.live.cfg` | allow, Retries 0, no symmetry | leader change, crash, drift (rule 6: loss and duplicate at 0) | loss, duplicate | 1,330,013 after 420 s (784,298 left on the queue) | 15 so far | 420 s cap | not finished; TLC's periodic liveness checks on the partial graph found no violation |

Mutants with a passing control (the control is the variant with the same constants, which passed):

| Mutant | Property | Variant | Counterexample |
| --- | --- | --- | --- |
| `apply_no_recheck` | `G17_OneRunPerOccurrence` | `Cron.clock.cfg` | 9 states |
| `forbid_unknown_not_running` | `ForbidNeverOverlaps` | `Cron.loss.cfg` | 14 states |
| `replace_no_wait` | `ReplaceStopsBeforeStart` | `Cron.replace.cfg` | 12 states |
| `attempt_id_unchecked` | `AttemptIdsDistinct` | `Cron.loss.cfg` | 12 states |
| `retry_off_by_one` | `AttemptsBounded` | `Cron.loss.cfg` | 13 states |
| `fire_oldest_missed` | `CatchUpAtMostOne` | `Cron.clock.cfg` | 6 states |
| `apply_ignores_pause` | `NoOccurrenceWhilePaused` | `Cron.pause.cfg` | 6 states |

The liveness mutants `fire_on_exact_tick` and `new_leader_ignores_unstarted` are on `Cron.live.cfg`. They have a
passing control only if that run finishes.

The five faults are leader change, leader crash, clock drift, machine loss and duplicate delivery. These fault
PAIRS are explored in no finished variant:
- leader change + leader crash;
- leader change + duplicate;
- leader crash + drift;
- leader crash + duplicate;
- drift + machine loss;
- drift + duplicate;
- machine loss + duplicate.

Duplicate delivery at 1 is in no finished variant at all: `Cron.leader.cfg` holds it and does not finish. In the
finished variants, duplicates arise only from a stale and a new leader proposing the same entry.

The earlier tables below describe the runs before this round.

## Status (branch `dr/cron`, 2026-12-06, last round)

No `tla_check.py` run was made: the brief allows it only when every single run is green. So there is no
`nabedra-tla-summary` verdict. Hand runs on the final model, TLC v1.8.0, two workers, default heap. Every mutant
and the witness below fail on exactly the named property, but none has a passing control, because no baseline
finishes. Trace lengths are in states.

| Row | Property or goal | Kind | Baseline | Verdict | Mutant (trace) or witness |
| --- | --- | --- | --- | --- | --- |
| C01 | `OccurrenceCompleted` | W | `Cron.cfg` constants | reached | `occurrence_completed`: 8 |
| C02, C03, C04 (S) | `G17_OneRunPerOccurrence` | S | all three | no violation in 24.8M states (depth 17) of `Cron.cfg`, not exhaustive | `apply_no_recheck` (`Cron.replace.cfg` constants): 7 |
| C05 | `ForbidNeverOverlaps` | S | `Cron.cfg` | as above | `forbid_unknown_not_running`: 14 |
| C06 | `ReplaceStopsBeforeStart` | S | `Cron.replace.cfg` | not run | `replace_no_wait`: 12 |
| C07 | `AttemptIdsDistinct` | S | `Cron.cfg`, `Cron.pause.cfg` | as for `Cron.cfg` above | `attempt_id_unchecked` (`Cron.pause.cfg` constants): 10 |
| C07 | `AttemptsBounded` | S | `Cron.cfg`, `Cron.pause.cfg` | as for `Cron.cfg` above | `retry_off_by_one` (`Cron.pause.cfg` constants): 13 |
| C08 | `CatchUpAtMostOne` | S | `Cron.cfg`, `Cron.pause.cfg` | as for `Cron.cfg` above | `fire_oldest_missed` (`Cron.pause.cfg` constants): 6 |
| C09 | `NoOccurrenceWhilePaused` (action property) | S | `Cron.pause.cfg` | not run | `apply_ignores_pause`: 6 |
| C04, C02 second half | `DueOccurrenceEventuallyRuns` | L | `Cron.live.cfg` (one cron, `allow`) | not run | `fire_on_exact_tick`: lasso, 8; `new_leader_ignores_unstarted`: lasso, 11 |

The liveness lassos come from TLC's liveness check on the partial state graph, in runs cut at a time limit.

Every safety baseline checks every invariant and `NoOccurrenceWhilePaused`. Each property's mutant runs on the
baseline whose workload exercises it. With a pause in the workload, `apply_no_recheck` breaks the resume cursor
(`NoOccurrenceWhilePaused`) first, so its cfg uses the constants of `Cron.replace.cfg`.

## Baselines

All baselines: one cron, three machines (model values), scheduled times `{1, 2}` (the two concurrent requests),
`MaxTime 2`, `MaxDrift 1`, `Retries 1`, and a budget of one for each fault: leader change, leader crash, clock
drift, machine loss and duplicate delivery of a proposal. Safety baselines use symmetry on machines and no
constraint.

| Baseline | Workload | Result |
| --- | --- | --- |
| `Cron.cfg` | `forbid`, no pause | stopped after 16 minutes: 24,800,666 distinct states, depth 17, 14,794,881 states left on the queue and still growing (about 1.6M distinct states a minute). No violation |
| `Cron.replace.cfg` | `replace`, no pause | not run (same shape as `Cron.cfg`) |
| `Cron.pause.cfg` | `allow`, one pause and resume | not run |
| `Cron.live.cfg` | `allow`, no symmetry | not run. Rule 6 (machine loss set to zero in the liveness cfg) was not applied, because the liveness run never started |

History of `Cron.cfg`-sized runs:
- two crons: 13.3M states at depth 15 after 9 minutes, then 7.0M at depth 14 after 4 minutes;
- one cron: 10.1M at depth 17 after 8 minutes;
- one proposal in flight per leader task: 24.8M at depth 17 after 16 minutes.

None of these changed the growth rate much. TLC's per-action coverage shows new states spread over every
action, with `Tick`, `StartRun`, `ApplyRecordJobAttempt` and `Crash` the largest. The size is the product of
independent dimensions:
- true time (4 values);
- each machine's clock skew;
- leader, term and up to two believing leaders;
- each machine's `up` and `reachable` flags;
- run, attempt and container state for two runs with retries;
- the two proposal channels.

No single cut removes it. Options for the lead:
- a smaller fault set per safety baseline (not allowed by the rules as written);
- `MaxDrift` applied only to the leader's clock rather than per machine;
- `Retries = 0` in the baselines that do not check `AttemptsBounded`;
- a simulation tier (not in the frozen set).

Abstractions in the model:
1. `apply` consumes a proposal; a rejected one commits as a no-op.
2. A container's end and the commit of its status report are one step, taken while the machine reaches a voter.
   Stamped clock readings are clamped to `0..MaxTime`.
3. Approved by the lead: there is no `NoticeDeposed`, so a deposed leader acts on stale state until it crashes.
   The commit of an attempt starts its container in the same step when the machine reaches a voter. The
   occurrence commit and the attempt commit stay separate steps (C02).
4. Lead decision (design): a leader task has one proposal in flight per cron and per run. Its in-memory
   "proposed" marker is its own non-duplicate proposal of its current belief still in the channel. Applying or
   rejecting the entry clears it, and a crash loses it. `DuplicateOcc` and `DuplicateAtt` (budget `MaxDups = 1`)
   deliver one proposal twice. At most two machines believe they lead: a new election needs `leader = None`, and
   only the one leader change (the old leader stays stale) or the one crash (the crashed leader forgets) makes
   that true.

## Model

- Three machines can lead or run jobs. True time `now` runs to `MaxTime + MaxDrift`. Each machine's clock is
  `now + skew[m]`, with `|skew| <= MaxDrift`.
- Raft is one linearizable log. `RecordCronOccurrence` and `RecordJobAttempt` proposals travel in set channels.
  `apply` re-checks the pause, the cursor (`scheduled_at` after the newest recorded occurrence or the resume
  cursor), the forbid rule, the attempt id, the retry bound, the machine and the replace wait.
- The leader's cron pass proposes the latest scheduled time at or before its own clock and after the cursor,
  stamped with that clock reading.
- The job reconciler proposes the next attempt for a run that has none, whose last attempt failed with retries
  left, or whose attempt's machine is committed unreachable.
- Machines start the attempt their view lists, end it (`ok`, or `failed` for a non-zero exit or the timeout),
  remove containers their view no longer lists, and report.

Faults, each its own action with a budget:
- `LeaderChange`: the old leader stays stale.
- `Crash`: a leader daemon loses its volatile state, for instance between the commit of an occurrence and the
  start of its run.
- `ClockDrift`.
- `MachineLoss`, with `MachineReturn` as healing that has no fairness.
- `DuplicateOcc` and `DuplicateAtt`.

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

## Interpretations, and plan sentences (accepted by the lead)

- **Forbid.** "The forbid check is made inside `apply(RecordCronOccurrence)` from committed state. A run counts as
  running or unknown while it waits for an attempt, has an active attempt, or has an attempt whose end no status
  report has confirmed, including an attempt on a machine committed unreachable."
- **Replace.** "Under `replace`, `apply(RecordCronOccurrence)` records a stop intent on every other running or
  unknown run of the cron, and an attempt of the new run is committed only once every other run of the cron is
  confirmed stopped. An unknown run, whose machine is unreachable, blocks the new run until its machine reports."
- "Started" in `DueOccurrenceEventuallyRuns` means an attempt of the run is committed (`RecordJobAttempt`).
- The safety half of C04 ("no double fire") is checked by `G17_OneRunPerOccurrence`.
- A retry after a lost machine is a new attempt with the next id, counted against the retry bound.
- Resume stores the proposing leader's clock reading as the cursor.

## Design bugs

None found. No run reached a violation of the main design (24.8M states of `Cron.cfg`, depth 17).
