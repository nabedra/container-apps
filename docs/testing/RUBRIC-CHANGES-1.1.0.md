# Rubric changes for 1.1.0

## What the owner must decide

Each point is one that no rule of decision 58 and no decision settles. Until it is decided the record stays as written and its verdict follows the evidence.

1. **COR-213 (`stopped` within 5 s of the stop command).** Decision 55 lets the stop gate wait up to 5 s before SIGTERM and the image then needs 2 s to exit, so a slow gate can fail the record. A: keep 5 s, a slow gate is a defect. B: widen the bound to 8 s.
2. **Negative controls by "a build that ..." (58d), in about 140 blocker records.** The testers show each as a control inside the test and no mutated build exists. A: reword the records to the in-test form. B: keep the words and require each evidence file to name the in-test control that stands for the build.
3. **EDGE-204 and COR-217 (decision 65).** A secret named by an active run cannot be removed, and neither record says so. A: add the case to the two records. B: leave them and let a gap test carry it.
4. **`docs/api/v2.md` sections 11.4 and 11.13 against the daemon.** v2.md speaks of `force` and of a reachable voter that holds pods, and says `/v2/local/backup` is "a voter only"; the daemon removes a reachable voter through a membership change and writes the backup on a standby too. EDGE-303 (a) and COR-124 follow the daemon. A: v2.md follows the daemon. B: the daemon follows v2.md and the two records change again.
5. **Criteria the Docker machines cannot show (58e):** SEC-004 (b), REC-020 (host reboot), EDGE-006 and FT-036 (5 machines), COR-019 (12-minute drain), COR-315 (loop-device volume), COR-007 (runner smoke). The records stay and are PARTIAL_PASS at best. A: accept that for the beta. B: provide the machine or device first.
6. **EDGE-307 (midnight, 49 hours, exact `00:00:00.000`) and the live steps of CON-301 and EDGE-305.** The product exposes no clock hook for the first; the live tester ran out of time and wrote no step for the others (`w1-live.md` lists them as "not reached": besides these two, for example FT-307, REC-301, RES-303, SEC-301, SEC-302 and SEC-303). A: the missing hook and steps are added before the final campaign. B: the owner accepts PARTIAL_PASS for them.
7. **Non-blocker records that still speak 1.0.0** (a "member" that relays, "simulated clock", `nca machine leave ID`: COO-004, COO-005, COO-014, COO-015, FT-003, FT-007, FT-008, IDM-003, IDM-006, SEC-009, SEC-028, SEC-029 and others). A: reword them in a later pass under 58a. B: leave them until they become blockers.
8. **PYCOR-012 and the plan page.** The plan page marks `apps.metrics_push` as planned while the SDK has it and the record names it. A: the plan page is corrected. B: the record drops the method.

This page lists every change made to the pass criteria of the launch-blocker records in two rounds. Round 1 followed nine testers who compared the records with the tests (their maps are `notes/coverage/u1-deploy.md` to `u9-sdk-b.md`); round 2 applied the orchestrator's decisions 53 to 71, the testers' second-pass updates (the `NCA_FULL=1` rounds `s2` to `s5`) and the live tester's file `notes/coverage/w1-live.md`, and judged each new proposal by decision 58 only. It also lists the records retired and the proposals that were refused. Nothing else in the rubrics changed: ids, types and functionalities are as they were, names changed only in round 2 and only where a name stated something false (COO-006, COR-010), and otherwise only `specification` and `pass_criteria` cells were edited, with the smallest change that makes the sentence true. Rows marked "round 2" belong to the second round; the other rows are round 1. Every CSV still parses with 6 columns, ids are unique and no cell is empty (`docs/testing/daemon/helpers/shared/check_rubrics.py`, run after every CSV that changed).

## The rules

A reword was applied only where decision 58 allows it; everything else stayed as written and the record's verdict follows the evidence. The rules: (a) a factual correction (an endpoint, a CLI form, a field, a status code, a topology the product cannot have, a superseded rule) follows the plan, `docs/api/v2.md` and the decisions; (b) "simulated clock" becomes the cluster's real clock with the daemon's timers shortened by configuration, and a bound widens only as far as the harness's resolution forces, with the number stated; (c) a count of seeds, repetitions, clients or events stays whenever a test can run it, and the final campaign runs it with `NCA_FULL=1`; (d) a negative control by a mutated build becomes a control inside the test; (e) a criterion only real machines can show stays and gets a live step on Docker machines, and a criterion that needs a real cloud account or an arm64 host stays as written, the record then being PARTIAL_PASS and listed for the owner. Decisions 22, 53, 54, 59 and v2.md settled the rest (the rule column below names the part of 58 or the decision).

One reading of 58b needed a ruling and was applied the same way everywhere (called P in the entries): a scenario counted in units of a daemon timer (idle periods, settle periods, cooldowns, the autoscale interval) scales with the shortened timer; a fixed constant (the 10-minute progress deadline, the probe periods, `MAX_ATTEMPTS`) or a span that is not a timer stays in real time and is listed below as a long run. The `NCA_FULL=1` flag is in the tree (the gap tests of `daemon/tests/gap_*.rs` read it): a seeded or timed test runs a smaller count by default and the record's count with the flag.

Totals after the changes: 141 daemon and 53 SDK launch blockers, as before. The daemon rubric holds 409 records (411 less the 2 retired) and the SDK rubric 75.

## Counts per map

A proposal is one reword a tester numbered in the map (one proposal can touch several records, and several proposals can touch one record). "Applied" means the reword was put into the rubric as proposed (with the exact v2.md or plan form where the tester had the form wrong), "in part" that a part was applied and the rest refused, "no edit" that the record was already right or the fix is not a rubric edit.

| map | proposed | applied | applied in part | refused | no edit |
| --- | --- | --- | --- | --- | --- |
| u1 deploy | 10 | 2 | 4 | 4 | 0 |
| u2 (edge, idempotency, fault, recovery, security) | 15 | 1 | 5 | 8 | 1 |
| u3 workloads | 12 | 4 | 5 | 3 | 0 |
| u4 volumes | 17 | 6 | 5 | 6 | 0 |
| u5 faults | 17 | 6 | 4 | 7 | 0 |
| u6 carried | 8 | 6 | 0 | 1 | 1 |
| u7 demo path | 7 | 5 | 0 | 2 | 0 |
| u8 SDK a | 11 | 6 | 2 | 2 | 1 |
| u9 SDK b | 6 | 2 | 2 | 1 | 1 |
| total | 103 | 38 | 27 | 34 | 4 |

Outside the maps, COO-006 (an open question of `BETA-BLOCKERS.md`: a plain member does not relay) was corrected under 58a; it is counted in the tables below but not in the totals above. The proposal counts above are round 1. The round 1 tables show 129 edited cells in 80 records. Round 2 added 24 edited cells in 18 records, 25 rows because COR-312 pass_criteria has two (the rows marked "round 2"; 8 of the 18 were also edited in round 1: CON-201, COO-006, COR-010, COR-212, COR-312, FT-201, REC-202 and SEC-202). Together the tables hold 153 edited cells in 90 distinct records.

## Round 2 in short

Applied from the orchestrator's decisions (each has a row and the exact text in the tables below):

- **COR-209 (decision 66).** The 5 s runs from the moment `apps.pods` first reads the pod `ready: false`, to the moment the name no longer answers its address; the three failed probes before it are not part of the 5 s.
- **EDGE-303 (a) (decision 67).** A reachable voter that holds no pod is removed through a membership change when the voters left are a reachable majority; `force` does not change that. The refusal case stays (b).
- **FT-201.** A relayed write that was sent and not answered raises `UnknownOutcomeError` (`504 unknown_outcome`); only the repeatable ones end as `TransportError`.
- **EDGE-013.** A route domain with capital letters is `invalid` (`must be lowercase`), never `conflict`.
- **SEC-004.** The refusal says the peer presented a certificate from another cluster CA; the joiner's own private key is the one file it writes before its first dial.
- **COO-006 and COR-010 (names).** Both names said "member"; a worker never relays and a join peer is a controller (decisions 33, 36, 49).
- **COR-312 (decision 53).** The volume of an app declared after the first keeps its own backing through every step of (3).
- **Decision 49 sweep.** A worker is no entry point: CON-201, COR-010, COR-062, COR-301 (f), SEC-202 and REC-202 now say standby controller or controller where they said member.
- **Backup (decision 33).** `nca cluster backup -o FILE` runs on a voter or a standby controller (through a context a controller relays to a voter); a worker's local socket answers `unavailable`. PERF-024, REC-026 and SCA-006 corrected; COR-124 was already right.
- **Decisions 61 to 65.** Only COR-103 stated the old rule (decisions 47 and 61: a slot that never had a ready pod is not a degradation). No record states the opposite of 62, 63, 64 or 65.

## The ten rewords with the most consequence

1. **Real clock for "simulated clock" (58b), about 40 cell edits.** COR-205, COR-210, COR-211, COR-309, COR-314, COR-319, COR-320, COR-321, COR-325, EDGE-301, EDGE-302, EDGE-304, FT-307, REC-301 and others (see the rule column): every criterion that asked for a simulated clock now asks for the cluster's real clock with the timers shortened by configuration, and the long runs stay as real-time runs of the final campaign.
2. **COR-312 criterion (2), decision 53.** A declared volume keeps the backing it got when it was first created, for every slot including later scale-ups; a volume handler subscribed later changes nothing for it.
3. **COR-125, decision 54.** `GET /v2/cluster/status` is answered by controllers and its `pod_count` counts every pod `apps.pods` lists, pending ones included.
4. **EDGE-024 and COR-315, v2.md 11.5.** The old text made a shrink and a growth beyond the free disk both `conflict`; now a shrink is `invalid` and a growth beyond the free disk is `conflict`, and COR-315 says the resize event carries its size as a string.
5. **COO-006, decisions 33 and 49.** A worker never relays: it answers `403 forbidden` to every `/v2/*` call. Only a standby (non-voting controller) forwards, so the 3 "members" of the criterion became 3 workers that must refuse.
6. **COR-212, v2.md probe contract.** The probe numbers (ready 5 s, live 10 s, 2 s timeout) and the request targets, read in the live image's server log; 0 requests after 20 s; a 503 held for 9 s.
7. **EDGE-005, COR-018 and COR-010, decision 36.** `nca machine leave` takes no id and runs on the leaving machine; removing another machine is `nca machine remove ID [--force]`; a join peer is any controller, not a worker.
8. **EDGE-304 (a) and (g).** A pod whose image cannot be pulled is already placed (a pull failure is only seen after placement), so it raises no capacity event; (g) now says when counting starts for a pod that does wait for room.
9. **PYSEC-010, v2.md 3.2 and 11.6.** A join token (`ncaj_...`) is not an `nca_v1` key: the constructor refuses it with `ValidationError` and no request; "fails on 10 calls each" becomes a live step with a raw bearer.
10. **PYCMP-002, PYCMP-004, PYCOR-024, PYCOR-013.** The SDK criteria follow the wire: `request_id` is the one of the answer received, setuptools may be present on 3.11, the whole key string is the bearer, and requests are counted in the client transport because TLS passes through the proxy.

## Changes by rubric file

Columns: the record, whether it blocks the beta, what the criterion said, what it says now, the rule that allows it, and the source checked. The exact old and new text of each cell edit follows each table.

### Daemon: concurrency (`docs/testing/daemon/rubrics/concurrency.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| CON-201 (pass_criteria) | yes | 1,000 rounds per seed | 1,000 rounds per seed, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| CON-302 (pass_criteria) | yes | simulated clock, 20 seeds | real clock, 20 seeds run with NCA_FULL=1 | 58b and 58c | DECISIONS 58b, 58c |
| CON-009 (pass_criteria) | yes | 3 voters, 3 members | 3 voters and 3 other machines, 50 seeds run with NCA_FULL=1 | 58a and 58c | daemon/src/cluster/mod.rs (voter target 3); DECISIONS 58c |
| CON-019 (pass_criteria) | yes | 3 voters, 2 members, 50 seeds | 3 voters and 2 other machines, 50 seeds, pod half included, NCA_FULL=1 | 58c | DECISIONS 58c |
| CON-201 (pass_criteria, round 2) | yes | 2 non-voter members as entry nodes | 2 standby controllers as entry nodes; a worker answers `403` | 58a | DECISIONS 49; docs/api/v2.md section 11.13 |

<details><summary>Exact text changed in this file</summary>

**CON-201** (pass_criteria), from map u1:

Old:

> Also with 2 non-voter members as entry nodes and 1,000 rounds per seed;

New:

> Also with 2 non-voter members as entry nodes and 1,000 rounds per seed (the final campaign runs the full count with `NCA_FULL=1`);

**CON-302** (pass_criteria), from map u3:

Old:

> In-process 3 controllers and 2 workers, simulated clock, 20 seeds.

New:

