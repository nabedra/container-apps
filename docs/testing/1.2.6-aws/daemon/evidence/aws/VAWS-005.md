# VAWS-005 — FAIL

## Attempt 1 — 24 December 2026

Real AWS with one Ubuntu 24.04 controller and t3.medium workers. The custom
app requested one 1 GiB disk. Product and check commit
`87d7e5d0980edb9172c83dd851d94ef05d75eea3` ran under harness
`7dd29dcde63b7559a3c5d25233e5c39db934b919`. The check ran 1,989 s and
the host reported after 2,071 s, within the 90-minute budget. The recovered machine log records the daemon
binary SHA-256
`991c11c3f9c7af5b35ac34ef2a9123bd83f2cd2c46ab431ecd0ddc8b07e43618`.

| Criterion | Verdict | Observation |
| --- | --- | --- |
| 1 | PASS | After the 60 s retry window the webhook matched 4 join, 2 left and 1 refusal event by ID, each delivered once. All 7 deliveries verified with the webhook secret. |
| 2 | FAIL | The custom job found all six expected variable names and its tagged worker joined in 91 s against 900 s. The volume helper reported creation complete after issuing the attach. The disk-backed app missed its 600 s readiness limit, so the 16 MiB write, SHA-256 readback and attachment predicate were not reached. The worker's instance ended and the worker disappeared 65 s after app removal against 600 s. |
| 3 | PASS | Duplicate handlers were refused with conflicts naming `my-machines` for `capacity.needed` and `aws-volumes` for `volume.create`. The job list stayed the same. |
| 4 | PASS | The custom refusal appeared in the waiting pod after 40 s and in the machine scale problem. The handler called `failed()` twice and exactly one event still carried the same reason 90 s later. |
| 5 | PASS | The ended worker was removed in 72 s against 300 s. A replacement was active at 122 s with two workers at the configured maximum of two. Both replicas were ready at 132 s, one on the replacement. |
| 6 | PASS | The 300 s network cut produced one `machine.lost` event and an unreachable state. The helper succeeded for that event, every poll still listed the worker, and it returned to active on the same running EC2 instance. |
| 7 | PASS | The plain and infrastructure jobs without `aws_role` reported empty matching environment lists from 7 and 11 variables respectively. The API refused `aws_role` on a plain job and the job did not exist. |
| Negative control | PASS | With the helper unsubscribed from `machine.lost`, EC2 termination still produced the event, but the worker remained listed at 360 s, beyond the 300 s removal limit. |

The retained logs establish provider creation and the application timeout.
They do not establish a formatting failure on this worker. VAWS-003 observed
a matching symptom with a formatting failure, which is a lead for diagnosis.
The private run artifacts contain cloud identifiers and are kept off Git.
The [sanitized first result](assets/VAWS-005/attempt-1-result.txt) records
all seven criteria and the negative control.

First-run reproduction from the pinned harness checkout with the established
AWS fixture:

```sh
scripts/aws/check run VAWS-005 --ref 87d7e5d0980edb9172c83dd851d94ef05d75eea3
```

## Attempt 2 — 24 December 2026

The isolated diagnostic `VAWSA-005` used product and check commit
`f110355463ca6b80e30d8e5ff02e0ac0951a2758` under harness `d955493ab`.
The daemon binary SHA-256 was
`d39c181885e02d8e37f2c319b6c5681e742fd21d5e59e3a26c811bfd3c2b472a`.
One Ubuntu 24.04 controller, one `t3.medium` Ubuntu 24.04 worker and a
1 GiB persistent disk ran on real AWS. The worker reported an active nca
1.2.6 daemon, admin API v3 and Docker 29.1.3. The check ran 826 s and
its host reported after 914 s, within the 90-minute budget.

| Criterion 2 observation | Verdict | Measured result |
| --- | --- | --- |
| Custom handler with `aws_role` | PASS | All six expected environment variable names were present, as in attempt 1. |
| Custom worker joins | PASS | Tagged instance joined in 91 s against 900 s. |
| Persistent volume works | FAIL | The controller scheduled `vaws-db` and emitted `volume.create` with `can_initialize_ebs=true`. The volume helper logged creation, attachment and completion at 12:13:00, 12:13:02 and 12:13:04 UTC, and its job succeeded. The app never became ready within 600 s. The 16 MiB write, SHA-256 readback and independent EC2 attachment predicate were not reached. |
| Custom worker ends | PASS | The custom handler ended the instance and the worker disappeared 66 s after app removal against 600 s. Volume detach and delete helper runs succeeded; cleanup reported nothing left. |

Criteria 1 and 3–7 and the negative control were `NOT SELECTED` by this
isolated check. Their passing observations remain documented in attempt 1.
The diagnostic exited 1. The repeated readiness deadline failure leaves
criterion 2 false and the record FAIL.

The retained events establish schedule and volume creation, followed by
draining, app/volume deletion and machine removal. A provider helper
reporting success does not establish a mounted filesystem or a ready pod.
Three late worker facts reported the daemon active. The worker serial
console contains boot output but no nca mount diagnosis, and the controller
journal contains no volume error. The retained artifacts omit the live
waiting pod message, worker journal, and volume binding/initialization
state. The mechanism behind the timeout remains unconfirmed. The matching
first-run VAWS-003 symptom warrants examining the first-format path, now
with the initialization permission present in the event.

