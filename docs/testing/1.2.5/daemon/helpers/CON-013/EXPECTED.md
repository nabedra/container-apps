# CON-013: what is expected, fixed before the first run

Commit under test: `release/1.2.5` at `982a4fc9`, through `.github/workflows/record.yml` on a
GitHub-hosted runner. `run.sh` runs it, `analyze.py` judges. Method from
`docs/testing/1.2.2-backlog/helpers/CON-013/` on `backlog/1.2.2`.

## The row (`docs/testing/daemon/rubrics/concurrency.csv`)

> Specification: During rolling updates, every container a machine creates belongs to the
> generation its view lists as current for that instance, and runs the image digest pinned when
> that generation committed. This holds when a start retry of the old generation races the start of
> the new one, when the image tag is pushed to a new digest mid-rollout, and when a second update or
> a rollback commits while a rollout is in progress: before each start attempt the machine reads its
> view again, images are pulled by digest, and no placement of a superseded generation commits after
> the superseding one.
>
> Pass criteria: Simulated cluster: 3 voters, 3 members, 50 seeds; 6 replicas updated to B, to C
> once 2 reach B, to D once 1 reaches C; first start attempts fail twice and the tag moves between
> attempts. Expected: every container created has the current generation and its pinned digest.
> Live cluster: 3 machines, local registry, same sequence: `docker inspect` digests match each
> `nca.generation`. Evidence: commit, seeds, run log.

## Readings

1. **Simulated cluster.** The 1.2.2-backlog run read it as a live cluster, because "the
   repository's old in-process harness does not run on 1.2" (its `INPROCESS.md`). On this commit
   that harness runs, and the task of this round says an in-process cluster named by a row is what
   the runner runs. Checked: six real `Node`s in one process (`daemon/tests/support`: real Raft,
   SWIM, SQLite, API, scheduler, reconcilers), with Docker, host network and Caddy faked.
   `con013.rs` is copied into `daemon/tests` of a scratch copy; it is not a repository test.
2. **"Current generation".** The specification says "the generation its view lists as current for
   that instance". The stricter wording a reader could take from "no placement of a superseded
   generation commits after the superseding one" is that nothing is asked of Docker for a
   generation once a newer one is committed. Judged: the view (the allocation is listed active and
   no higher generation of the instance is). The committed reading is measured and printed
   (`committed reading: ...`), not judged, as settled for this record in 1.2.2-backlog.
3. **"Once 2 reach B", "once 1 reaches C".** The next deploy is sent when that many pods are first
   seen ready at the generation before it. The rollout of 1.2.5 surges all new pods at once, so
   more may be ready by the time it commits. Judged: at least that many had become ready before the
   commit, and the rollout before it was unfinished when the deploy was sent.
4. **"First start attempts fail twice".** For every allocation: attempt 1 fails at the first change
   it asks of Docker (the pull, if the machine lacks the image, else the create), attempt 2 at the
   start. **"The tag moves between attempts"**: before each of those failures is answered, the tag
   points at a manifest that no generation pinned. A failed attempt takes a seeded 0 to 1.5 s
   (simulated) or 0 to 2 s (live) to answer, so that a newer commit can overtake it.
5. **"3 voters, 3 members"**: three controllers and three workers, six machines. **"Live cluster: 3
   machines"**: three controllers, as the 1.2.5 fixture forms them.
6. **"`docker inspect` digests match each `nca.generation`"**: `Config.Image` carries `@` the
   digest pinned for the generation on the container's label, and `.Image` is the image of that
   digest.

## Seeds and counts

| Part | Seeds | Rng seed | At a time | Sampling |
| --- | --- | --- | --- | --- |
| Simulated, the record's sequence | 1 to 50 | 13000 + seed | 5 | views every change, listing every 100 ms |
| Simulated, rollback | 101 to 110 | 13000 + seed | 5 | the same |
| Live, the record's sequence | 1001 | 13000 + seed | 1 | listing every 1 s |
| Live, directed rounds | 3 rounds | none | 1 | requests at the Docker socket |
| Control, simulated | 1 to 10 | 13000 + seed | 5 | as above |
| Control, live | 1001 and the directed rounds | 13000 + seed | 1 | as above |

