# VLINK-006: what is expected, fixed before the first run

Record: `rubrics/cluster_link.csv`, VLINK-006, "A change is made at most once, and never late".

## Texts that do not hold together, and the reading checked here

1. The record: "after a lost answer, a broken connection or a change of leader, the repeat returns the
   first result". The record, next sentence: "A request whose time has passed is not carried out and is
   answered `503 unavailable` with that reason." `docs/api/v3.md`: "If it was carried out before and its
   answer got lost, it answers that first result."
   **Reading:** a request that was carried out keeps its first result, also after its time passed. The
   `503` is for one that was not carried out. Both are checked.
2. The record: "A request whose time has passed is not carried out", "The time is read against the
   platform's clock". The plan, section 3: "`before - now` ms, counted on the cluster's monotonic clock
   from the arrival of the answer"; `v3.md`: "counted from the arrival of the website's answer". By the
   plan, an answer that is d ms on its way lets its requests start up to d ms after `before`.
   **Reading:** as the record words it: the time has passed when the website's clock is at `before`. The
   pass criteria's "deploys whose time has passed" (passed when given) are checked as they stand. The case
   of an answer held up on its way is checked beside them, in seed 1, and reported on its own.
3. The record: "makes the change of a request at most once for its ID". `v3.md`: `POST
   /v3/webhooks/{name}:test`, `POST /v3/usage-webhook:test` and `POST /v3/apps/{id}/metrics` "keep no such
   receipt ... and can run twice". **Reading:** the pass criteria name deploys and job runs; only those are
   checked. The three are not.
4. The record: "In-process cluster". `TESTER.md`: the product under test is the release build.
   **Reading:** the record. The library of commit `8a44782f` is compiled into the harness (test profile,
   feature `integration-faults`, no fault switched on). The release binary is not run.
5. "The connection is cut before the cluster got the requests, between the commit and the answer, or in the
   middle of the answer." **Reading:** 20 cuts in all per seed, spread over the three points. "In the middle
   of the answer" is the website's answer, cut after half of it (the fixture's `half_response`). The other
   reading, the cluster's own answer cut while it is sent, cannot be made with answers of under 4 KB: they
   are sent whole before the website can cut, so for the cluster it is the same as a call with answers
   closed without `200`, which is among the cuts "between the commit and the answer".
6. "The cluster's clock 10 minutes behind the website's": the website's clock is put 10 minutes ahead
   (`clock_offset_ms`), as the fixture does. The cluster's clock is the host's. The product sees only the
   difference. No clock of the host or of the process is shifted.

## Set up

- Per seed, one process: 3 controllers, each a real `Node` of the repository's harness
  (`daemon/tests/support`: real Raft, SWIM, SQLite, admin API and link loop over loopback; Docker, host
  network and Caddy are fakes). Every timer is at its production default (`NodeConfig::default()`).
- The shared website (`helpers/shared/website.py` through `site06.py`, which adds the fault `late`) over
  HTTPS on loopback, scope `admin`. Seeds 1 to 5: it answers at once. Seeds 6 to 10: it holds the calls.
- Seeds 1 to 10 run side by side.
- Declared directly before the link is used: 10 apps and 60 jobs. No machine has room, so pods and runs
  stay pending. The harness, as the owner and not through the link, cancels each run as soon as it exists,
  so that the job may run again: a request carried out twice then shows as a second run.

## The writes

- 200 per seed: 140 deploys, each with its own value of the variable `V` of one of the 10 apps, and 60 job
  runs, each of its own job. The order is the seed's. They are given in 40 waves of 5, a wave in one answer;
  the next wave when this one is answered (after `lose_ack`: answered twice).
- `before` is 10 minutes after the request is queued; 30 s for the first write.
- 20 cuts per seed, each on its own wave (never the first): 7 `drop_requests` (before the cluster got the
  requests), 4 `drop_answers` and 3 `lose_ack` (between the commit and the answer), 6 `half_response` (in
  the middle of the answer).