> In-process 3 controllers and 2 workers, real clock (the daemon's timers shortened by configuration), 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`).

**CON-009** (pass_criteria), from map u6:

Old:

> Simulated cluster: 3 voters, 3 members, 50 seeds;

New:

> In-process cluster: 3 voters and 3 other machines (standby controllers or workers; the voter group never exceeds 3), 50 seeds (the final campaign runs all 50 with `NCA_FULL=1`);

**CON-019** (pass_criteria), from map u6:

Old:

> Simulated cluster: 3 voters, 2 members, 50 seeds, 4 clients

New:

> In-process cluster: 3 voters and 2 other machines, 50 seeds (the final campaign runs all 50 with `NCA_FULL=1`, the pod half included), 4 clients

**CON-201** (pass_criteria, round 2), from decision 49:

Old:

> Also with 2 non-voter members as entry nodes and 1,000 rounds per seed

New:

> Also with 2 standby controllers as entry nodes (a worker is no entry node: it answers every `/v2` call `403 forbidden`, decision 49) and 1,000 rounds per seed

</details>

### Daemon: coordination (`docs/testing/daemon/rubrics/coordination.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| COO-006 (specification) | no | a standby or a plain member forwards an admin write to the leader | a standby forwards it; a worker never relays | 58a | docs/api/v2.md section 11.13 (a non-voting controller relays; a worker never relays) and decisions 33, 49 |
| COO-006 (specification) | no | (nothing about workers) | a worker answers 403 forbidden and relays nothing | 58a | docs/api/v2.md section 11.13; decision 49 |
| COO-006 (pass_criteria) | no | through each of the 5 non-voter nodes (2 standbys and 3 members) | through each of the 2 standbys; the 3 workers are checked for 403 below | 58a | docs/api/v2.md section 11.13; decisions 33, 49 |
| COO-006 (pass_criteria) | no | 3 members | 3 workers | 58a | docs/api/v2.md section 11.13 |
| COO-006 (pass_criteria) | no | live: 5 machines (3 voters, 2 members); disabling forwarding on members | live: 3 voters, 2 standbys and a worker (403); disabling forwarding on standbys | 58a, 58d | docs/api/v2.md section 11.13; decisions 33, 49 |
| COO-012 (pass_criteria) | yes | 100 seeds | 100 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| COO-006 (name, round 2) | no | Writes sent to a standby or a plain member reach the leader | Writes sent to a standby reach the leader and a worker never relays | 58a | DECISIONS 33, 49; docs/api/v2.md section 11.13 |

<details><summary>Exact text changed in this file</summary>

**COO-006** (specification), from map u0:

Old:

> An admin write sent to an enrolled machine that is not a voter (a standby or a plain member; the controllers are COR-202's) is forwarded to the leader, committed there,

New:

> An admin write sent to an enrolled controller that is not a voter (a standby; the voters are COR-202's) is relayed to a voter and forwarded to the leader, committed there,

**COO-006** (specification), from map u0:

Old:

> and a forwarded write that is answered with success has been committed exactly once.

New:

> and a forwarded write that is answered with success has been committed exactly once. A worker never relays: every `/v2` call on its TLS listener is answered `403 forbidden` with the standard error body and a request id, with or without a key (decision 49), and nothing is committed.

**COO-006** (pass_criteria), from map u0:

Old:

> through each of the 5 non-voter nodes (2 standbys and 3 members) send 100 writes of 10 kinds,

New:

> through each of the 2 standbys send 100 writes of 10 kinds,

**COO-006** (pass_criteria), from map u0:

Old:

> Simulated cluster: 3 voters, 2 standbys and 3 members, 20 seeds;

New:

> Simulated cluster: 3 voters, 2 standbys and 3 workers, 20 seeds;

**COO-006** (pass_criteria), from map u0:

Old:

> Live cluster: 5 machines (3 voters, 2 members): the same 10 kinds sent to each of the 2 members give the answers the leader gives. Negative control: disabling forwarding on members makes at least 1 request fail.

New:

> In each seed the same 10 kinds sent to each of the 3 workers are answered `403 forbidden` with nothing committed. Live cluster: 5 machines (3 voters, 2 standbys) and 1 worker: the same 10 kinds sent to each of the 2 standbys give the answers the leader gives, and sent to the worker give `403 forbidden`. Negative control: disabling forwarding on standbys makes at least 1 request fail.

**COO-012** (pass_criteria), from map u7:

Old:

> For 100 seeds inspect each committed membership

New:

> For 100 seeds (the final campaign runs all 100 with `NCA_FULL=1`) inspect each committed membership

**COO-006** (name, round 2), from decisions 33 and 49 (the specification and criterion were corrected in round 1):

Old:

> Writes sent to a standby or a plain member reach the leader

New:

> Writes sent to a standby reach the leader and a worker never relays

</details>

### Daemon: correctness (`docs/testing/daemon/rubrics/correctness.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| COR-202 (pass_criteria) | yes | 10 seeds, with no definition of a seed | 10 seeds, a seed defined as a fresh 3-controller cluster; all 10 run with NCA_FULL=1 | 58c | DECISIONS 58c |
| COR-205 (pass_criteria) | yes | virtual clock | real clock, daemon timers shortened by configuration | 58b | DECISIONS 58b; wave9-handoff (no clock hook beyond shortened timers) |
| COR-210 (pass_criteria) | yes | virtual clock | real clock, timers shortened by configuration | 58b | DECISIONS 58b |
| COR-210 (pass_criteria) | yes | 50 seeds, scale 1 to 6, fake clock | 50 seeds all run with NCA_FULL=1, real clock with shortened timers | 58b and 58c | DECISIONS 58b, 58c |
| COR-210 (pass_criteria) | yes | 50 seeds, persistent app | same 50 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| COR-211 (pass_criteria) | yes | virtual clock | real clock | 58b | DECISIONS 58b |
| COR-212 (specification) | yes | ready and live probed every 10 s | ready every 5 s, live every 10 s, 2 s timeout | 58a | daemon/src/state/deploy.rs `probes()`: ready 5s x 3, live 10s x 3, timeout 2s; plan pod_spec.md "health" |
| COR-212 (specification) | yes | the numbers are the 1.0.0 defaults | the numbers are the daemon's fixed values | 58a | daemon/src/state/deploy.rs `probes()` |
| COR-212 (pass_criteria) | yes | the server log | the live image's server log | 58e | DECISIONS 58e (the path is only visible in the live image) |
| COR-212 (pass_criteria) | yes | 0 requests after 10 s | 0 requests after 20 s | 58a | daemon/src/state/deploy.rs `probes()` (follows from the 5 s cadence) |
| COR-212 (pass_criteria) | yes | 503 held for 15 s | 503 held for 9 s | 58a | daemon/src/state/deploy.rs `probes()` (follows from the 5 s cadence) |
| COR-213 (specification) | yes | the pod reports draining for every cause | draining, or stopped after apps.stop | 58a | docs/api/v2.md section 9, `Pod.status` table (`draining`, `stopped`) |
| COR-216 (pass_criteria) | yes | 20 seeds in parallel, 12 minutes | 20 seeds, 12 minutes, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| COR-302 (pass_criteria) | yes | an app-sourced and an external metric both named q | a served metric under an external rule's name, and a pushed value under an app-sourced rule's name | 58a | docs/api/v2.md section 7.1 validation table, row `scale` ("custom names unique") |
| COR-302 (specification) | yes | scraped every 15 s | scraped every `autoscale_interval`, 15 s by default | 58b | DECISIONS 58b; daemon/src/lib.rs `autoscale_interval` (default 15 s) |
| COR-306 (specification) | yes | the message names the dimension that excluded the machines (cpu, memory, disk or architecture) | the message has one of the forms of v2.md section 9 | 58a | docs/api/v2.md section 9 "Pending pods" (message forms); DECISIONS 31 |
| COR-306 (pass_criteria) | yes | each message names memory, CPU, disk or architecture; 100 seeds across 4 reasons | each message has the v2.md form of its reason; 100 seeds across the forms, run with NCA_FULL=1 | 58a and 58c | docs/api/v2.md section 9 "Pending pods"; DECISIONS 58c |
| COR-308 (pass_criteria) | yes | simulated clock | real clock | 58b | DECISIONS 58b |
| COR-308 (pass_criteria) | yes | 30 s plus or minus 1 s | 30 s plus or minus 2 s (second precision of the timestamps) | 58b | DECISIONS 58b, 8 (`pending_since` is an ISO-8601 string to the second); plan machines/autoscaling.md payload |
| COR-308 (pass_criteria) | yes | within 1 s | within 2 s | 58b | DECISIONS 58b, 8 |
| COR-309 (pass_criteria) | yes | simulated clock, 20 seeds around the 5 m boundary | real clock, 20 seeds on a shortened `idle_after`, run with NCA_FULL=1 | 58b and 58c | DECISIONS 58b, 58c |
| COR-309 (pass_criteria) | yes | 5:00 plus or minus 5 s | 5:00 plus or minus 7 s | 58b | DECISIONS 58b, 8 (`idle_since` is an ISO-8601 string to the second) |
| COR-309 (pass_criteria) | yes | 60 further simulated minutes | 12 further idle periods of real time; the 60 real minutes run with NCA_FULL=1 in the final campaign | 58b | DECISIONS 58b (scenarios counted in daemon-timer periods scale with the shortened timer) |
| COR-311 (pass_criteria) | yes | a pod of another app asking to mount the volume is rejected at deploy | the declaration cannot name another app's volume; same-named volumes of two apps are separate | 58a | docs/api/v2.md section 7.1 (`volumes["<path>"]` names the app's own volume) |
| COR-311 (pass_criteria) | yes | 20 seeds in-process | 20 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| COR-312 (specification) | yes | each volume records its backing when created | each declared volume records its backing when first created; later slots keep it | decision 53 | DECISIONS 53 |
| COR-312 (specification) | yes | new volumes created after subscribing are external | a volume first declared after subscribing is external | decision 53 | DECISIONS 53 |
| COR-312 (pass_criteria) | yes | slot 1 gets volume.create and backing external | slot 1 stays local, no volume.* event; an app declared later is external | decision 53 | DECISIONS 53; plan cluster/app/volumes.md line 72 |
| COR-313 (pass_criteria) | yes | simulated clock | real clock with `volume_repeat` shortened in process; the default 10 minutes in the live run | 58b and 58e | DECISIONS 58b, 58e; daemon/src/lib.rs `volume_repeat` (default 10 minutes) |
| COR-313 (pass_criteria) | yes | re-emissions at 10 and 20 minutes within 25 simulated minutes | every `volume_repeat`: 3 s and 6 s in process, 10 and 20 minutes in the live run | 58b and 58e | DECISIONS 58b, 58e |
| COR-314 (specification) | yes | preferred_zone is not used for a disk's pod | required_zone first; the event carries both zones | 58a | plans/1.1.0/cluster/machines/autoscaling.md (payload; handler example `zone = d["required_zone"] or d["preferred_zone"]`) |
| COR-314 (pass_criteria) | yes | simulated clock | real clock, timers shortened by configuration | 58b | DECISIONS 58b; daemon/src/lib.rs `volume_idle_detach` (default 5 minutes) |
| COR-314 (pass_criteria) | yes | detach at 5 minutes plus or minus 5 s | detach at `volume_idle_detach` plus or minus 5 s, not earlier; the default is read from the configuration | 58b | DECISIONS 58b |
| COR-315 (specification) | yes | a shrink or a growth beyond the free disk is `conflict`; sizes are integer bytes | a shrink is `invalid`, a growth beyond free disk is `conflict`; the resize event carries a size string | 58a | docs/api/v2.md section 7.1 (`volumes["<path>"]`: shrinking `size` is invalid) and section 11.5 (growth beyond free disk is `409 conflict`); DECISIONS 8 |
| COR-317 (pass_criteria) | yes | 20 events of each type | 20 events of each type, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| COR-319 (pass_criteria) | yes | simulated clock | real clock, settle shortened | 58b | DECISIONS 58b |
| COR-320 (pass_criteria) | yes | simulated clock | real clock, settle shortened | 58b | DECISIONS 58b |
| COR-321 (pass_criteria) | yes | simulated clock over 6 hours | 6 hours of real time, settle shortened | 58b | DECISIONS 58b |
| COR-325 (pass_criteria) | yes | simulated clock of 2 hours | 2 hours of real time, settle shortened | 58b | DECISIONS 58b |
| COR-035 (specification) | yes | every pod of the app reports `stopped` | every pod still listed reports `stopped`; a removed pod is no longer listed | 58a | docs/api/v2.md section 9 `Pod.status` row `stopped` |
| COR-035 (pass_criteria) | yes | every pod of a1 reports `stopped` | every pod of a1 still listed reports `stopped`; the list is empty within 30 s | 58a | docs/api/v2.md section 9 `Pod.status` row `stopped` |
| COR-127 (specification) | yes | every custom metric with its value and time | every custom metric with its latest value; the reading's timestamp is the sample's | 58a | docs/api/v2.md section 9 (metrics reading: `timestamp`, `cpu_usage`, `memory_usage`, `custom` by name) |
| COR-010 (specification) | yes | any member's address (leader, other voter or plain member) | the address of any controller; a worker is not a join peer | 58a | DECISIONS 49; docs/api/v2.md section 16 (`POST /v2/join` on the admin TLS listener) |
| COR-010 (pass_criteria) | yes | machine 3 joins through machine 2 (not the leader) | machine 3 joins through a controller that is not the leader | 58a | DECISIONS 49; docs/api/v2.md section 16 |
| COR-018 (specification) | yes | `nca machine leave ID` | `nca machine leave`, run on the leaving machine | 58a | DECISIONS 36; daemon/src/cli/args.rs `MachineCmd::Leave` |
| COR-124 (specification) | yes | `nca cluster backup FILE` on any machine | `nca cluster backup -o FILE` on any controller | 58a | daemon/src/cli/args.rs `ClusterCmd::Backup { out }`; DECISIONS 33 |
| COR-124 (pass_criteria) | yes | through a plain member | through a standby controller or a follower voter | 58a | DECISIONS 33, 49 |
| COR-125 (specification) | yes | `GET /v2/status` | `GET /v2/cluster/status` | 58a | docs/api/v2.md section 11 (`GET /v2/cluster/status`) |
| COR-125 (specification) | yes | each count equals the length of its full list | same; `pod_count` includes pending pods | decision 54 | DECISIONS 54 |
| COR-125 (specification) | yes | every machine answers it | every controller answers it; a worker answers 403 | 58a | DECISIONS 49 |
| COR-125 (pass_criteria) | yes | the full pod list | the full pod list, pending pods included | decision 54 | DECISIONS 54 |
| COR-007 (pass_criteria) | yes | from another VM | from another machine of the cluster or a client container on the same network | 58e | DECISIONS 58e; nothing in the guarantee depends on a separate physical host |
| COR-010 (name, round 2) | yes | Join enrols a machine through any member | Join enrols a machine through any controller | 58a | DECISIONS 36, 49 |
| COR-062 (specification, round 2) | yes | through any endpoint of the cluster, voter or member | through any controller endpoint, voter or standby; a worker answers `403` | 58a | DECISIONS 49; docs/api/v2.md section 11.13 |
| COR-103 (specification, round 2) | no | `app.degraded` when a ready app has fewer ready pods than desired | `app.degraded` only for an app whose slots all had a ready pod; a slot that never had one, a drain move or a rollout surge causes neither the state nor the event | 58a | DECISIONS 47, 61 |
| COR-209 (specification, round 2) | yes | the name stops answering within 5 s of the readiness change | within 5 s counted from the moment the pod reads `ready: false` in `apps.pods` | 58a | DECISIONS 66; COR-212 (the probe cadence) |
| COR-209 (pass_criteria, round 2) | yes | 2 addresses within 5 s | 2 addresses within 5 s of the moment `apps.pods` first reads that pod `ready: false` | 58a | DECISIONS 66 |
| COR-212 (pass_criteria, round 2) | yes | 5 minutes of virtual time | 5 minutes of real time | 58b | DECISIONS 58b |
| COR-301 (pass_criteria, round 2) | yes | pushed through a member node | pushed through a standby controller (a worker answers `403`) | 58a | DECISIONS 49 |
| COR-312 (pass_criteria, round 2) | yes | simulated clock; (3) slot 1's pod keeps running, slot 1 stays pending | real clock; (3) the pod of the app declared after the first (external backing) keeps running while the first app's local slots are untouched, and that later app's pod stays pending | 58a and 58b | DECISIONS 53 (a volume keeps one backing), 58b; round 1 had done criterion (2) |
| COR-312 (pass_criteria, round 2) | yes | (3) Remove the handler app: slot 1's running pod keeps running; stop then start the app: slot 1 stays pending | (3) the running pod of the app declared after it keeps running while the local slots of the first app are untouched; stop then start that later app: its pod stays pending | 58a | DECISIONS 53 |

<details><summary>Exact text changed in this file</summary>

**COR-202** (pass_criteria), from map u1:

Old:

> In-process 3-controller cluster, 10 seeds, and a live run on three Docker machines.

New:

> In-process 3-controller cluster, 10 seeds (a seed is a fresh 3-controller cluster with its own app ids and its own rotated order of entry controllers; every seed runs the whole scenario below; the final campaign runs all 10 with `NCA_FULL=1`), and a live run on three Docker machines.

**COR-205** (pass_criteria), from map u1:

Old:

> In-process cluster, fake runtime, virtual clock.

New:

> In-process cluster, fake runtime, the cluster's real clock with the daemon's timers shortened by configuration (the cron of (2) is an interval cron of `1m` and the three occurrences are waited for).

**COR-210** (pass_criteria), from map u1:

Old:

> In-process cluster with fake runtime that records mounts and a virtual clock; plus a live run.

New:

> In-process cluster with fake runtime that records mounts, on the cluster's real clock with the daemon's timers (the healthy hold, the probe periods) shortened by configuration where a seeded run needs it, so that the hold checked is the configured one (10 s in the runs that are not shortened); plus a live run.

**COR-210** (pass_criteria), from map u1:

Old:

> Simulated cluster: 3 nodes, 50 seeds, `scale` 1 to 6, the same bounds checked at every commit with a fake clock.

New:

> In-process cluster: 3 nodes, 50 seeds (each seed a fresh cluster; the final campaign runs all 50 with `NCA_FULL=1`), `scale` 1 to 6, the same bounds checked at every commit on the real clock with shortened timers.

**COR-210** (pass_criteria), from map u1:

Old:

> Simulated cluster: 3 nodes, 50 seeds, the same checks at every commit.

New:

> In-process cluster: 3 nodes, 50 seeds (the final campaign runs all 50 with `NCA_FULL=1`), the same checks at every commit.

**COR-211** (pass_criteria), from map u1:

Old:

> In-process cluster, fake runtime, virtual clock. (a)

New:

> In-process cluster, fake runtime, the cluster's real clock (the 10-minute progress deadline is a constant of the daemon and is waited for in real time). (a)

**COR-212** (specification), from map u1:

Old:

> The daemon probes every 10 s with a 2 s timeout; after 3 consecutive failures the pod reports `ready` false

New:

> The daemon runs the ready check every 5 s and the live check every 10 s, each with a 2 s timeout; after 3 consecutive failures of the ready check the pod reports `ready` false

**COR-212** (specification), from map u1:

Old:

> The plan fixes no probe numbers; these are the 1.0.0 defaults, which the pod spec can no longer change.

New:

> The plan fixes no probe numbers; these are the daemon's fixed values (`probes()` in `daemon/src/state/deploy.rs`), which the pod spec cannot change.

**COR-212** (pass_criteria), from map u1:

Old:

> (1) The server log shows the exact request targets

New:

> (1) In the live run the image's server log shows the exact request targets

**COR-212** (pass_criteria), from map u1:

Old:

> it receives 0 requests after 10 s, is absent

New:

> it receives 0 requests after 20 s (3 failed ready probes at a 5 s cadence, a 2 s timeout and the request in flight), is absent

**COR-212** (pass_criteria), from map u1:

Old:

> held at 503 for 15 s on pod 1 (at most 2 failed probes)

New:

> held at 503 for 9 s on pod 1 (at most 2 failed ready probes at the 5 s cadence)

**COR-213** (specification), from map u1:

Old:

> While it waits the pod reports `draining`, and the removal

New:

> While it waits the pod reports `draining` (scale-down, rollout retirement, restart, machine drain) or `stopped` (`apps.stop`), and the removal

**COR-216** (pass_criteria), from map u1:

Old:

> (7) Simulated cluster, 3 nodes, 20 seeds in parallel, real clock, 12 minutes:

New:

> (7) In-process cluster, 3 nodes, 20 seeds (each seed a fresh cluster; the final campaign runs all 20 with `NCA_FULL=1`), real clock, 12 minutes:

**COR-302** (pass_criteria), from map u3:

Old:

> (c) app-sourced metric named q with value 1000 is invisible to an external rule named q and vice versa.

New:

> (c) a metric a pod serves under the name of an external rule is invisible to that rule, and a value pushed under the name of an app-sourced rule is invisible to that rule (custom rule names are unique within an app, so one app cannot hold two rules named q).

**COR-302** (specification), from map u3:

Old:

> reads samples scraped every 15 s from

New:

> reads samples scraped every `autoscale_interval` (15 s by default; the in-process tests shorten it by configuration) from

**COR-306** (specification), from map u3:

Old:

> `Pod.message` and `AppStatus.message` carry the reason that excluded the machines (cpu, memory, disk or architecture).

New:

> `Pod.message` and `AppStatus.message` carry the reason in the forms of v2.md section 9: `no machine has room: needs <cpu> CPU, <memory> memory, <disk> disk` (what the pod needs), the machine holding its local volume unavailable or without room, no machine in the zone of its volume's disk, or no machine of an architecture its image supports.

**COR-306** (pass_criteria), from map u3:

Old:

> its message names memory and the small app is ready; repeated with CPU, with disk (the `size` of a local persistent volume) and with an image that has no manifest for any machine's architecture, each message naming its own reason. Simulated cluster: 3 nodes, 100 seeds across the 4 reasons, each message names its reason.

New:

> its message is the room form (`no machine has room: needs ...`) with the memory the pod asked for, and the small app is ready; repeated with CPU, with disk (the `size` of a local persistent volume) and with an image that has no manifest for any machine's architecture (the architecture form), each message having the form of its reason. In-process cluster: 3 nodes, 100 seeds (the final campaign runs all 100 with `NCA_FULL=1`) across the message forms of v2.md section 9 (room, architecture, local volume machine, volume zone), each message having the form of its reason.

**COR-308** (pass_criteria), from map u3:

Old:

> In-process cluster, simulated clock, 3 workers

New:

> In-process cluster, real clock, 3 workers

**COR-308** (pass_criteria), from map u3:

Old:

> at 30 s plus or minus 1 s exactly one event

New:

> at 30 s plus or minus 2 s (timestamps on the wire have 1 s precision, so each reading is off by up to 1 s) exactly one event

**COR-308** (pass_criteria), from map u3:

Old:

> pending_since within 1 s of the first pending time.

New:

> pending_since within 2 s of the first pending time (second precision of the timestamp).

**COR-309** (pass_criteria), from map u3:

Old:

> In-process cluster, simulated clock, 4 workers with fake instance ids, 20 seeds that move episode lengths around the 5 m boundary.

New:

> In-process cluster, real clock, 4 workers with fake instance ids, 20 seeds that move episode lengths around the 5 m boundary (the seeded boundary table shortens `idle_after` by configuration; the final campaign runs all 20 with `NCA_FULL=1`).

**COR-309** (pass_criteria), from map u3:

Old:

> exactly one at 5:00 plus or minus 5 s with payload

New:

> exactly one at 5:00 plus or minus 7 s (the 5 s task tick plus 1 s of second precision for each of the two timestamps read) with payload

**COR-309** (pass_criteria), from map u3:

Old:

> 60 further simulated minutes: still exactly one event

New:

> 12 further idle periods of real time (60 minutes at the default `idle_after`; with `idle_after` shortened by configuration, 12 times the shortened value): still exactly one event

**COR-311** (pass_criteria), from map u3:

Old:

> a pod of another app asking to mount the volume is rejected at deploy.

New:

> two apps that declare a volume of the same name get separate volumes (distinct volume ids, each listed by `GET /v2/volumes` under its own app) and no declaration can name another app's volume (v2.md section 7.1), so a mount of another app's volume cannot be asked for.

**COR-311** (pass_criteria), from map u3:

Old:

> plus an in-process run with a fake runtime filesystem, 20 seeds in-process.

New:

> plus an in-process run with a fake runtime filesystem, 20 seeds in-process (the final campaign runs all 20 with `NCA_FULL=1`).

**COR-312** (specification), from map u3:

Old:

> Each volume records its backing when created and keeps it:

New:

> Each declared volume records its backing when it is first created, and every slot of it, including slots added by a later scale-up, keeps that backing:

**COR-312** (specification), from map u3:

Old:

> New volumes created after subscribing are external.

New:

> A volume of an app first declared after subscribing is external.

**COR-312** (pass_criteria), from map u3:

Old:

> scale to 2: slot 1 gets a volume.create and backing "external".

New:

> scale to 2: slot 1 is local like slot 0, on its own machine, and no volume.* event is emitted for it; an app declared after the handler app gets backing "external".

**COR-313** (pass_criteria), from map u3:

Old:

> In-process with a fake handler and simulated clock, plus a live run on 3 Docker machines with a fake handler pod and a loop device as the disk.

New:

> In-process with a fake handler on the real clock with `volume_repeat` shortened by configuration, plus a live run on 3 Docker machines with a fake handler pod and a loop device as the disk (the live run keeps the default `volume_repeat` of 10 minutes).

**COR-313** (pass_criteria), from map u3:

Old:

> the pod stays pending with the waiting message for 25 simulated minutes without an answer, with re-emissions at 10 and 20 minutes plus or minus one scheduler interval (three emissions in total);

New:

> the pod stays pending with the waiting message without an answer, and the same request is emitted again every `volume_repeat` (three emissions in total: in process with `volume_repeat` of 3 s at 3 s and 6 s plus or minus one scheduler interval; in the live run at the default, at 10 and 20 minutes within 25 minutes plus or minus one scheduler interval);

**COR-314** (specification), from map u4:

Old:

> (preferred_zone is not used for it)

New:

> (handlers use `required_zone` first and `preferred_zone` only when it is null; the event carries both)

**COR-314** (pass_criteria), from map u4:

Old:

> In-process cluster with 3 zones and a fake cloud and handler, simulated clock, plus a live check

New:

> In-process cluster with 3 zones and a fake cloud and handler, real clock with the daemon's timers (`volume_idle_detach`, `capacity_grace`) shortened by configuration, plus a live check

**COR-314** (pass_criteria), from map u4:

Old:

> detach emitted at 5 minutes (plus or minus 5 s) with no pod, not earlier;

New:

> detach emitted at `volume_idle_detach` (5 minutes by default, shortened by configuration in process) plus or minus 5 s after the pod stopped, not earlier;

**COR-315** (specification), from map u4:

Old:

> (A shrink, or a growth that does not fit the free disk, is refused with `conflict`: EDGE-024.) Sizes are integer bytes on the wire.

New:

> (A shrink is refused as `invalid`, and a growth that does not fit the free disk of a machine is refused with `conflict`: EDGE-024.) Sizes in declarations are integer bytes; the `volume.resize` event carries `size` as a size string such as "20Gi" (decision 8).

**COR-317** (pass_criteria), from map u4:

Old:

> 20 events of each type.

New:

> 20 events of each type (the final campaign runs the full count with `NCA_FULL=1`).

**COR-319** (pass_criteria), from map u4:

Old:

> plus an in-process run with a simulated clock.

New:

> plus an in-process run on the cluster's real clock (`usage_settle` shortened by configuration).

**COR-320** (pass_criteria), from map u4:

Old:

> In-process 3 workers, simulated clock, plus a live check

New:

> In-process 3 workers, real clock (`usage_settle` shortened by configuration), plus a live check

**COR-321** (pass_criteria), from map u4:

Old:

> In-process, simulated clock over 6 hours, then a live check

New:

> In-process on the cluster's real clock (`usage_settle` shortened by configuration; the 6 hours are counted in settle periods and scale with it; the final campaign runs the 6 real hours with `NCA_FULL=1`), then a live check

**COR-325** (pass_criteria), from map u4:

Old:

> In-process, simulated clock of 2 hours, 3 workers

New:

> In-process, real clock (`usage_settle` shortened by configuration; the 2 hours are counted in settle periods and scale with it; the final campaign runs the 2 real hours with `NCA_FULL=1`), 3 workers

**COR-035** (specification), from map u6:

Old:

> every pod of the app reports `stopped`;

New:

> every pod of the app that is still listed reports `stopped` (a pod of a stopped app is listed only until its machine confirms the container removed);

**COR-035** (pass_criteria), from map u6:

Old:

> every pod of `a1` reports `stopped`,

New:

> every pod of `a1` that is still listed reports `stopped` and the list is empty within 30 s,

**COR-127** (specification), from map u6:

Old:

> with its value and time.

New:

> with its latest value (the `custom` map of a metrics reading holds the value by name, and the reading's `timestamp` is the sample's).

**COR-010** (specification), from map u7:

Old:

> against any member's address (leader, other voter or plain member),

New:

> against the address of any controller (the leader, another voter or a standby; a worker is not a join peer and its TLS listener answers `403`, decision 49),

**COR-010** (pass_criteria), from map u7:

Old:

> then machine 3 through machine 2 (not the leader).

New:

> then machine 3 through a controller that is not the leader (a standby or another voter).

**COR-018** (specification), from map u7:

Old:

> `nca machine leave ID` on a joined, reachable machine

New:

> `nca machine leave` on a joined, reachable machine (the command takes no id and runs on the machine that leaves: `POST /v2/local/leave`, decision 36)

**COR-124** (specification), from map u7:

Old:

> `nca cluster backup FILE`, run on any machine of a healthy cluster,

New:

> `nca cluster backup -o FILE`, run on any controller (voter or standby) of a healthy cluster (a worker keeps no cluster state; its local socket serves `/v2/local/*` only, decision 33),

**COR-124** (pass_criteria), from map u7:

Old:

> run the backup through a plain member while

New:

> run the backup through a standby controller (and in other seeds through a follower voter) while

**COR-125** (specification), from map u7:

Old:

> `GET /v2/status` (`nca cluster status`, ``cluster.status()``)

New:

> `GET /v2/cluster/status` (`nca cluster status`, ``cluster.status()``)

**COR-125** (specification), from map u7:

Old:

> each count equals the length of the corresponding full list,

New:

> each count equals the length of the corresponding full list (`pod_count` counts the pods `apps.pods` lists, pending pods included: decision 54),

**COR-125** (specification), from map u7:

Old:

> Every machine answers it, and while nothing writes every machine gives the same values.

New:

> Every controller (voter or standby) answers it, and while nothing writes every controller gives the same values; a worker's TLS listener answers `403 forbidden` (decision 49).

**COR-125** (pass_criteria), from map u7:

Old:

> equal the lengths of the full machine, app and pod lists,

New:

> equal the lengths of the full machine, app and pod lists (the pod list includes pending pods, decision 54),

**COR-007** (pass_criteria), from map u7:

Old:

> succeeds over TLS from another VM;

New:

> succeeds over TLS from another machine of the cluster or a client container on the same network;

**COR-010** (name, round 2), from decisions 36 and 49 (the specification and criterion were corrected in round 1):

Old:

> Join enrols a machine through any member

New:

> Join enrols a machine through any controller

**COR-062** (specification, round 2), from decision 49:

Old:

> through any endpoint of the cluster, voter or member.

New:

> through any controller endpoint of the cluster, voter or standby (a worker answers every `/v2` call `403 forbidden`, decision 49).

**COR-103** (specification, round 2), from decisions 47 and 61:

Old:

> `app.degraded` when a ready app has fewer ready pods than desired;

New:

> `app.degraded` when an app whose slots all had a ready pod has fewer ready pods than desired (a slot that never had a ready pod, added by a deploy with a higher `scale` or by the autoscaler, causes neither the state nor the event, and neither does a drain move or a rollout surge: decisions 47 and 61);

**COR-209** (specification, round 2), from decision 66:

Old:

> readiness changes within 5 s;

New:

> readiness changes within 5 s, counted from the moment the pod reads `ready: false` in `apps.pods` (after three failed ready probes at the cadence of COR-212) to the moment the name no longer answers its address (decision 66);

**COR-209** (pass_criteria, round 2), from decision 66:

Old:

> 2 addresses within 5 s;

New:

> 2 addresses within 5 s of the moment `apps.pods` first reads that pod `ready: false` (the test polls `apps.pods` and the name together and starts the 5 s at that reading; the three failed ready probes of COR-212 before it are not part of the 5 s);

**COR-212** (pass_criteria, round 2), from a leftover of round 1 (58b):

Old:

> unchanged over 5 minutes of virtual time

New:

> unchanged over 5 minutes of real time

**COR-301** (pass_criteria, round 2), from decision 49:

Old:

> pushed through a member node:

New:

> pushed through a standby controller (a worker answers `403`, decision 49):

**COR-312** (pass_criteria, round 2), from decision 53:

Old:

> In-process cluster with 3 machines, simulated clock.

New:

> In-process cluster with 3 machines, real clock.

**COR-312** (pass_criteria, round 2), from decision 53:

Old:

> (3) Remove the handler app: slot 1's running pod keeps running; stop then start the app: slot 1 stays pending

New:

> (3) Remove the handler app: the running pod of the app declared after it (external backing, see (2)) keeps running while the local slots of the first app are untouched; stop then start that later app: its pod stays pending

</details>

### Daemon: edge cases (`docs/testing/daemon/rubrics/edge_cases.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| EDGE-201 (pass_criteria) | yes | expires_in values written as strings (`"15m"`, `"0s"`), an injected clock | expires_in as integer milliseconds, strings are invalid, real clock | 58a and 58b | docs/api/v2.md section 11 rows `POST /v2/tokens` and `POST /v2/machines:invite` (`expires_in` 900000, integer); DECISIONS 58b |
| EDGE-201 (pass_criteria) | yes | boundaries at 14:59 / 15:01 and 9:59 / 10:01 on an injected clock | 2 s expiries in process; the 15 and 10 minute boundaries stay as a live step | 58b and 58e | DECISIONS 58b, 58e; no clock hook in the daemon (wave9-handoff) |
| EDGE-202 (specification) | yes | `None` or an empty collection | an empty collection written `{}`, `[]` or omitted; `None` is the SDK's spelling | 58a | docs/api/v2.md section 7 and 7.1 field table (`env` is an object with default `{}`); wave9-handoff (the wire sends `{}`, never `null`) |
| EDGE-205 (specification) | yes | refuses and names the migration instructions | refuses and names the 1.0.0 data format; no migration exists | decision 22 | DECISIONS 22 ("A 1.0.0 data directory is refused with a clear message") |
| EDGE-205 (pass_criteria) | yes | exits non-zero naming the migration | exits non-zero naming the 1.0.0 data format | decision 22 | DECISIONS 22 |
| EDGE-301 (pass_criteria) | yes | simulated clock | real clock, timers shortened by configuration | 58b | DECISIONS 58b |
| EDGE-302 (specification) | yes | refusal in under 10 s (specification) and 5 s (pass criteria) | one bound: under 5 s | 58a | the record gave 5 s in its pass criteria and 10 s in its specification; the stricter bound holds |
| EDGE-302 (pass_criteria) | yes | under 10 s | under 5 s | 58a | same |
| EDGE-302 (pass_criteria) | yes | simulated clock | real clock | 58b | DECISIONS 58b |
| EDGE-304 (pass_criteria) | yes | (a) image pull fails with no room; simulated clock; 150 s | (a) a placed pod with a failing pull raises no event; real clock; five graces | 58a and 58b | plans/1.1.0/cluster/machines/autoscaling.md ("pods pending for other reasons (image pull failures, ...) are not counted"); DECISIONS 58b |
| EDGE-304 (pass_criteria) | yes | (g) image becomes pullable while no room exists: an event within grace plus 1 s | (g) a pod with a failing pull is already placed; counting starts when it waits for room | 58a | same |
| EDGE-005 (specification) | yes | `nca machine leave ID` | `nca machine leave` (socket) and `nca machine remove ID` (remote) | 58a | daemon/src/cli/args.rs `MachineCmd` (`Leave` without an id; `Remove { id, force }`); DECISIONS (API and CLI) |
| EDGE-005 (specification) | yes | `nca machine leave ID --force` | `nca machine remove ID --force` | 58a | daemon/src/cli/args.rs `MachineCmd` |
| EDGE-005 (pass_criteria) | yes | leave and leave --force, each through the socket and the remote endpoint | leave through the socket; remove and remove --force through the remote endpoint | 58a | daemon/src/cli/args.rs `MachineCmd` |
| EDGE-024 (specification) | yes | a shrink and a growth beyond the free disk are both `conflict` | a shrink is `invalid`; a growth beyond the free disk is `conflict` | 58a | docs/api/v2.md section 7.1 (`volumes["<path>"]`: shrinking `size` is invalid) and section 11.5 (growth beyond free disk is `409 conflict`) |
| EDGE-024 (pass_criteria) | yes | each answered `conflict` | the two shrinks `invalid`, the growth beyond the free disk `conflict` | 58a | docs/api/v2.md sections 7.1 and 11.5 |
| EDGE-013 (specification, round 2) | yes | domains compared case-insensitively | a route domain with capital letters is `invalid` (`must be lowercase`), never `conflict` | 58a | docs/api/v2.md section 7.1; the daemon's route validation |
| EDGE-013 (pass_criteria, round 2) | yes | a route differing only in domain case | a route whose domain differs from `a.test` only in case: `invalid` at `routes[0].domain`, `must be lowercase`, not `conflict` | 58a | docs/api/v2.md section 7.1 |
| EDGE-303 (specification, round 2) | yes | (no sentence for a reachable voter) | a reachable voter that holds no pod is removed through a membership change when the voters left are a reachable majority; `force` does not change that | 58a | DECISIONS 67; docs/api/v2.md section 11.4; daemon/src/api/v2/machines.rs, daemon/src/cluster/mod.rs (`quorum_guard`, VoterTask promotes a caught-up standby) |
| EDGE-303 (pass_criteria, round 2) | yes | (a) all voters up: remove(voter) with force is refused when it would leave fewer than a majority reachable | (a) all voters up, the voter holds no pod: remove(v3, force=True) is accepted and v3 leaves `voter_ids` within 30 s; the cluster accepts writes within 5 s; the refusal case is (b) | 58a | DECISIONS 67; daemon/tests/v2_machines.rs and v2_membership.rs; daemon/src/cluster/mod.rs |

<details><summary>Exact text changed in this file</summary>

**EDGE-201** (pass_criteria), from map u2:

Old:

> In-process cluster with an injected clock. Matrix of 5 scopes times `expires_in` in {omitted, `"15m"`, `"1h"`, `"0s"`, `"-5m"`, `"abc"`}

New:

> In-process cluster on the real clock. Matrix of 5 scopes times `expires_in` (integer milliseconds on the wire) in {omitted, 900000, 3600000, 0, -300000, `"abc"` and `"15m"` (strings are not integers: `invalid`)}

**EDGE-201** (pass_criteria), from map u2:

Old:

> Default worker token: a join at 14 min 59 s succeeds once, a second join with the same token is refused and `uses_left == 0`, a fresh default token used at 15 min 01 s is refused; a `max_uses=3` token enrols 3 machines and refuses the 4th. An `admin` key with `expires_in="10m"` works at 9 min 59 s and is refused at 10 min 01 s.

New:

> Default worker token: a join succeeds once, a second join with the same token is refused and `uses_left == 0`, and a default token reports `expires_at` exactly `created_at` + 900000 ms; a worker token with `expires_in` 2000 is accepted 1 s after issue and refused 2.5 s after issue; a `max_uses=3` token enrols 3 machines and refuses the 4th. An `admin` key with `expires_in` 2000 works at 1 s and is refused at 2.5 s. Live run on the Docker machines (real clock): a join at 14 min 59 s with a default token succeeds once, a fresh default token used at 15 min 01 s is refused, and an `admin` key with `expires_in` 600000 works at 9 min 59 s and is refused at 10 min 01 s.

**EDGE-202** (specification), from map u2:

Old:

> `None` or an empty collection for `env`, `labels`, `routes`, `volumes` and `handlers`

New:

> an empty collection written as `{}` or `[]`, or omitted, for `env`, `labels`, `routes`, `volumes` and `handlers` (the SDK's `None` becomes the empty collection before the wire)

**EDGE-205** (specification), from map u2:

Old:

> A 1.1.0 daemon started on a data directory written by 1.0.0 without the migration refuses to start, names the migration instructions and leaves the files byte-identical.

New:

> A 1.1.0 daemon started on a data directory written by 1.0.0 refuses to start with a clear message that names the 1.0.0 data format (there is no migration, decision 22) and leaves the files byte-identical.

**EDGE-205** (pass_criteria), from map u2:

Old:

> exits non-zero naming the migration;

New:

> exits non-zero naming the 1.0.0 data format (no migration is offered or run);

**EDGE-301** (pass_criteria), from map u4:

Old:

> In-process 3-node cluster, simulated clock.

New:

> In-process 3-node cluster, real clock with the daemon's timers (`autoscale_interval`, the cooldowns) shortened by configuration; the bounds are the configured values.

**EDGE-302** (specification), from map u4:

Old:

> The refusal names the app and the volume and happens in under 10 s,

New:

> The refusal names the app and the volume and happens in under 5 s,

**EDGE-302** (pass_criteria), from map u4:

Old:

> are both refused in under 10 s with an error naming the app and the volume;

New:

> are both refused in under 5 s with an error naming the app and the volume;

**EDGE-302** (pass_criteria), from map u4:

Old:

> In-process 4-machine cluster, simulated clock, plus a live check

New:

> In-process 4-machine cluster, real clock, plus a live check

**EDGE-304** (pass_criteria), from map u4:

Old:

> In-process cluster, simulated clock, no machine has room for any of the pods. Scenarios each held for 150 s (five times capacity_grace): (a) image pull fails (unauthorized), (b)

New:

> In-process cluster, real clock with `capacity_grace` shortened by configuration, no machine has room for any of the pods except in (a). Scenarios each held for five times capacity_grace (150 s at the default of 30 s): (a) an image whose pull fails (unauthorized) on a machine with room: the pod is placed and holds its room, because a pull failure is only seen after placement, (b)

**EDGE-304** (pass_criteria), from map u4:

Old:

> (g) make the image pullable while no room exists: an event appears within capacity_grace plus 1 s of that moment, not earlier.

New:

> (g) an image that cannot be pulled is only found after placement, so a pod never waits for room with such an image; a pod that starts to wait for room starts counting at that moment (shown by (f)).

**EDGE-005** (specification), from map u6:

Old:

> `nca machine leave ID` for that machine, the only voter, is refused

New:

> `nca machine leave` on that machine (local socket) and `nca machine remove ID` for it (remote endpoint), the only voter, are refused

**EDGE-005** (specification), from map u6:

Old:

> `nca machine leave ID --force` is refused the same way

New:

> `nca machine remove ID --force` is refused the same way

**EDGE-005** (pass_criteria), from map u6:

Old:

> leave and leave `--force`, each through the socket and through the remote endpoint, answer `conflict`

New:

> `nca machine leave` through the socket, and `nca machine remove ID` and `nca machine remove ID --force` through the remote endpoint, answer `conflict`

**EDGE-024** (specification), from map u6:

Old:

> is refused with `conflict` and changes nothing: a `size` below the volume's current declared size (shrinking is rejected, so a size below the bytes the volume holds is refused too), or, for a local volume, a size larger than the free disk of the machine that stores it.

New:

> is refused and changes nothing: a `size` below the volume's current declared size (shrinking is rejected as `invalid` at `volumes[...].size`, so a size below the bytes the volume holds is refused too), or, for a local volume, a size larger than the free disk of the machine that stores it (`conflict`).

**EDGE-024** (pass_criteria), from map u6:

Old:

> plus 1Gi: each answered `conflict`;

New:

> plus 1Gi: the two shrinks are answered `invalid` and the growth beyond the free disk is answered `conflict`;

**EDGE-013** (specification, round 2), from v2.md 7.1:

Old:

> claiming the same domain and path (domains compared case-insensitively) within one app (`invalid`)

New:

> claiming the same domain and path within one app (`invalid`); and, after the sentence on numeric conflicts, this sentence is added: A route domain written with capital letters is refused `invalid` at `routes[i].domain` (`must be lowercase`, v2.md section 7.1), whether or not another route owns the lowercase name; it is never a `conflict`.

**EDGE-013** (pass_criteria, round 2), from v2.md 7.1:

Old:

> a route differing only in domain case,

New:

> a route whose domain differs from `a.test` only in case (refused `invalid` at `routes[0].domain`, `must be lowercase`, not `conflict`),

**EDGE-303** (specification, round 2), from decision 67:

Old:

> and its pods are released. remove() never terminates a VM

New:

> and its pods are released. A reachable voter that holds no pod is removed through a membership change when the voters left are a reachable majority (a caught-up standby, when there is one, is promoted to keep three voters); `force` is for fencing an unreachable machine and does not change that answer. remove() never terminates a VM

**EDGE-303** (pass_criteria, round 2), from decision 67:

Old:

> (a) All voters up: remove(voter) with force by the admin key is refused when it would leave fewer than a majority reachable.

New:

> (a) All voters up, the voter to remove holding no pod: remove(v3, force=True) by the admin key is accepted (the answer says the machine was removed), because the voters left, v1 and v2, are a reachable majority (v2.md section 11.4: a voter leaves through a membership change and is refused only when the quorum would be lost); within 30 s v3 is no longer in `voter_ids` (the cluster has 2 voters, or 3 when a caught-up standby exists and is promoted) and the cluster accepts writes within 5 s of the answer. The refusal case is (b).

</details>

### Daemon: fault tolerance (`docs/testing/daemon/rubrics/fault_tolerance.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| FT-201 (pass_criteria) | yes | 20 seeds | 20 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| FT-202 (pass_criteria) | yes | virtual clock | real clock; the deadline is waited for | 58b | DECISIONS 58b; daemon/src/state/rollout.rs `PROGRESS_DEADLINE_MS` |
| FT-203 (pass_criteria) | yes | virtual clock | real clock | 58b | DECISIONS 58b |
| FT-301 (pass_criteria) | yes | 5 voters, simulated clock, 40 simulated minutes | 3 voters plus 2 standbys, real clock with shortened cooldowns at the same ratios | 58b and 58c | DECISIONS 58b, 58c; daemon/src/cluster/mod.rs (voter target 3) |
| FT-301 (pass_criteria) | yes | rejected proposals observable in the log of rejections | no log of rejections exists; shown by the cooldown and oracle checks | 58a | no event, log or API for autoscaler commits, terms or rejections exists (u5 map, F6) |
| FT-301 (pass_criteria) | yes | simulated 3 nodes, 20 seeds | in-process 3 nodes, 20 seeds, run with NCA_FULL=1 | 58b and 58c | DECISIONS 58b, 58c |
| FT-302 (pass_criteria) | yes | 5 voters, simulated clock, 20 seeds | 3 voters plus 2 standbys, real clock, 20 seeds run with NCA_FULL=1 | 58a, 58b and 58c | DECISIONS 58b, 58c; daemon/src/cluster/mod.rs (voter target 3) |
| FT-302 (pass_criteria) | yes | partition 3 of 5 voters for 10 simulated minutes | cut off 2 of 3 voters for 10 minutes | 58a and 58b | DECISIONS 58b; daemon/src/cluster/mod.rs |
| FT-303 (pass_criteria) | yes | simulated clock | real clock, force time shortened by configuration | 58b and 58c | DECISIONS 58b, 58c |
| FT-304 (pass_criteria) | yes | simulated clock | real clock, reschedule delay shortened | 58b | DECISIONS 58b |
| FT-304 (pass_criteria) | yes | 60 simulated minutes | 60 reschedule delays at a shortened delay | 58b | DECISIONS 58b |
| FT-304 (pass_criteria) | yes | simulated cluster, 30 seeds | in-process cluster, 30 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| FT-305 (pass_criteria) | yes | (a) any handler: 12 attempts with gaps up to 300 s; simulated clock | (a) for an event that keeps retrying while it applies; real clock | 58a and 58b | docs/api/v2.md section 15 ("Other event types: at most 10 attempts"); daemon/src/state/handlers.rs `MAX_ATTEMPTS = 10`; DECISIONS 58b |
| FT-306 (pass_criteria) | yes | 5 voters, simulated clock, 2 simulated hours | 3 voters plus standbys, real clock, 24 settles at a shortened settle | 58a, 58b and 58c | DECISIONS 58b, 58c; daemon/src/cluster/mod.rs |
| FT-307 (pass_criteria) | yes | simulated clock | real clock, settle shortened and times scaled | 58b and 58c | DECISIONS 58b, 58c |
| FT-036 (pass_criteria) | yes | the view age grows by 10 s plus or minus 2 s between calls | the view age grows by the time between the calls, plus or minus 2 s | 58a | the calls are made every 10 s; the elapsed time between two calls is the quantity the age must follow |
| FT-201 (specification, round 2) | yes | the error is `TransportError` or `UnavailableError` | also `UnknownOutcomeError` for a relayed non-repeatable write that was sent and not answered (`504 unknown_outcome`) | 58a | docs/api/v2.md sections 5 and 6.2; daemon relay code (a relayed write is never retried) |

<details><summary>Exact text changed in this file</summary>

**FT-201** (pass_criteria), from map u2:

Old:

> In-process 3-controller cluster, 20 seeds: a client on a follower

New:

> In-process 3-controller cluster, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`; about 40 minutes): a client on a follower

**FT-202** (pass_criteria), from map u2:

Old:

> In-process cluster, fake runtime, virtual clock; plus a live crash-loop run.

New:

> In-process cluster, fake runtime, the cluster's real clock (the 10-minute progress deadline is a constant of the daemon, `PROGRESS_DEADLINE_MS`, and is waited for in real time); plus a live crash-loop run.

**FT-203** (pass_criteria), from map u2:

Old:

> In-process cluster, fake runtime and probe controller, virtual clock, apps of 3 pods.

New:

> In-process cluster, fake runtime and probe controller, the cluster's real clock, apps of 3 pods.

**FT-301** (pass_criteria), from map u5:

Old:

> In-process 5 voters, simulated clock, 20 seeds. App Autoscale(min=1, max=12, rules=[custom external total target 10]); the pushed value alternates between 1000 and 1 every 10 s for 40 simulated minutes (default cooldowns).

New:

> In-process cluster of 3 voters and 2 standby controllers (the voter group never exceeds 3), real clock with the cooldowns shortened by configuration, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`). App Autoscale(min=1, max=12, rules=[custom external total target 10]); the pushed value alternates between 1000 and 1 every 10 s for 40 minutes at the default cooldowns, or at the same ratios when the cooldowns and the alternation are scaled by one factor (the evidence states the seconds used).

**FT-301** (pass_criteria), from map u5:

Old:

> (zero entries from a deposed term accepted, rejected proposals observable in the log of rejections)

New:

> (zero entries from a deposed term accepted: the API exposes neither terms nor rejected proposals, so this is shown by zero cooldown violations and the oracle count read through `apps.status` after each leader fault)

**FT-301** (pass_criteria), from map u5:

Old:

> Also a fault-free run, simulated 3 nodes, 20 seeds:

New:

> Also a fault-free run, in-process 3 nodes, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`):

**FT-302** (pass_criteria), from map u5:

Old:

> In-process 5 voters, simulated clock, 20 seeds. Set capacity_grace 45 s

New:

> In-process cluster of 3 voters and 2 standby controllers, real clock, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`). Set capacity_grace 45 s

**FT-302** (pass_criteria), from map u5:

Old:

> (c) Partition 3 of 5 voters away so the leader loses quorum for 10 simulated minutes with

New:

> (c) Cut off 2 of the 3 voters so the leader loses quorum for 10 minutes (the same number of graces when the grace is shortened by configuration) with

**FT-303** (pass_criteria), from map u5:

Old:

> In-process, simulated clock, 5 nodes, fake cloud where a disk records its single attached instance and rejects writes from a detached instance; 20 seeds that jitter timing by up to 10 s.

New:

> In-process, real clock with the force-detach time shortened by configuration (the times below are written for the default of 5 minutes and scale with it, the bounds in seconds staying as written), 5 nodes, fake cloud where a disk records its single attached instance and rejects writes from a detached instance; 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`) that jitter timing by up to 10 s.

**FT-304** (pass_criteria), from map u5:

Old:

> plus an in-process run with a simulated clock for the long outage.

New:

> plus an in-process run on the real clock with the reschedule delay shortened by configuration for the long outage.

**FT-304** (pass_criteria), from map u5:

Old:

> (60 simulated minutes in-process)

New:

> (60 reschedule delays in-process, at the delay shortened by configuration)

**FT-304** (pass_criteria), from map u5:

Old:

> Simulated cluster, 30 seeds, with a leader kill

New:

> In-process cluster, 30 seeds (the final campaign runs all 30 with `NCA_FULL=1`), with a leader kill

**FT-305** (pass_criteria), from map u5:

Old:

> In-process, simulated clock. (a) Handler exiting 1 for the first 11 attempts then 0:

New:

> In-process, real clock. (a) For an event that is retried while it still applies (`capacity.needed`, `machine.idle`, `volume.*`; every other event type gives up after 10 attempts, v2.md section 15), a handler exiting 1 for the first 11 attempts then 0:

**FT-306** (pass_criteria), from map u5:

Old:

> In-process 5 voters and 3 workers (and a live repeat on 3 voters and 2 workers, one leader kill), simulated clock, 20 seeds. Workers run pods for 2 simulated hours.

New:

> In-process cluster of 3 voters (plus 2 standby controllers) and 3 workers (and a live repeat on 3 voters and 2 workers, one leader kill), real clock with the settle shortened by configuration, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`). Workers run pods for 2 hours of settles (24 settles of 5 minutes at the default, run at the shortened settle).