The [sanitized diagnostic check log](assets/VAWS-005/attempt-2-check.txt)
and [selected lifecycle and helper records](assets/VAWS-005/attempt-2-lifecycle.txt)
show the timestamps and outcomes. Original logs remain private. To
reproduce the isolated diagnostic from the pinned harness checkout with
the established AWS fixture:

```sh
scripts/aws/check run VAWSA-005 --ref f110355463ca6b80e30d8e5ff02e0ac0951a2758
```

The owner subsequently authorized one additional round for failed or
unobserved cases. Attempt 3 below records that additional round.

## Attempt 3 — 24 December 2026

The owner-authorized final isolated check, `VAWSA-005`, ran on product
commit `2aec207a48e4b0f02e6c16e28c1b4c05efc1a94e` under harness
`d955493ab24fbaa6f26553ee642450df9c1d51de`. The unchanged diagnostic's
assertions and limits are the same as in attempt 2. The daemon binary
SHA-256 was
`d39c181885e02d8e37f2c319b6c5681e742fd21d5e59e3a26c811bfd3c2b472a`.
The real AWS test used one Ubuntu 24.04 controller with four CPUs and
15 GB of memory and one `t3.medium` Ubuntu 24.04 worker with a 1 GiB
persistent disk. The worker reported an active nca 1.2.6 daemon, admin
API v3 and Docker 29.1.3. The check ran 818 s and the host reported
after 902 s, within the 90-minute budget. The harness exited 1.

| Criterion 2 observation | Verdict | Measured result |
| --- | --- | --- |
| Custom handler with `aws_role` | PASS | All six expected environment variable names were present, as in previous attempts. |
| Custom worker joins | PASS | Tagged instance joined in 91 s against 900 s. |
| Persistent volume works | FAIL | `vaws-db` was scheduled, then `volume.create` emitted `can_initialize_ebs=true`. The volume helper completed but withheld initialization permission. At 13:04:12 UTC, the app missed the 600 s readiness deadline. The 16 MiB write, SHA-256 readback and independent EC2 attachment predicate were not reached. |
| Custom worker ends | PASS | Instance ended and worker removed in 65 s after app removal against 600 s. The volume detach and delete helper runs succeeded. |

The volume helper's stderr recorded the following messages on the create
run, in UTC.

| Time | Message |
| --- | --- |
| 12:54:05.548 | `created an EBS disk for the requested volume` |
| 12:54:05.720 | `pinned precise EBS creation time from a whole-second receipt` |
| 12:54:07.799 | `attaching the disk to the requested machine` |
| 12:54:07.931 | `EBS initialization withheld: attachment differs from receipt` |
| 12:54:09.449 | `volume create is done` |

The helper's success log lacked the `verified fresh EBS creation and first
attachment` message. At this commit `_attach` emits `attachment differs
from receipt` if the observed attachment's instance, disk, state, device
or exact attachment time differs from the accepted receipt. This guard
cleared the permission to initialize the disk. Its diagnostic omits the
specific field and values that differed. Separately, read-only paired
`DescribeInstances` and `DescribeVolumes` observations of three real
VAWS-003 disks found matching instance and volume IDs, devices and attached
states. For each of the three, the former API reported the attachment time
with milliseconds while the latter truncated it to the same whole second.
This supports a timestamp precision hypothesis for VAWS-005. The exact
attachment field that differed for this VAWS-005 worker is unconfirmed.

The controller's retained events show the successful helper run followed
by draining, app deletion, detach, delete and machine removal. Three
late worker reports show the daemon active. The worker serial console has
boot output and no nca mount or format diagnostic. The controller journal
has no volume error. The check's retained artifacts omit the live waiting
pod message, binding state and worker daemon journal, so the exact node
mount failure remains unconfirmed.

The check reported cleanup complete at 13:05:59 UTC. A read-only EC2
inventory after the run confirmed that its controller and worker were
terminated and no volumes remained with its worker run tag. The harness
scanned 11 files and reported no key found.

The [sanitized final check log](assets/VAWS-005/attempt-3-check.txt)
and [selected lifecycle and helper records](assets/VAWS-005/attempt-3-lifecycle.txt)
contain the retained observations. Original logs remain private. To
reproduce this run in a future separately authorized round from the pinned
harness checkout with the established AWS fixture:

```sh
scripts/aws/check run VAWSA-005 --ref 2aec207a48e4b0f02e6c16e28c1b4c05efc1a94e
```

Criterion 2 failed in all three attempts. Criteria 1 and 3–7 and the
negative control were not selected in the last two attempts. Their passing
observations remain in attempt 1. **Final record verdict: FAIL.** The
owner-authorized round is exhausted. A future corrective check would need
to show that the same custom-worker disk becomes ready, passes the 16 MiB
write and SHA-256 readback, and is independently confirmed attached to
the worker's instance while retaining the initialization guard for unsafe
attachments. No further run was made.
