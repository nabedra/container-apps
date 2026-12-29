# PYSTEP-001 · PASS

One official run on 2026-12-29, 13:55 to 14:02 UTC, with the release build of `ffa9b08fa` of `release/1.2.12`, SHA-256
`67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`, and the SDK of the same branch (`sdk/python` has not
changed since). The [check](../../helpers/PYSTEP-001/check.py) and its harness as in `a02cad9c8`. Both SDKs were
installed with pip, each into an environment of its own. The clusters are one Docker machine each on the laptop. Load
at most 1.63 and no compiler in 41 samples. In one of them, before the timed parts, a container ran that was not of this
check and that nobody named ([environment.txt](assets/PYSTEP-001/environment.txt), [laptop.tsv](assets/PYSTEP-001/laptop.tsv)).

In (4) and (5) 2,000 visitors with a cookie jar made 400 requests a second. All **115,806 were answered with 200**, also
while three versions failed and four times somebody went back.

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | The four forms of the plan through `to_dict`, JSON and `from_dict` | unchanged | **4 of 4**, and a fifth with the other arguments |
| 1 | The same four deployed to the cluster and read from it | unchanged | **4 of 4** |
| 1 | `canary` and `blue_green` against their written-out form | equal | **equal**. No two different forms are |
| 2 | `rollout` in the dictionary of an app without one | no such key | **none**. The dictionary is the one that the SDK of 1.2.11 makes |
| 2 | That app on a cluster of 1.2.11, deployed by the SDK of 1.2.12 | deployed | **ready**, 2 of 2 pods, a visitor got its answer, read back equal, and its next version ready too |
| 3 | The refusals of the record, 15 declarations | same path | **15 of 15**: `400 invalid` from the cluster and `ValidationError` from the SDK, at the same path ([refused.tsv](assets/PYSTEP-001/refused.tsv)). No app and no revision was left |
| 3 | The nearest declarations that are allowed, as 20 steps, 10 s, 30 days | allowed by both | **9 of 9** |
| 4 | `wait_ready()` after the first new pod was ready | 10-25 s | **10.5 s**, with a share of 10. 9.55% of the visitors had the new version then |
| 4 | `wait_ready(share=50)` after 50% was set | none in the record, 10-25 s in the check | **10.2 s**. 49.8% of the visitors |
| 4 | `wait_ready(share=100)` after everybody was given it | after it, within 25 s in the check | **11.1 s**, `ready`. 2,000 of 2,000 visitors, and no answer of the version before after it |
| 4 | A version that answers 500 | `DeploymentError` with the reason | from both waits, 0.33 s after the failure: "the new version failed 7 of 7 requests (500), the version before keeps serving" |
| 4 | One whose container exits after 3 s | the same | from both, after 0.35 s: "the new version exited with code 1 ..." |
| 4 | One that breaks in the second step | the same | `wait_ready()` had returned at 10%. `share=100` raised after 0.07 s: "the new version failed 53 of 4291 requests (500), ..." |
| 5 | `promote` | the next step, and its clock runs again | **10 to 50**, 48.5% of the visitors, the next step 30.0 s after the call |
| 5 | `promote(to=20)` | stays until the next `promote` | **50 to 20**, 21.6%, no next time, still 20 after 35 s. The next `promote` went to **50** |
| 5 | `promote(to=100)` | finishes | everybody 0.7 s later, once the second pod was ready. The version before was kept for 60 s with 2 of 2 pods |
| 5 | `promote` without a rollout, and when everybody has it. `rollback` with nothing to go back to | `409 conflict` | **`ConflictError`**, 3 of 3 |
| 5 | A `promote` whose answer is lost | never two steps | sent twice with **one** idempotency key |
| 5 | `rollback` in a step, and while the version before is kept | within 1 s, no steps | the last request to the new version **0.01 s** after the call, both times. The declaration and the digest of the version before |
| 5 | `rollback` after a failure, and when the version before has no pod any more | no steps | **ready** after 13.0 s, both times, without a step |
| 5 | `redeploy` after a push. Deploying the same again had changed nothing | the new image, through the steps | the pushed digest at 10%, 11.2% of the visitors, the declaration unchanged |
| 5 | `redeploy(image=...)` | only the image changes | **only `image`** differs. The digest of that image at 10%, 11.0% |
| 5 | `redeploy` of the image that runs | starts a rollout too | the same digest at 10%, with 1 new container |
| 5 | The fields of the status | each of the plan, with its type | **8 and twice 6**, in 347 answers in all three states, and the cluster sends no other. See the first reading ([status.json](assets/PYSTEP-001/status.json)) |
| 6 | A state from the future | the string that was sent | **`paused_by_the_moon`** from `apps.status`, `promote` and `Deployment.status` |
| 7 | The README's section about rollouts, byte for byte | runs | **exit 0**, nothing on stderr. See below ([readme.txt](assets/PYSTEP-001/readme.txt)) |

