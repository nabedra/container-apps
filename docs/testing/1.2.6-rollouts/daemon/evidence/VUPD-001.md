# VUPD-001 manual upgrades under load

**PASS**, 2026-12-24. Both upgrades kept the app serving and all deploys succeeded. Both negative
controls detected overlapping controller restarts. This was the second and final recheck attempt.

The [frozen rubric](../../../1.2.4/daemon/rubrics/self_update.csv) and [1.2.6 readings](../../../1.2.6/READINGS.md)
require both 1.2.5 → 1.2.6 and 1.2.6 → the same candidate built as 1.2.7. The
[previous recheck](../../../1.2.6/daemon/evidence/recheck/VUPD-001.md) remains available.

- PR #804 product commit `6c7c8590dd5b7fe8e8bf6ddc88ade1952a120bae`. Test commit
  `0fd97afe0d76cec84b36d80cf70103fcea797f96` merged that commit with
  `b768847ae044252954866b7464f944db367585cf`. The daemon tree was
  `2b8dced1fbc37e0dc6a4566c4b8cd60af1919f02`.
- One AWS `m7i.2xlarge` reference host from 15:06 to 15:28 UTC. Each product and control run
  had three Docker controllers and two Docker workers. One-minute load was below 8 when each
  timed run started and stayed at or below 1.07 in all counted windows.
- Two clients sent 20 requests per second each, one to the ingress route and one directly to a pod
  on a different machine. The deploy client rotated through five apps, submitting a change every
  5 s through the first controller to restart. The readiness limit was 60 s under the
  [original reading](../../../1.2.4/README.md#readings).
- The counted windows were 165.4 s and 164.5 s, from 2 s before the SDK start call to 30 s
  past `update.finished`. The helper recorded observations without judging the record.
  Request statuses, latencies, and deploy outcomes were also recounted from the client logs.

| Criterion | 1.2.5 → 1.2.6 | 1.2.6 → 1.2.7 |
|---|---|---|
| Five machines on the starting version, with four ready pods and a local HTTPS release source. SDK start accepts the target. | All five starting binary hashes matched. Four ready pods on four machines. Start returned `updating` and target 1.2.6. | All five starting binary hashes matched. Four ready pods on four machines. Start returned `updating` and target 1.2.7. |
| Every ingress request gets HTTP 200 within 2 s. | 3,307/3,307, slowest 23.2 ms. | 3,290/3,290, slowest 41.6 ms. |
| Every direct pod request gets HTTP 200 within 2 s. | 3,307/3,307, slowest 12.7 ms. | 3,289/3,289, slowest 7.2 ms. |
| Every changed deploy succeeds within 10 s and its pods become Ready. | 33/33. Slowest call 27.1 ms, slowest Ready 11.59 s. | 33/33. Slowest call 23.3 ms, slowest Ready 12.09 s. |
| All five machines report the target version within 10 minutes. | 134.1 s from the start call. All five target binary hashes matched. | 132.7 s from the start call. All five target binary hashes matched. |
| Controllers restart one at a time, original leader last. Workers move after the controllers. Each move waits for the previous machine to be active. | Order m2, m3, m1 (leader), m4, m5. No restart overlap. Smallest gap after the previous machine was active was 0.104 s. | Same order, no restart overlap. Smallest gap was 0.838 s. |
| The four pods keep their container IDs and start times. | All four matched. | All four matched. |
| `update.started`, one `update.machine_updated` per machine, then `update.finished`. | All seven in order. | All seven in order. |
| Each status poll during the update reports the target, machine versions and machine states. | 133 polls, zero failed or incorrect, all five machines seen updating. | 132 polls, zero failed or incorrect, all five machines seen updating. |
| Afterwards the target version is everywhere, the cluster is idle and there is no target. | All five machines 1.2.6 and updated, cluster idle, target null. | All five machines 1.2.7 and updated, cluster idle, target null. |
| The old daemon is refused as a peer. | 1.2.5 join exited 1 with `incompatible_api`. The cluster still listed five machines. | 1.2.6 join exited 1 with `incompatible_api`. The cluster still listed five machines. |
| Starting again reports up to date and changes nothing. | SDK and CLI reported up to date. Machine and pod observations matched before and after. | SDK and CLI reported up to date. Machine and pod observations matched before and after. |
| CLI and SDK status agree. | JSON matched to 1 ms and the CLI text showed the same state and five machines. | JSON matched to 1 ms and the CLI text showed the same state and five machines. |
| The build with serial controller updates disabled makes the timeline detect overlap. | Controllers m3 and m2 restarted at the same time for 0.215 s. Twenty polls saw both updating. | Controllers m3 and m2 restarted at the same time for 0.118 s. Twenty polls saw both updating. |

## Binary provenance

The AWS cache had all five builds before the run. The plain candidate came from
[GitHub build 51586887040](https://github.com/nabedra/container-apps/actions/runs/51586887040).
These are the SHA-256 digests before the fixture inserted its signing key. Each measurement
file also records the digest of the starting binary, destination binary, and control binary
when used.

| Build | Source | SHA-256 |
|---|---|---|
| 1.2.5 | `5deee38c9d8b1dcaa351215aa1e5163ee8bb3224` | `963fdb31d44f769350f47ca3b09485e07d525cefb509152490ffa4e54580485a` |
| 1.2.5 control | `18f095c6ad8edab0ca0ee056103574d2b117ffe8` | `b3e99d169cee60dbc6b540ac5d9fcda2afc0e66e0d469bea694d4a7357f69cd0` |
| 1.2.6 | Pinned candidate | `14edcd0c2f597b45dbfd5dbf923322774ae84299efc06440ed4159ababeba0ec` |
| 1.2.6 control | Candidate with [control.patch](../../../1.2.4/daemon/helpers/VUPD-001/final/control.patch) | `2ddf6830811030a4e2570c7c81db4e4229a9849b79e385d6ba4ee9746130e8be` |
| 1.2.7 | Candidate with [to-127.patch](../../../1.2.6/daemon/helpers/shared-older/to-127.patch) | `f00be5a0c7ae5156e2ed5b96252eb754d82426bffe4cb86234f2112b9687f637` |

## Measurements and command

- 1.2.5 → 1.2.6 [product](assets/VUPD-001/from125-main.json) and [control](assets/VUPD-001/from125-control.json)
- 1.2.6 → 1.2.7 [product](assets/VUPD-001/to127-main.json) and [control](assets/VUPD-001/to127-control.json)

Run from the root of the harness checkout at `7dd29dcde63b7559a3c5d25233e5c39db934b919`.

```bash
AWS_PROFILE=nca-test scripts/aws/check run VUPD-001 --ref 0fd97afe0d76cec84b36d80cf70103fcea797f96 --out .run/vupd001-final-0fd97afe
```
