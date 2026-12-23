# FT-202 on the commit that ships: what is expected, fixed before the first run

Record: FT-202 "A failed rollout halts with old pods serving and no rollback"
(`docs/testing/daemon/rubrics/fault_tolerance.csv`). Product: `release/1.2.5` at `982a4fc9`, built by
the `record` workflow on a GitHub-hosted runner. This is a new check of a new commit.

## Where two texts differ, and the reading checked

1. **"at most 1 new pod exists".** The record's live sentence says so. `docs/api/v3.md` "Rollouts" on
   this commit says: "A new version of an app without a `local` or `persistent` volume starts a new
   pod beside every old one at once, as far as the machines and the quotas have room" (changed on
   2026-12-22 by the owner for COR-210; FT-202's row was not changed). Checked **as the record words
   it**, on a cluster with room for all three new pods: the cluster is not made smaller to make the
   sentence true. Recorded beside it: how many new pods exist before the rollout fails and how many
   are left after it.
2. **"`wait_ready` raises `DeploymentFailedError`".** The SDK of this commit has no class of that name
   (it was a class of admin API v2). `Deployment.wait_ready` raises `DeploymentError` with `state`
   (`sdk/python/.../errors.py`). Read as: it raises `DeploymentError` with `state == "failed"`.
3. **"(earlier for (b))" and the crash loop.** On this commit three exits count only 12 s after
   placement. "Earlier" is read as before the 10 minute deadline; the time is reported.

## The check, in two parts (two jobs of one check)

### Live (`run.sh live`): three machine containers, all controllers, `m1` the ingress

Apps `ft-a`, `ft-b`, `ft-c`: `scale=3`, port 8080, `health="/cgi-bin/health"`, one route each
(`http://<app>.test`), `reserved_cpu=0.05`, `max_cpu=1`, `reserved_memory=32Mi`, `max_memory=64Mi`,
`stop_timeout=1s`. Images are built from `busybox:stable` and served by the fixture's registry.
v1 answers `GET /` with `v1`. Updates, sent one after another:

| App | v2 |
|---|---|
| `ft-a` (a) | `busybox@sha256:000...001`, a digest the registry does not hold |
| `ft-b` (b) | an image whose command exits with code 1 |
| `ft-c` (c) | an image that answers `probe=ready` with 503 and `probe=live` with 200 |

Watched for 720 s from the updates, one sample a second (containers of all machines, pods,
deployment), one request a second per app through the route. Then the working v2 (an image that
answers `v2`) is deployed to all three.

A sentence is true when, for every app:

| Key | Sentence | True when |
|---|---|---|
| L1 | over 12 minutes, 3 v1 pods stay ready with unchanged container ids | every sample: the 3 pod IDs of before are listed `ready`, and the 3 container IDs of before are running. A sample that could not be read is counted and printed; more than 1 in 100 unread makes it "not observed" |
| L2 | at most 1 new pod exists | every sample: at most 1 pod of a newer generation has a machine and is not `draining` or `stopped`, and at most 1 container of a newer generation exists on the machines |
| L3 | 1 request per second through the route is answered with v1's body 100 percent of the time | every request of the 720 s answers `200` with body `v1`; at least 700 requests per app |
| L4 | the deployment reports `failed` by minute 11 | first sample that reads `failed` is within 660 s of the app's deploy call, and no later sample reads anything else. Printed beside it: whether within 605 s (the record's in-process bound) |
| L5 | `wait_ready` raises `DeploymentFailedError` (reading 2) | `wait_ready(timeout="11m")`, called right after the deploy, raises `DeploymentError` with `state == "failed"` |
| L6 | a working v2 then completes within 180 s with no failing pod left | within 180 s of its deploy call `wait_ready` returns, the app lists exactly 3 pods, all of the new generation and ready, and the machines hold exactly 3 containers of the app, all running and of that generation. Printed beside it: whether within 120 s |
| L7 | history gains only the v2 revision; no automatic revision; v2 stays desired | after the 720 s: one entry more, the newest is v2's revision, older entries unchanged; the app's image is v2's; the cluster revision is that of the last of the three updates |
| L8 | crash-looping v2, 1 request per second for 5 minutes: 0 failed requests | the requests to `ft-b` of the first 300 s all answer `200` with `v1` |

### In process (`run.sh process`): fake runtime, the real clock

`ft202_deadline.rs` (beside this file; copied into `daemon/tests/` on the runner only) is the removed
test `v2_rollout_deadline::ft202_the_ten_minute_deadline_on_the_real_clock` (last at `e24aced2^`)
brought to admin API v3. Five clusters of three controllers at once, one per variant, each a 3-pod
app behind no real proxy (the fake one): (a) never ready, (b) exits 1 after 300 ms, (c) a
digest-pinned image of a registry that refuses the pull, (d) ready 9 min 30 s after the v2 deploy
call, (e) ready at 10 min 30 s. Watched once a second to 10 min 45 s.

For (a), (b), (c), (e): in every sample the 3 old containers run and 3 old pods are ready, no stop
call reaches them; the deployment reads `failed` within 605 s and stays so; history gains only the
v2 revision, the cluster revision stays v2's, v2 stays the desired image; a fixed redeploy reads
`ready` within 120 s with 3 ready pods of its generation. For (d): the deployment reads `ready`,
never `failed`, and ends with 3 new pods. That the variant happened is checked too: (b)'s message
names a crash loop, (c)'s pulls were refused.

The route is not sent requests in process: the fake proxy serves none. The requests are the live
part's.

## Negative controls (`run.sh control`): two builds of the commit with one patch each

| Patch | The record's words | Expected: the check finds false |
|---|---|---|
| `control-rollback.patch` | "a build that rolls back on failure adds a revision and fails" | L7 for `ft-b` (history gained 2) |
| `control-retire-early.patch` | "a build that removes an old pod when its replacement starts rather than when it is ready fails (c)" | L1 for `ft-c` |

Each on its own cluster, the same judging code, watched 90 s instead of 720 s (the crash loop fails
at about 12 s; a replacement is placed at once). The working v2 is not deployed. In the committed
state a replacement has no "started" mark, so the second patch retires the old pod when the
replacement is placed, which is when its start begins. A control that does not turn its sentence
false means the check or the patch is wrong, and is reported so.

## Harness fault found by the first control run (2026-12-23, run 51312216207)

`control-retire-early.patch` changed only the decision to release the old pod
(`reconciler/rollout.rs`). Applying a release checks again that a ready replacement has been held
(`state/alloc.rs`, `can_retire_ready_generation`) and ignored it, so the patched build behaved as the
product does and L1 for `ft-c` stayed true. The patch now removes both checks. The control named
above is run once more, alone (`run.sh control OUT retire-early`); no expectation changed.

## Not covered

The specification's parenthesis about a surge pod that is pending for lack of room (not in the pass
criteria; its test took 23 minutes and was not ported); `apps.rollback` after a failure
(specification, not pass criteria). No seeds: nothing is random.
