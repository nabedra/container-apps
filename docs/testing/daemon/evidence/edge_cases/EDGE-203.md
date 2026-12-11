# EDGE-203 A deploy that cannot be admitted commits nothing

**Full rubric status** PASS (1.1.0, tree 01d8c6e)

[Rubric](../../rubrics/edge_cases.csv)

## 1.1.0 launch evidence

PASS: the in-process test refuses 9 calls (5 apps, 3 causes, 3 positions) with nothing changed and then commits the fixed batches, and the live run against the cluster's own registry shows the SDK `ValidationError` at `pod_spec.image`, the same message from the CLI, and nothing committed.

| Pass criterion (shortened) | Check | Where | Result | Source |
|---|---|---|---|---|
| A batch of 5 valid apps with 1 offending element first, in the middle or last, for each of 3 causes (repeated app id, tag that does not exist, unreachable registry): 9 calls, each fails with the documented error | `edge203_five_apps_three_causes_three_positions_are_nine_refused_calls_then_commit`; also `edge203_a_deploy_that_cannot_be_admitted_commits_nothing`, `edge203_a_tag_that_does_not_exist_commits_nothing_at_each_position_of_a_batch`, `batch_that_cannot_be_admitted_commits_nothing`, `an_image_that_cannot_be_resolved_fails_the_whole_call` | in process | All 5 ok. Doc comment of the 9-call test: `400 invalid` at `apps[i].id`, `400 invalid` at `apps[i].pod_spec.image` naming the image, `503 unavailable` naming the image; 3 controllers, fake runtime and fake registry. | `final/summary.txt` (IP12, IP13) |
| A full state dump before and after is identical; the runtime start counter is unchanged; no pod record exists for the offending app (none `Pending`); no event is emitted | the same 9-call test | in process | ok. After each refused call the state dump (revision, apps and history, `app.*` event ids), revision, start counter, containers and events of every type equal those before, and no machine holds a pod record of an app of the batch. | `final/summary.txt` (IP13) |
| The same batches with the cause fixed commit all 5 apps in one revision | the same test ("then_commit") | in process | ok. Doc comment: the three batches commit, all 5 apps in one revision each, pods ready. | `final/summary.txt` (IP13) |
| Live, 3 VMs: an app whose image tag does not exist in the local registry raises `ValidationError` at `pod_spec.image` naming the image through the SDK | `blockers4.sh EDGE203` (the cluster's own `registry:2`, SDK from the built wheel, client container) | live | Precondition: the registry holds `z2/small` with exactly the tag `v1`, not `nope`. "raises ValidationError (code invalid)"; the error's path is `pod_spec.image`; the message is `pod_spec.image: image "172.31.242.40:5000/z2/small:nope" was not found`. | `final-live/blockers4-01d8c6e-full.out` |
| ... and makes `nca app deploy -f` exit non-zero with the same message | `blockers4.sh EDGE203`; `blockers2.sh MISC` (public registry) | live | `nca app deploy -f miss.json` exits 1; the CLI message equals the SDK's (request ids differ); the CLI `--json` error body carries the same message and path. Also in `blockers2.sh MISC` with a missing tag of the public registry: exit 1, `invalid: pod_spec.image: image "docker.io/library/alpine:no-such-tag-b2" was not found`. | `final-live/blockers4-01d8c6e-full.out`, `final-live-b2/run1.out` |
| ... leaves the cluster revision unchanged, `nca app pods` empty and `docker ps` free of a container of that app | `blockers4.sh EDGE203` | live | Revision 0 before and after the two refused deploys; no event emitted (newest event id 1 before and after); `nca app pods miss` exits 1 with `not_found` and `nca apps` lists nothing; `docker ps -a` on m1, m2 and m3 lists no container of `miss` and none uses an image of `172.31.242.40:5000/z2/small`. Control: the same app with the tag `v1` commits (revision 0 to 1, ready_pods 1). | `final-live/blockers4-01d8c6e-full.out` |
| Negative control: a build that commits the valid apps before validating the last one, or commits the app and leaves its pods `Pending` with no event, must fail | in-test control (decision 73) of the 9-call test | in process | ok. Doc comment: the dump after the commits differs from the dump before and each commit moves the revision by one, so the comparison can fail; the dump covers pod records and events. | `final/summary.txt` (IP13) |

## Runs

Tree `01d8c6e`, date 2026-12-11. In process: `IP12` (the `v2_deploy_validation` and `v2_deploy_history` tests above, passed) and `IP13` (the three `edge203_` tests, passed). Live: `blockers4.sh EDGE203` (one run on `01d8c6e`, 14 PASS, 0 FAIL, 3 machines) and `blockers2.sh MISC` (live scripts of commit `4349001`, daemon identical to `01d8c6e`).

## Limits

- The negative control is the in-test control that stands for the build (decision 73); no mutant build was made. The live step says so too.
- The live run is one app with one missing tag on three machines; the 9 calls, the repeated id and the unreachable registry are the in-process part.
- "`nca app pods` empty" is shown as `not_found` for an app that was never committed (exit 1), the same fact.

## Earlier evidence (1.0.0 and before)

### Runs

Tree `01d8c6e`, date 2026-12-11. In process: `IP12` (the two `v2_deploy_validation` and `v2_deploy_history` tests above, passed) and `IP13` (the three `edge203_` tests, passed). Live: `blockers2.sh MISC` (live scripts of commit `4349001`, daemon identical to `01d8c6e`). pending: `blockers4.sh EDGE203`.

### Limits

- The verdict cannot be proposed until `blockers4.sh EDGE203` has run: if it passes, every sentence is shown and the verdict is `PASS`.
- The negative control is the in-test control that stands for the build (decision 73).
- The CLI half of the live sentences ran against the public registry (docker.io), not the cluster's own registry.