- One leader stop per seed (`Node::shutdown`, the daemon stopped), in a wave from 10 to 29 that has no cut.
  No answer of that wave reaches the website until the leader is down (its calls with answers are closed
  without `200`; counted apart from the 20). Odd seeds stop it once the wave's 5 changes are committed; even
  seeds 0 to 30 ms after the website handed the wave out. It is started again when the wave is answered.
- Then every one of the 200 is given once more, the first write after its `before`.

## What is observed, per seed, and what counts as true

| Sentence | True when |
|---|---|
| each request made exactly one change | each deploy's value is in exactly one history entry over all apps (`GET /v3/apps/{id}/history`); each run request's job has exactly one run (`GET /v3/runs`); new history entries 140, cluster revision +140, 60 runs |
| every answer matches its change | deploy: `200`, `resource_id` its app, `revision` the revision of that entry. Run: `201`, `id` the run of its job |
| the repeat returns the first result, however often given | every request answered again, same status and body as first; all copies of an answer the website received, lost ones included, are one (status and SHA-256 of the body); counts unchanged |
| a carried out request given after its time | the first write: `200`, its first body |
| each of the three cut points was hit | the website's `hits`: 20 cuts as planned, each point at least once, plus the leader stop |
| 20 deploys whose time has passed | `before` 1 s before it is queued: all 20 answered `503`, code `unavailable`, the message names `before`, says it had passed and that it was not carried out; no history entry carries their values; revision unchanged |
| the same with the cluster 10 minutes behind | the same, with the website's clock 10 minutes ahead |
| a deploy with 30 s left is carried out | with the website still ahead: `200`, one history entry, revision +1 |
| a deploy that waited while the cluster was away never undoes a newer one (seed 1) | website stopped; old deploy queued with 5 s left; newer deploy made directly; website back after 10 s: the old one is answered `503` as above and the app keeps the newer value |
| the same with the answer held up (seed 1) | the answer that carries a deploy with 5 s left is made at once and sent 20 s later; a newer deploy is made directly meanwhile: the old one is answered `503` and the app keeps the newer value |

A request without an answer 180 s after it was queued counts as false. A change of leader nobody caused is
reported with the load and does not make anything false by itself. Lines starting `harness:` check that the
scenario happened; if one is false, the part it guards was not observed.

## Negative control

`control.patch`: a build that ignores the ID. The `Idempotency-Key` it makes for a write is random instead
of `<link id>-<request id>`, and the loop does not look up the ID of a request it is given (neither among
those it holds nor among those it has answered). The same run, seeds 1 to 10. Expected: at least one request
makes more than one change in at least one seed. Reported: whether this shows before the requests are given
once more, or only then.

## Harness development

`SMOKE=1 run.sh` (40 writes, 4 cuts) may be used to make the harness compile and start. No result of it is
counted and nothing above changes after it.

One smoke run was made (seed 1, 2026-12-22). It showed two faults of the harness, fixed before the counted
run; no expectation above was changed:

- A deploy's answer names its app as `resource_id` `app/<id>` (the deployment is a `batch`); the harness had
  compared it with `<id>`.
- After `lose_ack` only the answers that were in the cut call come again. The harness had waited for a second
  answer to all 5 of the wave, so it sat out its 180 s. "After `lose_ack`: answered twice" above means those.

A third fault of the harness, in the run started 2026-12-22T16:07:57Z, which was meant to be the check. The
control had been built just before, in a second scratch tree with the same relative paths and the same
target directory. `git archive` gives files the time of the commit, so cargo took the control's library for
the check's: that run ran the control binary (same SHA-256 as the control build; the library holds paths of
the control's tree only). It says nothing about the product.

- Fixed in `run.sh` alone: the sources are touched, the package gets file names of its own per tree, and the
  library that is linked must hold paths of this tree only.
- The check is run again, once, for this fault of the harness. No expectation above was changed.
- That run is the one run of the negative control: the same harness, seeds and patch. The control is not run
  again.
