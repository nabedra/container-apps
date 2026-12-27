# VRLT-003 · Replicated apps spread within verified zones

**PASS** · 2026-12-26 · Both additional attempts authorized by the owner used.

## Second round, attempt 2

The final attempt exercised the outstanding worker-update criterion against product
fix `38b2c796634ef2da2ab3ba7dd96afd450dfac030` (the same change on the isolated check
branch is `84a995eb06c10b2464516940435be23634d5ef22`). Check commit
`2271d9f5a5f9e68fdd61584571d01d6705676ee0`. The runner used one
`m7i.xlarge` spot host (four CPUs, 15,700 MiB memory, Docker 29.1.3, Linux
7.0.0-1021-aws) with one controller, six worker containers and the same verified-zone
fixture. The test-signed binaries held this product fix and the deterministic helper
image. The check prepared one occupied worker and one spare worker in each zone,
started the signed 1.2.9→1.2.10 update, and finished with exit 0. The runner reported
129 seconds. Both the placement and drain observations below and this
targeted update observation satisfy the frozen criteria.

- [Environment, commit, test-signed binaries and verified immutable manifest](assets/VRLT-003/round2-attempt-2-environment.txt)
- [Registry manifests](assets/VRLT-003/round2-attempt-2-images.txt)
- [Committed events and version snapshots](assets/VRLT-003/round2-attempt-2-observations.jsonl)
- [Runner result](assets/VRLT-003/round2-attempt-2-done.json)

| Time in fixture | Observation |
| --- | --- |
| 10.25 s | Seven active members on 1.2.9, one ready app copy in each verified zone, each copy reserved 0.787 CPU, and each zone's spare worker had 1.75 CPU available. |
| 10.34 s | The signed 1.2.10 target was accepted. |
| 12.36 s | Controller m1 reported 1.2.10. |
| 16.36 s | Spare worker m6 reported 1.2.10. Occupied worker m3 in zone C reported `waiting for ready replacements in the same zone`. |
| 28.38 s | Worker m3 reported `updating` after its copy had been evacuated. |
| 30.38 s | Worker m3 reported `updated`, version 1.2.10. The event reconstruction established the order below and retained a minimum of one ready copy per zone. The targeted assertion passed. |
| 30.83 s | The local binary on m3 reported 1.2.10 and its systemd service was active. The check ended successfully while the cluster was still updating the other workers. |

| Committed event | Observation |
| --- | --- |
| 32 | Same-slot replacement `spread:1:79` on m7 in zone C became ready. |
| 33 | The old copy `spread:1:41` on m3 began draining. A, B and C all still had ready copies. |
| 34 | The old m3 copy stopped. |
| 35 | m3 reported completing its update to 1.2.10. |

The fix reselects an existing preparing worker before considering another worker
as a candidate, even while the set of reachable machines changes. The complete
worker update and its safe retirement were observed in the final check. The
precise cause of the first attempt's stalled update remains unresolved. The
earlier passing assertions were retained and the final dispatch repeated only
the outstanding worker-update criterion, as approved by the owner.

## Second round, attempt 1

Check commit `0c9df28f03cb4213ab4ae6975691056cf2efce13`. The runner used one
`m7i.xlarge` spot host (four CPUs, 15,700 MiB memory, Docker 29.1.3, Linux
7.0.0-1021-aws) running one controller and six Docker workers. The check used
1.2.9 and a signed fixture release numbered 1.2.10. Both had the integration-faults
feature and the same deterministic built-in helper image. The fixture emulated
three AWS subnets and reports from IMDS and the outbound connectivity endpoint.
The runner completed in 620 seconds and returned exit 1.

- [Environment, commit, test-signed binaries and verified immutable manifest](assets/VRLT-003/round2-attempt-1-environment.txt)
- [Registry manifests](assets/VRLT-003/round2-attempt-1-images.txt)
- [Recorded assertions with event ordering and pod IDs](assets/VRLT-003/round2-attempt-1-observations.jsonl)
- [Runner result](assets/VRLT-003/round2-attempt-1-done.json)

