# Webhook — cluster webhooks and watch cursors (W01–W06)

Spec author's report. The plan (`plans/1.0.0.md`, rule "Events and webhooks") wins over this file.

Verdict of `python3 scripts/testing/tla_check.py specs/webhook Webhook`: **pass** (exit 0), run once on 2026-12-06 with 2 workers.

## Register rows

| Row | Property or goal | Kind | Baseline | Verdict | Mutant: counterexample, or witness trace |
|---|---|---|---|---|---|
| W01 | `Delivered` | W | `witnesses/delivered.cfg` (main design, `Poison = 0`) | pass | witness trace 8 states |
| W02 | `G16_EveryEventDelivered` | L | `Webhook.live.cfg` | pass | `no_retry_after_failure`: lasso, 5 states |
| W03 | `CursorNeverSkips` | S | `Webhook.cfg` | pass | `advance_on_failure` 6; `trim_past_webhook` 5; `prefix_dead_letter_local` 6 |
| W03 | `StableEventId` | S | `Webhook.cfg` | pass | `id_per_attempt` 4 |
| W04 | `CursorMonotonic` (action property) | S | `Webhook.cfg` | pass | `ack_overwrites` 13 |
| W05 | `DeadLetterRecorded` | S | `Webhook.cfg` | pass | `dead_letter_early` 4 |
| W05 | `LaterEventsEventuallyDelivered` | L | `Webhook.live-w05.cfg` | pass | `retry_forever`: lasso, 11 states |
| W06 | `WatchNoGap` | S | `Webhook.cfg` | pass | `watch_from_oldest_kept` 6 |
| — | `TypeOK` | S | every run | pass | `no-mutant` |

## Baselines

Every baseline: machines `m1 m2 m3` (all can lead), 3 events committed in `Init`, one cluster webhook
`h1`, `RetryLimit = 2`, `MaxLeaderCrashes = MaxDeposed = MaxReceiverDown = MaxLostAcks = 1`. No
`CONSTRAINT` anywhere.

| Baseline | Workload | Symmetry | Distinct states | Depth | Wall (2 workers) |
|---|---|---|---|---|---|
| `Webhook.cfg` (safety) | watcher `w1` polls, retention trims, event 2 is poison | machines | 167,194 | 26 | 20 s |
| `Webhook.live.cfg` (W02) | no watcher, no trim, no poison | none | 95,289 | 22 | 33 s |
| `Webhook.live-w05.cfg` (W05) | no watcher, no trim, event 2 is poison | none | 50,153 | 22 | 20 s |

Liveness workload (lead decision, 2026-12-06): the two liveness baselines have no watcher
(`Watching = FALSE`: the watcher never polls) and no trim (`Retention = FALSE`), because neither is
part of W02 or W05; `Webhook.cfg` keeps both. Every fault budget stays at one. Before that decision
the liveness model with watcher and trim had 1,537,386 distinct states.

## Fairness (`LiveSpec == Spec /\ Fairness`, weak fairness only)

| Conjunct | Mechanism (frozen liveness table, W02 and W05) |
|---|---|
| `\A h : WF_vars(DeliverByLeader(h))` | the leader's delivery worker and its backoff timer |
| `WF_vars(\E p \in props : ApplyAck(p))` | cursor commit: OpenRaft commits a proposed `AckWebhook` |
| `WF_vars(\E m \in Machines : Elect(m))` | the election timer |

None on faults, receiver healing, `NoticeDeposed`, trims or watchers.

## Model

- Faults, each its own action with a budget: `LeaderCrash` (volatile state lost; uncommitted
  `AckWebhook` entries kept or lost), `LeaderDeposed` (keeps delivering from stale state until
  `NoticeDeposed`; two leaders deliver at once), `ReceiverDown` (heals by `ReceiverUp`, no fairness),
  `SendLostAck` (the receiver accepted, the leader sees a failure). A receiver that refuses one event
  forever is the constant `Poison`.
- Delivery is stop-and-wait per webhook: the leader's worker sends event `max(next, cursor+1, first)`;
  on 2xx it proposes `AckWebhook(c)`; on failure it backs off and retries; after `RetryLimit` failed
  attempts it proposes `AckWebhook(c)` carrying the dead letter. It sends the next event only once
  the committed cursor covers the previous one. `apply(AckWebhook)` sets `cursor := max(cursor, c)`
  and commits the dead letter in the same entry.
- `TrimLog` (leader-stamped): apply trims `1..upto` only for `upto <= min webhook cursor`.
- `ServeWatch`: the event after the watcher's cursor, or `not_found` when the cursor is older than
  the oldest kept event.

## Design bugs

1. **Dead letters must be committed with the cursor.** Lead accepted; the plan gains the sentence.
   Property broken: `CursorNeverSkips`; reverted fix kept as `mutants/prefix_dead_letter_local.cfg`.
   The plan said where the cursor lives but not the dead letter (`local.db` holds "delivery
   attempts"). A dead letter kept only in the leader's `local.db` lets the committed cursor pass an
   event that no committed record explains, and a leader change loses it. Shortest trace (6 states):
   (1) receiver `h1` goes down; (2) `m1` is elected; (3) `m1` sends event 1, which fails; (4) `m1`
   sends it again, it fails, and `m1` dead-letters it only locally and proposes cursor 1; (5) apply
   sets cursor 1: event 1 is neither accepted nor dead-lettered in committed state.
   Plan sentence: *"A cluster webhook's dead letter is committed in the same `AckWebhook` entry as
   the cursor that passes it."* Public contract: `Command::AckWebhook { webhook, cursor, dead_letter }`
   (needs the user's approval).
2. **Stop-and-wait delivery.** Lead accepted; plan sentence: *"The delivery worker sends a webhook's
   next event only after the cursor covering the previous one is committed."* Without it, with
   proposals delayed and lost at a leader change, a dead letter for `e` can be lost while the ack of
   `e+1` commits. Modelled as the design; no separate mutant.

## Abstractions and interpretations

- The dead letter records its attempt count (`dead` holds `<<event, attempts>>`), and
  `DeadLetterRecorded` reads it, instead of a ghost count of attempts.
- The events are committed before the run (`nEvents = NumEvents` in `Init`; `AppendEvent` is not a
  step; accepted by the lead). Delivery, trim and watch read only committed events; this leaves out
  events committed while a delivery is in progress.
- `LaterEventsEventuallyDelivered` counts a later event as delivered when it is accepted or
  dead-lettered (an outage can dead-letter it; accepted by the lead).
- Backoff is a delay, which interleaving covers; no time is modelled. Proposals are delayed and lost
  at a leader change, not duplicated (apply takes the maximum, so a duplicate is a no-op).
- Daemon-scope webhooks are out of scope, as the plan says.

## Full check

`nabedra-tla-summary` verdict `pass`: three baselines exhaustive and clean, coverage 12 actions
(minimum 11,106), seven properties each caught by its mutant with a passing control, witness
`delivered` reached in 8 states. The first full run failed only on coverage: with `Watchers = {}`
in the liveness baselines TLC reported the empty watcher quantifier as a zero-count action; the
watcher is now switched off by the workload constant `Watching = FALSE` instead. Nothing is open.

