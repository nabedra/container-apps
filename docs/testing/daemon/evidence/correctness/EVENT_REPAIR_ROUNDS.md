# Lifecycle and one-shot webhook repair rounds

| Round | Scope | Observed result |
| --- | --- | --- |
| 1 | COR-112 test history and wire behavior, COR-105 local daemon events | On b3efca9, the 20 seeded one-shot scenarios passed. The previous missing-history behavior and append-event control each failed on their intended assertion. The lifecycle test was blocked by the broad formatting gate. The live fleet initialized and joined three voters before an invalid shell argument stopped certificate setup. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47723937512) |
| 2 | Hosted fixture and scoped formatting | On 144469f, the daemon lifecycle tests, the 20 seeded webhook cases, and both controls passed. The live fleet verified graceful stop and restart, then failed the HTTPS CLI text assertion before recording the structured status. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47730109924) |
| 3 | Live HTTPS result and trust diagnostics | On f5ef058, the daemon container verified HTTPS health with the fixture CA. The CLI JSON returned status null, ok false and error class response_body. The live expected HTTP 200 result remains an observed failure at the three-round cap. The exact cause was not established. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47731467908) |

## Follow-up to the live one-shot webhook failure

| Round | Scope | Observed result |
| --- | --- | --- |
| 1 | COR-112 final HTTP status discarded during response body collection | On `7eac1a4`, the 20 seeded checks and the incomplete-body and no-head cases passed. The body-dependent control lost the expected 200, and the unchanged native HTTPS receiver returned 200 to both CLI formats with one attempt each. This resolves the historical body-collection failure. [Focused run](https://github.com/nabedra/container-apps/actions/runs/47778081014) |

## Committed machine suspicion runtime

| Round | Observed result |
| --- | --- |
| 1 | On f087dce, the retention-only control rejected the replay as expected. The positive and no-producer cases stopped on the fixture's warm-history assertion before the partition. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47739165813) |
| 2 | On 800592f, the 20 deterministic cases and both controls passed. The live candidate stopped on a stale membership-index rejection before injecting the partition. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47740188681) |
| 3 | On 37439f4, the fixture awaited committed activation before the partition. The two positive checks and both controls passed. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47740955134) |

## Worker start, terminal job and hostpath runtime

| Round | Observed result |
| --- | --- |
| 1 | On e43710d, the build stopped on the unsupported unsigned SQLite field type before runtime cases. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47742313874) |
| 2 | On 5f6ea8d, the receipt database uses SQLite's signed integer fields and checks conversions at the boundary. The runtime-start ordering, 20 terminal job cases, hostpath filesystem checks and all three matched controls passed. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47742689367) |

## Repeated start of an existing pod container

| Round | Observed result |
| --- | --- |
| 1 | On b1ba2c5, the candidate compiled and reached the held physical restart. The worker did not report it after restart. The fake inspect compared a container ID with the name recorded in the operation history, so it produced no start identity. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47788215462) |
| 2 | On 0a90b2d, the worker test found two inspected starts under the same runtime ID, recovered the second occurrence after the worker restarted, and passed all 20 committed authority and replay checks. Both deliberate omissions reached the missing second-start assertion. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47789716294) |

## Cell, drain and resource observations

