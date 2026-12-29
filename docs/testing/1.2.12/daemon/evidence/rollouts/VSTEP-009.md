# VSTEP-009 · PASS

First attempt, one run on 2026-12-29, 13:45 to 13:55 UTC, on `nca` 1.2.12 built from `ffa9b08fa` of `release/1.2.12`,
SHA-256 `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`, with the
[check](../../helpers/VSTEP-009/check.py) of `475c06838`. (5) rests on a reading agreed before the run,
[below](#how-it-was-read).

Three Docker machines on one laptop, m1 and m2 ingress, an open registry and one with a login. Each part has a
repository and an app of its own with 4 pods, a route, steps 10 and 50 of 20 s and `keep` 10 s. Each part's images were
new to the machines, so each had to be pulled. Load at most 2.1, no compiler and no other cluster in 60 samples
([environment.txt](assets/VSTEP-009/environment.txt), [laptop.tsv](assets/VSTEP-009/laptop.tsv)).

The digest of a push is what the registry said, the digest of a pod is what Docker started it from, and each image has
its number baked in, which the answers carry. In (1) to (4) 2,000 visitors with a cookie jar made 200.0 requests a
second, half to each ingress machine.

| | What | Wanted | Observed |
| --- | --- | --- | --- |
| 1 | The same declaration after a push: pods started | none | **0** in 30 s. The declaration, the history and the events stayed too |
| 1 | What the command line says | the command | **"For the newest behind …/latest:latest: nca app redeploy latest"**. The check ran these words in (2) |
| 2 | Visitors with the new digest in the two steps | about 10 and 50% | **9.75 and 47.95%**, for 20.7 and 20.0 s, then everybody |
| 2 | The pods at the end | the new digest | **4 of 4**, none from before |
| 2 | The history | a new revision with that digest | **one**, with it |
| 3 | The command without a push | every pod new, same digest | **4 new pods with the same digest**, none from before, through 9.75 and 50.05% |
| 4 | The rollout before failed by itself | it did | at **50%**, 0.8 s after its pods began to answer 500 |
| 4 | The command after it | from the first step | **9.45%** of the visitors for 20.4 s, then 51.5%, then everybody. The status said 10, 50, 100 |
| 5 | Fields of the declaration that another image changes | the image | **`image` alone**, of 21, at once and at the end. The 4 pods had the other image |
| 6 | A private image, after a push and with another tag of its registry | works without credentials | **both**: 4 new pods of the new digest each time, the declared login unchanged |
| 6 | Another registry | refused, nothing changed | **exit 1, `400 invalid`**. 0 pods started in 15 s. Declaration, history, share, pods and events the same |
| 7 | The deploy key on its app: redeploy, move, roll back | works | **200, 200, 200**: pods of the new digest, 10 to 50%, then only pods of the first digest |
| 7 | The deploy key on another app, the read key on both | forbidden | **15 of 15 calls `403 forbidden`**, nothing changed |
| 8 | One idempotency key, 5 times | one rollout | **one**: the same deployment in all 5 answers, 1 revision, 4 pods started, 10 to 50 and 50 to 100% once each |

- (7) The two apps were in the first step when a move and a way back were refused, so both would have been possible.
  Right after that an admin key did all three on the other app.
- (8) The first two calls went to m1 and m2 at the same moment, the others to m3 in the first step, to m1 in the second
  and to m2 after the end. Another key then made a second revision, so the count would have seen one.
- The refusal in (6) says: "the app declares credentials for 172.30.198.28:5000, not for 172.30.198.29:5000: deploy it
  with the image and its credentials". A pull from that registry without a login was refused by the registry.
- None of 71,710 requests of (1) to (4) failed, also while version 2 answered 500 in (4). The record does not ask for it.

A count over the raw load and Docker's events, without the functions of the check, gave the same six shares, only
status 200, and 4 containers for each version of (1) to (4).

Raw, for each app: what was commanded and answered, the events and the history (`latest.json`), and the status four
times a second (`latest-status.tsv`), in [assets](assets/VSTEP-009). [result.json](assets/VSTEP-009/result.json) has
every number with what was wanted, [pods.tsv](assets/VSTEP-009/pods.tsv) each start and end of a container, and
[latest](assets/VSTEP-009/latest-by-generation.tsv) and [again](assets/VSTEP-009/again-by-generation.tsv) the answers of
each version in each second.

## Negative control

In the same run, after the push and before the command, `nca app restart latest` went through the measurement of (2).
All 4 pods were replaced, and **all 4 had the digest from before the push**. The new pods answered with the old image,
there were no steps, and the history got no revision, so six of the eight measurements of (2) that a rollout has to
meet failed, the digest among them. The deployment ended `ready`.

## How it was read

- **(5) "differs in the image only".** What `GET /v3/apps/{id}` returns also has `version`, the number of the revision,
  and it went from 10 to 11. [The API document](../../../../../api/v3.md) says "Resource reads include `version`" and
  "Exclude read metadata from writes", so it is what a read adds and no part of the declaration. By the letter two
  fields of the answer differ.
- **(2) and (4)** give no bounds for the shares. The check takes 7-13% and 46-54%, as VSTEP-006 and VSTEP-001 do.
- **(6) and (7) "nothing changed"** compares the declaration, the history, the share, the running containers and the
  app's events before and after.

## Before the run

- Two tries of the whole check with steps of 10 s on `ee663e560`, an earlier build, no attempts. Both went as wanted, and
  no number of the run differs clearly from them: the rollout of (4) stopped after 0.6 s in both.
- After them the check began to read the digest of a pod by itself instead of through the shared harness. So part (5) ran
  once on the final build with short steps, under the same lock, right before the run. Nothing in the check changed after
  that.

## Not observed

- (5) and (6) went on from 10% with `promote --to 100`, not through both steps.
- (8) over the command line, which has no option for a key, and a change of the leader between two calls with one key.
- The deploy key and the read key were used over the API, not with the command line.
- In (4) the rollout failed by answers of 500 in the second step. Other failures are in VSTEP-004.
- Amazon ECR, images for several platforms, and a registry on a real network.

## Again

```bash
python3 docs/testing/1.2.12/daemon/helpers/VSTEP-009/check.py NCA "$(mktemp -d)/run"
```

`NCA` is the program. It needs Docker, 10 minutes and a laptop with a load below 8.