| Frozen criterion | Observation |
| --- | --- |
| Three verified zones, scale 3→6→3 | Ready distributions `1/1/1`, `2/2/2`, `1/1/1` at 48.65, 49.17, 49.69 s. The ready third copy after m4 joined was on m4, in B. |
| Free slot in A, request for empty B | At 35.33 s, A had 0.963 CPU available for a 0.787-CPU copy, A and C each had a ready copy, and B was empty. The capacity event had `required_zone=B`, `preferred_zone=B`, `reason=pending`, `pending_pods=1`, `machines=2`, `joining=0`, `room=1`. |
| Exhaust worker maximum and retain coverage | At 84.73 s, three workers, zero joining, one pending pod, and the reported problem `the cluster is at its maximum of 3 workers`. No new capacity request or worker joined during the observation. The attempted extra reservation was rejected. The committed events retained at least one ready copy per zone and six copies were ready by the end (`2/2/2`). |
| Drain with replacement ready before retirement | Drain completed at 520.57 s. In A, m6's `spread:0:616` became ready at event 86 before m2's `spread:0:34` was retired at event 87. The committed event ordering retained coverage in A, B and C. |
| Worker update with replacement ready before retirement | Target 1.2.10 began at 89.07 s. In B, m5's `spread:2:147` became ready at event 81 before m4's `spread:2:58` was retired at event 82, retaining A, B and C. After 420 seconds of waiting, at 509.48 s the update was still `updating` with no reason and the committed event log contained no worker-updated event. The expected completed worker update remained unobserved, so the two update assertions failed. At that time the app was settled again at `1/1/1`. |
| Capacity and workload status | At 85.27 s `capacity=unverified`, the singleton's spread was `singleton`, the scale-zero app's spread was `sleeping`. |
| Negative controls | Duplicate `A,A,C` was rejected at `resources[0].zones`; unknown `A,B,D` was rejected at `zones`. In both cases the policy remained inactive. Positive verification of A, B and C followed. |

This establishes the placement and withdrawal safety behaviour in the Docker
fixture. The update moved a copy safely, but the complete worker update was not
observed within the check's wait. The frozen criterion has no duration bound and
the update reported neither completion nor a refusal. The runner's failed
assertion left the update criterion incomplete at that checkpoint. The check did not
capture each participant's version, update state or daemon journal, so the cause
of the unfinished update cannot be established from this run alone.

### Follow-up diagnosis

In `daemon/src/state/update.rs`, `go` reserves one preparing worker and refuses
updates of other workers until that preparation finishes. It also checks for
all of that worker's replicated stateless allocations, including stopping rows,
before granting the update. At the end of the observation m4's app allocation was
absent from the public pod list. The leader in `daemon/src/update/cluster.rs`
selects the first older reachable worker when the update allowance is one, and
the plan's `moving` list only includes updating rows. If another worker ordered
before the preparing worker becomes reachable again, the leader can propose
that other worker while `go` still refuses it because of the preparing row. This
is a source-level candidate for a stall, not an observed cause in this attempt.
The next check should identify each machine's reported version, preparation
state and reason, the committed stop event and the update delivery state. All
fixture members installed through the normal setup/join entry points and kept
their configured metadata endpoint. The signed release download uses the test
CA and does not require the AWS role credentials used by the zone fixture.

## Original round

**BLOCKED** · 2026-12-26 · Both original attempts used.

The AWS runner supplied one m7i.xlarge spot host for a seven-machine Docker fixture, including a controller and workers. A local IMDSv2 and EC2 Query fixture provides the three subnet zones and the outbound connectivity response. The test binary uses the integration-faults feature and a fixture image pin. A second build changes only the test release's version for the signed update. Each attempt prepared Docker infrastructure but stopped before cluster enrolment.

| Attempt | Check commit | Observation |
| --- | --- | --- |
| 1 | `dbeb159b2` | The old fleet helper called `nca install`, a subcommand that 1.2.9 no longer accepts. The runner stopped after 150 seconds. [Environment and error](assets/VRLT-003/attempt-1.txt) |
| 2 | `701989198` | The corrected machine preparation completed. The local registry returned HTTP 404 for the specific immutable manifest expected by the fixture build. The runner stopped after 94 seconds. [Environment and error](assets/VRLT-003/attempt-2.txt) |

The first attempt was updated to use the current `nca setup` and `nca join` entry points, with the fixture metadata URL and EC2 endpoint set before installation. The second stopped at the registry image preflight and produced no placement observations. Neither attempt showed the requested 1/1/1, 2/2/2, 1/1/1 distributions, the empty-zone shortage request, the worker ceiling, ready-before-retire during drain or update, or the coverage status distinctions. Neither negative control ran. There is no product verdict on these behaviours yet.

The additional attempt above used the deterministic helper image already exercised in VRLT-012 and verified the digest of the manifest actually served by the registry. The original attempt budget had been exhausted before the owner authorized this additional round.

## Rerun

The final check ran the update-only driver on the independent branch. The first
additional attempt used commit `0c9df28f03cb4213ab4ae6975691056cf2efce13`, whose
runner entry point exercises the complete record. Both additional attempts are used.

```bash
scripts/aws/check run VRLT-003 --ref work/129-r2-003
```
