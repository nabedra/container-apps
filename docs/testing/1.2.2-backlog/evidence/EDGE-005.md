# EDGE-005: leaving the only voter refused

Observations of the first attempt, binary `nca-2b0f1eaa` (sha256 `98e439d5fe407ab1ff86601393a2950e15592c3be87720990f9f1871f9dfa983`, release build of commit `2b0f1eaa`; `daemon/src` and `sdk/python` at the head of `backlog/1.2.2`, `a64b6a71`, are identical to that commit). Expectations were written before the counted run in `helpers/EDGE-005/EXPECTATIONS.txt`; this note follows the sentences of the record.

## What was tested

| Item | Value |
|---|---|
| Cluster | one Docker machine `m1` (systemd container, 2 CPUs, 3 GB, own inner Docker 26.1.5), `nca init`, nothing joined: 1 machine, 1 voter, leader `0000000000000001`. Host Docker 29.1.3, kernel 6.18.58.1-microsoft-standard-WSL2, Python 3.13 |
| Where the "simulated cluster of 1 machine, 20 seeds" ran | on this live cluster of one machine, as decided for records that name an in-process cluster: seeds 1 to 20, each on its own app id (`e5s01` to `e5s20`); seed 0 is the run of the record in its own order (leave, remove, remove --force) |
| What a seed draws (`random.Random(seed)`, written into `seeds.json`) | the order of the three commands, the number of pods of the app (1 to 3), a pause of 0 to 0.8 s before each command, whether the raw HTTP twin of a command goes before or after its command line, which of the two writes goes first |
| Commands | leave: `docker exec m1 nca machine leave` (local Unix socket). Remove: `nca machine remove ID` and `nca machine remove ID --force` run on the WSL host with a CLI context whose endpoint is `https://172.31.238.11:7400` (remote endpoint, TCP, admin key). Each also has a raw HTTP twin: `POST /v3/local/leave` over the socket, `DELETE /v3/machines/ID`, `DELETE /v3/machines/ID?force=true` |
| Per seed | deploy an app of busybox pods (`sleep`), wait until all pods are ready, snapshot, the 3 commands and the 3 twins, snapshot, two writes, then remove the app, the secret and the label |
| Snapshot | `GET /v3/machines/ID`; `GET /v3/cluster/status`; the pods of the app; the collections machines, cluster/resources, apps, jobs, secrets, tokens, volumes, certificates, webhooks (without `last_seen`, `cpu_usage`, `memory_usage`); every page of `GET /v3/events` (count, last id, count of `machine.left`); the count of audit lines `machine.left` and `machine.removed` in the journal; id, running, StartedAt and RestartCount of every pod container in the machine's Docker; and `nca cluster backup`, read as SQLite: row count and sha256 of the rows of each of the 89 tables |
| Docker events | `docker events` of the machine's Docker, kept for the whole run, counted per window |
| Load | the load average of the laptop was 31.6 to 51.0 at the start of the 21 seeds of the counted run (20.6 to 28.1 in the control, 31 to 41 in the diagnosis); about ten other clusters and builds shared the host. `uptime` of every run is in `env.txt` and `run.log` of its asset folder |

### Reading of the record (fixed before the run)

- "Simulated cluster of 1 machine, 20 seeds": run on the one-machine live cluster, see above. The record also names a "live cluster of 1 VM": that is the same cluster, seed 0 being the one run of the record in its own order.
- `nca machines get ID` is read as `nca machine get ID` (`docs/api/v3.md`, "Command line"). The reading tables do not list it.
- "the voter list in `nca cluster status`" is `voter_ids` of `GET /v3/cluster/status`.
- "no `machine.left` event": the cluster event log. Both a leave and a removal commit `machine.left` (`daemon/src/state/machines.rs`, `remove`). `machine.removed` is, in v3, an audit-log action of `DELETE /v3/machines/{id}` and not an event, so it was read in the journal. The reading tables do not cover this.
- "the running instance's container id": the container of a pod of the seed's app (label `nca.alloc`), with StartedAt and RestartCount.
- "a write right after": `nca secret set` and `nca machine label ID K=V` through the remote endpoint, read back.
- "a message saying the cluster would lose its last voter": the gate was that the message states that the machine is the only voter. The product's wording is not the record's (see below); this was decided after one uncounted probe that showed the messages, before the expectations were written.
- Nothing in the record is about `usage.query`, `usage.costs`, prices or price sheets, so nothing was left out for release 1.2.3.