One run of each. A part is run again, once, only for a fault of this harness, and the report says so.
`run.sh shake` and `shake-live` (seeds 9001, 9101, 9002) are for faults of the harness only; nothing of it counts, and
nothing below changes after it.

## Judged lines (`analyze.py`), all expected `ok` on the product

Both parts:

- `sequence: every seed ran to the end`; `the deploys are generations 1, 2, 3, ... in order`;
  `c was committed once 2 replicas had reached the generation before it ...`;
  `d was committed once 1 replicas ...` (rollback seeds: `r was committed once 2 replicas ...`).
- `pin: the digest the deploy pinned is the digest the tag held then`.
- `every container created:` its generation was deployed; its image reference carries the pinned
  digest of its `nca.generation`; `docker inspect`'s image is that digest's; and Docker's create
  events are exactly the creates that were inspected.
- `current (view):` every create was asked for while the view listed the allocation active, and no
  newer generation of the instance.
- `view re-read before a start attempt:` every start was asked for while its allocation was listed
  active. `view re-read before a pull:` an active allocation of that digest was listed.
- `pulled by digest:` every pull of a run's repository names a pinned digest, never a tag.
- `first start attempts fail twice:` every allocation that started had failed exactly 2 attempts.
- `the tag moves between attempts:` every failure moved it to a digest never pinned or used, after
  attempt 1 and after attempt 2 of each started allocation.
- `no placement of a superseded generation committed after the superseding one`.
- `end: 6 running containers of the last generation on its pinned digest, and no other`.
- `docker inspect listings: every digest matches the nca.generation`.
- `harness:` the proxy had no fault, the views were read without error.

Simulated only: `the race the record names happened` (at least one allocation with a failed
attempt behind it that a newer commit overtook). Without it the run has not tried the record's
case. Live it is printed, not judged: one seed need not hit it.

## Beyond the pass criteria, reported apart

- **Rollback** (simulated seeds 101 to 110): A, then B, then a rollback to A's revision once 2 are
  ready at B. The specification names a rollback; the pass criteria do not.
- **Directed rounds** (live). One replica: deploy A, deploy B, hold the first start of B's
  container, deploy C, and answer that start with a failure only when the machine's view no longer
  lists the allocation. By "before each start attempt the machine reads its view again", expected:
  nothing is created or started for that allocation afterwards
  (`directed round N: after its start failed, no container of the dropped allocation is created or
  started`). Read in the code before any run: `start_pod` in `daemon/src/docker/pod_runtime.rs`
  answers a failed first start of an `nca-runc` container by creating and starting another in the
  same call, without reading the view; whether that happens on a cluster is what these rounds show.
  The daemons are restarted first, because a daemon stops using its own pod network after three such
  fallbacks.

## Control

`control.patch`, two defects: the machine acts on the view it held up to 4 s ago instead of
reading it again, and it starts an image by its tag, accepting whatever digest the pull returns
(both in `daemon/src/machine/reconciler.rs`; so that the machine has a tag to start by, the pinned
reference keeps the tag, `daemon/src/scheduler/digest.rs`). Built and run only on the runner.
The first form of the patch, in the shake-out run, left the tag defect without effect: the pinned
reference the view carries has no tag, so the machine still pulled by digest and every line stayed
`ok`. The patch was changed; the lines it must fail were not. The check is shown able to
fail when, on the patched build, in each part:

- `every container created: docker inspect's image is the image of that pinned digest` FAILS,
- `pulled by digest` FAILS, and
- `view re-read before a start attempt` or `current (view)` FAILS.

A line of these that stays `ok` on the control is reported as not shown able to fail.

## Not covered

The simulated part fakes Docker, the host network and the proxy; its `.Image` is the digest the
fake registry held. The live part is one seed on three machines in containers on one host, with a
proxy on each Docker socket. Neither restarts a daemon or moves the leader during a rollout.
