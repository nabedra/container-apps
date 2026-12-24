# COR-217 expectations (written before any run, not edited after it)

The record, frozen: "A run, scheduled or created by `crons.runs.trigger`, records the cron revision and the pinned image digest in force when it was created. Every attempt of that run, including retries after failures and a start delayed while the run waits for room, uses that revision's command, env, timeout and retry settings and that digest, even if the cron is redeployed, its tag moves or `refresh_images` re-resolves it in between. `CronRun.revision` reports it. The next run created after the redeploy uses the new revision."

Pass criteria: "In-process cluster with a local registry, fake runtime. Cron with `retries=2`, command C1, tag at digest A; trigger a run whose first attempt fails (controlled exit code). Between attempts redeploy the cron with command C2, move the tag to digest B and refresh. Expected: attempts 2 and 3 run C1 on digest A (read from the runtime's create log); `runs.get(run).revision` equals the revision at trigger. A run created after the redeploy runs C2 on digest B and reports the newer revision. Repeat for a scheduled run delayed by a full cluster until room appears after a redeploy. Negative control: a build that reads the current cron spec at each attempt fails. Evidence: commit hash, test names, seeds, the command and the run log kept under the record's evidence folder."

## Reading (written before the run)

From the table of the README: `Cron(...)` is a `Job`; a manual `Job` (no `schedule`) for "created by `crons.runs.trigger`", which is `cluster.jobs.run(id)`; a scheduled one is `Job(schedule=...)`; `CronRun` is `JobRun` and `crons.runs.get` is `cluster.jobs.runs.get`; `crons.deploy` is `cluster.deploy(job, refresh_images=...)`.

What no table covers, and what I read:

