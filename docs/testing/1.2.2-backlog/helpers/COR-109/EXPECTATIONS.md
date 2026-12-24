# COR-109 expectations (written before the counted run)

Record: "Subscribed events reach the receiver in order". Binding text: `python3 ~/nca123/bin/show.py COR-109`.

## Reading

- `cluster.webhooks.deploy(Webhook(name, url=, events=, secret=))` is `cluster.deploy(Webhook(id, url=, events=, secret=Secret(...)))`
  (reading table). `GET /v2/events` is `GET /v3/events`. The webhook's `name` is its `id`.
- "Simulated cluster, 3 nodes, 20 seeds": no table row covers it; as decided for such records it runs on the live cluster with its three
  controllers (m1, m2, m4), 20 seeds, one after the other, each seed with its own webhook, receiver path and events.
- "A receiver on loopback": a cluster webhook must be `https` and loopback targets are refused unless the daemon setting
  `allow_loopback_webhooks` (for in-process tests) is on. The receiver is an HTTPS server in the client container
  (`<subnet>.30`), outside the four machines, with a leaf certificate of a throwaway CA installed in each machine's store. Loopback
  itself is not tested.
- "500 events of 10 types": the events are made by real apps (a pod app with `stop_timeout` 1 s; its life gives the ten types
  `app.created app.updated app.ready app.stopped app.deleted pod.scheduled pod.started pod.ready pod.draining pod.stopped`, 21 events
  per life), with apps of no pod (`app.created`, `app.deleted`) added until the log holds 500. 500 is the least: the number reached
  (500 to about 520, events of the apps' last pods) is reported per seed and all of them are judged.
- "Live cluster, 3 machines": the fixture has 4 machines (controllers m1, m2, m4, worker m3). An app of 3 pods is deployed; which machines
  the pods ran on is reported.
- Not covered by the reading tables: the simulated cluster and the loopback receiver (above). Not tested because of release 1.2.3:
  nothing; no sentence of the record is about `usage.query`, `usage.costs`, prices or price sheets.

## Per seed (20 seeds, seeds 1 to 20; `plan.py` draws each seed's choices from `random.Random(seed)`)

A seed: a quiet cluster (no app, event head unchanged for 4 s), the seed's webhook (4 subscribed types of the 10, receiver path `/sNN`,
a signing secret), then 8 to 14 workers (apps) at the same time through seeded controllers until the event list after the webhook holds
at least 500 events, then the delivery is waited for (up to 120 s) and 3 s more. The receiver answers 200 after a seeded pause of 0 to
100 ms (the record: within 1 s) for the n-th request of the seed's path: `random.Random(f"{seed}:{n}")`.

Required, for every one of the 20 seeds (the pass of the record is 20 of 20):

- S1 The received ids equal the ids of the listed events (`GET /v3/events` after the webhook's start) whose type is one of the 4
  subscribed types, in cursor order, as lists, in each of two orders: the order the receiver got the complete requests (arrival number
  `n`) and the order it accepted them, that is answered them after its seeded pause (answer number `m`). Made of: 0 missing, 0
  duplicates, 0 receipts with an id lower than an earlier receipt's, in each order. (The second order was added after a development
  smoke of the variant on one seed: its 8 requests overlapped, 60 pairs of 120, but arrived in connection order, because the receiver
  takes connections one at a time and the pause comes after the arrival; the pause only changes the order of the answers. The product
  must hold both orders.)
- S2 Each received body, parsed as JSON, equals (dict equality) the event of that id in the list.
- S3 Every receipt is at most 5000 ms after the event's `timestamp` (receipt time at the receiver, host clock, minus the event's
  commit time).
