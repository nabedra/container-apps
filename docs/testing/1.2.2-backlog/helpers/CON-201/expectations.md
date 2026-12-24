# CON-201: what is expected, fixed before the counted run

Record: "A stale expected_revision commits nothing and one writer wins". The check is `check.py`, run by `run.sh`.

## Readings

| The record says | The 1.2 contract says | What is run |
|---|---|---|
| `expected_revision` on `apps.deploy`, `cluster.deploy`, `apps.remove`, `apps.rollback`, and `deploy` and `remove` of connections, crons and webhooks | "Drop global `expected_revision`"; "Direct deploy uses the same validation with no user-supplied precondition" (`plans/1.2.0/cluster.md`). The ledger: `expected_revision` is `if_version`, and rows COR-022 and IDM-201 read a conditional deploy as a reviewed preview | A deploy (also of a job, a webhook, or an app with `connects_to`) is a preview (`dry_run=True`) made at revision R and committed. A removal or rollback carries `if_version` |
| "also when they touch different apps, because the revision is cluster-wide" | "A touched resource, relevant dependency or ownership change invalidates the preview with `ConflictError`. Unrelated writes leave the preview valid." `if_version` is "that resource's own version" | **Both.** `shared`: all 8 writes change one app (`hub`). `disjoint`: the sentence as written, no two writes touch one app. The record expects 1 success and 7 `ConflictError` in both; the contract expects that for `shared` and 8 successes for `disjoint` |
| "a deploy that changes `scale` or `labels` of another app commits between the read and the write, and that write gets `ConflictError`" | The same texts: the preview stays valid | Run as written (the deploy changes `labels` of `other`). The record expects 0 successes and 8 `ConflictError`; the contract expects 1 success and 7 |
| R is the cluster revision | `if_version` is per resource | Before every round one direct deploy writes every app the round's removals name, so that their version is R. The value sent as `if_version` is R |
| `nca app deploy -f` | The command is `nca deploy -f` (ledger, IDM-201); `-f -` reads stdin | `nca deploy -f - --dry-run`, then `nca deploy -f - --review-token T`, against the SDK's preview and commit |
| Cron, connection | A job with `schedule` or manual; `connects_to` on the source | The same |
| In-process 3-controller cluster | (run rule) | Live cluster of Docker machines, 3 voters |
| "injected delays", "at the same time" | | The 8 writers wait on one barrier, then each waits a seeded 0 to 10 ms and sends. A round counts as overlapped when all writes were sent before the first answer arrived. Live part: SDK writers wait 0 to 80 ms, because an `nca` process still has to connect |

No row of the ledger settles the second and third lines for this record.

## Cluster and counts

Five controllers: m1 inits, m2 and m3 join (voters); the 20 seeds of part A, the sequential cases and the live part run on
these three. Then m4 and m5 join and are the standbys; part B enters only through them. A worker is no entry node and
none is used.

- Part A, seeds 1 to 20: per seed one `shared` race and one `disjoint` race of 8 clients. Each client has one op of a
  seeded order of 3 three-app batches, 3 single deploys, 2 removals, and an entry node (every voter used).
- Sequential, seeds 1 to 20: previews of a single deploy and of a 3-app batch made 1 and 5 revisions ago, and
  `apps.remove` and `apps.rollback` with `if_version` R-1 and R-5: all `ConflictError`; no event; the API's collections
  on each voter and the tables of each voter's `state.db` that hold declarations, deployments, revisions, resources,
  placements, secrets and events are equal before and after (the other tables that changed are listed); then the same
  declarations at the current revision commit, one revision each.
- Once: stale and current writes of a job, a webhook and a `connects_to`; writes with no precondition commit; a raw
  `If-Match` on `POST /v3/deploy` and on the usage webhook's removal (observations only).
- Live, on the three voters: 200 rounds of 4 clients, 2 `nca` and 2 SDK.
- Part B, seeds 1 to 20: 1,000 rounds each through the standbys, `shared` shape; 200 of them, chosen by the seed, have
  the unrelated deploy between read and write. Beside the 1,000, per seed: one round with a stop, one with a start, one
  with an autoscaler decision (a pushed external metric changes `desired_pods`) of the written app between read and
  write, and one `disjoint` round.

## A round holds when