## What was observed, sentence by sentence

All numbers are from `assets/EDGE-005/product/` (21 seeds, 253 checks, 251 passed, 2 failed).

1. **`nca machine leave` on the machine (local socket) is refused with `conflict`, the command exits non-zero.** True in 21 of 21 seeds. Exit code 1, stderr `error: conflict: machine 0000000000000001 is the cluster's only voter and no standby controller can take its seat: leaving would leave the cluster without a voter. Join another controller first (nca machine invite --role controller) (request req_...)`. The raw twin `POST /v3/local/leave` answered HTTP 409 with `error.code` `conflict` in 21 of 21. The command line took 0.089 to 0.433 s, the twin 0.124 to 0.754 s (at load above 30).
2. **`nca machine remove ID` through the remote endpoint is refused with `conflict`, non-zero exit.** True in 21 of 21: exit 1, stderr `error: conflict: cannot remove machine 0000000000000001: it is the only voter and no controller can take over (request req_...)`; the raw `DELETE /v3/machines/ID` answered 409 `conflict` in 21 of 21 (command line 0.018 to 0.114 s).
3. **`nca machine remove ID --force` is refused the same way.** True in 21 of 21, the same message as 2 (command line 0.013 to 0.082 s, twin 409 `conflict`).
4. **The message says the cluster would lose its last voter.** The messages say that machine `0000000000000001` is "the only voter" and that there is no controller to take over, and the leave message adds "leaving would leave the cluster without a voter". The words "lose its last voter" do not appear in any of the three. Every answer (126 answers: 21 seeds, 3 commands, 2 forms) contained "only voter".
5. **Nothing changes: the machine stays `Active` and the voter.** True in 21 of 21: `GET /v3/machines/ID` before and after equal except `last_seen`, state `active`, role `controller`, raft_role `leader`; `voter_ids` `["0000000000000001"]` and the whole of `GET /v3/cluster/status` equal.
6. **Its instances keep running.** True in 21 of 21 seeds: the 45 pod containers (1 to 3 per seed) have the same container id, StartedAt and RestartCount before and after, their pods the same ids, generation, state and `ready` (all ready). In the Docker event stream of the machine no container event (create, start, die, stop, kill, destroy, restart, oom, pause, unpause) fell in any of the 21 windows between the two snapshots (0.325 to 2.775 s each); the whole run saw 272 such events, all outside those windows (the deploys and removals of the apps).
7. **No `machine.left` event is committed.** True: the event log held 0 `machine.left` events after every seed and after seed 20 (290 events in the whole log), and the event count and last event id are equal before and after in 21 of 21 seeds (for example 7 and 7 for seed 0). The journal holds no `audit action="machine.left"` or `"machine.removed"` line (`audit-lines.txt`); the refusals write no audit line.
8. **The event count is equal before and after.** True in 21 of 21 seeds (count and id of the last event).
9. **The state is equal before and after (the stored state, which this note reads with `nca cluster backup`, 89 tables).** True in 19 of 21 seeds: every table equal by row count and hash. **False in 2 of 21 seeds (13 and 16):** the table `applied` (the Raft apply index) differed, the other 88 tables and every API view were equal (check E4 in the run). A diagnosis is in the next section. This sentence is not in the record's pass text, which names four quantities (`nca machine get ID`, voter list, container id, event count); those four were equal in 21 of 21 seeds, including seeds 13 and 16.
10. **The refusal holds through the local socket and the remote endpoint.** True, see 1 to 3.
11. **The cluster accepts writes right after.** True in 21 of 21 seeds: `nca secret set` and `nca machine label` both exited 0 and were read back (the secret listed, the label set). The first write started 0.754 to 5.932 s after the last refusal (median 1.509 s); the snapshot after the refusals ran in between at load above 30. One seed (9) started its first write 5.932 s after the last refusal; the expectations file said "within 5 s", which was missed there (a harness bound of mine, not a sentence of the record).
12. **The seeds are recorded.** True: `seeds.json` holds seed, order, number of pods, pauses, twin order, write order, load at start and end, the answers with their times. The 21 seeds used 6 different orders of the commands (3 times leave-remove-force, 6 leave-force-remove, 2 force-remove-leave, 4 force-leave-remove, 1 remove-leave-force, 5 remove-force-leave).
13. **Evidence: commit hash, seeds, command, run log.** The commit is above, the seeds are in `seeds.json`, the command is below and the local run log is `run.log.gz`. There is no Actions run (the check ran locally).