1. "In-process cluster with a local registry, fake runtime": the live cluster of `~/nca123/bin/live` with its fixture registry, as `INPROCESS.md` decides. "The runtime's create log" is the Docker `create` events of the inner Docker of each of the 4 machines, and `docker inspect` of every created container made at the moment of its create event (command, environment variables beginning `C217_`, the image id and the image reference the container was created from, the `nca.alloc` label that names run and attempt).
2. "The cron revision" of a run: a Job has no revision of its own on 1.2. The daemon stores `decl.revision`, the cluster revision of the commit that last changed the job's declaration, and `JobRun.revision` is that number. "The revision at trigger" is read as the cluster revision returned by the `cluster.deploy` receipt (`Deployment.revision`) that last committed the job before the trigger; I also read `cluster.status().revision` just before the trigger and expect it to be the same number (nothing else commits then).
3. "Controlled exit code": the command exits with 7 after a fixed sleep. A command of the redeployed spec exits with 9 or is cut by its timeout, so the two are told apart.
4. "Between attempts redeploy": the redeploy receipt returns after attempt 1 has been created and before attempt 2 is created (it is made while attempt 1 sleeps). The retry of a failed attempt follows within about a second, so the window between attempt 1 ending and attempt 2 starting cannot be hit from outside; what the sentence needs is that attempts 2 and 3 are created after the redeploy, and that is what is judged. Where the receipt returns after attempt 2's create event the case is not observed (harness fault), not a pass.
5. "Digest A" is read three ways: `JobRun.image` is `<repo>@sha256:<A>`; the container's `Config.Image` of the create log is that reference; the container's image id equals the config digest of A's manifest (read from the registry). "Moves the tag to B": a second image is pushed under the same tag, the registry's tag then answers digest B, and the redeploy has `refresh_images=True` so that the job's own pin moves to B.
6. "A full cluster": a filler app (scale = number of machines, one pod per machine) whose `reserved_cpu` is read from what the machines report (`machines.list()[i].resources.available.cpu`): `min(available) - 0.2` cores, so that every machine has less than 0.5 cores (the job's `reserved_cpu`) left. Judged from the machines' own report after the filler is ready: every machine's `available.cpu` is below 0.5. "Room appears" is the removal of the filler app.
7. "Scheduled": `Job(schedule="1m")` (the minimum interval; occurrences are at the full minute of UTC), `overlap` left at its default `skip`, with `retries=2`. A later occurrence that falls while the delayed run is pending or running is recorded as `skipped`; it creates no run to judge.
8. "Timeout and retry settings": C1 has `timeout="40s"`, `retries=2`; C2 has `timeout="4s"`, `retries=0`. C1's attempts sleep 15 s and exit 7 (longer than C2's timeout and shorter than C1's); C2 sleeps 30 s and would exit 9, so it is cut by its 4 s timeout.
9. "`crons.runs.trigger` runs" with the redeployed spec: the run created after the redeploy by `jobs.run` (manual case) and by the next occurrence of the schedule (scheduled case).
10. Nothing in this record is about `usage`, prices or costs, so nothing is left out for release 1.2.3.

## What is judged (every line is `expect(tag, ...)` in `check.py`; seed 217001 picks the controller of each call)

Setup
- S1: in each of the 3 repositories the digest `docker push` printed equals the registry's `Docker-Content-Digest` of the tag; A and B differ.

Part A (manual job `c217-man`, no full cluster)
- A1: the first deploy (C1, `C217_ENV=one`, `retries=2`, `timeout=40s`) returns revision R1; `status().revision` just before the trigger is R1; `jobs.run` returns a run with `revision == R1` and `image == <repo>@sha256:<A>`.
- A2: attempt 1's create row has the command C1, `C217_ENV=one`, image reference with digest A and image id equal to A's config digest.
- A3: after attempt 1 exists the registry tag is moved to B (registry tag digest is B and differs from A), `cluster.deploy(job C2, refresh_images=True)` returns action `updated` and revision R2 > R1 before attempt 2's create row exists; `jobs.get` then shows command C2, `retries=0`, `timeout=4s`.
- A4: the run has exactly 3 attempts (no 4th although the current spec says `retries=0`), each ended with `exit_code` 7, and the run ends `failed`.
- A5: the create rows of attempts 2 and 3 are later than the redeploy receipt, and each has command C1, `C217_ENV=one`, image reference with digest A and image id equal to A's config digest. No container of the run has command C2, `C217_ENV=two`, B's reference or B's image id.
- A6: each attempt lasts at least 12 s from start to finish (C1's own timeout of 40 s applies, not C2's 4 s).
- A7: in every poll of `jobs.runs.get(run)` through the 3 controllers, from the trigger to the end (more than 30 polls), `revision == R1` and `image == <repo>@sha256:<A>`; the same in the last read after the run ended and in the list of the job's runs.
- A8: the run created after the redeploy (`jobs.run`) has `revision == R2`, `R2 > R1`, `image == <repo>@sha256:<B>` (B's digest); its attempt 1 has command C2, `C217_ENV=two`, image reference with digest B and image id equal to B's config digest; it has exactly 1 attempt and it was cut by the timeout: the attempt's exit code is not 7 and not 0, its length is under 12 s; the run ends `failed`. The first run still reports R1 and A afterwards.

Part B (scheduled job `c217-sch`, `schedule="1m"`, retries 2, a full cluster)
- B1: after the filler is ready every machine reports `available.cpu` below 0.5 and the filler has one ready pod on each machine.
- B2: the first run of the job has trigger `schedule`, a `scheduled_at` at a full minute, `revision == R1s` (the receipt of the deploy of the job) and `image == <repo>@sha256:<A2>`; it stays `pending` with no attempt placed on a machine and no container created for it in at least 3 consecutive polls over at least 5 s while the cluster is full.
- B3: while it is pending the tag moves to B2 (registry tag digest B2) and `cluster.deploy(job C2, refresh_images=True)` returns `updated` and R2s > R1s; the pending run still reports `R1s` and the A2 reference in a poll after the redeploy; the filler is then removed (room appears) and no container of the run exists before that.
- B4: after the room appears the run has exactly 3 attempts, each created after the redeploy, each with command C1, `C217_ENV=one`, A2 reference and A2 image id, each ending with exit code 7, each at least 12 s; the run ends `failed`; no container of it has C2, B2 or `C217_ENV=two`.
- B5: in every poll of the run from its creation to its end (more than 30 polls) `revision == R1s` and `image == <repo>@sha256:<A2>`.
- B6: the next run created by the schedule after the run ended (trigger `schedule`, created after the redeploy) has `revision == R2s`, `image == <repo>@sha256:<B2>`, attempt 1 with command C2, `C217_ENV=two`, B2 reference and B2 image id, exactly 1 attempt, cut by the 4 s timeout (exit code not 7 and not 0), and the run ends `failed`.
- B7: the first run of part B still reports R1s and A2 at the end.

The job is paused (`jobs.pause`) after B6 and every app and job of the check is removed at the end.

## Control

`reads-current-spec.patch` builds the daemon at `73ec2a73` with one function (`refresh_pinned`) that replaces the job a run pinned with the job declared now, wherever an attempt of a cron run reads it: the apply of an attempt, the machine's view of the attempt, the pinned image, and the job pass (retries, timeout, resources, placement). The same `check.py` on that build must fail A4, A5, A6, B4 (attempt count, command, image) and the run's `revision`/`image` lines may still pass (the stored revision is not read again). Expected: the run ends after 1 attempt (current `retries=0`) or its attempts run C2 on B.