exactly one write succeeds and every other raises `ConflictError`; the revision after is R+1 (R+2 with the unrelated
deploy); the apps are the ones before plus the winner's change alone, each changed app with the winner's labels and the
new version, every other app unchanged; the `app.created`/`app.updated`/`app.deleted` events since the read are exactly
the winner's, and no event names an app that only a loser would have made. In a stop, start or autoscaler round also:
the revision and the app's version are still R after the action. An answer other than success or `ConflictError` is a
failure. A read outside a race that finds no leader is sent again for up to 30 s and counted.

## Negative control

`check.py control`, on a cluster of its own with 3 voters: the same `shared` race over seeds 1 to 20, with the client of
the check changed, not the daemon. Each client reads R; after the barrier and its delay it reads the revision again,
raises `ConflictError` itself if it moved, and otherwise sends a write with no precondition (a direct deploy, or
`apps.remove` without `if_version`). It must show 2 successes in at least 1 of 20 seeds and fail the check. A removal of
an app already removed succeeds without a commit, so the seeds with 2 or more committed revisions are counted as well.

## Where it runs and how long

On the laptop: the record needs five machines (a GitHub runner carries the four of `live enroll`) and part B far more
than 40 minutes. It names no bound in time. Part B is 20,000 rounds and needs more than the 60 minutes the run rules
ask to announce; nothing is cut, and the seeds are run in pieces (`CHUNK`) on the one cluster.

## Before the counted run

Shaken out with seeds 93 to 99 (none of 1 to 20), a few rounds each, uncounted. Faults of the harness found and
corrected there: a removed `pulse` was stopped; the `connects_to` target had no port; the control counted its own
revision check as a retried request; the SDK's usage removal was called by a wrong name. The SDK delay of the live part
was set after the shake-out showed the SDK winning every round.

## Round of 2026-12-23: the live part again, fixed before the counted run

Product: `backlog/1.2.2` at `b1995a73`, which takes a review token that begins with `-` (`98749b5c`). Run:
`run.sh OUT live`, 3 machines (three voters), 200 rounds of 4 clients, 2 `nca` and 2 SDK, on a GitHub runner.

A round holds, as before, when exactly 1 write succeeds and 3 get `conflict`, the revision is R+1, the state is the
winner's change alone and the only declaration event is the winner's. The part fails when one of the 200 rounds does not.

Changes to the check, each with its reason:

| Change | Reason |
|---|---|
| `run.sh OUT live`: three machines, the live part, the token step. `calibrate` for harness work | Only the live part is run again |
| The default binary is `rel/CURRENT` and the default clone `t5` | A runner builds its own binary |
| An `nca` writer runs under `sh`, which says `ready` before it starts `nca` and stamps the clock after it. All four writers wait on the barrier only after both `nca` processes said `ready` and 0.3 s passed. `nca` gets the same arguments | The writes overlap more; the answer time is `nca`'s own end, not the later return of `docker exec` |
| The two SDK writers of a round share one seeded start, 0 to 6 ms after the barrier; `nca` writers 0 to 2 ms. Before: SDK 0 to 80 ms each, `nca` 0 to 10 ms | The earlier delays were why all four were sent before the first answer in only 106 of 200 rounds. 0 to 6 ms was chosen in shake-out runs, for overlap with winners on both paths |
| An `nca` refusal counts as `conflict` only when its JSON error has that code (before: the word anywhere in its output) | Stricter |
| Each client's row says whether its review token begins with `-`; the totals count them by path and outcome | Asked: such tokens must occur |
| `review-token.py` requires exit 0, one committed revision and the app for `--review-token TOKEN`, and fails otherwise. The `--review-token=TOKEN` form is gone | It was a diagnosis, now a check |
| A read of R before a write is read again when it is older than the acknowledged write (as the other parts do) and counted | The live part stopped on such a read before it could be judged |
| The leader is read from `machine` of `nca status` | The raw rows named the leader wrongly |
| The live part ends non-zero when a round does not hold, and writes `live-summary.json` | |

"Sent before the first answer" is measured at the clients: an SDK write is sent when the call starts; an `nca` write when
its file is handed to the waiting process, which then still reads it and connects. So for `nca` writes the measure is the
hand-over, not the arrival at the daemon; the margin (first answer minus last send) is reported for that reason.

Shake-out (uncounted): runs 51341002568 and 51342168597, 20 and 30 rounds per delay window, and the token step.