### The two seeds whose `applied` differed

`applied.log_idx` is the last applied Raft log index (`daemon/src/state/mod.rs`, `write_applied`). The counted run kept only a hash of the table, so the values were not known. A diagnosis was run once, on a fresh cluster (`assets/EDGE-005/diagnose/`, `helpers/EDGE-005/diagnose.py`), at load 31 to 41:

- Part A, seeds 13 and 16 run once more with the values of `applied.log_idx` kept: all checks passed; `applied` was 31 before and 31 after in seed 13, 44 and 44 in seed 16.
- Part B, 21 windows with no command at all (an app of 3 ready pods, two snapshots back to back, 0 to 0.8 s apart): `applied` moved in 1 of 21 windows (window 7: 57 to 58, the gap 0.263 s), no other table differed in any window.

So the apply index also moved once with no refusal in between. What committed that entry was not identified. The counted run's 2 failures stay failures of the gate "all 89 tables equal"; the diagnosis shows only that the same difference appears with no refusal.

## Negative control

Mutant `mut-EDGE-005` (`helpers/EDGE-005/no-last-voter-check.patch`, built with `~/nca123/bin/mutant` on `2b0f1eaa`, debug profile, sha256 `ced7a4e57f3aeee2a97c16a9f990688b081a2b30f93947a1cf8b069253041cc5`). Two lines: in `quorum_guard` (`daemon/src/api/v2/machines.rs:318`) the successor test becomes `true || ...`, and in `leave_keeps_quorum` (`daemon/src/api/v2/local.rs:274`) the condition becomes `false && ...`. The same `run.py` ran on a fresh one-machine cluster, seed 0 only (order leave, remove, remove --force), twice (`assets/EDGE-005/control-run1/`, `assets/EDGE-005/control/`). 10 of 13 checks failed in both; the 3 that passed were the start (E1), the Docker events window (E6, nothing was started or stopped in the window) and the deploy.

- Leave through the socket: accepted. The command line did not return in the 60 s the harness allowed (the CLI waits up to 15 minutes for a leave that goes on), no `conflict`; the raw twin answered HTTP 200 `{"state":"leaving"}`.
- `nca machine remove ID`: exit 0, "machine 0000000000000001 removed"; the raw twin `{"removed":true}`.
- `nca machine remove ID --force`: exit 0; the raw twin `{"removed":false}` (the machine was already gone).
- After them: `GET /v3/machines/ID` no longer answered the machine, the event log held 1 `machine.left` (events 7 before, 11 after), the journal 5 audit lines `machine.left` or `machine.removed`, and the state tables differed.
- The writes right after: `nca secret set` exited 0 (0.584 s after the last command in run 1, 1.397 s in run 2) and `nca machine label ID K=V` failed with `error: not_found: machine 0000000000000001 not found`.
- The second control run kept what the cluster answers afterwards: at about 1 s and again at 20 s later `GET /v3/cluster/status`, `/v3/machines` and `/v3/secrets` on `172.31.238.11:7400` were refused by the connection (`Connection refused`), `nca secret set` through the remote endpoint exited 1 with `error: unavailable: connecting to 172.31.238.11:7400: Connection refused`, and `nca status` on the machine's socket said `state left the cluster`, `machine 0000000000000001 (no longer a member)`. So the mutant removes the only voter without a successor and the cluster ends with no machine that answers; the first secret write, started within 1.4 s, was still accepted before that. Whether the record's "next write fails" is read as the label write (failed, `not_found`) or the writes after the daemon left (failed, `Connection refused`), both failed; the secret write that came first did not.

The product passes the same checks (E2, E3, E4, E5, E7 and the final check) that the control fails.

## Reruns

- The control ran twice. The first control run did not keep what the endpoint answers after the removal; the second adds that read-only block (control mode of `run.py` only) and otherwise ran the same check. Both are kept.
- The diagnosis of the two seeds above is the one rerun of a failed part.
- The counted product run was not repeated. The expectations were not changed after any run.

