# VBOX-022 · FAIL

On 2026-12-29 both scheduled updates completed without interrupting the
app or its deploys. After the first update the worker reported ready,
but the first sandbox create returned HTTP 409, `sandbox did not start`.
The second update therefore ran without the required guests.

[Run and hashes](assets/VBOX-022/run.txt) ·
[Worker observations](assets/VBOX-022/worker.txt) ·
[Build and run commands](../../helpers/VBOX-022/README.md)

## Starting point

The `v1.2.12` tag resolved to `821c59b81575a77556e80e4e124327ac13020bb3`.
The [release workflow](https://github.com/nabedra/container-apps/actions/runs/52613077555)
failed and GitHub listed no release for the tag. This rehearsal used
the tagged source and its Python SDK. The local 1.2.12 executable had
SHA-256 `10b0ec1fb9f14eea6e1b19dbde9be4deac66545691faa14aa03d77b70a569f83`.
The [subsequent workflow](https://github.com/nabedra/container-apps/actions/runs/52620898294)
published [1.2.12](https://github.com/nabedra/container-apps/releases/tag/v1.2.12)
at 22:03 UTC. The [published binary](../../../README.md#how-to-read-the-checks)
was not used for this rehearsal. The owner excluded repeat tests.

Both targets used `b27530db2a0130605189015a0d8b33f5cb67a6ba`. The higher
fixture changed the version to 1.3.1. All three builds trusted a local
signer and checked for updates every 60 seconds. Use the helper from
`b781eaf7b` in the candidate checkout. The run log includes the two
target hashes, runtime archive hash, five file hashes and guest image digest.

Three controllers and two workers ran 1.2.12 under systemd on separate
Docker machines in x86_64 WSL Ubuntu. Worker 4 had KVM and a 20 GiB XFS
mount. The one-minute load was 7.75 before setup, 5.45 and 4.94 before
the moves. Each move began when the scheduler discovered the new signed
files on the private HTTPS source. No client started an update.

## Rolling updates

| Target | Publication to discovery | Discovery to all five | Controllers in order | Workers in order |
| --- | ---: | ---: | --- | --- |
| 1.3.0 | 60.247 s | 46.025 s | 2, 3, 1 (leader) | 4, 5 |
| 1.3.1 | 28.927 s | 47.086 s | 1, 3, 2 (leader) | 4, 5 |

Status polls showed one machine updating at a time, with each previous
machine on target before the next started. All five running executable
hashes matched each target. While worker 4 was updating to 1.3.0,
an early create returned HTTP 409 requiring the update to finish.
No sandbox remained. The last write to each of five rotating apps
survived each move.

Clients sent 20 requests per second to each destination and deployed
every five seconds with the 1.2.12 SDK. Counts include the wait for
discovery. Parentheses give counts during the move. Every response was
HTTP 200 within two seconds. All 38 deploys were accepted within ten
seconds and reached ready.

| Target | Route | Pod | Slowest route / pod | Deploys | Slowest acceptance / ready |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1.3.0 | [2,153 (920)](assets/VBOX-022/1.3.0-route.tsv.gz) | [2,149 (921)](assets/VBOX-022/1.3.0-pod.tsv.gz) | 24.3 / 22.1 ms | [22 (9)](assets/VBOX-022/1.3.0-deploy.tsv.gz) | 633.9 / 16,132.8 ms |
| 1.3.1 | [1,578 (942)](assets/VBOX-022/1.3.1-route.tsv.gz) | [1,544 (942)](assets/VBOX-022/1.3.1-pod.tsv.gz) | 10.5 / 28.7 ms | [16 (10)](assets/VBOX-022/1.3.1-deploy.tsv.gz) | 2,379.2 / 20,359.7 ms |

The four ready `web` pods kept their IDs, creation times, container IDs,
start times, zero restart counts and four distinct disk hashes across both
moves. The `team=blue` label, `web.test` route and explicit quota of 2 CPUs,
1 GiB and 4 pods stayed intact. The original token still read the app
with its deploy grant scoped to `app/web`.

## Guest start and missing observations

The worker journal recorded a failure to determine supplementary groups
and exit status 216 at the systemd GROUP step, before the engine ran.
Separately, the worker saw the host KVM device with group ID 991 and
had no group named `kvm`. The observations do not establish which
group lookup failed.

This leaves the running VM's identity across daemon restart, the
sleeping guest's programs and new engine on compatible wake, and
the incompatible CPU control unobserved. That control requires the
synced disk, a new boot, no in-memory marker and a new `restarted_at`.
The next check needs a worker that can launch both guests before
the second update. The restore fix and this single run exhausted
the two attempts. There was no repeat.

The [additional readiness repair](../../../ATTEMPTS.md#kvm-readiness-after-an-update)
at `888b051f6` checks the engine's existing permission rule and resolves
the device group before the host advertises readiness. The library and
binary passed `cargo check --locked --offline --lib --bin nca` on Linux.
The original worker failure and the wake paths have no new runtime result.
