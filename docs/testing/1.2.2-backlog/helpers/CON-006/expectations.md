# CON-006: expectations, fixed before the first run

Product: `dffcb3e0` (`git diff dffcb3e0 -- daemon` is empty on this branch). Contract: admin API v3.

## Where the record's words and 1.2 differ

| The record says | 1.2 says | What is run |
|---|---|---|
| A deploy carries `expected_revision` | "Drop global `expected_revision`" (`plans/1.2.0/cluster.md`); a reviewed preview is the conditional deploy (README rows of COR-022, IDM-201, PYEDGE-005) | `POST /v3/deploy` with `dry_run`, then the same body with its `review_token`; in the CLI `nca deploy -f F --dry-run`, then `nca deploy -f F --review-token T` |
| A rollback carries `expected_revision` | `if_version` (`If-Match`), "with a resource's version" (`docs/api/v3.md`) | `If-Match: <the app's version read before the race>`; `nca app rollback ID REV --if-version V` |
| "checks it ... against the cluster revision (`ClusterStatus.revision` ...), not against an app's own revision" | The preview is bound to the versions of the touched resources, "Unrelated writes leave the preview valid"; rollback compares "that resource's last change version" (`plans/1.2.0/cluster.md`) | Both texts stand. The races use the 1.2 precondition. Three probes per seed show what an unrelated write and a literal cluster revision do. The record's sentence is counted and reported, and does not decide the exit status |
| "A valid rollback always appends one revision with the target content" | "Rollback ... If equal to the current state it is a no-op (`action: "unchanged"`)" (`docs/api/v2.md` 10.3, kept by v3); "An unchanged batch creates no revision or rollout" | The product contract is expected: a rollback to identical content is `unchanged` and appends nothing. Every such rollback is counted against the record's sentence and reported; it does not decide the exit status |
| "`unchanged` at that revision" | The answer of an unchanged deploy carries the current cluster revision | The app's history gains nothing and its latest revision and `version` stay; the answer's `revision` must equal the cluster revision at the entry's log position. How often that differs from the app's latest revision is counted |
| `nca app deploy -f` | `nca deploy -f` | as said |
| Simulated cluster, 3 voters | No simulated cluster on 1.2 | The live cluster of 3 controllers (m1, m2, m4). The fourth fixture machine (worker m3) leaves before the run, so the cluster has 3 machines, as the live part says |

## What a round, a seed and the log are

- A seed (1 to 50) is one app and one `random.Random(seed)`, which fixes the order of the round kinds, the controllers, the order
  of sending, a jitter of 0 to 3 ms, contents and rollback targets. The seeds run side by side. Their interleaving, and so the
  timing, is not reproduced by the seed.
- A round is one race of a deploy against a rollback of the seed's app: read the app's version and the cluster revision, make the
  preview if the deploy is conditional, send the writes at the same time through different controllers, read the answers and the
  app. Each seed has 1,000 rounds. Setup writes and the probes are not rounds.
- The committed log is `log` in `raft.db` up to the `committed` index, read while the run goes from all 3 controllers. A model
  replays it (precondition, unchanged or append, idempotency key) and is the judge. Answers are matched to entries by
  `Idempotency-Key`.

## Round kinds per seed (of 1,000)

| Kind | Rounds | What races |
|---|---:|---|
| change | 400 | reviewed deploy of new content, `If-Match` rollback to other content |
| same-deploy | 150 | identical reviewed deploy, rollback to other content |
| multi-same | 50 | 3 identical reviewed deploys, rollback to other content |
| rb-same | 100 | reviewed deploy of new content, rollback to content identical to the current one |
| both-same | 30 | identical reviewed deploy, identical rollback |
| uncond | 150 | deploy without preview (new or identical), rollback without `If-Match` |
| dup | 60 | a changing race; then both requests again with their keys through other controllers, a concurrent pair with one new key, and one key with another body |
| unknown | 58 | a changing race in which the connection of one or both writes is closed before the answer; then the same key again through another controller |
| scale-heal | 1 | scale 1, the pod's container killed, then identical reviewed deploy and identical rollback |
| scale-change | 1 | reviewed deploy with scale 2, rollback to content with scale 0; the pods must end at the winner's scale |

