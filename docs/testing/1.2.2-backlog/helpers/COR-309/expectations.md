# COR-309: reading and expectations, fixed before the first run

Product: `nca-dffcb3e0` (`nca 1.2.3`). SDK: this clone's `sdk/python/src`.

## Names (1.1 record read on 1.2.3)

The reading table of `README.md` gives `webhooks.deploy` -> `cluster.deploy(Webhook(...))` and `Handler(event)` ->
`Job(on=[...])`. Not covered by any table, mapped here:

| The record says | Read as |
|---|---|
| In-process cluster | A live cluster of Docker machines: 3 controllers, 4 workers (the run's rule for in-process records) |
| 4 workers with fake instance ids | A fake metadata service gives each machine `i-cor309<last octet>`, type `t3.xlarge` and a zone |
| `machines` in the payload | The number of workers (4); controllers are never counted |
| a handler | `Job("idle-keep", on=["machine.idle"], infrastructure=True)` that prints `NCA_EVENT` and exits 0, keeping the machine |
| a webhook ("local HTTP server") | A receiver of the check in the client container. A webhook URL must be HTTPS, so it speaks TLS with a throwaway CA the machines trust |
| `NCA_FULL=1` | All 20 seeds are run |

## `idle_after` and the scaled times

`idle_after` is **60 s** (`/etc/nca/config.json` of every machine before `nca init`). The daemon's idle task runs
every `min(idle_after / 4, 5 s)` = 5 s, the same tick as with the default 5 m, so the record's tolerance of 7 s is
the same quantity here and is not scaled.

| Record, `idle_after` 5 m | Here, 60 s |
|---|---|
| no event at 4:59 | no event read at `idle_since + 59 s` |
| exactly one at 5:00 +- 7 s | exactly one; event `timestamp - idle_since` within 53 s to 67 s |
| episode ended at 4:00 | ended by a deploy called at `idle_since + 48 s` |
| 12 further periods (60 min) | 12 x 60 s: the machine is watched until `idle_since + 780 s` |
| second event after 5 more minutes | exactly one more, 60 s +- 7 s after the new `idle_since` |

The two texts "no event at 4:59" and "exactly one at 5:00 plus or minus 7 s" overlap (the tolerance alone would
allow 4:59). Both are required: nothing read at 59 s, and the event within 53 s to 67 s.

## Seeds

Seed s runs on worker `m4 + (s-1) mod 4`. Four seeds run at the same time, one per worker, in 5 rounds; the
episodes of one worker do not touch another's, because every pod of the check requires the label `pin=<worker>`.
Each seed, on its worker, in this order:

- **A** (a): the worker's only pod is removed; `idle_since`; nothing at 59 s; one event; then 12 further periods.
- **C** (c): a pod lands and leaves again after 2 s to 8 s; a new episode; one more event.
- then, in a seeded order: **B** (b) ended at 48 s; **S** ended at a seeded length below the boundary
  (48, 50, 52, 54 or 56 s); **G** ended at a seeded length above it (68, 70, 72 or 75 s).

The seed `COR-309/<s>` also chooses a wait of 0 to 5 s before each episode starts (the phase against the tick).
The lengths move around the boundary with `idle_after` fixed: it is a committed cluster value, written at `init`.

## Expectations

"Qualifying time": the commit that removes the worker's last pod's app, which lies inside the `apps.remove` call.

"Pods that need the room": a pod that requires `pin=<worker>`, which no other machine can take.

Per seed:

1. A, C, B, S, G: `machines.get` shows `idle_since` set, with `idle_since` in [call of `apps.remove`, its return
   + 2 s] ("at once": 1 s of second precision, 1 s spacing of the task's wake).
2. A and C: no `machine.idle` of the worker read at `idle_since + 59 s`; at `idle_since + 67 s` exactly one, with
   that `idle_since`, and `timestamp - idle_since` in [53, 67] s.
3. A and C: `data` has exactly the keys `machine_id, instance_id, instance_type, zone, idle_since, pods, labels,
   machines`; `machine_id`, `instance_id`, `instance_type`, `zone`, `labels` equal the fixture's; `pods` 0;
   `machines` 4; `idle_since` is `machines.get`'s cut to the second.
4. A, at `idle_since + 780 s`: still exactly one event of the worker since A began; `idle_since` unchanged; the
   worker `active` in every sample of the window; no `machine.drained`, `machine.left`, `machine.lost` or
   `machine.suspected` of it, no `pod.draining` or `pod.stopped` on it, and no `die`, `stop`, `kill` or `destroy`
   in its Docker events, in the window from `idle_since + 2 s` (A's own pod is gone by then) to the end.
5. After a pod lands (C, and the end of B, S, G): `machines.get` shows `idle_since` `null` once the pod is ready.
6. C: two events of the worker since A began, one per episode.
7. B and S: no `machine.idle` with that episode's `idle_since`, ever. G: exactly one.
8. Oracle, per seed: the harness's own episodes (start: the remove call; end: the `timestamp` of the deployed
   pod's `pod.scheduled`; lasting to the end of the window for A) give the expected count: 1 for an episode of at
   least 67 s, 0 for one below 60 s. A length in between would be ambiguous and fails the seed. The count of
   `machine.idle` events of the worker inside each episode equals it (3 per seed, 60 in all).

Whole run:

9. Every `machine.idle` of a worker with a seed's window is one of the oracle's episodes (no event besides).
   Events before a worker's first seed (the setup) are listed and not judged, but they too must name a worker.
10. (d) Every `machine.idle` of the run reaches the watch (`cluster.watch(events=["machine.idle"])`) and the
    webhook receiver (signature verified by `webhook.verify`), equal in `id`, `type`, `timestamp`, `machine_id` and
    `data` to the event log. Every event of A and C also reaches a run of the handler job, with the same equality
    in `NCA_EVENT`, and the run succeeds. A G episode ends a few seconds after its event: a responder run not yet
    placed is then skipped as obsolete (`daemon/src/state/event_jobs.rs`), so G's handler runs are counted and
    listed, not required.
11. No action of the daemon: no `machine.drained`, `machine.left`, `machine.lost` of any machine; every
    `pod.draining` and `pod.stopped` on a worker is of an app the harness had removed; every `die`, `stop`, `kill`
    in a worker's Docker events is of a container of such an app, after the removal call; every worker is `active`
    in every sample.

Election retries (`503` naming no leader) are sent again for up to 30 s and counted.

## Negative control

`every-tick.patch`: `machine.idle` is emitted on every evaluation tick for every open episode (no `idle_after`, no
once per episode). Built with `bin/mutant` at `dffcb3e0`, on its own cluster of the same shape, **block A only, one
round (seeds 1 to 4, one per worker)**, with the same check. It must fail expectations 2 and 4.

## Where and when

On the laptop: the record's times are bounds, and the cluster has 7 machines. The counted run takes the shared
lock in two parts, decided here: rounds 1 to 3 (seeds 1 to 12, about 55 min) and rounds 4 and 5 (seeds 13 to 20,
about 36 min). Inside each lock it waits for a 1-minute load below 8 (every 30 s, at most 30 min).

The shake-out before it is seed 1 with 1 further period in place of 12, uncounted.

## Not covered by this check

A worker that is idle while it holds movable pods (`pods` above 0), a local volume, the zone and architecture
rules, and the default `idle_after` of 5 m.