**FT-307** (pass_criteria), from map u5:

Old:

> In-process, simulated clock, 20 seeds, plus a live run

New:

> In-process, real clock with the settle shortened by configuration (the times below are written for the default settle of 5 minutes and scale with it), 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`), plus a live run

**FT-036** (pass_criteria), from map u6:

Old:

> the view age grows by 10 s, plus or minus 2 s, between calls.

New:

> the view age grows by the time between the two calls, plus or minus 2 s.

**FT-201** (specification, round 2), from v2.md 5 and 6.2:

Old:

> a typed SDK error (`TransportError` or `UnavailableError`);

New:

> a typed SDK error (`TransportError` or `UnavailableError`, and `UnknownOutcomeError` for a non-repeatable write that was relayed to the leader, sent and not answered: a relayed write is never retried by the relay and answers `504 unknown_outcome`, v2.md sections 5 and 6.2);

</details>

### Daemon: idempotency (`docs/testing/daemon/rubrics/idempotency.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| IDM-202 (pass_criteria) | yes | fault injection by the daemon that closes the connection after the commit, 5 seeds | the client loses the response; 5 seeds, 120 runs, NCA_FULL=1 | 58a and 58c | DECISIONS 58a, 58c; `integration-faults` has no after-commit connection hook |
| IDM-203 (pass_criteria) | yes | 20 seeds | 20 seeds, a seed defined, all run with NCA_FULL=1 | 58c | DECISIONS 58c |
| IDM-204 (pass_criteria) | yes | 20 seeds | 20 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| IDM-301 (pass_criteria) | yes | 20 seeds in-process | 20 seeds, a seed defined, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| IDM-302 (pass_criteria) | yes | a resized answer for an older size is ignored | a resized answer with no resize outstanding, or for a superseded request, is ignored | 58a | docs/api/v2.md section 11.5 (`volumes.resized` request is `{}`; an answer that does not match the pending request returns `applied: false`) |
| IDM-302 (pass_criteria) | yes | 30 simulated minutes | 30 minutes, three repeat periods at a shortened `volume_repeat` | 58b | DECISIONS 58b; daemon/src/lib.rs `volume_repeat` |
| IDM-303 (pass_criteria) | yes | 5 voters, simulated clock, fault injection by the workers | 3 voters plus standbys, real clock, the test delivers the reports | 58a, 58b and 58c | DECISIONS 58b, 58c; v2_usage fixtures (`feed`) |

