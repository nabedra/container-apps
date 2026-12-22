# CON-008: what is expected, written before the first counted run

## Readings

| The record says | Read as |
|---|---|
| Simulated cluster, 3 voters, 3 members | Six Docker machines: `m1`, `m2`, `m3` join as controllers, `m4`, `m5`, `m6` as workers. A live cluster, because the old in-process harness does not run on 1.2. |
| 50 seeds, 3 clients sending 100 bursts | 100 bursts for each seed: 5,000 bursts, 15,000 deploys. A burst is one deploy from each of 3 clients, released together, each client through a different controller (a seeded permutation; a worker's listener takes no deploy). |
| `scale` values from 0 to 10 | Each client draws its value on its own, uniform in 0..10, from the seed. |
| Advance the cluster revision, app history | `revision` of `GET /v3/cluster/status`; `GET /v3/apps/{id}/history`. |
| Live cluster: 3 machines, 30 bursts, `docker ps` count equal to the final value | Three machines, all controllers. The count is compared after **each** of the 30 bursts with that burst's final value. The narrower reading, one comparison after the 30th burst, is contained in it. |
| Within the 30 s stop grace plus 30 s | 60 s from the last answer of the seed's last burst to the first observation that shows the end state. `stop_timeout` is left at its default of 30 s. |

The app has no volume and no port. Its image is busybox; it exits at once on SIGTERM. Seeds run in waves of 5 on separate app ids.
`NCA_PROBE=1` is set on the controllers, so that the leader prints one line per scheduler pass with its rejected placements. It changes
nothing else.

## What each sentence is read from, and what must hold

Terms: a deploy is *changed* when its answer says `action` other than `unchanged`. `scale_at(app, R)` is the value of the changed deploy
of the app with the largest revision not above R.

1. "Concurrent deploys ... each commit, add a revision to the app's history and advance the cluster revision when they change the count."
   - every deploy of every burst is answered `200`;
   - the three requests of a burst are in flight together: the last one leaves before the first answer arrives (reported for every burst);
   - the revisions of all changed deploys of all seeds, with the removals of the apps, are exactly the integers above the cluster
     revision at the start up to the one at the end: no gap, no duplicate;
   - for each app, the revisions in its history are exactly the revisions of its changed deploys, each with the value that deploy sent;
   - for each app, `app.created` and `app.updated` events carry exactly those revisions, once each, in ascending order of event id;
   - two successive changed deploys of an app have different values.
2. "A deploy with the current count and an otherwise identical declaration commits nothing."
   - every unchanged answer has `scale_at(app, answered revision)` equal to the value sent, and adds no history entry and no event (by 1);
   - after each seed has settled and no deploy is running, one more deploy with the current count is answered `unchanged`; the cluster
     revision, the history, the pod ids and the app's events are the same before and after.
3. "The committed pod count at every log position is the value of the latest committed deploy at or before it."
   - after each burst, the app status read through one controller has the largest revision of the app's changed deploys so far, and
     `desired_pods` equal to the value of that deploy;
   - every status sample taken while the bursts run (all three controllers) has `desired_pods == scale_at(app, its revision)`, and its
     revision is one of the app's changed deploys.
   The state is not dumped at every log index: it is read at sampled positions, and the events give the order of the commits that change it.
4. "No placement commits for a replica slot at or above the pod count committed at its own position, a stale scheduler pass included."
   - for every `pod.scheduled` event, the slot in its pod id (`<app>:<slot>:<log index>`) is below the value of the last
     `app.created`/`app.updated` event of the app with a smaller event id;
   - reported: the number of placements, how many of them filled the highest slot then allowed, and the rejected placements of the
     scheduler passes that name `ordinal outside` (a stale pass that reached the commit and was refused).
5. "After the last deploy the slots are exactly 0 to r-1, and the running pod count equals r within the 30 s stop grace plus 30 s."
   - within 60 s: `GET /v3/apps/{id}/pods` lists slots 0..r-1 once each and nothing else, all `running`, `desired_pods` is r, and
     `docker ps` on all six machines shows exactly the containers of slots 0..r-1 of that app;
   - 5 s later the same holds.
6. Live cluster: after each of the 30 bursts, within 60 s, `docker ps` over the three machines counts exactly the burst's final value,
   and the other checks above hold.

The events of the window read at the end through each of the three controllers are identical.

A `503` that names no leader, or a broken connection, is sent again with the same `Idempotency-Key` for up to 30 s; every such retry is
counted and reported. Any other answer is recorded as it is.