| Scope | Observed result |
| --- | --- |
| Cell health and drain | On 46ec8ed, the 20 seeded health and drain cases passed. The first-recovery and premature-drain controls rejected as expected. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47740729247) |
| Machine drain | On 61b09fb, the shared scenario also passed the committed drain episode, reopened state and conflicting capacity termination cases. The duplicate-termination control rejected as expected. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47743517349) |
| Continuous idle, round 1 | On bc1c4ee, the five-daemon scenario emitted both expected nonvoter idle events, and 20 storage-recovery cases passed an intervening placement and release, later-term replay, and the exact expiry boundary. The control bypassing the placement reset rejected on the episode assertion. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47782416099) |
| Machine join and drain activation, round 1 | On 2bd3856, normal first enrollment produced the ordered join and readiness pair. The control reinstating enrollment before activation reproduced the missing readiness event. All 20 complete machine, cell and local daemon event inventories passed. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47792050233) |
| Route | On e300ef8, the fake proxy loaded the serving route through the three-voter runtime fixture. The committed events covered readiness, upstream loss, deletion, recreation and old-version rejection. The omitted-ready and omitted-failure controls rejected as expected. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47744528990) |
| Volume, build block | On ea7df6a, all four jobs stopped before any scenario or control ran. The revision called `Metrics::record_usage` before the commit adding that method, 4163e39. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47746168973) |
| Volume, behavior round 1 | On e345f35, the candidate timed out while waiting for the combined `volume.created` and `volume.attached` sequence. Source inspection established that the creation event had no producer. Attachment was not independently established. The omitted-attach control stopped at the same combined assertion. The inferred-detach and lost-closing-record controls could not reach retirement. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47747666672) |
| Volume, behavior round 2 and final | On 41eff51, the isolated three-voter fake-runtime candidate passed separate checks for committed creation, mounted start and attachment, missing hostpath, confirmed removal, exact late detach, and stale and duplicate receipts. The omitted-attach, inferred-detach and lost-closing-record controls each rejected on its own assertion. This closes the scoped repair after the build block and two behavior runs. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47749403952) |
| Job-mounted volumes, round 1 | On 7ecc94f, the product compiled. The mount fixture indexed an optional view capability before activation and panicked before the runtime and authority checks. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47784602273) |
| Job-mounted volumes, round 2 | On 270a7a9, the three-voter runtime completed the job's physical attach and detach. Both controls failed on their intended assertions. The positive reached the active trim and then queried from cursor zero. The reader rejected that stale cursor at actual floor 16, before the remainder of the 20 seeded cases. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47785612049) |
| Job-mounted volumes, round 3 | On 1f7919c, the runtime and all 20 exact retired attempt, wrong-authority and replay cases passed. The fixture confirmed that retention moved beyond the old event before retrying attachment and detach. The wrong-version control rejected on its exact new assertion. [Final positive](https://github.com/nabedra/container-apps/actions/runs/47786868498/job/146519142738) · [Matched version control](https://github.com/nabedra/container-apps/actions/runs/47786868498/job/146519142792) |

## Aggregate event campaign feasibility

A single hosted campaign can run the scripted checks in separate seed and fleet jobs. The existing scoped passes do not constitute an aggregate result. A campaign that only replays them would omit mandatory causes and controls. The expected multiset would have to be fixed before each test runs and keyed by event type and subject.

| Rubric | Expected event inventory and required boundary | Current limit |
| --- | --- | --- |
| COR-103 | On 20 three-voter seeds, compare `app.created`, `app.updated`, `app.ready`, `app.degraded`, `app.stopped` and `app.deleted` by app; `pod.scheduled`, `pod.started`, `pod.ready`, `pod.draining`, `pod.stopped` and `pod.failed` by instance; and `blueprint.applied`, `blueprint.reconciled` and `blueprint.failed` by revision. Include the required readiness failure and recovery, failed image and omitted-degrade control. | All 20 exact inventories passed on c21f932. The altered daemon was missing exactly one app degradation in each of 20 controls. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47789034586) |
| COR-104 | On 20 three-voter seeds, compare `volume.created`, `volume.attached`, `volume.detached`, `volume.failed` and `volume.deleted` by volume; `route.created`, `route.ready`, `route.failed` and `route.deleted` by route; `job.started` by run and attempt and one terminal outcome per run; and `capacity.required`, `capacity.requested`, `capacity.available` and `capacity.failed` by instance or request. Include a retried and cancelled job, fulfilment and failure, the once-per-run start control and the separate live three-machine mount and ingress witness. | The scoped checks cover selected histories, with fake runtime and proxy operations in the event scenarios. The real mount and ingress witness and the full provisioner multiset are absent. Old mount labels and stale route versions cannot establish new receipts. |
| COR-105 | On 20 five-daemon seeds, compare the machine join, ready, suspicion, loss, cordon, drain, idle and leave events by machine; the five cell events by cell; and started, ready, stopping and failed by local daemon. Preserve the formal loss-on-suspicion control. | All 20 full histories passed on 2bd3856. The original suspicion control and later first-enrollment activation control rejected on their named assertions. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47792050233) |
