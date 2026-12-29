# VSTEP-002 · PASS

One official run on 2026-12-29, 12:17 to 12:23 UTC, with the release build of `ffa9b08fa` of `release/1.2.12`, SHA-256
`67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`, and the [check](../../helpers/VSTEP-002/check.py) of
`07643e3d6`. First attempt. (3) rests on a reading agreed before the run, [below](#how-it-was-read). By the letter it held
in this run too, but not in a short try right before it.

Three Docker machines on one laptop, m1 and m2 ingress, one app with 4 pods, steps 5, 20 and 50 of 60 s, and the header
`X-User` declared. All of these asked it from 20 s before the rollout until 57 s into the next one:

| Who | How many | Requests a second |
| --- | --- | --- |
| Visitors with a cookie jar, in turn at m1 and m2 | 2,000 | 200.0 |
| Users with the header and no cookies, one client at m1 and one at m2 | 1,000 | 100.0 at each |
| Clients with neither | | 600.0 |
| The same, for answers with `Cache-Control: public` | | 50.0 |

An app with the steps 0 and 5% and one without steps had 100 a second each. All **308,213** requests were recorded and
none failed. 99% were sent at most 2.2 ms late, with a load of 2.4 at the start
([environment.txt](assets/VSTEP-002/environment.txt)).

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | Answers of the version before to a visitor who had had the new one, by the letter | 0 | **0 of 22,922**, all 2,000 visitors, each at both machines |
| 2 | Visitors with the new version at 5% who had only the new one at 20% | all | **95 of 95** |
| 2 | at 20%, then at 50% | all | **373 of 373** |
| 2 | at 50%, then at 100% | all | **967 of 967** |
| 3 | Users whose two clients got two versions, at 5, 20, 50 and 100% | 0 | **0, 0, 0, 0** of 1,000, in 40,669 answers |
| 3 | Between the two machines getting a share | under 0.3 s | **0.034, 0.153, 0.011, 0.007 s** |
| 3 | Users with two versions in these gaps | named | **none** |
| 4 | New version among 10,000 requests without cookie and header at 5% | 3.5-6.5% | **4.97%** (m1 4.80%, m2 5.14%) |
| 5 | Cookies that are not four digits | 0 | **0 of 147,842**. All 10,000 numbers came up |
| 6 | Of the visitors first in the second rollout, those first in the one before | under 30% | **7.5%** (8 of 107) |
| 6 | The same for the users with the header | under 30% | **3.3%** (2 of 61) |

(5), where nothing may set the cookie:

| | Answers | With the cookie |
| --- | --- | --- |
| Before the rollout | 20,919 | **0** |
| At 0% | 1,520 | **0** |
| Everybody has the new version, from the moment both machines had 100% | 13,723 | **0** |
| The same at the app with the steps 0 and 5% | 1,711 | **0** |
| An app without steps, during its deploy: 768 answers of the old version, 4,590 of the new | 5,358 | **0** |
| With the declared header | 52,663 | **0** |
| `Cache-Control: public`: 6,793 of the old version, 2,287 of the new | 9,080 | **0** |
| For comparison, clients with neither during the steps | 107,783 | 107,783 |

No visitor who had a cookie got another one. The whole line is
`nca-rollout=N; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax` ([answers.txt](assets/VSTEP-002/run/answers.txt)).

Raw: [result.json](assets/VSTEP-002/run/result.json), what [each visitor](assets/VSTEP-002/run/visitors.tsv.gz) and
[each client of each user](assets/VSTEP-002/run/users.tsv.gz) got in each step,
[their requests around each change](assets/VSTEP-002/run/around-the-changes.tsv.gz),
[visitors](assets/VSTEP-002/run/cookie-by-second.tsv) and [clients with neither](assets/VSTEP-002/run/nothing-by-second.tsv)
every 2 s, [events](assets/VSTEP-002/run/events.json), [status](assets/VSTEP-002/run/status.jsonl.gz). A count over the raw
files without the check found no answer of a lower version than the one before it, for visitors and for users.

## Negative control

The same source with [control.patch](../../helpers/VSTEP-002/control.patch), after which the ingress ignores the cookie and
the header (SHA-256 `c28d6df3ec2850305d7cf80301ce91d6cec7381e1b01ea09bd15af78586a91d8`), right after the run with the same
check. **(1) and (3) fail** as the record says:

- (1): 1,954 of 2,000 visitors went back, with 12,353 answers of the version before.
- (3): 459, 940 and 999 of 1,000 users got two versions at 5, 20 and 50%.

(2) and (6) fail as well, and (5) because requests with the header get the cookie. (4) holds with 5.14%
([result.json](assets/VSTEP-002/control/result.json)). In this build a random answer looks like a new share, so its gaps
say nothing.

## How it was read

| | The record says | What happens | Reading, agreed before the run | Taken literally |
| --- | --- | --- | --- | --- |
| 3 | "in each step both clients of a user always get the same version" | The two ingress machines get a new share a moment apart | A step begins when both have its share, by their own answers. The gap has to stay under 0.3 s, and one user with two versions after it is a FAIL | **Held in this run.** In the try right before it, on the same build, **1 of 200 users** did not: at the change from 5 to 100%, `user-117` got the old version at m1 and 5 ms later the new one at m2, in a gap of 6 ms ([try](assets/VSTEP-002/try/result.json)) |
| 5 | "Nothing sets it before the rollout, at 0%" | The cookie is set from **0.04 s** after the deploy. The first new pod was ready after 0.88 s, the first new answer came after 0.92 s | The rollout begins with the deploy, and its step is 5% from then on, not 0% | If the rollout began with the first new answer, this would fail: 527 of 552 clients with neither got a cookie before it |

The gap is measured from the first answer that shows a share at one machine to the first at the other, so it is the longest
it can have been. At 20% nobody whose version changed asked m2 during the 0.153 s, so nobody could get two versions there.

## Against the tries

Four tries with 10 s steps, 400 visitors and 200 users, no attempts: three with `ee663e560`, one of them the control, and one
with this build under the same lock. The gap at 20% is longer here, 0.153 s against 0.005 to 0.067 s. Nothing else differs
clearly. After the first tries, and before the run, the check changed:

- (3) and (5) no longer skip a fixed second after a change. The machines' own answers say when a share is in effect.
- The first try also judged the cookie between the deploy and the first new answer, and (5) failed on it. No sentence of
  the record asks for that, so it is now only reported, above.
- The clients with neither ask 600 times a second instead of 200, so that a new share shows sooner.

## Not observed

- What a failure does to this. When the machine of the only new pod dies, visitors do go back to the version before, which
  [VSTEP-008](VSTEP-008.md) saw.
- A request with both the header and a cookie, HTTP/2, and HTTPS, where the cookie is also `Secure`.
- (6) is one pair of rollouts.
- Real machines: these share one kernel and one clock, and the gap between two ingress machines depends on the network.

## Again

```bash
python3 docs/testing/1.2.12/daemon/helpers/VSTEP-002/check.py NCA "$(mktemp -d)/run"
```

`NCA` is the program. It needs Docker, 6 minutes and a laptop with a load below 8. `--control` judges a build with the patch.