<details><summary>Exact text changed in this file</summary>

**IDM-202** (pass_criteria), from map u2:

Old:

> In-process 3-controller cluster with fault injection that closes the connection after the commit and before the response, 5 seeds.

New:

> In-process 3-controller cluster, 5 seeds (a seed fixes the client's delays and the order of the write kinds; the final campaign runs all 5 with `NCA_FULL=1`). The response is lost by the client closing the connection before it reads the answer; the retry is sent after the commit is seen in the state (the daemon has no after-commit fault hook, and to the daemon a client that never reads the answer is a lost response).

**IDM-203** (pass_criteria), from map u2:

Old:

> In-process 3-controller cluster, fake runtime, 20 seeds.

New:

> In-process 3-controller cluster, fake runtime, 20 seeds (a seed fixes the order of the controllers and of the clients; the final campaign runs all 20 with `NCA_FULL=1`).

**IDM-204** (pass_criteria), from map u2:

Old:

> In-process 3-controller cluster, 20 seeds. (1)

New:

> In-process 3-controller cluster, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`). (1)

**IDM-301** (pass_criteria), from map u5:

Old:

> then a live run on 3 machines, 20 seeds in-process.

New:

> then a live run on 3 machines, 20 seeds in-process (the final campaign runs all 20 with `NCA_FULL=1`; a seed fixes the order of the controllers and the timing of the concurrent rounds).

**IDM-302** (pass_criteria), from map u5:

Old:

> (c) A resized answer for an older size and a detached answer sent while the disk is attached are ignored.

New:

> (c) A resized answer sent when no resize is outstanding (the answer carries no size; an answer to a resize request that a later growth superseded is ignored as well) and a detached answer sent while the disk is attached are ignored.

**IDM-302** (pass_criteria), from map u5:

Old:

> 30 simulated minutes later no further volume.create;

New:

> 30 minutes later (three `volume_repeat` periods; shortened by configuration in process) no further volume.create;

**IDM-303** (pass_criteria), from map u5:

Old:

> In-process, 5 voters and 3 workers, simulated clock of 2 hours with settles every 5 minutes, 20 seeds. Fault injection duplicates 30 % of reports,

New:

> In-process, 3 voters (plus 2 standby controllers) and 3 workers, real clock with the settle shortened by configuration (2 hours of settles every 5 minutes = 24 settles, run at the shortened settle), 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`). The test delivers the workers' reports to the leader with the sequence rules of a worker (the daemon's worker cannot be told to duplicate), duplicates 30 % of reports,

