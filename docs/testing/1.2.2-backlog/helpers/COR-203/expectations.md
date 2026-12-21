# COR-203 expectations (fixed before the counted run; edited after the two uncounted shake-outs as the note says)

Record text: `python3 ~/nca123/bin/show.py COR-203` (frozen). This file says how each sentence of the pass criteria is
read and judged on the 1.2.2 / 1.2.3 product with API v3, before the first run. Nothing here changes a number, count or
bound of the record.

## Readings

R1. Reading table of the README, what is used: `apps.deploy` is `cluster.deploy`; `cpu` is `reserved_cpu`; `refresh_images=True`
is the field of the deploy body (`cluster.deploy(app, refresh_images=True)`, `refresh_images` of the batch, v3.md "Optional
envelope fields"); "revision" of an app is an entry of `apps.history(app)` (its `id` is the cluster revision of the commit).
The reading table does not cover: "in-process cluster", "fake runtime", "simulated cluster", "fake registry" (INPROCESS decision:
run on the live cluster, the registry is the fixture's registry container, `registry:2.8.3`), "request log" (the registry
container's access log, `docker logs`), "the VM's container runtime CLI" (the `docker` CLI inside a machine container),
"cache" (the machine's inner Docker image store) and "generation with two digests" (below, R9).

R2. "Pod.image shows `repo@sha256:<digest>`" is judged on the exact string of `Pod.image` of `apps.pods`. "Runs exactly that digest" is
judged on the running container: `docker inspect` `.Image` (image ID) equals the config digest of the image manifest of that
digest in the registry, and `RepoDigests` of that image holds `repo@sha256:<digest>`. "Shows the reference `repo@sha256:<digest>`"
is judged on the exact string of the container's `Config.Image`.

R3. "By-tag manifest request": an access-log line of the registry container with method GET or HEAD and path
`/v2/<repository>/manifests/<reference>` where `<reference>` does not start with `sha256:`. Requests of the host's own `docker push`
and of the check come from the bridge gateway address and are left out; the requests of the machines are those from
`<subnet>.11` to `<subnet>.14`. A by-digest manifest request is counted apart and not judged.

R4. "Kill one pod": `docker kill` of one container of the app through the Docker of the machine that runs it. "Container IDs
unchanged": the set of full container IDs of the app (all states) on the four machines.

R5. "Exactly one new revision": `apps.history(app)` gains one entry (count + 1, the newest `id` rises) and gains no other entry
in the 10 s after the rollout is ready.

R6. The scale of the record's "3 pods" is 3. The images are busybox plus one layer with a marker, their command ends at once on
SIGTERM, `reserved_cpu` 0.05, `reserved_memory` 16Mi, no port. The cpu change of (3) is `reserved_cpu` 0.05 to 0.06.

R7. Part (7) "one container removed through the VM's container runtime CLI and the old image deleted from one VM's cache": the
container removal is `docker rm -f` of one container on a machine P. The image deletion is on a machine Q: Docker does not delete
an image that a container uses, so the containers of the app on Q are removed with `docker rm -f` first and then the image is
removed with `docker rmi -f`; the image is checked to be absent on Q before the daemon is given time to put it back. P and Q are
different machines when two machines run a pod. This is the least that deleting a cached image needs.

R8. Simulated cluster, 3 nodes, 50 seeds: run on the live cluster of 3 controllers (m1, m2, m4; leader named in the note) and a
worker, seeds 1 to 50, `random.Random(203000 + seed)`; the fake registry is the fixture registry, a tag is moved by a `PUT` of the
manifest of one of five prebuilt variants to the seed's tag name, which is the whole of what the record's fake registry does.
Each seed has its own app id `c203s<NN>` and its own tag (the app id) in one repository, runs in a thread, 17 seeds at a time (3 waves), `reserved_cpu` 0.02 for the seed apps so that the fixture's 7 CPUs hold them;
the seed's pseudo-random choices are the operations, the controller of each write and the timing of the moves.

R9. "A generation with two digests": for one app id and one generation number, the set of digests over (a) `Pod.image` of every pod
seen by `apps.pods` with that generation, and (b) the digest that corresponds to the image ID of every container (any state) whose
label `nca.generation` is that generation, seen at any time by the sampler of the check (every machine every 1 s), has two members.

## Expectations

Part M (record items 1 to 6, one app `c203-a`, image `<registry>/live/c203a:1`, scale 3; repository of the second app `c203b`, of
the digest-pinned app `c203d`).

- M0. First deploy `created`; 3 pods ready within 240 s, each `Pod.image` = `repo@sha256:A`, `apps.history` has 1 entry whose
`resolved_images` maps the image string to `repo@sha256:A`; 3 running containers, each on A and with `Config.Image` `repo@sha256:A`;
the registry log shows at least 1 by-tag manifest request for the repository from a machine during this deploy (the log method
sees what it must see).
- M1 (1). After the tag was moved to B (the registry's tag answers B): three identical `cluster.deploy` calls, each through another
controller in an order drawn by the seed: each receipt `action` `unchanged`; the three receipts have one `revision`; `apps.history`
count and newest `id` unchanged; after 10 s the set of container IDs of the app (all states) equals the set before and `apps.pods`
shows the same pod IDs at the same generation, all `repo@sha256:A`.
- M2 (2). `docker kill` of one running container: within 120 s `apps.status` shows 3 ready pods again, 3 containers running, every
pod `repo@sha256:A`, every running container on A with `Config.Image` `repo@sha256:A`; a container of the app started after the
kill (Docker event `start`); no new history entry.
- M3 (3). `reserved_cpu` 0.06: receipt `updated`; history +1 (R5); the new entry's `resolved_images` is `repo@sha256:A`; within 120
s 3 pods ready at one generation above the earlier one, all `repo@sha256:A`, 3 containers running all on A.
- M4 (4). Second app `c203-b` (tag not moved): `cluster.deploy(b, refresh_images=True)` receipt `unchanged`; its history count and
newest `id` unchanged; its container IDs unchanged after 10 s.
- M5 (5). `cluster.deploy(a, refresh_images=True)`: receipt `updated`; history +1 (R5); the new entry's `resolved_images` is
`repo@sha256:B`; within 120 s of the call 3 pods ready, one generation above the earlier one, all `repo@sha256:B`, 3 containers
running all on B, `Config.Image` `repo@sha256:B`.
- M6 (6). The image of `c203d` is pushed under a tag, its digest D read, then the by-tag count window opens: deploy `c203-d` with
`image = repo@sha256:D` (scale 2), wait ready: 0 by-tag manifest requests for the repository in the window (R3); pods
`repo@sha256:D`; containers on D. The by-digest manifest requests in the window are reported.

Part L (item 7, app `c203-l`, `<registry>/live/c203l:1`, 3 pods).

- L1. 3 pods ready on A; the tag then pushed to another image B (the registry's tag answers B).
- L2. Unchanged redeploy: receipt `unchanged`, history unchanged.
- L3. Scale to 6: 6 pods ready within 240 s.
- L4. One container removed on machine P (R7): within 120 s 6 pods ready and 6 containers running; the removed container ID is
gone; a container started after the removal; the new container on A.
- L5. The image deleted on Q (R7): the image is absent on Q before the recovery; within 120 s 6 pods ready, 6 containers running;
the image is on Q again; 0 by-tag manifest requests of repository `c203l` from Q's address in the window (the tag answers B, so a
by-tag pull would be seen as B); at least 1 request of repository `c203l` from Q in the window (blob or manifest), which shows that Q
fetched the image from the registry again (a by-digest pull of an image whose manifest the machine's Docker still holds asks for blobs
only, found in the shake-out, so the by-digest manifest count is reported and not judged).
- L6. At the end: all 6 pods ready, each `Pod.image` `repo@sha256:A`; each of the 6 running containers: image ID = config digest of
A, `RepoDigests` has `repo@sha256:A`, `Config.Image` = `repo@sha256:A`; the registry's tag still answers B.

Part S (50 seeds, R8, R9). Per seed (model: P = the digest pinned by the last deploy or successful refresh, T = the digest the tag
has now): 2 pods at start; 8 operations drawn by the seed from: identical redeploy, a change of an environment value, a change of
scale (2 to 4), kill of a container, refresh (one drawn at least once per seed); before a refresh the tag is moved with
probability 0.7, and before every other operation a move runs concurrently with the operation with probability 0.6, started at a
random delay of 0 to 0.4 s before or after it.
- S1. Per operation, after the app settles (desired pods ready, desired containers running, 3 s quiet): every pod is `repo@P`; every
running container is on P with `Config.Image` `repo@P`. An identical redeploy is `unchanged` and adds no history entry; a change
of environment or scale is `updated` with +1 history entry whose `resolved_images` is `repo@P`; a kill adds no history entry; a
refresh with T = P is `unchanged` with no entry and no new container; a refresh with T different from P is `updated` with +1 entry
whose `resolved_images` is `repo@T`, and P becomes T.
- S1b. Harness bounds of a seed (not sentences of the record): an operation must settle within 120 s (the record's bound of item (5) is used for every operation); a seed stops at its first
failing step (the model of the seed is not valid after it); every seed also samples `apps.pods` once a second.
- S2. Over all seeds and all samples: no (app, generation) with two digests (R9): the count is 0.
- S3. Overlap: the number of steps whose move overlapped the operation in time is reported with the times of both sides; the
number of seeds in flight at once is reported.

## Negative controls

C1 `mut-COR-203` (`resolve-every-deploy.patch`): the deploy ignores the stored pin of an app and resolves the tag again. Must fail M1
(rolls out), M3 and M4 or S1.
C2 `mut-COR-203-start` (`resolve-at-start.patch`): the machine creates the container from the tag instead of the pinned digest, so
the tag is resolved when a container starts. Must fail L4/L5/L6 or M2 and S2 or S1.
Each runs the whole `check.py` unchanged on a debug build.
