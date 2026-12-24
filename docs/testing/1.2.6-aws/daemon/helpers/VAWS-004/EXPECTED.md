# VAWS-004: what is observed, and what counts

Run: `scripts/aws/check run VAWS-004` (`aws.sh`). One test machine, no EC2 worker. About 50 minutes of check.
Exit 0 only if every sentence held on the product and the control failed (2). The result is `result.txt`, one line per
observation: `PASS`, `FAIL` or `NOT OBSERVED`, the number, the measured value.

## Setup

- Clusters of three controllers as systemd containers (the update fixture of 1.2.4), one cluster per flow, one after
  another. `nca` on them has no AWS to ask: the test machine drops their requests to the metadata service.
- Two registries of the test: one for the pods' image, one for the helper's images only. "The registry is stopped"
  means the second, so that nothing else stops with it.
- Test releases signed on the test machine: `old` (release 1.2.5, commit 5deee38c), `r1` (the product, 1.2.6, built with
  `NCA_AWS_IMAGE` = digest A), `r2` (the product calling itself 1.2.7, digest B), `control` (`r2` whose leader never
  proposes). `NCA_AWS_IMAGE` is set at compile time through `daemon/.cargo/config.toml` (`patches/digest-*.patch`).
- The helper's images (`image/`) are the pinned Python image plus a script and a marker (`A`, `B`, `own`), with a digest
  that is the same wherever they are made. The script answers the event with `POST /v3/shortages/{id}:failed` (a volume
  request with `:failed`) and prints its marker and the API's status.
- "Which digest answered" is read twice: the cluster's record (the run's `image`, the `capacity.failed` message) and
  the helper's own (the marker and HTTP 200 in the run's log). They must agree.
- A shortage is a new app whose `requires` label no machine has, so each has its own `shortage_id`.
- Product intervals are left as they are: `capacity_grace` 30 s, `capacity_repeat` 10 min, the pull again after 30 s, the
  leader's look every 5 s. A shortage app is removed once it is judged.

## Sentences

| n | Sentence of the row | How it is observed | True when |
|---|---|---|---|
| 1 | After a deploy of `aws.Machines(...)` on the first release, `capacity.needed` is answered by the first digest | Flow `main`, after the update to `r1`: `MachineScale`, `aws.Machines("m7i.large")`, one shortage | The job's `resolved_image` is A and the only answer is A, within 300 s |
| 2 | Within 5 minutes of the last machine's update the job shows the second digest, nobody having deployed, and the next request is answered by it | `main`: `r1` updates itself to `r2` (`updates.start()`, no deploy of the job) | `resolved_image` is B at most 300 s after every machine is on 1.2.7 and the update is idle; the job's `version` is the one before; a shortage opened then is answered by B |
| 3 | A shortage opened every 20 s during the whole update is answered, each one, and by exactly one of the two digests | `main`: one new shortage every 20 s from 45 s before `start()` until 70 s after the change | Every one has an HTTP 200 answer, all its answers have one marker, the runs' `image` is that marker's digest, no `capacity.failed` names the other |
| 4 | With the registry stopped during the update the old digest goes on answering, and the new one takes over within 5 minutes of the registry's return | Flow `registry`: the helper's registry stopped, update `r1` to `r2`, shortages every 20 s until 120 s after it; then the registry is started | All those are answered by A, `resolved_image` stays A and no controller has B; after the return the job shows B within 300 s and the next shortage is answered by B |
| 5 | The leader is killed between the pull and the change: the change still happens once | Flow `kill`: update with the helper's registry stopped, so that the update is settled; start it; `docker kill` the leader's machine the moment the third controller has B; start the machine again after the change | The killed leader's journal has no "the built-in image of this version is in use" (else the kill came too late: the trial does not count, at most three); B within 300 s; that line exactly once in all journals; `resolved_image` went A, B and nothing else, also 90 s after the old leader is back; next shortage answered by B |
| 6 | A job with its own `image=` keeps it | `main`: `aws.Volumes(image=<own tag>, id="own-volumes")` beside the built-in one; a persistent volume asked for before and after the update to `r2` | Its `image` and `version` are unchanged and the run after the update has the marker `own` and the own digest |
| 7 | During the update from 1.2.5 no controller of 1.2.5 receives a command, field or column it can't read, and its apps answer throughout | `main`: a 1.2.5 cluster with a routed app, 20 requests/s through the ingress from 20 s before `start()` to 30 s after the last machine; the helper is deployed on 1.2.5 and again and again while both versions run (source at 2 MB/s) | (a) no request fails (more than 500 sent); (b) no line of a 1.2.5 daemon's journal says that something is unknown, missing or could not be read, no daemon restarted but for the update, every deploy of the helper while a 1.2.5 runs is refused; (c) at least one such deploy was tried while both versions ran (else `NOT OBSERVED`). `from125.json` lists all `ERROR` lines of the 1.2.5 daemons: whoever writes the evidence reads them |
| 8 | A build without an AWS image refuses `aws.Machines(...)` and says to pass `image=` | Flow `nobuild`: one controller on the product as GitHub builds it (`aws.sh` checks that it holds no image) | The deploy is refused with `this build of nca has no AWS image; pass image=`, and the same with `image=` is accepted |
| control | A build in which the leader never proposes the new digest fails (2) | Flow `control`: `r1` updates to `control` | All controllers have B, yet after 300 s the job shows A and the next shortage is answered by A |

## What this does not show

- No real AWS and no real helper image: VAWS-001 runs those. `aws_role` finds no metadata here.
- The controllers are containers on one machine; a killed controller is a killed container.
- (7) reads journals for the words of an unreadable message. A 1.2.5 daemon that silently ignored a field would not say
  so; the refusal of the helper while a 1.2.5 runs is the other half of that observation.