</details>

### Daemon: performance (`docs/testing/daemon/rubrics/performance.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| PERF-024 (specification, round 2) | no | `nca cluster backup FILE` on a plain member | `nca cluster backup -o FILE` on a standby controller (a worker keeps no cluster state) | 58a | DECISIONS 33; daemon/src/cli/args.rs (`-o`); daemon/src/api/v2/local.rs (a worker's socket answers `unavailable`) |
| PERF-024 (pass_criteria, round 2) | no | 3 voters and 1 plain member | 3 voters and 1 standby controller | 58a | DECISIONS 33 |

<details><summary>Exact text changed in this file</summary>

**PERF-024** (specification, round 2), from decision 33:

Old:

> `nca cluster backup FILE` on a plain member

New:

> `nca cluster backup -o FILE` on a standby controller (a worker keeps no cluster state, decision 33)

**PERF-024** (pass_criteria, round 2), from decision 33:

Old:

> Live cluster of 3 voters and 1 plain member

New:

> Live cluster of 3 voters and 1 standby controller

</details>


### Daemon: recovery (`docs/testing/daemon/rubrics/recovery.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| REC-201 (pass_criteria) | yes | virtual clock | real clock; the outage stays 3 h 20 min | 58b | DECISIONS 58b |
| REC-201 (pass_criteria) | yes | 20 seeds | 20 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| REC-202 (pass_criteria) | yes | 20 seeds | 20 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| REC-202 (pass_criteria) | yes | 50 seeds | 50 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| REC-301 (pass_criteria) | yes | hash identically at the same applied index | hash identically once all controllers have applied the same entries | 58a | docs/api/v2.md (no applied-index field in any response) |
| REC-026 (specification, round 2) | no | `nca cluster backup FILE` | `nca cluster backup -o FILE` | 58a | daemon/src/cli/args.rs |
| REC-202 (specification, round 2) | yes | with any voter or member as the node the watcher reconnects to | with any controller, voter or standby; a worker answers `403` | 58a | DECISIONS 49 |
| REC-202 (pass_criteria, round 2) | yes | 2 non-voting members | 2 standby controllers | 58a | DECISIONS 49 |

