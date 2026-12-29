# Gradual rollouts: a few visitors first, then more

Use cases it serves:

- I release a new version to a few visitors first, then to more, and go back at once if something breaks.
- I try a new version in production before any visitor sees it.

**Today (1.2.6).** Every new version of an app with a route gets a tenth of the requests for 2 seconds, then all of them, and goes back by itself if it breaks within 10 seconds. The numbers are fixed. Each request is assigned by itself, so one visitor can switch versions between two clicks. That stays the default, unchanged, for every app that says nothing.

**New.** An app can say how its new versions reach its visitors. Gradual, canary and blue-green are one mechanism with other numbers. The cluster runs the steps by itself. Feature flags are not part of this.

## What the owner of an app writes

```python
App("web", image="ghcr.io/me/web:latest", routes=["web.example.com"], scale=4,
    rollout=Rollout([5, 20, 50], wait="10m"))
```

| I want | I write |
|---|---|
| 5 %, 20 %, 50 %, then everybody, ten minutes each | `Rollout([5, 20, 50], wait="10m")` |
| Canary: 10 % for ten minutes, then everybody | `Rollout.canary(10, wait="10m")` |
| Blue-green: nobody until I say so, then everybody at once | `Rollout.blue_green()` |
| 5 %, and from there only when I say so | `Rollout([5, 20, 50], wait=None)` |

```python
class Rollout:
    def __init__(self, steps, *, wait="10m", keep="10m", user_header=None)
    # canary(share=10, *, wait="10m", keep="10m", user_header=None)  ->  Rollout([share], ...)
    # blue_green(*, keep="1h", user_header=None)                     ->  Rollout([0], wait=None, ...)
```

| Field | Meaning | Rule |
|---|---|---|
| `steps` | The percentages of visitors that get the new version, one after another. 100 comes by itself after the last | 1 to 20 whole numbers from 0 to 99, each larger than the one before |
| `wait` | How long each step lasts. `None`: until I say so | At least 10 s, at most 30 days |
| `keep` | How long the version before stays ready after everybody has the new one, so that going back takes a second | 0 to 7 days |
| `user_header` | The request header that says who the user is, for clients without cookies | A header name. Not `Cookie`, `Host` or one that the ingress sets |

And what is done to a running app:

| I want | Python | Command line |
|---|---|---|
| The next step now | `apps.promote("web")` | `nca app promote web` |
| Exactly 50 %, or everybody | `apps.promote("web", to=50)`, `to=100` | `nca app promote web --to 50` |
| Back to the version before | `apps.rollback("web")` | `nca app rollback web` |
| The newest image behind `latest` | `apps.redeploy("web")` | `nca app redeploy web` |
| The same app with another image | `apps.redeploy("web", image="ghcr.io/me/web:a1b2c3")` | `nca app redeploy web --image REF` |

Three verbs, and each does the whole of what its name says:

- **`promote`** moves on. Without `to` it goes to the next step and its clock runs again. With `to` the rollout stays at that share until the next `promote`: whoever sets a share by hand has taken over. `to` may be lower than now. `to=100` finishes.
- **`rollback`** without a revision goes back to the version before, as fast as that can be done: within a second while its pods are there (during the steps, while it is kept, after a failure), else by deploying it. It never goes through the steps. `rollback(revision)` stays as it is and does not go through them either.
- **`redeploy`** answers "it is still `latest`". A deploy pins a tag to the image behind it, so deploying the same declaration again changes nothing. `redeploy` takes the declaration that the cluster has, looks the tags up again and starts a rollout, through the steps. It always starts one, also when the image is the same, so it is also the way to try a failed version again. `image` changes only the image. The declared credentials of a private image stay while the registry is the same, else it is refused.

## What happens

| Moment | New version | Version before |
|---|---|---|
| Deploy | Its first pods start. Nobody gets it before they are ready | Serves everybody |
| A step at `s` % | `s` % of the visitors, always the same ones | The others. It keeps all its pods, grows with the load and heals |
| Next step, by the clock or by `promote` | The share grows. Who had it keeps it | |
| After the last step | Everybody. The 1.2.6 trial of 10 seconds judges it once more | Stays ready for `keep`, then stops |
| Trouble during a step | Nothing any more, within a second | Serves everybody. The deploy has failed, and the status says why |

**Pods.** A step runs as many new pods as the *next* share needs, so that moving on is instant: `max(1, ceil(replicas × next share))`, and all of them when the next share is 100. So 5 % of a 20-pod app costs a few pods and not 20. The version before keeps `replicas` pods until it goes. As in 1.2.6 the new version never gets a larger share than the part of `replicas` that is ready.

**The clock of a step** starts when the share is in effect: the later of the commit that set it and the moment the pods that this share needs were all ready. A step ends when its `wait` is over, those pods have been ready for 10 s without a break, and every ingress machine has reported a finished observation of this share. An ingress machine that does not report holds the rollout where it is and never fails it.