- S4 The next request reached the receiver only after the receiver had finished answering the previous one (0 overlaps, in the
  receiver's own times).
- S5 The list holds at least 500 events, every one of the 10 types occurs, at least one event matches, and the receiver had every
  matching id before the wait ended.
- S6 `GET /v3/webhooks/{id}/deliveries` has one row per matching event, each `delivered` with `attempts` 1, and no other row.
- S7 The three controllers' stored state agrees: `webhook_cursor` equal on all three and at or past the last matching id and not past the
  newest event; `webhook_delivery` all `delivered` with 1 attempt; 0 `webhook_dead_letter` and 0 `webhook_claim` rows; the same newest
  event on all three. (That a cursor was committed before the next send is not seen directly; S4 and S6 show the order of sends and
  answers, S7 shows the committed end state.)
- S8 Every request is a `POST` with `Content-Type: application/json`, `X-NCA-Event-Id` equal to the body's id, `X-NCA-Delivery-Id` equal to
  `<webhook>:<id>`, a signature present, and comes from one of the machine addresses.

## Live part (once)

A webhook on `pod.ready` with the receiver path `/live` (no pause), an app of 3 pods deployed through m2 and waited ready.
Required: L1 the receiver got exactly the `pod.ready` events of the list after the webhook (at least 3), in cursor order, none twice, none
missing; L2 bodies equal the listed events; L3 each within 5000 ms; L4 each from a machine address; L5 the pod ids named in the events
are pods the app listed; L6 only `pod.ready` was received.

## Negative control

`eight-in-parallel.patch`: in the leader's cluster delivery (`daemon/src/webhooks/cluster.rs`), after the claim of an event the
worker reads up to 7 more matching events (`StateReader::read_ahead`) and sends all 8 requests at the same time; the events sent ahead
are only claimed and completed when their turn comes (no second request). The same `run.sh` and the same seeded receiver pauses on a
fresh cluster. Expected: at least 1 out-of-order receipt (S1's third count) in the 20 seeds, `check.py` exit 1 (S1 and S4 fail).

## Times

`uptime` beside every seed and at the start and end. A bound that is missed by little at a load above 14 is said so with the numbers.
About 50 to 60 minutes of cluster time per run (a development smoke of one seed took 140 s to 175 s at a load of 11 to 18; 20 seeds), so
about 110 minutes for the product run and the control together: more than the 60 minutes the run notes call for. No repetition can be
cut here (each seed is a count of the record, and the seeds run one after the other so that each has its own 500 events); stated
before the run.

## Second attempt (binary `nca-acee3f27`, written before the run)

The first attempt (binary `nca-f9505e7c`, branch head `89cb4acc`) is kept in the evidence note as history. This second attempt runs the same
check on the release built from `acee3f27` of `backlog/1.2.2` (sha256 starts `70f0b1ce`), which carries the fix of #498 (a delivery pass
goes on to the next waiting event at once; a completion that was accepted and failed to commit is committed again and the event is not sent
again for it; a pass keeps the connection of its last request; the daemon's own history row of an attempt is written off the delivery path).

No expectation changes: the same 20 seeds, the same plan, receiver, delays and event generator, 500 events of 10 types, 4 subscribed, every
receipt within 5 s of its commit, 0 duplicates, 0 missing, cursor order, and S1 to S8 and L1 to L6 as above. The changes of the check, the
only ones:

1. Load gate (`~/nca123/briefs/QUIET.md`, fixed before any run; the first attempt ran without it). `run.py` waits before each seed and before
   the live part until the 1-minute load average (`/proc/loadavg`) is below 8, checking every 30 s for up to 30 minutes; if it has not dropped
   by then the part runs anyway and the timeline says so (`gate open` or `gate timed out, running anyway`, with the load and the seconds
   waited). `uptime` is recorded at the start and the end of each seed (`uptime.txt`, as before). Nothing is built during a counted part: the
   control's binary is built before the product run, with `nice -n 19` (the build script's own setting). A seed that misses the 5 s bound is
   reported as it is with the load beside it and is not run again for that reason. The gate applies to the control run in the same way.
2. The control's patch (`eight-in-parallel.patch`) is made again against `acee3f27`, because the code it patched changed: `deliver_event` now
   takes the connection kept for the pass's next request, the delivery pass no longer ends after each event, and an accepted completion is
   committed again. The variant is the same in kind: after the claim of an event the leader reads up to 7 more matching events and sends all
   up to 8 requests at the same time (each of the parallel ones on a connection of its own, the first on the pass's kept connection); the
   events sent ahead are claimed and completed when their turn comes, with no second request. Same `run.sh`, same seeds, same seeded
   receiver pauses.
3. Reading aid `journal.py` (not a check): for each receipt later than 5 s, the queue it stood in (receipts of the same path between the event's
   commit and this receipt, with the receiver's pauses), the load at the start and the end of the seed, and the journal lines of the three
   controllers that name the webhook or are about raft health, from 1 s before the commit to 1 s after the receipt; for each event received
   twice, both receipts and the journal lines of the controller the requests came from, from 5 s before the first to 5 s after the second
   receipt. `analyze.py` (the first attempt's reading aid) is run as before. Both are readings of raw data; no verdict depends on them.

Reading as in the first attempt: no table row covers the simulated cluster and the loopback receiver; they run on the live cluster with an
HTTPS receiver outside the machines. No Actions run was dispatched.

## Round of 2026-12-23 (written before the run)

On `c73230df` of `backlog/1.2.2`, on GitHub runners through `record.yml`. No expectation, bound, count, seed, generator, receiver
or delay changes: 20 seeds of 500 events of 10 types, 4 subscribed, every receipt within 5 s of its commit, 0 duplicates,
0 missing, cursor order, bodies equal; the live part; the control that sends up to 8 at once. A receipt later than 5 s or an id
received twice is a miss whether or not the cluster stalled.

Changes of the check, the only ones:

1. The seeds are split over several clusters, each on its own runner with its own receiver (`C109_SEEDS`, `C109_LIVE` of
   `run.py`): 20 seeds in one job do not fit the 45 minutes of the runner's check step. `check.py` judges the seeds its
   directory holds (`seeds.json`); `merge.py` puts the directories together and `check.py` then judges all 20 and the live part.
   The body of each check is unchanged.
2. For every seed, written down beside the receipts and judged by nothing: the leader each controller names at the start and the
   end, and the lines of the three journals inside the seed that show an election, a new leader, a lapsed lease or a failed
   heartbeat (`stall.py`); the host's load at the start, the end and every 5 s.
3. `eight-in-parallel.patch` made again against `c73230df` (the pass got a wait for a due retry between the lines the patch
   touched). The variant is the same in kind.
4. The load gate before each seed stays (1-minute load below 8, at most 30 minutes); on a runner it sees only this run's own load.
5. A `503` is retried by the SDK within its own retry budget; the driver adds no retry of its own.

Uncounted shake-out before the counted run: run 51378570717 on the control binary, seeds 1 and 2 and the live part. It found one
fault of the harness, fixed before the counted run: `stall.py` showed no leader because `run.py` asked for the status without
`--json`. Nothing else changed after it.
