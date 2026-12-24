# CON-018: readings and expectations, written before the counted run

## The record

> CON-018 [invariant] One secret version per pod generation.
> SPEC: A secret rotated while a rollout is in progress, or between the commit of an `apps.deploy` and the start of its first new pod, never gives pods of one app generation different values. Each generation fixes the version of every secret it references when it commits, as it fixes its image digest, and every pod of that generation, restarts and start retries included, gets that version, whichever version is newest at the moment its container starts.
> PASS: Simulated cluster: 3 voters, 3 members, 50 seeds, a `secrets.rotate()` injected right after the deploy commits, after the first new pod starts, and during a start retry. Expected: within each generation every pod's environment carries the same secret version. Live cluster: 3 machines, a rotation during a rollout: hashes of the variable inside each container agree per `nca.generation` label. Evidence: commit, seeds, hashes only and never values, run log.

## Readings

1. "A rotation": `cluster.secrets.set(name, <new random value>)`. 1.2 has no `secrets.rotate` (release notes of 1.2.2; the rows for COR-215 and SEC-022 in "Readings settled later" of the backlog README). Such a set makes the next version and, in the same commit, a new generation of every app that references the secret.
2. "Simulated cluster: 3 voters, 3 members": the repository's in-process harness does not run on 1.2, so this part runs on a live cluster of 6 Docker machines, 3 controllers (the voters) and 3 workers (the members). Controllers run pods too.
3. "50 seeds, a rotation injected right after the deploy commits, after the first new pod starts, and during a start retry": every seed makes all three, one in each of three rollouts, in an order it draws. So each moment is taken 50 times.
4. "Right after the deploy commits": the set is sent as soon as the deploy call has answered, with no read in between.
5. "After the first new pod starts": 0 to 0.3 s after Docker has answered `204` to the first start of a container of the deploy's generation.
6. "During a start retry": `proxy.py` (CON-013's) fails the first two start attempts of every allocation of the round's image (pull by digest or create, then start). The set is sent 0 to 0.8 s after the first failure of an allocation of the deploy's generation (the retry is due after 1 s), or 0 to 1.8 s after a failed start, its second failure (due after 2 s); the seed draws which.
7. "The same secret version": the version of a value is told by the SHA-256 of the value, which only the driver can pair with a version. The version a generation must carry is the one current when it committed (the SPEC's words), not only the same within the generation.
8. "Every pod's environment": the variable in `docker inspect` (`Config.Env`) of every container Docker was asked to create, including those that never started, and the variable read inside every running container: after every start, after each rotation (old containers included) and at the end of each round, hashed in the container.
9. "Restarts and start retries included" (SPEC): after each rotation one running container of an older generation is killed (`docker kill`) or removed (`docker rm -f`), as the seed draws.
10. "Live cluster: 3 machines": a fresh cluster of 3 controllers, one app, a rollout with failing starts (so that it lasts), one set after the first new container has started. No kill. "Per `nca.generation` label": the label of the container read.

## Choices a seed makes

Seeds 1 to 50 (`random.Random(18000 + seed)`), five at a time, each on its own app, secret and repository; 3 replicas (the record names no number; a shake-out with 6 took 420 s for one seed, which would put the 50 seeds far over an hour). Live part: seed 1001. A seed draws the order of the three moments, the controller of each deploy and set, the delays of reading 5 and 6, kill or remove, and whether the rollout of the `commit` round fails its starts (the other two rounds always do, the first deploy never). App generations: 1 (first deploy), then per round one for the deploy and one for the set, 7 in all.

## Expected

| # | Expected | Sentence |
|---|---|---|
| 1 | 50 seeds run all three rounds to the end; every set makes the next version, every deploy and set the next generation; every round's moment is reached | the sequence |
| 2 | every create request and every created container carries the hash of the version its generation committed with | "every pod's environment carries the same secret version"; "gets that version" |
| 3 | every read inside a running container gives that hash | the same, and "hashes of the variable inside each container" |
| 4 | each (app, generation) with a container has exactly one hash over 2 and 3 | "within each generation every pod's environment carries the same secret version" |
| 5 | live: per `nca.generation` label the reads give one hash, and the set was made during the rollout | the live sentence |
| 6 | Docker's create and start events name no container the proxy did not see | "every pod" |
| 7 | no secret value in any output file; the proxy has no error | "hashes only and never values" |

Measured and reported, not judged: how many containers and starts of an older generation came after a newer version had committed (those are the ones where "whichever version is newest at the moment its container starts" is put to the test), the restarts after each kill or remove, and how each moment fell against the pods.

The judge is `analyze.py`. A `503` with no leader, or a broken connection, is retried for up to 30 s and counted; an unknown outcome is not resent. Each part starts when the 1 minute load is below 12, or after 30 minutes of waiting. No bound in time is judged.

The record names no negative control, and none is made. Not run: a secret mounted as a file, a job, a second secret on one app.