## Not observed

- A simulated (in-process) cluster: the repository's in-process harness does not run on 1.2 and the run decided to use the live cluster. The 20 seeds were run on one live cluster, not on 20 fresh ones; each seed removed its app, secret and label at its end, so the cluster carried the events of earlier seeds (290 in all).
- "Stored state of all three controllers": there is one controller. The state was read from `nca cluster backup` of that one.
- The path where a successor exists (a second controller that can take the seat) is not part of the record and was not run.
- `nca machine drain` of the only voter was not run (the same guard, `quorum_guard`, is called at `daemon/src/api/v2/machines.rs:609`).
- An Actions run URL: none; the evidence is the local run log.
- The cause of the moves of `applied` (see above).

## Product observations

- No sentence of the record failed in observation, apart from the wording of the message (sentence 4), the two `applied` differences (sentence 9, which the record does not name) and the harness bound of 5 s (sentence 11).
- `guard_last_voter` at `daemon/src/api/admin.rs:2361-2383` (its comment names EDGE-005) is called only at `admin.rs:2922` and `admin.rs:2974`, which are the handlers of the `/v1/machines/{id}` routes (`admin.rs:57-60`). A request to `/v1/machines` answers `incompatible_api` ("admin API v1 was removed in nca 1.1.0"), so the function cannot be reached on v3. The guards that did the refusing here are `quorum_guard` (`daemon/src/api/v2/machines.rs:302-332`, called at 609 and 677) and `leave_keeps_quorum` (`daemon/src/api/v2/local.rs:269-282`).
- The two refusal messages do not agree in wording ("it is the only voter and no controller can take over" and "is the cluster's only voter and no standby controller can take its seat").

## Rerun

```
# product: one cluster, seeds 0..20 (about 6 minutes at load above 30)
LIVE_PREFIX=nca-bl-edge005 LIVE_SUBNET_PREFIX=172.31.238 LIVE_CLONE=t12 \
  bash docs/testing/1.2.2-backlog/helpers/EDGE-005/run.sh product OUT_DIR
# control
~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-005/no-last-voter-check.patch ~/nca123/rel/mut-EDGE-005 2b0f1eaa
LIVE_PREFIX=nca-bl-edge005 LIVE_SUBNET_PREFIX=172.31.238 LIVE_CLONE=t12 \
  bash docs/testing/1.2.2-backlog/helpers/EDGE-005/run.sh control OUT_DIR
# diagnosis of the two seeds, then 21 windows with no command
... run.sh diagnose OUT_DIR
python3 docs/testing/1.2.2-backlog/helpers/EDGE-005/summarize.py OUT_DIR
```

The raw data of every run (answers with times, seeds, snapshots' summaries, Docker events, audit lines) is in `assets/EDGE-005/`: `product/`, `control-run1/`, `control/`, `diagnose/`. `run.py` was extended after the counted product run only by the block that runs when the mode is `control` (the answers after the removal); the product path is unchanged.

## Verdict

PASS. On a live cluster of one machine, 21 rounds (the record's own order and 20 seeds that draw the order, the pods and the pauses, in place of the simulated cluster): `nca machine leave` through the socket and `nca machine remove ID`, with and without `--force`, through the remote endpoint all exited 1 with `conflict`, and their raw requests answered 409, in 21 of 21. `machine get`, the voter list, the 45 pod containers (ids, start times, restart counts) and the event count were equal before and after, with no `machine.left` event and no container event in Docker. A secret write and a label write right after succeeded in 21 of 21, the first one 0.75 to 5.93 s after the last refusal. The control, a build without the successor check, accepts all three, and the machine is gone with a `machine.left` committed.

Named: the messages say "the cluster's only voter ... leaving would leave the cluster without a voter" and "it is the only voter and no controller can take over", which is the record's meaning in other words. On the control the first write about 1 s after the removal still succeeded; the next one failed and the endpoint then refused connections, so "whose next write fails" came one write later than the record says. The check's own comparison of all stored tables differed in 2 of 21 rounds, in the apply index only, which also moves on an idle cluster; the record's four quantities were equal in all 21.

Seen and not judged: `guard_last_voter` in `daemon/src/api/admin.rs` is reachable only through routes that answer `incompatible_api`.