Per seed, besides the rounds: (P2) after an unrelated app advanced the cluster revision, a rollback with `If-Match` = that cluster
revision; (P1) a rollback with `If-Match` = the app's version after an unrelated write; (P3) a preview committed after an unrelated
write; (P4) a stale reviewed deploy and a stale rollback, with the app and its whole history read before and after.

The leader's daemon is stopped for 3 s and started again 5 times, spread over the rounds. A request that meets a closed connection,
`503 unavailable` or `unknown_outcome` is sent again with the same key to the next controller for up to 30 s; every such retry is
counted.

## Expected, each counted over all seeds (these decide the exit status)

- E1 Every answer equals the outcome of the model at the first log entry of its key: status, `action`, `revision`; `conflict` where
  the model says conflict.
- E2 Every entry of the log that is a deploy or rollback of a run's app carries a key that the run sent; no key appends twice.
- E3 change and unknown and dup races: exactly one of the two succeeds and appends one revision, the other is `conflict`, and the one
  that is first in the log is the one that appends.
- E4 Identical conditional deploys are `unchanged`, append nothing and leave the cluster revision. All of them succeed when no
  changing write of the app is before them in the log, also when a changing write follows at the same version; after one they are
  `conflict`.
- E5 A rollback to identical content is `unchanged` and appends nothing; the deploy of new content beside it succeeds in either
  order unless it was first, then the rollback is `conflict`.
- E6 uncond: no `conflict`; each write is `unchanged` or appends in log order.
- E7 A duplicate and a retry answer as the first delivery did (same deployment id, action, revision, or the same conflict), also
  when the precondition is stale by then, and append nothing. The same key with another body is `conflict` and appends nothing.
- E8 The app's history read through the API equals the model's revision sequence (newest 100) at every 25th round and at the end;
  its version and content equal the model's after every round.
- E9 At the end `app_decl`, `revision_v2` and the `resource` rows of every run app are equal on the 3 controllers and equal to the
  model.
- E10 P4: `conflict`, app and history unchanged.
- E11 scale-heal: both `unchanged`, and a running container with a later start replaces the killed one, app ready, same generation
  (bound 120 s). scale-change: one wins, and the app reaches the winner's scale (bound 120 s).
- E12 The log shows at least one leader change for each restart of the leader, and no check above fails across them.
- E13 The sent pairs overlapped (both sent before either was answered) in at least 95 % of the rounds.
- CLI, 100 rounds (50 changing races, 50 with an identical reviewed deploy), each pair through two controllers: the exit codes and
  `--json` outputs equal the model's outcomes, E3 and E4 hold, and the history of `nca app history` equals the model's after each
  round.

## Counted, reported, not deciding the exit status

- R1 rollbacks to identical content that appended a revision (the record expects all of them to).
- R2 P1 to P3: what the product did where the record's cluster-revision sentence expects otherwise.
- R3 unchanged answers whose `revision` is not the app's latest revision.

## Not tested

- Expiry of an idempotency key: keys are retained 24 h (`DAY_MS`, `state/apply.rs`) and no clock is changed.
- That a duplicate performs no reconciliation is seen only as "no new deployment id, no append": the reconciler runs on its own.

## Negative control

`rollback-ignores-precondition.patch`: `rollback_app` no longer calls `check_version`, so a conditional rollback never conflicts.
The same `check.py` with 2 seeds of 40 rounds, 10 CLI rounds and no leader restart on a cluster of the mutant. It must exit
non-zero, with E1 and E3 failing: in a race whose deploy is first in the log, both writes succeed.