**Who runs it.** The leader, from what is committed. The share, the time it was set and whether it is held are committed, so a new leader goes on where the old one was, and a cluster that lost its link to a platform finishes by itself.

## Visitors, not requests

The ingress puts each visitor into one of 10,000 places and compares the place with the share.

1. `user_header` is declared and the request has it: the place is a hash of the rollout's ID and the header's value. Every ingress machine computes the same.
2. Else the cookie `nca-rollout`: a random number from 0000 to 9999, shifted by a hash of the rollout's ID, so that not the same people are first each time. It names nobody: with 1 million visitors, a hundred share each number.
3. Neither: a random place. The answer sets the cookie (`Path=/`, 30 days, `HttpOnly`, `SameSite=Lax`, `Secure` on HTTPS). A client that drops cookies is assigned at each request, which is right on average.

A place below the share gets the new version. So a larger share keeps everybody who had it. The cookie is set only during a step above 0 % and below 100 %, never when `user_header` decided, and never on an answer that a shared cache may keep (`Cache-Control` with `public` or `s-maxage`).

**Trying it before anybody.** The status of a rollout has a link, `https://web.example.com/?nca-preview=<token>`. Opened, it sets the session cookie `nca-preview` for the route's path and redirects (303) to the same address without the token. With the cookie every request goes to the new version, at any share, also 0 %. `curl -b nca-preview=<token>` does the same. The token is 128 random bits, new for each rollout, and is worth nothing afterwards. Requests with it get the new version's own answers: they are not sent again to the version before, and they do not count for or against it. Without a ready new pod they get `503`.

**Calls between apps** (`connects_to`) go to the version before until everybody has the new one. They are not split.

## The failure rule for hours

The 1.2.6 rule asks at every broken request whether chance explains it less than once in 100,000 times. Over ten seconds that is rare. Over hours it is asked so often that chance gets there. A simulation of a good version for 6 hours, on one ingress machine:

| Good version, both versions break the same share | 1.2.6 rule: stopped by mistake | New rule |
|---|---|---|
| 20 requests/s, half of them to it, 1 % / 10 % break | 7 of 40 / 19 of 40 | 0 of 40 / 0 of 40 |
| 200 requests/s, 5 % to it, 1 % / 10 % break | 2 of 40 / 11 of 40 | 0 of 40 / 0 of 40 |
| 200 requests/s, half of them to it, 1 % / 10 % break | 12 of 40 / 21 of 40 | 0 of 40 / 0 of 40 |
| 100 requests/s for 2 hours, everything breaks at both versions for 20 s (a shared database) | 40 of 40 | 0 of 40 |

**During a step** the versions run beside each other, so they are compared over the same time: the last 10 seconds, the last 5 minutes and the whole step. The new version fails when in one of these windows

