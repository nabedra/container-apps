# New versions: at once, and safer than k3s

Asked for by the owner on 2026-12-24: "we should get BOTH: faster deployments yet even more secure than k3s".

**Today.** NCA keeps a new pod away from requests for 10 seconds after it is ready, and only then lets it take over. One wait does two jobs badly: a good version comes 10 seconds late, and a version that only breaks on real requests still takes over, because nobody sent it one. k3s has the same blind spot: it looks at the ready check and at nothing else.

| Measured on 2026-12-24 ([PERF-019](../../docs/testing/1.2.6/daemon/evidence/recheck/PERF-019.md)) | NCA | k3s |
|---|---|---|
| First answer of the new version | 10.3 s | 3.0 s |
| Last answer of the old version | 10.2 s | 25.9 s |

**The idea.** Use the 10 seconds instead of waiting them out. The new version gets requests as soon as it is ready, a small share first. The old pods stay beside it, running and ready. The ingress is our own code now, so it sees every answer. If the new version breaks, the requests go back to the old pods, which never stopped.

## What happens in a deploy

| Time after a new pod is ready | Requests | Old pods |
|---|---|---|
| At once | A tenth goes to the new version | Serve the rest |
| After 2 s without trouble, once it has answered | All go to the new version | Stay ready in reserve |
| After 10 s without trouble | All go to the new version | Stop, as today |
| Trouble at any time in the 10 s | All go back to the old pods, within a second | Serve everything. The deploy has failed, and the app's status says why |

This time is the **trial**. The new version never gets a larger share than the part of its pods that is ready, so one early pod isn't flooded.

## What counts as trouble

A request to the new version **broke** when no connection could be made, the connection ended before an answer, the answer was 500 to 599, or nothing came for 3 seconds although the old version answered everything within 1 second in the minute before. (1.3.1) Nothing for 3 seconds counts always, at both versions alike. Only where the old version was that quick does it end the request.

The trial fails when

- at least 3 requests broke, and that is clearly more than at the old version: chance alone would explain it less than once in 100,000 times, at the share that broke at the old version in the same time and the minute before (taken as at least 1%). Counted over the whole trial and over its last 2 seconds. (1.3.0) That share is a sample too, so chance has to explain the difference between the two versions as rarely (Fisher's exact test), where an old version of which fewer than 3 broke counts as one with at least 300 answers. (1.3.1) What is only assumed of it is weaker: then its real answers have to say so too, by chance less than once in 10,000 times, or the whole less than once in 50 million times. So rare it has to be as well for silence, where the old version was not that quick, and there nothing is assumed; or
- a container of the new version exits; or
- (1.3.1) it has answered no request well 10 minutes after its last pod was ready. Until it has, it doesn't pass, and it gets one request a second if a tenth is less.

So an app that always answered some requests with 500 can still be deployed, and one unlucky request stops nothing. Tried in a simulation with 60 requests a second:

| | A fixed limit (5%, and 3 times the old share) | This rule |
|---|---|---|
| Good version of an app where 1% or 10% of requests always break: stopped by mistake | 5% to 7% of deploys | about 1 of 1,000 |
| Every request breaks: stopped after | 3 requests, 0.5 s | the same |
| 30% break | | 4 requests, 2 s (median) |
| Good for 5 s, then every request breaks | | 9 requests, 0.15 s |

**A visitor rarely notices.** A `GET` or `HEAD` that broke at the new version during the trial is sent once more, to an old pod, and the visitor gets that answer. Other requests can't be repeated safely, so their failure reaches the visitor; the small share and the early stop keep them few.

## What the owner of an app sees

- Nothing to set, and nothing new to learn. `nca deploy` answers as today, once the trial is over.
- A failed trial is a failed deploy, as a crash loop is today. The status and the event say, for example: `the new version failed 3 of 11 requests (500), the version before keeps serving`.
- What I declared stays declared. NCA doesn't change my app back, it only keeps the version that works in front of visitors. My next deploy starts a new trial.

## Rules at the edges

| Case | Rule |
|---|---|
| Several ingress machines | Each one judges by itself and turns back at once, also without a leader. Its report fails the deploy, and then all turn back |
| A second deploy during a trial | The reserve is the last version that passed a trial. The version whose trial was cut short goes |
| No room for all new pods at once | They come in turns, and the trial lasts until the last one has been ready for 10 s |
| An app without a route | No requests to watch. The old pod stops after 10 s, as today |
| An app with a disk | The old pod has to stop first, so there is no reserve and no trial. The new pod gets requests as soon as it is ready: 10 seconds less without an answer |
| A machine still on 1.2.5 | Everything as in 1.2.5 until all machines have moved |
| Waking an app from zero, scaling, moving pods off a machine | Same version, no trial |

## Limits

- At most 60 KB more in the program: half the size of k3s is the limit, and about 310 KB are left for all of 1.2.6.
- No measurable cost for a request outside a trial.

Records: [1.2.6-rollouts](../../docs/testing/1.2.6-rollouts/README.md).