<details><summary>Exact text changed in this file</summary>

**REC-201** (pass_criteria), from map u2:

Old:

> In-process cluster, virtual clock: crons

New:

> In-process cluster, the cluster's real clock (the 3 h 20 min outage is waited for in real time): crons

**REC-201** (pass_criteria), from map u2:

Old:

> Leader kill at an occurrence boundary, 20 seeds: at most 1 run per occurrence.

New:

> Leader kill at an occurrence boundary, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`): at most 1 run per occurrence.

**REC-202** (pass_criteria), from map u2:

Old:

> In-process 3-controller cluster, 20 seeds, retention shortened in the test configuration.

New:

> In-process 3-controller cluster, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`), retention shortened in the test configuration.

**REC-202** (pass_criteria), from map u2:

Old:

> Also, simulated cluster of 3 voters and 2 members, 50 seeds:

New:

> Also, in-process cluster of 3 voters and 2 non-voting members, 50 seeds (the final campaign runs all 50 with `NCA_FULL=1`):

**REC-301** (pass_criteria), from map u5:

Old:

> hash identically on all controllers at the same applied index;

New:

> hash identically on all controllers once every controller has applied the same entries (no write in flight; the API exposes no applied index);

**REC-026** (specification, round 2), from the CLI form:

Old:

> `nca cluster backup FILE`

New:

> `nca cluster backup -o FILE`

**REC-202** (specification, round 2), from decision 49:

Old:

> This holds with any voter or member as the node the watcher reconnects to.

New:

> This holds with any controller, voter or standby, as the node the watcher reconnects to (a worker answers every `/v2` call `403 forbidden`, decision 49).

**REC-202** (pass_criteria, round 2), from decision 49:

Old:

> 2 non-voting members,

New:

> 2 standby controllers (a worker cannot be the node the watcher reconnects to: it answers `403`, decision 49),

</details>

### Daemon: resource management (`docs/testing/daemon/rubrics/resource_management.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| RES-202 (pass_criteria) | yes | 12 minutes of virtual time | 12 minutes of real time | 58b | DECISIONS 58b |
| RES-301 (specification) | yes | handler and surge pods are part of allocated | handler runs count while they run; the reserved room is off allocatable | 58a | docs/api/v2.md section 9 (`Machine.resources.allocatable` subtracts the system reservation and, on controllers, the handler reservation); plans/1.1.0/cluster/machines.md line 25 |
| RES-302 (pass_criteria) | yes | simulated clock | real clock, grace and repeat shortened and times scaled | 58b and 58c | DECISIONS 58b, 58c |
| RES-303 (specification) | yes | reserved as part of allocated | reserved by subtracting it from allocatable | 58a | docs/api/v2.md section 9 (allocatable subtracts the handler reservation on controllers); plans/1.1.0/cluster/machines.md line 25 |
| RES-303 (pass_criteria) | yes | allocated up by 0.5 cpu and 256Mi on each controller | allocatable and available down by that on each controller; allocated unchanged | 58a | same |
| RES-301 (specification) | yes | `GET /v2/resources` | `GET /v2/cluster/resources` | 58a | docs/api/v2.md section 11 (`GET /v2/cluster/resources`, line 713) |
| RES-301 (pass_criteria) | yes | `GET /v2/resources` | `GET /v2/cluster/resources` | 58a | docs/api/v2.md section 11 (line 713) |

<details><summary>Exact text changed in this file</summary>

**RES-202** (pass_criteria), from map u2:

Old:

> Sampled every 100 ms over 12 minutes of virtual time:

New:

> Sampled every 100 ms over 12 minutes of real time:

**RES-301** (specification), from map u5:

Old:

> (starting, running, draining, handler and surge pods included)

New:

> (starting, running, draining and surge pods, and handler runs while they run; the room reserved for handlers is taken off `allocatable` on controllers and is not counted in allocated)

**RES-302** (pass_criteria), from map u5:

Old:

> In-process cluster, simulated clock, 3 voters and 2 workers, 20 seeds that move event times by up to 5 s

New:

