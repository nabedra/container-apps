# SEC-029: expectations, written before the first run

Record: SEC-029, "Token revocation applies within 5 s" (`python3 ~/nca123/bin/show.py SEC-029`). Product: daemon `nca-dffcb3e0` (sha256 starts `1634b1f4`), by path, and the SDK of the clone. The record is binding.

## The record, as it is

SPEC: Once `tokens.revoke(token_id)` (`nca token revoke ID`) returns success, requests with that token are refused `unauthenticated` at once on the endpoint that answered and within 5 s on every machine, voter or member, while a quorum exists and each machine reaches a voter. No write made with the token that reaches any machine more than 5 s after the revoke returned is answered success or commits, and none made through the answering endpoint after the revoke returned does. A stream opened with the token (`nca app logs --follow`, `nca events watch`, `cluster.watch()`) is closed within the same 5 s. A revoked token never becomes valid again.

PASS: Simulated cluster of 3 voters and 2 members, 20 seeds: an admin token sends 50 writes per second (`apps.deploy` alternating `scale=1` and `scale=2`) to each machine and holds one event stream per machine; revoke at T. On the answering endpoint, 0 successes after the revoke response; on every machine, the last success before T+5 s; the committed history shows no revision by that token proposed after T+5 s; every stream closed by T+5 s. Live cluster of 3: once per machine, maximum delay recorded and at most 5 s. Negative control: caching token lookups for 60 s must fail. Evidence: commit hash, seeds, per-machine timestamps, the command, Actions run URL.

## Machines: what "every machine, voter or member" is on 1.2

Read in the source before the run. An admin request and a stream are served by a controller only (`daemon/src/api/v2/mod.rs` `authenticate`): a voter or a standby (learner) checks the token against its own applied state; a controller outside the serving group (`group_state()` is `None`) relays the whole request, streams included, to a voter (`daemon/src/api/relay.rs`). A worker answers every admin call `403 forbidden` without reading a key, so it has no "last success" and no stream, and nothing about a revocation can be seen on it.

- **voter**: m1, m2, m3.
- **member**: a controller outside the serving group, m6 and m7 (the reading of SEC-028 and SEC-009). The leader keeps 2 standbys first (`MAX_LEARNERS`), so m6 and m7 exist only with m4 and m5 as standbys.
- **standbys** m4, m5: machines of the cluster too, so they are driven and judged the same way and counted apart.
- **workers**: none in the fleet. Not observed: the record's `unauthenticated` on a worker (a worker answers `403` to any key, revoked or not).

So the simulated cluster of 5 is a live cluster of 7 controllers: the 5 machines of the record are m1, m2, m3, m6, m7, and m4, m5 are beside them. All 7 get the full load, so the cluster carries 350 writes a second, not 250; the rate to each machine is the record's.

## Names on 1.2

| The record says | Read as |
|---|---|
| `tokens.revoke(token_id)`, `nca token revoke ID` | the same: SDK `cluster.tokens.revoke` (20 seeds), CLI `nca token revoke` on a machine (live part) |
| `apps.deploy` alternating `scale=1` and `scale=2` | `POST /v3/deploy` of one `app` resource (README table: `cluster.deploy`), raw HTTPS with an `Idempotency-Key`, so that every answer is seen as sent (the SDK would retry) |
| `nca events watch` | `nca events --follow` (`GET /v3/events?follow=true`) |
| `nca app logs --follow` | the same (`GET /v3/apps/{id}/logs?follow=true`) |
| "simulated cluster" | the live fleet (`INPROCESS.md`) |
| "committed history" | `GET /v3/apps/{id}/history`: each machine writes its own app, so every revision of that app is by that token; `created_at` is the time the leader stamped the proposal. The history keeps the newest 100, which are the ones near T |

Not covered by any table, decided here:

