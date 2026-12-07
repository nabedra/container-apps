# Lifecycle and one-shot webhook repair rounds

| Round | Scope | Observed result |
| --- | --- | --- |
| 1 | COR-112 test history and wire behavior, COR-105 local daemon events | On b3efca9, the 20 seeded one-shot scenarios passed. The previous missing-history behavior and append-event control each failed on their intended assertion. The lifecycle test was blocked by the broad formatting gate. The live fleet initialized and joined three voters before an invalid shell argument stopped certificate setup. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47723937512) |
| 2 | Hosted fixture and scoped formatting | On 144469f, the daemon lifecycle tests, the 20 seeded webhook cases, and both controls passed. The live fleet verified graceful stop and restart, then failed the HTTPS CLI text assertion before recording the structured status. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47730109924) |
| 3 | Live HTTPS result and trust diagnostics | On f5ef058, the daemon container verified HTTPS health with the fixture CA. The CLI JSON returned status null, ok false and error class response_body. The live expected HTTP 200 result remains an observed failure at the three-round cap. The exact cause was not established. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47731467908) |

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

## Cell, drain and resource observations

| Scope | Observed result |
| --- | --- |
| Cell health and drain | On 46ec8ed, the 20 seeded health and drain cases passed. The first-recovery and premature-drain controls rejected as expected. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47740729247) |
| Machine drain | On 61b09fb, the shared scenario also passed the committed drain episode, reopened state and conflicting capacity termination cases. The duplicate-termination control rejected as expected. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47743517349) |
| Route | On e300ef8, the fake proxy loaded the serving route through the three-voter runtime fixture. The committed events covered readiness, upstream loss, deletion, recreation and old-version rejection. The omitted-ready and omitted-failure controls rejected as expected. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47744528990) |
| Volume, round 1 | On ea7df6a, the focused fixture checks installed mounts, a missing operator base, confirmed removal, and an exact late close after allocation retirement. It includes the omitted-attach, inferred-detach and lost-closing-record controls. Hosted results are pending. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47746168973) |
