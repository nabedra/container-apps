# COR-107: expectations, fixed before the counted run

The record: "Every committed event has one cursor; cursors strictly increase in commit order, and every reader (list,
`cluster.watch()`, webhook) through any endpoint sees the same id, type and data at a given cursor and the events in the
same order. Event order follows cause order [...]. This holds for every operation sequence a single client performs."
Pass: "the 11 sequences are identical; cursors strictly increase; 0 cause-order inversions", with "3 voters and 2
members, 20 seeds, a scripted workload producing at least 400 events including 30 pods, 10 cron runs and 3 routes. Read
the full log through all 5 nodes, keep one watch open on each, and capture a webhook's deliveries." Control: "a variant
that assigns cursors at the proposing node instead of at commit must make the sequences differ or repeat a cursor in at
least 1 seed."

## Readings

| The record says | Read as | Why |
|---|---|---|
| Simulated cluster, 20 seeds | A live cluster of five Docker machines; each seed drives the order, the node of every request and the pauses | The repository has no simulated cluster on 1.2 |
| 2 members | 2 standby controllers (controllers outside the voter group) | A worker serves no cluster API (`docs/api/v2.md` section 1), so it cannot be a reader, and the record has 11 sequences: list and watch on all 5 nodes and one webhook |
| `job.started` | `run.started`; its terminal event is `run.succeeded`, `run.failed` or `run.cancelled` | `job.*` is now `run.*` (`docs/api/v2.md` section 12.2) |
| `route.created` | The `app.created` or `app.updated` of the deploy that added the route | 1.1.0 removed `route.created`: a route change is an `app.*` change (same section) |
| Cron | A `Job` with a `schedule`; a cron run is a run of it, started by the clock | The reading table |
| 400 events, 30 pods, 10 cron runs, 3 routes | Per seed | The stricter of the two readings |
| Full log | Per seed: every event after the seed's start cursor up to the seed's marker event; once at the end also the whole log from the oldest event through all 5 nodes | |

## One seed (seed N, ids `c107-sNN-...`)

`random.Random` seeded with the seed and the name of the step fixes the node of each request (any of the 5; a standby
relays a write to a voter) and the pauses. All writes of a phase are sent at the same time, so their order in the log is
not known in advance.

1. A webhook `c107-sNN-hook` for every event family, on the seed's path of one HTTPS receiver outside the machines. The
   start cursor c0 is the newest event after that, read when the head stood still for 3 s.
2. Five watches, `cluster.watch(cursor=c0)` of the SDK, one on each node, opened before the first write and kept open.
3. 3 apps `w0..w2` (4 pods each, `httpd`) and 6 apps `b0..b5` (3 pods each): 30 pods. `w0` and `w1` declare a route,
   `w2` gets its route from a second deploy once its pods are ready. 10 jobs with the schedule `* * * * *`: 6 exit 0,
   2 exit 3 (one of them with `retries=1`), 2 run until cancelled. 20 apps with `scale=0`, each deployed and changed
   twice by one thread of the client, one write after the other.
4. Each job is paused once it has a run; the two long runs are cancelled once they are `running`; every run ends.
5. All 9 apps are restarted (30 new pods).
6. All apps and jobs are removed, until every pod has ended.
7. The marker: an app `c107-sNN-end` with `scale=0`. A watch ends when it yields the marker's `app.created`; the lists
   and the webhook's deliveries are cut after it.

## Required rows (per seed)

1. The workload: at least 400 events, at least 30 pods, at least 10 cron runs, at least 3 routes, all in the window.
2. The scenario ran to its end; all 11 readers reached the marker.
3. The 11 sequences (list through m1..m5, watch on m1..m5, the webhook) are identical in `(id, type, data)`, in order.
   `data` is compared as a JSON value.
4. In each of the 11 sequences the ids strictly increase and `cursor == id`.
5. 0 cause-order inversions in each of the 11 sequences, by position:
   - pod: `pod.started` has a `pod.scheduled` of the same pod before it; `pod.ready` has a `pod.started` before it.
   - run: a terminal event of a run has a `run.started` of the same run before it, and no `run.started` follows it.
     Runs are cancelled only once `running`.
   - route: each `route.ready` has before it the `app.created` of its app (`w0`, `w1`) or the `app.updated` with the
     revision of the deploy that added the route (`w2`).
6. Once at the end: the whole retained log read through all 5 nodes is identical, with strictly increasing ids.
7. No pod has more than one `pod.started` in any of the 11 sequences (second attempt).

## Recorded, not required

`app_id`, `machine_id` and `timestamp` equal in the 11 sequences; for each `scale=0` app the order created, first
change, second change, deleted, with the revisions the deploys answered; `data.revision` of `app.*` events not
decreasing along the log; how often each watch opened its stream; how many pods have their `pod.ready` directly after
their `pod.started` (the next id) with the same timestamp.

## Fixed rules of the harness

- The webhook's sequence is the requests in the order they arrived. A request whose body equals the one before it is a
  redelivery (delivery is at least once) and is counted once; how many there were is reported.
- The SDK watch never yields an id that is not above the last one it yielded. A repeated id therefore shows as a
  missing event in the watch.
- A `503`, a `504` or a broken connection: the request is sent again for up to 30 s, with the same
  `Idempotency-Key` for a write. Every such retry is counted and reported.
- A wait that times out is written down and the seed goes on; row 2 then fails for that seed.
- No bound in time is judged. A counted run starts when the 1-minute load is below 8, or after 30 minutes of waiting.

## Second attempt: what changed in the check, fixed before its run

The product of this run is `dffcb3e0`. A ready report that reaches the state before the pod's start receipt now commits
`pod.started` itself, just before `pod.ready`, in the same entry, and the later receipt emits nothing
(`daemon/src/state/worker_receipts.rs`, `first_start`). The two events of one pod may therefore carry the same timestamp
and follow each other directly. Row 5 judges by position, so it assumed nothing else. No expectation is weaker.

| Change | Reason |
|---|---|
| New required row 7: no pod has more than one `pod.started` | The fixed product documents exactly one `pod.started` for each start. Row 5 looks at the first `pod.started` of a pod only, so a second one, from the late receipt, would not have been seen |
| New recorded row: `pod.ready` directly after `pod.started`, same timestamp | Shows how many pods were in the case the fix is about, or could have been |
| Every `503` is sent again, not only one whose text names a leader | A `503 unavailable` means nothing was proposed, and the SDK sends such a request again. Other texts, such as a read barrier that timed out, come from the same elections |
| The read of the event head and the two CLI status reads are sent again too | They were not, so one election would have ended the run with a traceback |
| A counted run waits for a 1-minute load below 8, not 12 | The rule for this attempt |

The node of a write and of the reads of pods and runs is fixed by the seed. The node of the log reads that the scenario
polls while it waits is drawn without a seed, as in the first attempt.
