# COR-103 expectations, fixed before any run

Record, as printed by `show.py COR-103`: each cause commits exactly one event of its type naming its subject. One scripted
scenario per seed performs each cause once: deploy an app of 2 pods, update it, make one pod fail its `ready` probe for 60 s
then pass, scale down, stop the app, deploy a declaration whose digest-pinned image is unpullable (a tag that cannot be
resolved is refused at deploy and commits no event), remove the app. Pass: per seed the events of the `app` and `pod` scopes
equal the expected multiset, per type and per subject: 0 missing, 0 extra, including exactly 1 `app.degraded`. Control: a
variant that never emits `app.degraded` fails in 20 of 20 seeds. 20 seeds.

## Readings (written before the run)

1. "Simulated cluster, 3 nodes": the live cluster, 3 controllers (m1, m2, m4) and one worker (m3), as `INPROCESS.md` says.
   The calls go raw over HTTPS to the three controllers; the controller of each call is drawn by the seed. The events are
   read through each of the three controllers at the end and must be identical.
2. Names (README table): `apps.deploy` is `POST /v3/deploy` (`cluster.deploy`), `apps.stop` is `POST /v3/apps/{id}:stop`,
   `apps.remove` is `DELETE /v3/apps/{id}`. The event types are those of the `/v2` catalogue kept by `/v3` (v2.md 12.2). No table
   covers scale down: on 1.2 it is a deploy with a lower `scale` (there is no scale call), so it is also a deploy that changes
   the app and commits one `app.updated`.
3. "Update it": a deploy that changes `labels` only (no rollout; v2 `requires_rollout` false), so that no pod event follows from
   it. "Scale down": 2 to 1 by a deploy. A rollout was not asked for by the record and is not made.
4. "Make one pod fail its ready probe for 60 s then pass": the app declares `health=/cgi-bin/health`, served by busybox
   `httpd` from a script the container writes itself; the script answers 503 to `?probe=ready` while `/tmp/fail` exists
   and 200 otherwise (the live probe always passes). The seed picks the pod (slot 0 or 1); the harness creates the file in
   that container (`docker exec`) and removes it 60 s later. The ready check runs every 5 s and three failures in a row take the
   pod out of traffic (v3.md, Health checks); the pass puts it back. Out of traffic is committed as a pod status that is no
   longer ready, so the pod commits `pod.ready` again when it passes; this follows "pod.ready on passing readiness" and
   "app.ready ... the end of an app.degraded" (v2.md 12.2).
5. "Deploy a declaration whose digest-pinned image is unpullable": after the stop of A, a stopped app creates no pod, so
   the declaration is a second app B of the same seed: scale 1, image `<registry>/live/c103-absent@sha256:<64 hex drawn by
   the seed>`, a digest that the registry does not hold. "A tag that cannot be resolved": a third app C, image
   `<registry>/live/c103-absent:nosuchtag`: refused with 400, no event, no app. "Remove the app" is app A. B is not part of
   the removal: it is removed after the events were read (cleanup, uncounted). B is watched 20 s after its `pod.failed`.
6. "The events of the `app` and `pod` scopes": every event of a type `app.*` or `pod.*` committed after the start of the
   run whose `app_id` is one of the seed's three apps. Subject: the app id of an `app.*` event (`data.app_id`, equal to the
   envelope's `app_id`), the pod id of a `pod.*` event (`data.pod_id`; the envelope's `app_id` is its app; its `machine_id` is
   the machine the pod listing names). An event of any other type or subject, or one more of an expected one, is extra; a
   missing one is missing.
7. `pod.draining` and `pod.stopped` "on scale down": the stop of an app is a scale to no pods, so `apps.stop` is read as
   also stopping each pod of the app with these two events (COR-035 saw them at a stop on this product). The primary expected
   multiset has them for both pods (one by the scale down, the other by the stop). The strict reading (only the scale down
   has them) is computed too and printed; it is not the one the check judges (the record says "pod.draining and pod.stopped
   on scale down" and gives no pod event for the stop; both texts are kept, and the data lets the orchestrator apply the other).

## Expected multiset of one seed (type, subject): count

App A (id `c103-sNN-a`), its pods P0 and P1 (ids from `GET /v3/apps/A/pods` once ready, `A:<slot>:<allocation>`),
F the pod that fails its probe (P0 or P1):

- `app.created` A 1, `app.updated` A 2 (the label update and the scale down), `app.ready` A 2 (first ready, and the end of
  the degraded state), `app.degraded` A 1, `app.stopped` A 1, `app.deleted` A 1.
- for P0 and for P1: `pod.scheduled` 1, `pod.started` 1, `pod.ready` 1, `pod.draining` 1, `pod.stopped` 1; and `pod.ready` for F
  one more (the pass after the 60 s).
- B (id `c103-sNN-b`) and its pod PB (id from its pod list): `app.created` B 1, `pod.scheduled` PB 1, `pod.failed` PB 1.
- C: nothing.

Total 22 events per seed: A's app events 8, the pod events of P0 and P1 11, B 3 (the harness prints the numbers). No `app.degraded` for B (never ready) and none from the label update, the scale down,
the stop or the removal; `app.ready` is not expected for B.

## Required checks (per seed, 20 seeds)

1. observed multiset of A, B, C == expected: 0 missing, 0 extra; `app.degraded` of A exactly 1; no subject or machine fault.
2. the unresolvable tag is refused (400 or 422), commits no event and creates no app (GET 404).
3. every call of the scenario was accepted (200).
4. once for the run: the events read through m1, m2 and m4 are identical.

Informational (printed, not judged): the strict reading of item 7; the event data of `app.degraded`; the pod listing during
the 60 s; the call and answer times; the overlap of the 20 scenarios; the order of events per pod and per app.

## Control

A daemon built with `app.degraded` never emitted (`helpers/COR-103/no-degraded.patch`, the one line of `observe_app` in
`daemon/src/state/lifecycle.rs` that commits the event). The same `check.py`, one run, on its own cluster: it must fail check 1
in 20 of 20 seeds, each time with `app.degraded` missing.