What the SDK says was held against the API without the SDK, the visitors, the pods' own log, Docker, and the digests
that the registry gave. The three shares of (4) came out the same when counted from the raw load without the check.

Raw: [result.json](assets/PYSTEP-001/result.json) with the 135 lines that were judged, all as wanted, and 29 that are
only noted, what the status said ([follow](assets/PYSTEP-001/follow-status.tsv),
[move](assets/PYSTEP-001/move-status.tsv)) and the visitors each second
([follow](assets/PYSTEP-001/follow-visitors.tsv), [move](assets/PYSTEP-001/move-visitors.tsv)). The tokens of the
preview links are taken out.

## Negative control

The SDK of 1.2.11 (`180d9d7f0`) went through the same lines. It refuses **14 of 14** with a rollout: the field with
`ValidationError at rollout: unknown field`, and `Rollout` is a name that it does not have. The line without a rollout
holds ([1.2.11](assets/PYSTEP-001/forms-1.2.11.jsonl), [1.2.12](assets/PYSTEP-001/forms-1.2.12.jsonl)).

## What the README needs around it

- `NCA_ENDPOINT` and `NCA_API_KEY`, a cluster that has finished its update, and Docker Hub for `nginx:latest`. The first
  deploy took 35 s with that download.
- For the second block, a rollout in progress. Otherwise its first line, `promote`, raises `ConflictError`. The check
  started one with `redeploy("web")`, because deploying the same declaration again changes nothing.
- The first deploy prints `None` and nothing else: there is no version before it, so no share. During the rollout the
  same block printed `5% of visitors have the new version, 20% at 14:11 UTC`, the share, its time, the errors and the
  link.
- The second block then made the changes 5 to 20, 20 to 100 and back, and its `redeploy` began at 5%.
- The check kept the cluster from asking Let's Encrypt for a certificate of `web.example.com`, which is nobody's here.

## How it was read

The lead agreed to the first two before the run. The third was in the report on the tries, the fourth is the tester's own.

| | The record says | The plan or the product says | Reading | Taken literally |
| --- | --- | --- | --- | --- |
| 5 | "the status has every field of the plan with its type" | The plan has "`preview`: The link" and names no null. The product sends null in `kept`, when everybody has the version and the link is worth nothing | Null is right in `kept`, and only there | The field is there in all 347 answers. In the 5 of `kept` it is null and no string |
| 7 | "The README's example runs as written" | The section has two blocks. The second has no import and goes on from the first | Both in one session, one after the other | The first block runs alone. The second one alone ended with `NameError: name 'Cluster' is not defined` in a try |
| 3 | "refused with the same path by the SDK and by the cluster" | `Rollout([5, 100])` fails before there is an app, so its path is `steps[1]` | The path of the same declaration counts, `rollout.steps[1]`, and `resources[0].rollout.steps[1]` in a batch | **Holds** for the same declaration |
| 4 | "`wait_ready` for the share 100 returns when everybody has it" | The deployment is ready when the last 10 s at 100% are over | Not before everybody has it, and within 25 s after | 11.1 s after it |

## Beside the record

- Before the run the check was changed once: it no longer takes `~/nca1212.lock` itself, because the official runs hold
  it around the whole check. The shared harness can now make a cluster of one machine.
- The tries on `ee663e560` gave the same: 10.1-10.5 s, 10.2-10.5 s and 11.1-11.2 s for the three waits.
- The plan writes `wait_ready("2h", share=100)`. In the SDK `timeout` has to be named, as in the README. The SDK's
  `promote` has no `from`, which the API takes.
- (6) and the lost answer of `promote` ran against a scripted server that sent the cluster's own answers.
- Not checked here: `rollback` to a revision, `if_version`, private images (VSTEP-009), a `persistent` volume, more than
  one machine.

## Again

    docs/testing/1.2.12/sdk/python/helpers/PYSTEP-001/run.sh NCA NCA_1.2.11 NEW_DIRECTORY
