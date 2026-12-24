# CON-013: readings and expectations, written before the counted run

## The record

> CON-013 [invariant] Only the current generation starts at its digest.
> SPEC: During rolling updates, every container a machine creates belongs to the generation its view lists as current for that instance, and runs the image digest pinned when that generation committed. This holds when a start retry of the old generation races the start of the new one, when the image tag is pushed to a new digest mid-rollout, and when a second update or a rollback commits while a rollout is in progress: before each start attempt the machine reads its view again, images are pulled by digest, and no placement of a superseded generation commits after the superseding one.
> PASS: Simulated cluster: 3 voters, 3 members, 50 seeds; 6 replicas updated to B, to C once 2 reach B, to D once 1 reaches C; first start attempts fail twice and the tag moves between attempts. Expected: every container created has the current generation and its pinned digest. Live cluster: 3 machines, local registry, same sequence: `docker inspect` digests match each `nca.generation`. Evidence: commit, seeds, run log.

## Readings the table of the backlog README does not cover

1. "Simulated cluster: 3 voters, 3 members": the repository's in-process harness does not run on 1.2, so this part runs on a live cluster of 6 Docker machines, 3 controllers (the voters) and 3 workers (the members). A real runtime, registry and network are the stronger setting. Controllers run pods too.
2. "6 replicas updated to B": one app of 6 replicas. A is the first deploy; A, B, C and D are four images under four tags `a` to `d` of the seed's own repository, generations 1 to 4. A replica "reaches" a letter when its pod is ready at that generation.
3. "First start attempts fail twice": every allocation (the labels `nca.alloc`, `nca.generation`, `nca.allocated_at`) of every generation, A included, has its first two start attempts fail. The failures are injected by `proxy.py` between the daemon and the machine's Docker (`docker_socket` in `/etc/nca/config.json`), so the product is unchanged. A start attempt is one pass of the machine that asks Docker for what the start needs: attempt 1 fails at the pull by digest (`POST /images/create`) when the image is not on the machine, else at `POST /containers/create`; attempt 2 fails at `POST /containers/{id}/start`, which leaves a created, never started container that attempt 3 starts. Each failure is one the daemon reports as `pod.failed`, or keeps reported, and retries under its start backoff. A failed pull names no allocation: it counts as attempt 1 of every allocation of that digest that the machine's view lists as active at that moment.
4. "The tag moves between attempts": before each injected failure is answered, the tag of that generation is pointed at a new manifest that no generation pinned (another config digest), so it moves after attempt 1 and after attempt 2.
5. "Current generation" is read twice and both are judged. (view, the words of the SPEC) the machine's own view (table `view` of its `local.db`) lists exactly this allocation as active when the daemon asks Docker, and lists no active allocation of the same instance with a higher generation. (committed, the stricter words "current generation") no `app.updated` of a higher generation was committed before the request arrived. A machine learns of a commit a moment after it, so the second reading can count a request the first does not; each such request is reported with its delay.
6. "Its pinned digest": `resolved_images` of the history entry of the deploy that made the generation. A container "has" it when its `Config.Image` ends in `@<that digest>` and `docker inspect`'s `Image` is the config digest of the image with that digest.
7. "Every container created": every `POST /containers/create` that Docker answered 201; the proxy inspects each before it passes the answer on. The machines' Docker `create` events must be exactly these.
8. "Local registry": the fixture's `registry:2.8.3` on the cluster's Docker network.
9. "Live cluster: 3 machines": 3 controllers, a fresh cluster, the same sequence once, with the same failures and tag moves. Every machine's pod containers are listed with `docker inspect` every second.
10. "Placement": the commit of a `pod.scheduled` event. "After the superseding one": a higher event id than the `app.updated` of a higher generation of the app.

## The choices a seed makes

Seeds 1 to 50 (`random.Random(13000 + seed)`), five at a time, each on its own app and repository. Live part: seed 1001. A seed draws the controller of each deploy, and for C and D when the deploy is sent once its condition holds: `now` (1 in 3; 0 to 0.5 s after it) or `retry` (2 in 3; 0 to 2.5 s after the next new pod of the generation being superseded has failed its first attempt, so that its retry races the deploy).

## Expected

| # | Expected | Sentence |
|---|---|---|
| 1 | 50 seeds run a, b, c, d to the end; C committed with 2 to 5 pods ready at B, D with 1 to 5 ready at C (event order) | the sequence |
| 2 | every allocation that started had failed exactly 2 attempts before; every failure moved the tag to a new digest | "first start attempts fail twice and the tag moves between attempts" |
| 3 | every created container: generation current (both readings), `Config.Image` and `Image` of that generation's pinned digest | "every container created has the current generation and its pinned digest" |
| 4 | at the end 6 running containers of generation 4 per app and no other | the sequence |
| 5 | live: every container listed by `docker inspect` has the digest of its `nca.generation` | the live sentence |
| 6 | every create, start and pull is asked for while listed; every pull by a pinned digest; no `pod.scheduled` of a superseded generation after the superseding commit | the SPEC sentences |

The judge is `analyze.py`. A `503` with no leader, or a broken connection, is retried for up to 30 s and counted; an unknown outcome is not resent. The counted run starts when the 1 minute load is below 12, or after 30 minutes of waiting.

Not run: a rollback during a rollout (the SPEC names it, the pass criteria's sequence has none). The record names no negative control, and none is made.