1. The lane apps carry `requires={"sec029": "nowhere"}`: no machine has that label, so no container is started while the scale flips 50 times a second on 7 machines. Every change of scale is still a committed revision. The record names the write, not the pod.
2. Every machine writes an app of its own (`sec029-w-<machine>`), 16 requests at a time, request i sent at `start + i x 20 ms` (or as soon as a sender is free), scale `1 + i mod 2`.
3. T is the instant the revoke call returns to the client (SDK: the return of `tokens.revoke`; CLI: the exit of `docker exec ... nca token revoke`). The client, the 7 machines and the leader's stamp all read the clock of the one WSL kernel, so no offset is estimated. "After the revoke returned" is a request sent at or after T.
4. A "success" is a 2xx answer. Its time for "the last success before T+5 s" is when the answer arrived (stricter than when it was sent); both are given.
5. A stream is "closed" at end of file, at a reset, at an `{"error"}` line, or (SDK) when the watch raises, or (CLI) when the process exits. A blank keep-alive line is not an event.
6. The answering endpoint of seed s is `order[s mod 7]`, `order` being the machines shuffled with seed 2900. Seed s also draws the revoke instant: 4.0 s plus up to 1.0 s after the writes start. Writes go on until T+8 s. At T+6 s the admin deploys a marker app, so that a stream still open has an event to deliver.
7. Each seed holds per machine: an events follow (raw HTTPS, the record's event stream), an SDK `cluster.watch()` and an app log follow of a running pod that prints every 0.2 s. Streams are read until T+10 s.
8. Live part: a new cluster of 3 controllers. Once per machine: a new admin key, on each of the 3 machines `nca app logs --follow`, `nca events --follow` (CLI, context of that key and that machine) and `cluster.watch()`, the same 50 writes a second to each, then `nca token revoke` on that machine. The maximum delay over the 3 rounds and 3 machines is recorded. Streams are read until T+60 s, to say whether they close at all.

## Expectations (each printed `ok` or `FAIL`)

- **E0** (precondition) In every seed, on every machine, before T: at least 100 writes succeeded and every stream was open and had delivered data.
- **E1** On the answering endpoint, 0 writes sent at or after T are answered 2xx, and every one of them is `401 unauthenticated`.
- **E2** On every machine, the last 2xx answer arrives before T+5 s.
- **E3** On every machine, every write sent more than 5 s after T is answered `401 unauthenticated`.
- **E4** For every machine's app, the newest revision in the history has `created_at` at most T+5 s.
- **E5** Every stream is closed by T+5 s (one line per kind of stream).
- **E6** A revoked token never becomes valid again: after the 20 seeds the daemon of each of the 7 machines is restarted, one at a time; then each of the 20 revoked keys is sent a read and a write on each machine (all `401`), the admin's `:confirm` of each id answers no 2xx, and the creation request replayed with its `Idempotency-Key` gives no key that works.
- **E7** Live cluster of 3: in each of the 3 rounds the delay (the last 2xx answer after T, 0 if none) is at most 5 s on every machine, and the answering endpoint has no success for a write sent after T.
- **Rate**: not a pass condition. The writes sent per second to each machine are reported; 50 is the record's.

## Negative control

`cache-token-lookups-60s.patch`: the voter's bearer check keeps a token's principal for 60 s. Built from `dffcb3e0` (`~/nca123/bin/mutant`). One seed (seed 0) on a new fleet of 7. It must fail E1, E2 and E3.

## Retries

The writes of the lanes are never sent again: each answer is counted as it came. Admin calls of the harness (fixtures, history, topology) that answer `503` while the cluster elects are sent again for up to 30 s, and the retries are counted.

## Changes after the shake-out, before the counted run

The shake-out (one seed and the live part, uncounted, on this cluster) showed four things about the harness. They are changed here; no sentence of the record and no bound changes.

1. With all 7 machines at 50 writes a second and 16 senders each, the cluster did not reach the offered 350 a second: a write took about 650 ms and a lane sent about 25 a second. The record loads its 5 machines. From here m1, m2, m3, m6, m7 are offered 50 a second each and the standbys m4, m5 5 a second each (probes, judged by the same sentences), and every lane has 64 senders, so that an answer up to 1.2 s does not lower the offered rate. The rate reached is reported per machine.
2. After a refusal the daemon can close the keep-alive connection without `Connection: close`; the next write on it failed in the client (`BrokenPipeError`) and was never sent. A lane now opens a new connection after any answer that is not 2xx. No write is sent twice.
3. Ending the CLI streams of a machine killed both of its `nca` processes before the second was marked as ended by the harness, so it read as closed at T+60 s. All streams are now marked first.
4. E0 asked for 100 successful writes before T on every machine, which a probe lane cannot give. It is a precondition only (the token worked on that machine before the revoke): at least 10. E3 asks that at least 2 seconds' worth of writes of the lane were sent after T+5 s.
## Round of 2026-12-23: changes, written before the first run of the round

The product is `backlog/1.2.2` at `b1995a73`, which ends an open stream when its key is revoked or expires (PR #672). The record is run again in full. No sentence, bound, count or seed changes; the sentences above stay. The changes to the check, each with its reason:

1. It runs on GitHub runners through `record.yml`, on the release binary the workflow builds from the branch: another session times its own checks on the laptop. `run.sh` takes the parts as modes (`seeds A-B`, `live`, `control`, `shake`), so that seed ranges, the live part and the control run at the same time. The disk check and the lock of the laptop stay for the laptop. On a runner the wait for a load below 8 ends after 240 s.
2. **Size.** 7 controllers as before (3 voters, 2 standbys, 2 members that relay) if the shake-out shows that a runner carries them: the cluster enrols with that topology, writes succeed on every machine before T, 50 writes a second are offered to every machine, and no part of the harness fails from overload. Otherwise the record's own size, 5 controllers: 3 voters and 2 that do not vote (the standbys), with no relaying member.
3. **Every machine** of the cluster is offered 50 writes a second (the standbys were offered 5). The lanes now offer open loop: a request is handed out when it is due, and a new sender is started when none is idle (before, 64 senders, so a slow cluster was offered less). Offered and answered are both reported (check `O`).
4. **Reads with the revoked token**, which the earlier run did not probe: 10 a second to each machine (`GET /v3/apps`) for as long as the writes go on, and one read per machine on a connection opened before the revoke and sent the instant the revoke has returned. `R1` to `R3` judge them as `E1` to `E3` judge the writes. `E0` asks for 10 successful reads before T as well.
5. **Streams of another, valid token.** Every machine holds the same three kinds of stream with a second admin key. `E8`: none of them is closed at the end of the observation, each delivers after T+5 s, a log stream to the end (last line at most 5 s before it) and an event stream the change made late in the observation.
6. **Closed** for a raw HTTPS stream is the end of the response as the client reads it; before, it was the error line. The time of the error line is recorded beside it.
7. The seeds are observed until T+12 s (was T+10) and a second marker deploy is made at T+9 s (live: T+57 s), so that a stream that stays open has something late to deliver.
8. The control is built on the runner from `cache-token-lookups-60s.patch`. It now has to fail the stream check too, because the new re-check of a stream uses the lookup that the patch caches.

After the first shake-out (run 51340680759, uncounted), before the next run: with 7 controllers and 350 writes a second offered, the runner's 4 CPUs did not carry the cluster and the load (load average 96; the seed did not end within the 120 s a lane lived, and the harness stopped on a broken pipe). By rule 2 the seeds run on the record's own size, 5 controllers. The live part on 3 controllers went through every step. Harness change: a lane now lives for up to 300 s, so that a slow revoke is recorded instead of stopping the harness.

The one-seed run on 5 controllers (run 51343241836, uncounted) went through every step of the seeds and of the restart. So the counted run is: seeds 0-9 and the live part in one dispatch, seeds 10-19 in another, the control in a third, all from one commit.

**Supplement, declared before the counted run.** On 5 controllers no machine relays, so a stream served through a relaying member is not seen. After seeds 10-19, the same job starts 7 controllers and runs seeds 0-2 with 5 writes a second to each machine (`run.sh relay`; the answering endpoints are m6, a relaying member, then m5 and m2). The same expectations are printed. It replaces no part of the record: its rate is not the record's, and it is reported apart.

## Attempt 1 and what changed for attempt 2, written before the run of attempt 2

Attempt 1 (runs 51344655622, 51344691965, 51344725937, commit `38b66602`) did not get through the 20 seeds. One diagnosis, from the saved request rows: on three runners the cluster of 5 did not carry 250 writes a second (the latency of a successful write grew by about 0.8 s for every second of load, from 0.4 s in the first second, until answers were `504 unknown_outcome`), and **the check made it worse**: it warmed the probe connections with reads made one after another under that load, just before the revoke, so the revoke was called 49 to 101 s after the writes started instead of 4 to 5 s. The revoke calls then took 27 to 56 s, a seed ended with the revoke call raising `proposal timed out`, and the check stopped on it. In the control the 60 s of the cache had expired before the revoke. Changes, none of them to a sentence, a bound, a rate, a seed or a count:

1. The probe connections are opened and warmed before the writes start. A probe whose idle connection is gone is sent once more on a new one and marked `reconnected`.
2. `E0` counts a stream as closed too early only when it closed before the revoke was **called** (before: before the call returned). A stream that closes between the revoke taking effect and the CLI returning is closed in time (the live part of attempt 1 failed `E0` on one stream closed 0.5 ms before T).
3. Before each seed the check waits until a write of the admin is answered within 1 s (at most 180 s), so that one seed's backlog is not the next one's load.
4. A seed that fails half way is reported (`every seed ran to its end`) and the next one runs.
5. The daemons' journals are saved after the seeds.

Attempt 2 is one dispatch: seeds 0-19 on 5 controllers with the restart of the daemons, then the control. The live part is not run again: in attempt 1 it ran once per machine to its end and nothing in it changes but item 2. The laptop could not take the run (load average 25 to 38 from other work, 32 GB free where a build needs 40).
