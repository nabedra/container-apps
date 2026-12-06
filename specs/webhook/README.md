# Webhook — cluster webhooks and watch cursors (W01–W06)

Spec author's report. The plan (`plans/1.0.0.md`, rule "Events and webhooks") wins over this file.
Status: PARTIAL. The 75-minute limit ran out with runs still waiting for a TLC slot; see "Not green".

## Register rows

| Row | Property or goal | Kind | Baseline | Verdict | Mutant (expect) or witness |
|---|---|---|---|---|---|
| W01 | `Delivered` | W | `witnesses/delivered.cfg` (main design, `Poison = 0`) | green (single TLC runs) | witness |
| W02 | `G16_EveryEventDelivered` | L | `Webhook.live.cfg` | not run (size, see below) | `no_retry_after_failure` |
| W03 | `CursorNeverSkips` | S | `Webhook.cfg` | green (single TLC runs) | `advance_on_failure`, `trim_past_webhook`, `prefix_dead_letter_local` |
| W03 | `StableEventId` | S | `Webhook.cfg` | green (single TLC runs) | `id_per_attempt` |
| W04 | `CursorMonotonic` (action property) | S | `Webhook.cfg` | green (single TLC runs) | `ack_overwrites` |
| W05 | `DeadLetterRecorded` | S | `Webhook.cfg` | green (single TLC runs) | `dead_letter_early` |
| W05 | `LaterEventsEventuallyDelivered` | L | `Webhook.live-w05.cfg` | not run (size) | `retry_forever` |
| W06 | `WatchNoGap` | S | `Webhook.cfg` | green (single TLC runs) | `watch_from_oldest_kept` |
| — | `TypeOK` | S | every run | — | `no-mutant` |

## Results (single TLC runs, 2 workers, not yet the full `tla_check.py`)

| Run | Result | Distinct states | Depth / trace | Wall |
|---|---|---|---|---|
| `Webhook.cfg` (symmetry on machines, no constraint) | no error, 0 left on queue | 167,194 | depth 26 | 12 s |
| witness `delivered` | `NotDelivered` violated (goal reached) | 1,642 | 8 states | 1 s |
| `advance_on_failure` | `CursorNeverSkips` violated | 357 | 6 states | <1 s |
| `trim_past_webhook` | `CursorNeverSkips` violated | 218 | 5 states | <1 s |
| `prefix_dead_letter_local` | `CursorNeverSkips` violated | 225 | 6 states | <1 s |
| `id_per_attempt` | `StableEventId` violated | 78 | 4 states | <1 s |
| `ack_overwrites` | `CursorMonotonic` violated | 15,656 | 13 states | 2 s |
| `dead_letter_early` | `DeadLetterRecorded` violated | 61 | 4 states | <1 s |
| `watch_from_oldest_kept` | `WatchNoGap` violated | 342 | 6 states | <1 s |

Every action of `Next` had a nonzero count in the first baseline run (before pass 2 removed
`AppendEvent`); coverage of the final run was not re-read.

## Model

- Machines `m1 m2 m3` (all can lead), 3 events, one cluster webhook `h1` and one watcher `w1`
  (the two concurrent consumers), `RetryLimit = 2`.
- Faults, each budget 1 in every baseline: `LeaderCrash` (volatile state lost; uncommitted
  `AckWebhook` entries kept or lost), `LeaderDeposed` (keeps delivering from stale state until
  `NoticeDeposed`; two leaders deliver at once), `ReceiverDown` (heals by `ReceiverUp`, no fairness),
  `SendLostAck` (receiver accepted, leader sees a failure). The receiver that refuses forever is the
  constant `Poison` (event 2 in `Webhook.cfg` and `Webhook.live-w05.cfg`, none in `Webhook.live.cfg`).
- Delivery is stop-and-wait per webhook: the leader's worker sends the event `max(next, cursor+1,
  first)`, on 2xx proposes `AckWebhook(c)`, on failure backs off and retries, and after `RetryLimit`
  failed attempts proposes `AckWebhook(c)` carrying the dead letter. It sends the next event only
  once the committed cursor covers the last one. `apply(AckWebhook)` sets `cursor := max(cursor, c)`
  and commits the dead letter in the same entry.
- `TrimLog` (leader-stamped): apply trims `1..upto` only for `upto <= min webhook cursor`.
- `ServeWatch`: the event after the watcher's cursor, or `not_found` when the cursor is older than the
  oldest kept event.

## Fairness (liveness specs only, `LiveSpec == Spec /\ Fairness`)

| Conjunct | Mechanism (frozen table, W02/W05) |
|---|---|
| `WF_vars(DeliverByLeader(h))` | the leader's delivery worker and its backoff timer |
| `WF_vars(\E p \in props : ApplyAck(p))` | cursor commit: OpenRaft commits a proposed `AckWebhook` |
| `WF_vars(\E m : Elect(m))` | the election timer |

None on faults, healing, `NoticeDeposed`, trims or watchers.

## Design findings

1. **Dead letters must be committed with the cursor** (mutant `prefix_dead_letter_local`, expects
   `CursorNeverSkips`). The plan says where the cursor lives (`webhook_cursor`, `AckWebhook`) but not
   the dead letter; `local.db` holds "delivery attempts". If the dead letter stays in the leader's
   `local.db`, the committed cursor passes an event that no committed record explains, and a leader
   change loses the record (G16: "durable webhook deliveries survive daemon failures"). Trace (6 states): (1) receiver `h1` goes down; (2) `m1` elected;
   (3) `m1` sends event 1, fails; (4) sends it again, fails, dead-letters it only locally and proposes
   cursor 1; (5) apply sets cursor 1: event 1 is neither accepted nor dead-lettered in committed state.
   Proposed plan sentence, rule "Events and webhooks": *"A cluster webhook's dead letter is committed
   in the same `AckWebhook` entry as the cursor that passes it."* This changes the `Command` contract
   (`AckWebhook { webhook, cursor, dead_letter: Option<attempts> }`) and needs the user's approval.
2. **Stop-and-wait delivery** is an interpretation: the plan does not say whether the worker may
   pipeline acks. With a set channel and pipelined acks, a dead letter for `e` can be lost while the
   ack of `e+1` commits; stop-and-wait (send `e+1` only once the cursor covers `e`) removes it.
   Proposed sentence: *"The delivery worker sends a webhook's next event only after the cursor covering
   the previous one is committed."*

## Abstractions

- Pass 1: the ghost count of failed attempts per event was replaced by the attempt count the dead
  letter records (`dead` holds `<<event, attempts>>`).
- Pass 2: the events are committed before the run (`nEvents = NumEvents` in `Init`; `AppendEvent`
  is not a step). Delivery, trim and watch read only committed events, so no property depends on
  when an append interleaves; it leaves out events committed while a delivery is in progress.
- Backoff is a delay, which interleaving covers; no time is modelled.
- Proposals are delayed and lost at a leader change, not duplicated (apply takes the maximum, so a
  duplicate is a no-op).

## Not green

- Liveness (`Webhook.live.cfg`, `Webhook.live-w05.cfg` and their mutants): not run to completion.
  After two abstraction passes the liveness model (no symmetry, `Poison = 0`) has 1,537,386 distinct
  states, depth 26 (BFS alone 86 s with 2 workers); the first attempt before the passes was killed at
  over 2.3 million distinct states with the queue still growing. This is above the ~200,000 target for
  a liveness baseline; the lead decides (options: a lower `MaxDeposed`/`MaxLostAcks` in the liveness
  run only, which the frozen rules allow only for faults no L row names — all four are named by W02).
- Full `tla_check.py`: not run.