- at least 3 of its requests broke,
- chance explains that many less than once in 10⁹ times if 1 % break anyway (binomial), and
- chance explains the difference to the version before less than once in 10⁹ times (Fisher's exact test, one-sided).

| Bad version, 100 requests/s, 5 % to it | Stopped after (median, worst of 100) | Broken requests until then |
|---|---|---|
| Everything breaks | 1.4 s, 3.2 s | 6 |
| 30 % break | 5.4 s, 11 s | 8 |
| 5 % break, 0.1 % before | 90 s, 189 s | 23 |
| 3 % break, 1 % before | 5 min, 10 min | 45 |
| Good for an hour, then everything breaks | 2.1 s, 3.9 s | |
| Everything breaks, 1 request/s | 2 min, 4.5 min | 6 |

What counts as broken: a connection that ends before an answer, 500 to 599. **An answer that has not begun after 3 seconds counts as broken at both versions**, and unlike in the 10-second trial the request is *not* cut off: a report that takes 5 seconds must survive a rollout of a day. A `GET` or `HEAD` that broke at the new version is still sent once more, to the version before.

**No connection does not count**, and a closed one or silence only at a pod that takes a new connection afterwards, at both versions alike: a machine that goes down breaks its pods' requests in just these ways, and that says nothing about a version. Whoever gets no connection to the new version is served by the version before, and a pod that takes none fails its ready check, which holds the rollout, and its restarts end it.

**Exits.** During the first 10 seconds of the first step one exit of a new container fails it, as in 1.2.6. After that the rollout fails at the third exit, and only if the new pods exited more than twice as often per pod as the ones before since the rollout began.

**At 100 %** nobody is left to compare with. The 1.2.6 rule applies for its 10 seconds, with its cut at 3 seconds. After that the rollout has passed, and going back is the owner's decision for as long as the version before is kept.

Each ingress machine judges alone and turns back at once, without a leader, as today.

## The version before has to last

For ten seconds nobody noticed that the version before cannot be restarted. For hours it matters.

- **Its settings are kept.** Today only the newest template of an app is stored. A pod of an older version that has to be placed again would run the old image with the new command and variables. From now on the template (pod, app variables, secret references) of each version is stored until its last pod is gone, and placement and machines use the template of the pod's own version. What the new declaration has no more stays as long: the connections and the volumes with their data, and its secrets, its image login and the apps it connects to cannot be deleted. What a pod needs (its disks, their zone, one copy per slot) is read from the version of that pod.
- **It heals and grows.** While a rollout has steps or keeps the version before, and also after a rollout failed, each version has its own full set of slots: a pod of the version before that is lost, drained or added by scaling is placed again with that version.
- **Scaling.** The load of a slot is the sum of its two pods for CPU, requests and custom metrics, and the larger one for memory. An app may also shrink during a step. It does not sleep until the version before is gone.

## Rules at the edges

| Case | Rule |
|---|---|
| No route, or a `local` or `persistent` volume | `rollout` is refused at the deploy: there is nobody to split, or the two versions would need the same disk |
| The first deploy of an app, or an app without a running pod | No version before, so no steps: everybody at once. After a failed rollout the version before is there also without pods |
| Only the scale, the routes, the labels or `rollout` itself changed | No new version, no steps. A changed `rollout` applies to the rollout in progress: its share stays, the next step is the first one above it |
| `restart`, a rotated secret | A version that has passed: the 10-second trial, no steps. During a step: only the pods of the new version restart, and its visitors get the version before until they are ready again. After a failed rollout: from the first step |
| No pod of the version before works | A deploy, `restart` or rotated secret goes to everybody at once: a fix must not wait behind steps while everybody gets errors |
| The new version connects no more to an app, and that app is deleted or gives up its port or its UDP | `409 conflict` while the version before needs it: the message names the app whose `promote` or `rollback` ends that. An app without `rollout` never refuses it, and its connection closes |
| The new version has a volume no more | The volume goes, or is retained, when the last pod of the version before is gone. The new version is not tied to it: neither to its zone nor to its machine |
| A rotated secret that the version before uses | Its running pods keep the old value. The answer of the write and the CLI name the app, and `rollback` or the end of the rollout ends that |
| A deploy during a step | The new one starts at the first step. The version in between goes, the last one that passed stays |
| A deploy while the version before is kept | The kept one stops at once. The current one is what `rollback` goes back to |
| `rollback` during a step or while it is kept | All requests go to the version before with the commit. Then the declaration is that revision again, and its pods are replaced through the 10-second trial, as any deploy |
| `rollback` with nothing to go back to | `409 conflict` |
| `rollback` without a revision, later | The newest earlier revision that has other containers and did not fail or get rolled back |
| A backup made during a rollout is restored | Before the new version passed, everybody gets the version before and the rollout has failed; `redeploy` starts it again. After that everybody gets the new one |
| `stop`, a scale of 0 or the end of `max_runtime` during a step | The rollout has failed, and the status says what ended it. The app starts again with the version before; `redeploy` begins at the first step |
| The same after a failed rollout | The app starts again with the version before |
| The same while the version before is kept | The new one has passed: the app starts again with it, and nothing is kept |
| `rollout` taken out of the declaration during a rollout | Everybody gets the new version after the 10-second trial, also from a share set by `promote` |
| `promote` without a rollout, or when everybody has it | `409 conflict` |
| `promote` by two people at once | The body may have `from`: the share the caller saw. `409 conflict` if it changed |
| Not every machine is on 1.2.12 yet | A deploy with `rollout`, `promote` and `redeploy` are refused with `409 conflict` until the update is over. Everything else works as before |
| An older ingress process that finishes its connections after the update | It gets no new pods until everybody has the new version, because it would not know the share |
| Deploy keys | May `redeploy` and `promote` the apps they may deploy, and `rollback` them, under the same checks as a deploy of what results |

## What the status says

`apps.status("web").rollout`, `None` when no rollout with steps is in progress and nothing is kept:

| Field | |
|---|---|
| `state` | `starting` (the pods of this step are not ready yet), `waiting` (the share is in effect), `kept` (everybody has it, the version before is still there) |
| `share`, `next`, `next_at` | 5, 20 and when. `next_at` is null when it waits for `promote`, `next` is null at 100 |
| `new`, `old` | `revision`, `images`, `pods`, `ready_pods`, `requests` and `errors` since the rollout began |
| `preview` | The link |
| `kept_until` | When the version before stops |

`message` of the app's status says it in one sentence: `5% of visitors have the new version, 20% at 14:20 UTC`.

`wait_ready()` returns when the first step is in effect and has passed its first 10 seconds: that is what a pipeline waits for. `wait_ready(timeout="2h", share=100)` waits for a share. A deploy without steps behaves as today.

Every change of the share is one event, `app.rollout`, with `from`, `to` and `by` (`time`, `promote`, `rollback`, `failure`).

---

# For the builders

Names may differ where the code already has a better one, except on the wire. Behaviour may not.

## Wire (`contract/wire.rs`, `docs/api/v3.md`, SDK)

```json
"rollout": {"steps": [5, 20, 50], "wait": 600000, "keep": 600000, "user_header": null}
```

- `App.rollout`, null or absent by default, and **left out** when null, so that the stored hash of a declaration without it does not change and the newest SDK can still deploy to an older cluster. `wait` null: until `promote`. Absent `wait` and `keep`: 600000. Durations also accept strings, as `stop_timeout` does.
- `POST /v3/apps/{id}:promote` with `{"to": 50?, "from": 5?}` answers the new `rollout` status object.
- `POST /v3/apps/{id}:rollback` with `{"revision": N?}`, `If-Match` as today.
- `POST /v3/apps/{id}:redeploy` with `{"image": "REF"?}`, optional `If-Match`, answers a Deployment.
- All three take `Idempotency-Key`. The SDK sends one for `promote`, so a retry never moves two steps.
- `AppStatus.rollout` and `DeploymentStatus.apps[].rollout` as above, times in ms, absent when none.

## Stored state

New tables, so no migration of old ones. They go with the app and into backups and snapshots like `rollout_trial`.

```sql
-- the steps of the rollout in progress, beside its rollout_trial row
rollout_step (app, pod, generation, share, since /* ms */, at /* log index of the last change */,
              held, token, passed /* ms, everybody had it for the hold */,
              exits_new, exits_old, PRIMARY KEY (app, pod))
-- the template of each version that still has a pod
generation_template (app, pod, generation, pod_spec, app_env, app_secrets, grants, served /* it had everybody */,
                     PRIMARY KEY (app, pod, generation))
-- what only the version before declares: a connection or a volume
held_resource (app, kind, name, PRIMARY KEY (app, kind, name))
-- revisions that rollback must not go back to
withdrawn_revision (app, revision, PRIMARY KEY (app, revision))
```

The version that serves before the first 1.2.12 deploy has no template row: the deploy that replaces it writes one from the row it overwrites. A copy without a row uses the current row, as today.

New commands are added at the end of `Command` and proposed only when the cluster has settled: one that sets the share (from, to, held, by) and one that starts a generation for `redeploy`. The token comes with the proposal, never from apply. `JudgeTrial` keeps its meaning for the last 10 seconds. A pass of the leader every second is enough. Nothing may be read or written in it while no rollout has steps.

## Between the daemon and the ingress

```rust
/// types::OnTrial and ingress::protocol::Trial, both `#[serde(default, skip_serializing_if = "Option::is_none")]`
pub steps: Option<Steps>,
pub struct Steps { pub share: u32, pub at: LogIndex, pub user_header: Option<String>, pub token: String }

/// types::TrialWave: `#[serde(default)] pub step: LogIndex` — a new share is a new wave, so `complete` is about this share.
/// types::TrialCount: `#[serde(default)] pub old_asked: u64, pub old_broken: u64`
/// ingress::protocol::Hello: `#[serde(default)] pub steps: bool` — true: this process knows `Steps`.
```

- `steps: None` is the 1.2.6 trial, bit for bit. `share: 100` with `steps` is the 1.2.6 trial without its first 2 careful seconds.
- `of` stays `replicas`. A process whose `Hello.steps` is false gets the route without `trial`, with the pods of the version before, while `steps` is set.
- The rule for hours is a type of its own that gets the time as an argument, so that a check can link it and drive it with a simulated clock (VSTEP-005).
- The counts of a rollout survive the handover to the next ingress process, the windows included.
- While both versions break a lot, the test must not cost more than 1 % of one core at 10,000 broken requests a second: evaluate at most every 50 ms once a window holds many.

## Work packages

| | What | Where |
|---|---|---|
| A | Declaration, state, commands, leader, placement, templates, scaling, API, status, events | `contract/`, `state/`, `reconciler/`, `scheduler/`, `scaling/`, `api/`, `machine/view.rs`, `net/` |
| B | Visitors, cookie, header, preview, the rule for hours, counts, protocol, sending tables to older processes | `ingress/`, `proxy/ours.rs` |
| C | Python SDK, command line, `docs/api/v3.md`, README, `docs/product/ARCHITECTURE.md` | `sdk/python/`, `cli/`, `docs/` |

The types above land first, in one commit that A and B start from.

## Limits

- Latency is not judged, apart from the 3 seconds.
- Not split: calls between apps, and TCP or UDP without a route.
- At most 90 KB more in the program.
- Nothing measurable for a request outside a rollout with steps.

Records: [1.2.12](../../docs/testing/1.2.12/README.md).