> In-process cluster, real clock with `capacity_grace` and `capacity_repeat` shortened by configuration (the script's times scale with them), 3 voters and 2 workers, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`) that move event times by up to 5 s

**RES-303** (specification), from map u5:

Old:

> (as part of its allocated resources, whether or not a run is going)

New:

> (subtracted from the controller's `allocatable`, whether or not a run is going)

**RES-303** (pass_criteria), from map u5:

Old:

> machines.resources shows allocated up by exactly 0.5 cpu and 256Mi on each controller and 0 on the worker, and it is released after the app is removed;

New:

> machines.resources shows allocatable and available down by exactly 0.5 cpu and 256Mi on each controller and unchanged on the worker (allocated unchanged), and they are back after the app is removed;

**RES-301** (specification), from map u5:

Old:

> still adds up (`GET /v2/resources`, `nca cluster resources`

New:

> still adds up (`GET /v2/cluster/resources`, `nca cluster resources`

**RES-301** (pass_criteria), from map u5:

Old:

> every field of `GET /v2/resources` equals

New:

> every field of `GET /v2/cluster/resources` equals

</details>

### Daemon: scalability (`docs/testing/daemon/rubrics/scalability.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| SCA-006 (specification, round 2) | no | `nca cluster backup FILE` | `nca cluster backup -o FILE` | 58a | daemon/src/cli/args.rs |

<details><summary>Exact text changed in this file</summary>

**SCA-006** (specification, round 2), from the CLI form:

Old:

> `nca cluster backup FILE`

New:

> `nca cluster backup -o FILE`

</details>


### Daemon: security (`docs/testing/daemon/rubrics/security.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| SEC-202 (pass_criteria) | yes | 20 seeds | 20 seeds, run with NCA_FULL=1 | 58c | DECISIONS 58c |
| SEC-004 (specification, round 2) | yes | prints an error naming the fingerprint mismatch and writes no certificate or cluster key to disk | prints an error that refuses the peer, says it presented a certificate from another cluster CA, and stores no key or certificate of the impostor; its own freshly generated private key is the one file it writes before the first dial | 58a | daemon/src/cluster/mod.rs (the refusal message and the order of writes: `keys::KEY` is written before the first dial) |
| SEC-004 (pass_criteria, round 2) | yes | the joiner's `/var/lib/nca` holds no certificate or key | the error says the peer presented a certificate from another cluster CA; the joiner stores no cluster certificate or key of the impostor (its own private key may be there; no machine id, CA, worker CA, data key or certificate is) | 58a | daemon/src/cluster/mod.rs |
| SEC-202 (pass_criteria, round 2) | yes | plus 2 members | plus 2 workers, which answer `403` | 58a | DECISIONS 49; docs/api/v2.md section 11.13 |

<details><summary>Exact text changed in this file</summary>

**SEC-202** (pass_criteria), from map u2:

Old:

> In-process 3-controller cluster plus 2 members, 20 seeds, with one resource

New:

> In-process 3-controller cluster plus 2 members, 20 seeds (the final campaign runs all 20 with `NCA_FULL=1`), with one resource

**SEC-004** (specification, round 2), from the message and the key stored:

Old:

> prints an error naming the fingerprint mismatch, exits non-zero and writes no certificate or cluster key to disk.

New:

> prints an error that refuses the peer and says it presented a certificate from another cluster CA (the check is by the pinned fingerprint, and the message says the join token does not belong to this cluster), exits non-zero and stores no cluster certificate or key of the impostor: the only key it writes before its first dial is its own freshly generated private key, and no machine id, CA, worker CA, data key or certificate is written.

**SEC-004** (pass_criteria, round 2), from the message and the key stored:

Old:

> the joiner's `/var/lib/nca` holds no certificate or key,

New:

> the error says the peer presented a certificate from another cluster CA, no cluster certificate or key of the impostor is stored in the joiner's `/var/lib/nca` (its own private key, made before its first dial, may be there; no machine id, CA, worker CA, data key or certificate is),

**SEC-202** (pass_criteria, round 2), from decision 49:

Old:

> plus 2 members,

New:

> plus 2 workers (a worker answers every `/v2` call `403 forbidden`, with or without a key, decision 49),

</details>

### SDK: compatibility (`docs/testing/sdk/python/rubrics/compatibility.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| PYCMP-002 (pass_criteria) | yes | code and request_id equal those of a curl request | code and status equal those of a curl request; request_id equals that of the answer the SDK received | 58a | docs/api/v2.md section 5 (error envelope: `request_id`) |
| PYCMP-002 (specification) | yes | `unknown_outcome` always maps to UnknownOutcomeError | UnknownOutcomeError only for non-repeatable writes; reads and repeatable writes give TransportError | 58a | docs/api/v2.md section 6.2 (retry budget table: repeatable and non-repeatable writes) |
| PYCMP-004 (pass_criteria) | yes | `pip list` shows pip and the SDK only | same, with setuptools allowed on 3.11 where ensurepip installs it | 58a | measured: a 3.11 venv lists pip and setuptools, a 3.14 venv pip only (u8 map); the SDK declares no dependency |
| PYCMP-008 (pass_criteria) | yes | a build that leaves py.typed out of the package data fails the list comparison | the same list comparison fails against a wheel without py.typed | 58d | DECISIONS 58d |

<details><summary>Exact text changed in this file</summary>

**PYCMP-002** (pass_criteria), from map u8:

Old:

> `code` and `request_id` equal those of the same request sent with `curl`.

New:

> `code` and `status` equal those of the same request sent with `curl`, and the exception's `request_id` equals the request id of that very answer (the body field and the `X-Request-Id` header of the answer the SDK received; every request has its own id, so a second request cannot share it).

**PYCMP-002** (specification), from map u8:

Old:

> `unknown_outcome` to UnknownOutcomeError.

New:

> `unknown_outcome` to UnknownOutcomeError for non-repeatable writes (`runs.trigger`, `secrets.rotate`, `apps.rollback`, `apps.restart`); a read or a repeatable write whose retries end on `unknown_outcome` or without an answer raises `TransportError`.

**PYCMP-004** (pass_criteria), from map u8:

Old:

> `pip list` shows pip and the SDK only;

New:

> `pip list` shows pip and the SDK only (on 3.11 `ensurepip` also installs `setuptools`; it is not a dependency of the SDK, whose metadata lists no `Requires-Dist`, and it is allowed there);

**PYCMP-008** (pass_criteria), from map u8:

Old:

> Negative control: a build that leaves `py.typed` out of the package data fails the list comparison.

New:

> Negative control: the same list comparison, run against a wheel from which `py.typed` was removed, fails.

</details>

### SDK: correctness (`docs/testing/sdk/python/rubrics/correctness.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| PYCOR-013 (pass_criteria) | yes | a counting TCP proxy that logs each request and its limit | a counting TCP proxy counts connections; requests and limit are counted in the client's transport | 58a | docs/api/v2.md section 3 (the key carries the cluster CA and the SDK trusts that CA only) |
| PYCOR-006 (pass_criteria) | yes | the 20 valid documents are sent raw and are not answered invalid | the 20 valid documents are sent with disposable ids that the test removes afterwards | 58a | docs/api/v2.md (no dry-run flag exists on `apps:deploy`) |
| PYCOR-024 (specification) | yes | uses the random secret as bearer | uses the whole key string as the bearer | 58a | docs/api/v2.md section 3.2 ("Presentation: `Authorization: Bearer nca_v1.<meta>.<secret>`") |
| PYCOR-025 (pass_criteria) | yes | a table of 130 cases | case tables holding at least 130 cases | 58a | tests keep several tables (u8 map); the count stays |
| PYCOR-026 (pass_criteria) | yes | a table of 150 cases | case tables holding at least 150 cases | 58a | tests keep several tables (u8 map); the count stays |
| PYCOR-027 (pass_criteria) | yes | a table of 150 cases | case tables holding at least 150 cases | 58a | tests keep several tables (u8 map); the count stays |
| PYCOR-033 (pass_criteria) | yes | against a daemon build that lacks a feature the call raises UnavailableError and apps.list() and the revision are unchanged | on the scripted endpoint the failed deploy is followed by no further write; no daemon build lacks a feature | 58a | plan pages autoscaling.md, usage.md, webhooks.md, prices.md (every listed feature is implemented) |
| PYCOR-039 (pass_criteria) | yes | a build that drops max_age from the body | a build that drops max_age from the declaration | 58a, 58d | docs/api/v2.md section 7.1 (`max_age` in the scale rule) and section 11 (push body: name, value, pod_id, timestamp) |

<details><summary>Exact text changed in this file</summary>

**PYCOR-013** (pass_criteria), from map u8:

Old:

> a counting TCP proxy that logs each request and its `limit`:

New:

> a counting TCP proxy that counts the connections, with each request and its `limit` counted on the client side (the test instruments the transport's send; TLS passes through the proxy because the key's CA signs the controller certificate):

**PYCOR-006** (pass_criteria), from map u8:

Old:

> the 20 are accepted locally and not answered `invalid`;

New:

> the 20 are accepted locally and, sent with disposable ids that the test removes afterwards, not answered `invalid`;

**PYCOR-024** (specification), from map u8:

Old:

> uses the random secret as bearer.

New:

> uses the whole key string (`nca_v1.<meta>.<secret>`) as the bearer.

**PYCOR-025** (pass_criteria), from map u8:

Old:

> A table of 130 cases (

New:

> Case tables (their union in the tests) holding at least 130 cases, each run in-process and through the endpoint (

**PYCOR-026** (pass_criteria), from map u8:

Old:

> A table of 150 cases (

New:

> Case tables (their union in the tests) holding at least 150 cases, each run in-process and through the endpoint (

**PYCOR-027** (pass_criteria), from map u8:

Old:

> A table of 150 cases (

New:

> Case tables (their union in the tests) holding at least 150 cases, each run in-process and through the endpoint (

**PYCOR-033** (pass_criteria), from map u9:

Old:

> Against a daemon build that lacks one of these features, if any: the same call raises `UnavailableError` and `apps.list()` and the revision are unchanged after the failed deploy.

New:

> On the scripted endpoint, the failed autoscaled deploy is followed by no request other than the attempts of that deploy (no second write), and the same call raises `UnavailableError`; a daemon build that lacks one of these features does not exist in 1.1.0, so the clause is shown on the scripted endpoint only.

**PYCOR-039** (pass_criteria), from map u9:

Old:

> Negative control: a build that drops `max_age` from the body lets stale samples scale down and fails.

New:

> Negative control: a build that drops `max_age` from the declaration (`scale.rules[i].max_age`, sent in integer milliseconds) lets stale samples scale down and fails.

</details>

### SDK: edge cases (`docs/testing/sdk/python/rubrics/edge_cases.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| PYEDGE-004 (specification) | yes | numeric seconds and Duration strings are accepted for timeout and expires_in | numeric seconds only for timeout; expires_in takes Duration strings only | 58a | docs/api/v2.md section 1 (conventions: durations: numeric seconds for `Timeout` only) |

<details><summary>Exact text changed in this file</summary>

**PYEDGE-004** (specification), from map u9:

Old:

> (numeric seconds and `Duration` strings are accepted)

New:

> (`timeout` accepts numeric seconds and `Duration` strings; `expires_in` accepts `Duration` strings only)

</details>

### SDK: fault tolerance (`docs/testing/sdk/python/rubrics/fault_tolerance.csv`)

No change.

### SDK: security (`docs/testing/sdk/python/rubrics/security.csv`)

| id | launch blocker | what the criterion said | what it says now | rule | source checked |
| --- | --- | --- | --- | --- | --- |
| PYSEC-010 (specification) | yes | a join token used as api_key: every call raises AuthenticationError or ForbiddenError | the constructor refuses the value; as a raw bearer every call is refused by the daemon | 58a | docs/api/v2.md section 3.2 (key form `nca_v1.<meta>.<secret>`) and section 11.6 (join token value `ncaj_...`); decision 41 |
| PYSEC-010 (pass_criteria) | yes | join tokens as api_key fail on 10 calls each | the constructor refuses with 0 requests; as a raw bearer each token fails on 10 calls (live) | 58a | same as above |

<details><summary>Exact text changed in this file</summary>

**PYSEC-010** (specification), from map u9:

Old:

> A join token (`join-as-worker` or `join-as-controller`) used as `api_key` cannot administer the cluster: every call raises `AuthenticationError` or `ForbiddenError`.

New:

> A join token (`join-as-worker` or `join-as-controller`) cannot administer the cluster: its value (`ncaj_...`) is not an `nca_v1` key, so `Cluster(endpoint, api_key=<join token value>)` raises `ValidationError` before any request and without echoing the value; sent on the wire as a bearer by a raw client, every call is answered `unauthenticated` or `forbidden`.

**PYSEC-010** (pass_criteria), from map u9:

Old:

> A `join-as-worker` and a `join-as-controller` token used as `api_key` fail on 10 calls each.

New:

> A `join-as-worker` and a `join-as-controller` token passed as `api_key` raise `ValidationError` from the constructor with 0 requests and no echo of the value; sent as a bearer by a raw HTTP client (live step), each token fails on 10 calls with `unauthenticated` or `forbidden`.

</details>

## Rewords proposed and refused

Each row is a proposal, or the part of a proposal, that was not applied. Where only a part was refused, the rest is in the tables above.

| id | proposal | why refused |
| --- | --- | --- |
| COR-202 | Replace "10 seeds" by "10 rounds on one cluster" | Lowers the number of clusters from 10 to 1 because the in-process cluster has no seed. A cluster per seed can be built, so the count stays (58c). Only the word seed is now defined. |
| COR-205 | Name a "simulated leader clock" (`crons::simulated_occurrences`) as the clock | 58b allows only the real clock with shortened timers; the product has no clock hook and the function is not in the product tree. The wording of 58b is used instead. |
| COR-207 | Replace "the leader's committed entry count for the deploy is 1" by "the cluster revision advances by exactly one" | The specification says one Raft commit; the revision step is only one view of it and the proposal drops the commit count. The product has a Raft log, so counting its entries is a harness job, not a missing mechanism (58a does not apply). Both checks stay; the record stays PARTIAL_PASS until the count is read. |
| COR-209 | Replace "within 5 s" by "within 6 s in the resolver table (in process) and 5 s of the table change on the wire (live)" | The 5 s bound is a product guarantee. A test that measures 6 s has found a delay or a measurement gap, not a different guarantee; 58b widens only for the harness's resolution and 1 s is not that. Settled by decision 66 in round 2: the 5 s runs from the moment `apps.pods` reads the pod `ready: false`, which answers the tester's real problem (3 failed ready probes at 5 s); the bound itself stays 5 s. |
| COR-210 | Replace "50 seeds with a fake clock" by "apps of 1 to 6 pods in one cluster, 200 ms sampling, real clock" | The seed count stays (58c): 50 seeds is reachable by a seeded test. Only the fake clock changes (58b). |
| COR-211 | (a) Replace "polled every 100 ms for 11 minutes never returns `ready`; `wait_ready` raises `DeploymentFailedError`" by 50 s of polling and a halted rollout reading `failed` within 150 s | Eleven minutes of real polling is one test of 11 minutes; nothing makes it unreachable, and the ignored 10-minute test in `v2_deploy.rs` already shows the way. The deadline crossing is the point of (a). The 11 minutes stay, run in the final campaign. |
| COR-216 | (7) Replace "20 seeds in parallel, real clock, 12 minutes" by "one cluster, one window of a few minutes" | Lowers 20 seeds to 1 and 12 minutes to a few to fit a time budget (58c). Only the note that the final campaign runs the full count is added. |
| CON-201 | Replace "1,000 rounds per seed" by "20 seeds of 8 clients and 200 rounds", and "200 rounds per seed" by "100 + 100 rounds" | Both counts fit a time budget only (58c). The counts stay; the criterion now says the final campaign runs them with `NCA_FULL=1`. |
| EDGE-202 | Add that a `null` for such a field is `400 invalid` (v2.md 7.1) | Not applied: v2.md 7.1 does not say that a `null` collection is `invalid`; the document only types `env` as an object with default `{}`. The sentence is left out until the wire says it. |
| EDGE-203 | Keep two causes in process (repeated id, unreachable registry) and move the missing tag to the live run | This is the 1.0.0 defect that BETA-BLOCKERS lists under EDGE-203 (an unresolvable image left pods Pending). A fake registry that answers not-found is a harness job; the product has the path (v2.md section 8: `invalid` at `pod_spec.image`). The three causes stay in process. |
| IDM-202 | Replace the 120 seeded runs by 45 deterministic runs (7 kinds x 3 controllers x 2 variants + 3) | The 5 seeds and the 8 kinds x 3 controllers = 120 runs stay (58c); a seeded run of 120 is reachable. Only the way the response is lost is corrected. |
| IDM-203 | One pass with a fixed order of controllers and clients instead of 20 seeds | Lowers a seed count without a physical limit (58c). Order and timing of the five clients is the random input of (2) and (3). |
| IDM-204 | 5 seeds for 20; the unconfirmed value refused on `/v2/info` and at enrolment instead of "every admin route" | The seed count is cut for time (58c). The route sweep drops a stated demand: the table of admin routes can be walked by a test (the SEC-202 matrix does it), so "every admin route" stays. |
| FT-201 | 6 seeds for 20 (or let the run take the 20 seeds) | 6 seeds is a time cut (58c). The tester's own alternative is the one taken: the final campaign runs the 20 seeds. |
| FT-202 | Report `failed` within 20 s of a deadline "read from the daemon configuration"; (d) and (e) live only | The deadline is a constant, not configuration, so it cannot be read or shortened. The boundaries 9 min 30 s and 10 min 30 s stay as written and are waited for in real time (in process or in the live run). |
| FT-203 | (a) "for 110 s: no pod is restarted, except that a pod may be restarted a few seconds before the others reach their third failure" | It cuts 10 minutes to 110 s for time and allows a restart while all pods fail, which is the behaviour the record forbids (plan pod_spec.md: if all fail together they are pulled from traffic and left running; decision 11). If a pod restarts early the product has a defect; the record must show it. 10 minutes of real time is reachable. |
| REC-201 | Outage of 130 s, hourly cron live only, replay detected by 2 missed occurrences, 5 seeds | An outage of 3 h 20 min is long but reachable in real time, and the negative control needs at least 100 missed occurrences; shortening it to 2 minutes removes the control. The seeds are cut for time (58c). Listed for the owner as a long real-time run. |
| REC-202 | 2 seeds of 3,000 events for 20 of 5,000, and 2 seeds for 50 | Sample sizes cut for time (58c). Each seed holds a cluster for 40 s, which is reachable. |
| SEC-202 | One run of the matrix because it is deterministic and seeds add nothing | A seed count is lowered only when it is physically out of reach (58c); 20 runs of a matrix are not. |
| RES-202 | 60 s of sampling, state `pending` at 60 s, the 10-minute deadline checked live | The point of 12 minutes is to cross the 10-minute progress deadline (decision 12: a surge pod without room does not count toward it). One 12-minute real-time run is reachable; 60 s does not show it. |
| COR-304 | Check the mapping of `uname -m` on one amd64 and one arm64 host in the live run, or by a unit test of `facts::normalize_arch` | RULES forbid unit tests. The criterion needs injected host probes or an arm64 host; the product has no injection through `/v2` and this project has no arm64 host. By 58e it stays as written, the record is PARTIAL_PASS and is listed for the owner. |
| COR-306 | Replace "placed within three scheduler passes after room appears" by "within 5 s after the pod that held the room was removed" | The bound counts from the moment room appears, not from the removal request; the test must start its clock when the machine reports the pod gone. 5 s instead of three passes widens the bound for the test's own method, not for the harness's resolution (58b). |
| COR-308 | Exactly one event 29 to 34.5 s after `pending_since`, and `pending_since` from 2 s before to 3 s after the first pending sighting | Only the second precision of the wire forces a wider bound, and that is 1 s per reading (2 s in all). The rest (up to 4.5 s late, 3 s after the sighting) comes from the shortage task's own tick, a product timing; it would make the record pass a latency the record does not allow. |
| COR-309 | Hold one further minute in process and leave the 60-minute tail to the live run | The tail is counted in idle periods, so it scales with the shortened `idle_after` (12 periods); it is not dropped. The final campaign runs the 60 real minutes with `NCA_FULL=1`. Listed for the owner as a long run. |
| COR-311 | "20 seeds in-process" becomes "one in-process run per behaviour" | The 20 seeds stay (58c); the order of operations and the data can be seeded. |
| CON-301 | Remove "stale placements delivered late by a deposed leader" and "removal reports delayed by 5 s" from the workload; they are state-machine properties for model checks | It drops two criteria the product has to meet. The model checks are retired (RULES: no design review steps) and a missing fault switch is a harness gap, not a missing product mechanism (58a). Both stay; the record stays PARTIAL_PASS until they are injected. |
| CON-302 | Real clock, runs of a few hundred milliseconds, seeded bursts of 8 to 11 events, as many parts as fit the run | Cuts 30 events and runs of 1 to 120 s to what fits a time budget (58c). The real clock is taken; the counts and durations stay. |
| COR-314 | "at most a few seconds later" in place of plus or minus 5 s | The bound stays plus or minus 5 s (the tester's measured +3.5 s is inside it); no looser wording is needed. |
| COR-316 | Local keep: data unchanged at every sample over 150 s instead of 10 minutes | Ten minutes of real time is one wait and is reachable; 58c/58b give no ground to cut it. The tester notes the daemon has no timer on retained data, so the long window only shows that nothing deletes it later; it stays. |
| COR-317 | Show the exact-over-pattern rule on `app.updated` against `app.*` instead of 20 events of each named type | The count stays (58c): 20 volumes and 20 shortages can be produced. Moving the rule to another event type no longer shows the handler types of the record. |
| COR-318 | `web.internal` lists the 2 addresses only on machines whose resolver has the name (a machine lists apps it hosts or may reach) | connections.md says DNS resolves for every app whatever the connections are (name resolution does not grant authorization), so a machine that lacks a name is a defect to look at, not a different guarantee. The criterion stays as written. |
| COR-319 | Harness bound of 250 ms in place of 25 ms per pod interval | 58b widens a bound only as far as the harness's resolution forces and with a number that is shown. Existing tests use 250 ms, which is a habit and not a resolution; the meter reads millisecond event times. The 25 ms stays; a test that measures more is PARTIAL_PASS and the owner sees the gap. |
| COR-320 | Harness bound of seconds for the label change | The 3 s slack is the time the label takes to reach the machine through its view, a product delay and not a harness resolution; the 25 ms stays. |
| COR-321 | Seconds instead of 6 hours, tolerance 250 ms, settle of 1 s | The 25 ms stays and the 6 hours stay as the final-campaign run (58b allows a real clock and shorter timers, not looser bounds). The record stays FAIL while the sizeless shared volume is not charged measured bytes (decision: COR-321 keeps measured bytes). Listed for the owner as a long run. |
| COR-321 | State that a shared volume with no declared size is not charged (v2.md 11.5 says only "declared size") | The plan (cluster/usage.md) charges the declared size or the measured bytes when no size is set. COR-321 keeps "measured bytes"; the open product defect stays open. |
| COR-325 | A 10 s window and the settle granularity as the bound | The 25 ms stays and the 2 hours stay as the final-campaign run (see COR-319). Listed for the owner as a long run. |
| EDGE-303 | Drop (a) "all voters up: remove(voter, force) is refused when it would leave fewer than a majority reachable" | 58 allows no removal of a criterion. The tester is right that (a) could not hold as worded; decision 67 settled it in round 2: (a) is reworded to the product's rule for a reachable voter and (b) keeps the refusal. The drop stays refused. |
| EDGE-307 | Exactness by multiples and tolerance for the split; 49 hours and the exact-midnight stop only on synthetic rows; no clock step | These need a clock hook the product does not have (`usage_clock_offset_ms` cannot place a pod to the millisecond or step the clock). The criterion stays as written, the record is PARTIAL_PASS, and it is listed for the owner. Synthetic rows would show the arithmetic, not the daemon. |
| R-F1 | Counts of seeds and durations that fit five minutes | The real clock with shortened timers is taken (58b). The counts of seeds stay and run with `NCA_FULL=1` in the final campaign (58c); durations are scaled together with the timers, not cut to fit five minutes. |
| R-FT301-1 | Replace "every committed count entry was proposed by the leader of its term; rejected proposals observable; a partitioned old leader keeps proposing for 60 s" by the cooldown check alone | Only the log of rejections is dropped (it does not exist). The guarantee that a deposed leader's proposals change nothing stays, shown through the cooldown and oracle checks, and the 60 s of a partitioned old leader stays. |
| FT-303 | Forced detach "after the machine is declared unreachable plus the force time", bound kill + force time + detection (25 s in the test) | No number the harness forces is given: the measured delay is 2.4 to 2.7 s after the force time, inside the record's plus or minus 10 s, so the 10 s stands. |
| FT-305 | Gaps 1, 2, 4, 8, 16 s with a tolerance of -0.25 s / +3.5 s in process; 32 to 300 s and the 12th attempt live only | The tolerance of 1 s is a product timing (the retry tick), not a harness resolution (58b). The 17 minutes of the whole sequence are reachable on the real clock, in process or in the live run, so nothing moves out of the record. |
| FT-307 | Used usage of a fixed-scale pod is sampled every 30 s, so the bound is one sampling interval times the used cores | The record bounds the loss at one settle interval, which is what a killed worker can lose; a sampling interval is another quantity and the tester gives no reason the settle bound cannot be measured. The record is also on the list of open defects (FT-307, double count), whose reserved criteria stay. |
| FT-307 | Tolerance of 250 ms per pod (`TOL_MS`) in place of 25 ms in total | 250 ms is the habit of the existing tests, not a harness resolution (58b). The bound stays. FT-307 keeps its criteria on the double count (open defect). |
| IDM-301 | One run per step because the steps contain no randomness; the live run dropped or moved to the live suite | The seeds stay (58c); the concurrent rounds through three controllers have timing to vary. The live run stays (58e). |
| IDM-303 | At least 100 duplicate and 50 reordered deliveries on average over the 20 seeds instead of per seed | An average hides a seed with none, and the criterion asks for the count in every seed. The test can assert it per seed (the tester says it is a one-line change); the count stays. |
| REC-301 | The lag bound "at most one settle interval behind real time" is not an observable and is dropped | Not dropped: it can be read (the rows' totals against the oracle at a known time). Only the applied-index wording is corrected. |
| RES-302 | At least 50 scheduler passes in a quiet window of 5 s | The passes are not counted by the API but the window is: the quiet window is made long enough for 80 passes at the pass period (8 s at 100 ms). A count is not lowered for the test's own window (58c). |
| SEC-303 | "After a deploy that changes the pod spec and after a controller restart in process, and after a drain live" instead of "after restarts, rollouts and drains onto other machines" | The record is live already. A rollout that has not replaced its pods yet is not a rollout (the test checked a mix of old and new pods after 25 s): the check waits until the pods are replaced. The scope of the record is not cut. |
| CON-019 | State the seed count of the pod half as 3, or run that half live | A pod roll takes about a minute with production probe timings, so 50 seeds are about 50 minutes: reachable. The count stays (58c) and runs with `NCA_FULL=1`. |
| COO-012 | State the count run (9 machines, 2 seeds) or agree a smaller count in the record | 12 machines in process may be possible and nothing makes 100 seeds unreachable; a tester running 9 machines is not a reason (58c). The counts stay. |
| COR-125 | Alternative: "`pod_count` counts placed pods" with `apps.pods` filtered the same way | Decision 54 says `pod_count` counts what `apps.pods` lists, pending pods included; no wording that leaves pending pods out. The open defect (COR-125) stays. |
| RES-004 | Replace the precondition "hosts an instance that pods on machines 1 and 2 reach through a Connection" by "hosts at least one pod and machines 1 and 2 gained route, neighbour and firewall lines for its block (a before and after snapshot)" | A Connection can be deployed in the live step; that the step does not do it is a missing step, not a mechanism the product lacks. The snapshot lines can be taken as well, and the Connection stays in the precondition. |
| PYCMP-008 | `python -m build` replaced by the PEP 517 backend `setuptools.build_meta` because the `build` package is not installed on the test machines | A tool that is not installed is not a mechanism the product lacks; `build` can be installed in the test venv. The criterion stays `python -m build`. |
| PYCOR-019 | The SDK yields each record's `message` as the answer carries it; an answer that is not valid UTF-8 raises `TransportError` | Decision 69: PYCOR-019 stays as written, the SDK decodes a log answer with invalid bytes replaced and yields every record, it does not raise. The raise found by the test is a defect and stays visible. |
| PYCOR-028 | "a delivery recorded from the daemon" only when one is available, otherwise one built by the independent signer | A recording is one live or integration step away (a receiver on a daemon webhook); a missing fixture is not a missing mechanism. Without it the daemon's own signing would not be checked against the SDK. |
| PYCOR-040 | Remove "repeated" from the invalid `group_by` list because the SDK accepts a repeated key | DECISIONS 59: a repeated `group_by` key is a `ValidationError` before any request. The SDK defect stays open and the criterion keeps "repeated". |
| FT-305 (round 2) | The tolerance of each backoff gap is -0.25 s / +1.5 s at the record's count (`NCA_FULL=1`) | The record asks each gap within 1 s. The measured overhead at the default was at most 0.27 s, so the wider bound is a habit of the test and not a resolution of the harness (58b). The 1 s stays; a run with a gap beyond it fails the record. |
| CON-201 (12), COR-207 (3) (round 2) | Drop or loosen the criteria "not shown" because a private accessor of the state machine is needed | A missing accessor is a harness gap, not a missing product mechanism (58a does not apply). The criteria stay and the records stay PARTIAL_PASS until they are read. |
| Records with a negative control by "a build that ..." (round 2) | Replace the mutated build by a control inside the test in every blocker record | 58d allows the control inside the test and the testers do it, but rewording about 140 records is a large edit that no decision asks for; it is listed for the owner. Each evidence file must name the in-test control that stands for the build. |
| REC-020, SEC-004 (b), FT-036, EDGE-006, COR-019, COR-315, COR-007 (round 2) | Drop or narrow the criteria that the Docker machines of the live run cannot show (a host reboot, a second cluster beside the joiner, 5 machines, a 12-minute drain, a loop-device volume, the runner install smoke) | 58e: the criterion stays and the record is PARTIAL_PASS at best. Listed for the owner. |
| EDGE-204, COR-217 (round 2) | Add the decision 65 case (a secret named by an active run cannot be removed) | No rule orders it: decision 65 states the product's rule and does not reword a record. Listed for the owner; the gap test carries the case until then. |

### Proposals that needed no edit of a record

| id | proposal | why |
| --- | --- | --- |
| EDGE-205 | (2) name the live run with the released 1.0.0 binary as the evidence of the cross-version join | The criterion already is a live run with the 1.0.0 binary; nothing to change. The in-process handshake test is extra evidence, not a replacement. |
| COR-013 | Spell the filter as `label=k=v`, repeatable, all must match (v2.md 11.4) | The record states the SDK form `machines.list(labels=...)`, which v2.md section 11.4 gives (`machines.list(labels=, status=)`); `label=k=v` is only the wire form of the same filter. Nothing to change. COR-013 keeps its read-barrier criteria (open defect). |
| PYCOR-001 | Same reword for the requests the proxy shows | PYCOR-001 already says the proxy shows the connections the SDK opened (0 to any other member); only PYCOR-013 asked the proxy for requests and `limit`. |
| PYCOR-012 | Change the plan page (`plans/1.1.0`) so the extracted table and the record agree | A plan edit, outside the rubric documents this job may change. The record names the method and stays as it is. Flag for the owner: the plan page marks `apps.metrics_push` as planned. |
| PYFT-001, PYFT-004, PYFT-011 | Reword 6 (no wording change) | The proposal itself asks for no change of the wording; the evidence file says which half is in process and which is live. |
| COR-124 (round 2) | Check where the backup can run against decision 33 | The record says any controller and the daemon writes the backup on a voter or a standby; nothing to change. PERF-024, REC-026 and SCA-006 did need an edit (see the tables). |
| Decisions 61 to 65 (round 2) | Check every record that states the rule of 61 (growth is not a degradation), 62 (a scale-down releases slots in the commit), 63 (validation order), 64 (reads go through the barrier) or 65 | Only COR-103 stated the old rule and was edited. The others agree or are silent. |

## Records retired

COR-219 (A 1.0.0 single-pod app migrates to one app with digest and data preserved) and EDGE-206 (Multi-pod apps are never silently collapsed in migration) are retired by decision 22: 1.1.0 does not migrate 1.0.0 clusters, and a 1.0.0 data directory is refused with a clear message. They are in `daemon/RETIRED-1.1.0.md` with no successor, and removed from `correctness.csv` and `edge_cases.csv`. Neither was a launch blocker. The SDK rubric was searched for records about 1.0.0 data or compatibility: none exists. PYCMP-001 to PYCMP-008 are about the API version handshake of a 1.1.0 SDK with a daemon (the 1.0.0 daemon appears there only as the daemon whose `/v2/info` answers 404), and PYCOR-023 checks that no 1.0.0 name is exported; the 11 SDK records that left with profiles, blueprints and `wait_for` were already in `sdk/python/RETIRED-1.1.0.md`. `daemon/STATUS.md` still has rows for COR-219 and EDGE-206; that file is outside what this job may edit.

## Criteria that need what the project does not have

Not removed, not lowered. Each record keeps its text and is PARTIAL_PASS at best until the item exists.

- **An arm64 host (58e):** COR-304 (x86_64 and aarch64 mapping of the machine's architecture). The product has no injection of host probes through `/v2`, and no arm64 host is available.
- **A clock hook the product does not have:** EDGE-307 (exact-millisecond midnight splits, 49 hours, a clock step). `usage_clock_offset_ms` cannot place a pod to the millisecond or step the clock; synthetic rows would test arithmetic, not the daemon.
- **Fault injection the harness lacks (a harness gap, not a product gap):** CON-301 (stale placements delivered late by a deposed leader; removal reports delayed by 5 s). Both stay in the workload.
- **Real devices and tools a live step needs:** EDGE-305 (a disk that already has a filesystem is never formatted: real `mkfs`, `blkid` and a privileged Docker machine or loop devices; the fake journal only counts `format` lines), COR-326 (the AWS handler against a call-log table: `moto` is installed in a test venv and the 29 tests of `aws-handler/tests` pass; what the table asks and the tests do not do is the three pod sizes of the plan's type table, the cpu-bound and the memory-bound count, the `ClientToken` value, terminate before remove and one comparison of the whole call log with a "no call outside the table" assertion, so the missing part is scenarios in the Python suite, not a setup step).
- **Long runs in real time (58b and P):** REC-201 (3 h 20 min), COR-316 (10 minutes of unchanged local data), RES-202 (12 minutes), FT-203, COR-211 (a), FT-202 and FT-305 (fixed constants such as the 10-minute progress deadline and the probe periods cannot be configured shorter), the 60-minute tail of COR-309 (12 idle periods; the real 60 minutes run with `NCA_FULL=1`), and the 6 hours of COR-321 and 2 hours of COR-325 (run in settle periods, the real hours in the final campaign).
- **Bounds that the product's own timing decides:** the 25 ms bounds of COR-319, COR-320, COR-321 and COR-325 stay (the meter reads millisecond event times); a test that measures more than 25 ms is PARTIAL_PASS and shows the owner the gap. The 250 ms and "3 s slack" proposals were refused as habits of the harness, not a resolution.
- **Counts that need the full flag:** every seeded test runs the record's full count only with `NCA_FULL=1` (the flag is in the tree): for example COR-202 (10 seeds), COR-210 (50), COR-216 (20), COR-309 (20), CON-201 (1,000 and 200 rounds), COO-012 (12 machines, 100 seeds), IDM-203, IDM-204, FT-201, REC-202 and SEC-202.
- **Live criteria the four or five Docker machines cannot give (58e, round 2):** REC-020 (a host reboot; the machine is a container), SEC-004 (b) (a second cluster beside the joiner and the system trust store), EDGE-006 and FT-036 (the record asks 5 machines, the live run had 4), COR-019 (the 12-minute drain), COR-315 (a loop-device volume), COR-007 (the runner install smoke) and the negative controls of those records. They stay and each record is PARTIAL_PASS at best. Live steps the live tester did not reach for lack of time are in `notes/coverage/w1-live.md` as "not reached".

## Contradictions and open points found in the maps

Only what is still open after round 2. The points settled by a decision (COR-209 and COR-212 by 66, EDGE-303 (a) by 67, PYCOR-019 by 69, COO-006 by 33 and 49) and the points settled in round 1 (EDGE-203 and EDGE-202 in `BETA-BLOCKERS.md` and v2.md, COR-318, the blocker lists) are in the tables above.

- **COR-213 and decision 55.** "`stopped` within 5 s of the stop command" for an image that exits 2 s after SIGTERM, while the stop gate may wait 5 s before SIGTERM: a slow gate can fail the record (owner point 1).
- **Negative controls by a build (58d).** About 140 blocker records name a mutated build; none exists (owner point 2).
- **Decision 65 and EDGE-204, COR-217.** No record states it (owner point 3).
- **v2.md 11.4 and 11.13 against the daemon.** `force`, a reachable voter that holds pods, and `/v2/local/backup` "A voter only" against the daemon, which also writes on a standby (owner point 4).
- **PYCOR-012 and the plan page.** The plan page marks `apps.metrics_push` as planned while the SDK has it and the record names it (owner point 8).
- **Records outside the blocker lists** that still use the 1.0.0 sense of "member relays", "simulated clock" or `nca machine leave ID` (owner point 7).
- **Open defects.** PYCOR-019 (the SDK raises `TransportError` on invalid bytes; decision 69 says it must not) and the defects the wave 9 handoff lists (COR-217, COR-302, COR-321, FT-307, EDGE-010, COR-125, EDGE-302, FT-036, COR-013, COR-213, PYCOR-006, PYCOR-040) keep their criteria on the defect points; the edits to COR-125, COR-213, COR-302, COR-321, EDGE-302, FT-036, FT-307 and PYCOR-006 change forms, clock, units or sources, and none drops or loosens the defect point (EDGE-302 got a stricter bound).
- **`daemon/STATUS.md`** still lists COR-219 and EDGE-206 and its counts were not updated; it is outside this job.

## How this was checked

Every old text was found exactly once in its cell before it was replaced (the script stops otherwise). After each CSV file and after the retirement and the blocker file, `python3 docs/testing/daemon/helpers/shared/check_rubrics.py` was run: it parses every rubric CSV with 6 columns, requires unique ids and no empty cell, checks that each id of the blocker lists of `BETA-BLOCKERS.md` is a record and not retired, that every "(N ids)" count and the stated totals equal the ids listed. Untouched rows of every file are byte for byte as before (the files were rewritten with their original quoting). Round 2 was done the same way on branch `test/y6-rubric-round2`, one commit per rubric file; the old fragment of every round 2 row was checked to occur in the record before the edit and the new fragment in the record after it, the checker returned OK after every file (409 daemon and 75 SDK records, 141 and 53 launch blockers), and the decisions were read in `notes/DECISIONS.md` (33, 36, 47, 49, 53, 55, 58, 59, 61 to 67, 69, 70). The facts of the product were read in `daemon/src/cluster/mod.rs` (`quorum_guard`, VoterTask, the join refusal), `daemon/src/api/v2/machines.rs`, `daemon/src/api/v2/local.rs`, `daemon/src/cli/args.rs` and `docs/api/v2.md`.
