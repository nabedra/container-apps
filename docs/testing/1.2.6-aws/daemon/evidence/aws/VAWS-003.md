# VAWS-003 — Disks are made, follow the app, grow and go

## New run of (2) and (5) on 1.2.12 — PASS

1.2.12 changes how a disk is unmounted and detached, so these two clauses ran again on 29 December 2026, on the final program of
1.2.12, built from `ffa9b08fa`. They ran on the machines of
[VVOL-010](../../../../1.2.12-volumes/daemon/evidence/volumes/VVOL-010.md), one controller and two `t3.medium` workers in one zone.
The other clauses and the control were not run again.

| Clause | Observation |
| --- | --- |
| 2 · PASS | An app wrote a 64 MiB file on the second worker, which was then drained. The app started on the first worker with the same SHA-256 and every line. EC2 showed its disk as detaching from the old worker at 11:41:53 UTC and as attached to the new one at 11:41:59. The old worker no longer had the device. |
| 5 · PASS | The disk with `retain: false` was gone in EC2 24 s after its app had no mount of it left. The disk with the default was `available` after its app was removed, and gone in EC2 once its volume was deleted 90 s later. |

[disks.tsv](../../../../1.2.12-volumes/daemon/evidence/volumes/assets/VVOL-010/disks.tsv) has the changes of `disk-move`, `disk-gone1`
and `disk-gone2`, and [starts.tsv](../../../../1.2.12-volumes/daemon/evidence/volumes/assets/VVOL-010/starts.tsv) the starts.

## Attempt 4 — PASS (focused abrupt loss, growth and 13 disks)

On 24 December 2026 the authorized final `VAWSF-003` check ran on the
integrated product and check commit `8cf808f864a3c60899e39fc0df91ba2c595fbe9b`
with the AWS harness at `d955493ab24fbaa6f26553ee642450df9c1d51de`. One Ubuntu
24.04 `m7i.xlarge` Spot controller and two fresh `t3.medium` workers started
in one Availability Zone, `us-east-1a`. Both workers were active in 60 s.
The product binary SHA-256 was
`6b4570fd4a70fc3eb52c806ac6e7cee62178ce3b87a5d0a99ad82b965564c520`.
The host receipt reported PASS after 472 s (7 min 52 s). The harness
returned exit 0 at 14:50:35 UTC. The [result output](assets/VAWS-003/attempt-4-result.txt)
includes the setup, limits observed and all three selected verdicts.

The frozen clause 3 reads “The same when the machine is ended in EC2 without
a drain.” The earlier check first removed the drained worker and waited for
its replacement. This focused check keeps both original workers available
for abrupt loss and verifies recovery on the other original worker without
requiring a replacement first. Growth and the 13-disk check run on that
surviving worker before the loss. The 13 disks stay attached during recovery.
The previous mount-source strings could be reused by the kernel, so this
check compares the actual device number (`stat.st_dev`) with the mountinfo
major:minor number for each filesystem and the pod root.

| Clause | Observation |
| --- | --- |
| 3 · PASS | The source app was ready in 10 s and both known files (64 MiB and 16 MiB) read back with their SHA-256 values before termination. EC2 showed its disk solely on the source worker. The other original worker was active and eligible. The check requested direct EC2 termination at 14:45:19 UTC without a drain; EC2 reported the source terminated at 14:45:49 UTC. The app was ready on the surviving worker after 82 s, within 720 s. Both files retained their checksums. EC2 confirmed the ended instance was terminated and the same disk ID was attached only to the surviving worker, in 1 s, within the separate 120 s attachment limit. |
| 4 · PASS | The original app was ready in 10 s on the surviving worker. EC2 confirmed the original attached disk was 2 GiB and the 16 MiB file read back with its SHA-256. The pod grew from 1.90 to 3.87 GiB in 10 s after deployment of the 4 GiB request, within 900 s. The file kept its SHA-256 and EC2 showed 4 GiB on the same disk ID. |
| 9 · PASS | The app was ready in 61 s, within 900 s. EC2 showed all 13 of its distinct disk IDs on one `t3.medium` (15 disks attached in all). All 13 `ext4` mounts read back their respective 4 MiB writes with matching SHA-256 values. All 13 device numbers were distinct and agreed with mountinfo. The pod root device number was verified against mountinfo and was separate from all 13. |
| 1, 2, 5 · PASS (carried) | Attempt 3 observed three ready apps with all three encrypted tagged `gp3` disks on one machine, the planned drain with identical data and detach, and deletion of the non-retained disk. Attempt 2 observed retained disk deletion. |
| 6–8, Control · PASS (carried) | Attempt 2 observed shared EFS from first deploy with no prior cluster folder, the missing configuration and refused type/key messages, and the 1.2.5 control failing clause 1 for the intended `/dev/sdf` reuse reason. |

The collected helper run logs, EC2 log and controller journal contained no
AWS authorization or permission-denial messages. Read-only AWS inventory at
14:52:36 UTC found one historical controller and three historical workers
terminated, no controller or worker EBS volumes and no EFS access points with
this run's exact marks. The third worker was not a prerequisite for clause 3.

All frozen pass criteria, including the negative control, now have successful
observations across attempts 2–4.

Reproduce the final selection from the harness commit above.

```sh
AWS_PROFILE=nca-test scripts/aws/check run VAWSF-003 --ref 8cf808f864a3c60899e39fc0df91ba2c595fbe9b
```

## Attempt 3 — FAIL (focused EBS lifecycle)

On 24 December 2026 the authorized focused `VAWSA-003` check ran on the
integrated product and check commit `2084cf07e22219d7ddbbc0ca260a7a2dc4619a90`
with the AWS harness at `d955493ab24fbaa6f26553ee642450df9c1d51de`. One Ubuntu
24.04 `m7i.xlarge` Spot controller and two `t3.medium` workers started in one
Availability Zone. A third worker launched after the clause 3 deadline. The
command ran 1,923 s (32 min 3 s) and exited 1. The harness reported failure
at 14:38:33 UTC, about 34 minutes after the controller started. The product
binary SHA-256 was
`4fe8a3cec8c025451fd16a50eae17dd8c312631e50a7fdf263a7912ce32a9307`.
The [result output](assets/VAWS-003/attempt-3-result.txt) retains each focused
verdict. The [handler excerpt and worker launch times](assets/VAWS-003/attempt-3-handler-excerpt.txt)
record the delayed replacement and resize message without resource identifiers.

| Clause | Observation |
| --- | --- |
| 1 · PASS | Both workers were active in 60 s. All three applications were ready on the labelled worker in 20 s. One EC2 inventory response showed three distinct attached encrypted `gp3` disks of 1, 2 and 1 GiB. Every disk had the four expected tag keys and values. |
| 2 · PASS | The app was ready on the other worker 57 s after the drain began. The 64 MiB file had the same SHA-256. EC2 showed the disk attached solely to the new worker and absent from the old worker's device list. |
| 3 · FAIL | After the drain, the source apps were ready and the drained worker was removed. The check missed its 600 s replacement-worker limit at 14:18:49 UTC. The handler had counted one machine on its way and room for zero at 14:08:48 UTC. EC2 launched the third worker at 14:18:50 UTC. The check never reached abrupt termination of the survivor, its app recovery, checksums or attachment verification. |
| 4 · FAIL | The 2 GiB app was ready and served its initial size and write. The pod did not show the grown filesystem within 900 s. Although the handler reported `volume resize is done` at 14:18:53 UTC, the final checksum and EC2 size on the same disk were unobserved. |
| 5 · PASS | For 5b, the non-retained app was ready in 10 s and after removal its disk was absent from EC2 in 44 s. Attempt 2 already verified 5a, including deletion of the retained disk in 12 s after explicit volume removal. |
| 6–8 · PASS (carried) | The focused launcher excluded these already observed clauses. See attempt 2 below for the shared EFS, missing configuration and refusal observations. |
| 9 · FAIL | At 61 s the app was ready and EC2 confirmed 13 of its 13 disks attached to one `t3.medium`, with 17 disks attached in all. All 13 paths reported `ext4` and returned the SHA-256 of their respective 4 MiB writes. The check found only one distinct device string among them. It reads the source field in `/proc/self/mounts`, so the observation establishes equal mount source strings. The count of distinct underlying devices remains unproven. |
| Control · PASS (carried) | The 1.2.5 control in attempt 2 failed clause 1 for the intended `/dev/sdf` reuse reason. |

Read-only AWS inventory at 14:40:48 UTC verified that the batch controller
and all three historical workers were terminated, with zero controller or
worker EBS volumes and zero EFS access points bearing their exact marks.

Clauses 3, 4 and 9 still need successful observations. The next check needs
a replacement in time for the abrupt-loss step, the grown filesystem and
unchanged data on the same EC2 disk, and verified distinct device identities
for the 13 working mounts. The control and clauses already observed remain
recorded below and in this attempt.

Reproduce from the harness commit above.

```sh
AWS_PROFILE=nca-test scripts/aws/check run VAWSA-003 --ref 2084cf07e22219d7ddbbc0ca260a7a2dc4619a90
```

## Attempt 2 — FAIL

On 24 December 2026 the full check ran on product and check commit
`f110355463ca6b80e30d8e5ff02e0ac0951a2758` with the AWS harness at
`d955493ab24fbaa6f26553ee642450df9c1d51de`. Its `scripts/aws/check` and
`scripts/aws/box.sh` are byte-identical to those at `7dd29dcde`. The uploaded
harness files match the recorded launch commit. AWS took back the initial Spot
controller before it wrote a terminal result. The harness started one
on-demand Ubuntu 24.04 `m7i.xlarge` controller in its place. Two `t3.medium`
workers joined in 60 s in the same Availability Zone. The check ran 3,048 s
(50 min 48 s), exited 1, and its host reported after 3,135 s. The product
binary SHA-256 was
`d39c181885e02d8e37f2c319b6c5681e742fd21d5e59e3a26c811bfd3c2b472a`.
The saved [result output](assets/VAWS-003/attempt-2-result.txt) has resource
identifiers removed.

| Clause | Observation |
| --- | --- |
| 1 · FAIL | All three apps missed the 600 s ready limit. The NCA volumes were available, but the pods refused the NVMe devices because they held data with no recognized filesystem. The check stopped before its simultaneous EC2 inventory query. Attempt 1 had already observed attachment, encryption, type and team tags on the three disks. |
| 2 · NOT OBSERVED | The 64 MiB write could not start because ingress returned HTTP 503. Drain, checksum and detach were unobserved. |
| 3 · NOT OBSERVED | The original worker had not drained, so the abrupt-loss step could not start. No checksum or attachment outcome was observed. |
| 4 · NOT OBSERVED | Ingress returned HTTP 503 at the initial 2 GiB size read. The grow request and retention of data were unobserved. |
| 5 · FAIL | The retained disk existed in EC2 and disappeared 12 s after explicit volume removal, as in attempt 1. The non-retained app missed its 600 s ready limit, so deletion with its app was unobserved. |
| 6 · PASS | Before the first deploy a direct kernel NFS mount listed the file system, which held another cluster's folder and no folder for this cluster. Two pods were ready on different workers in 10 s without manual steps. Both read the other's startup files with matching SHA-256 values (two files, `nfs4`), and both read a later 4 MiB file with its matching checksum. |
| 7 · PASS | After 10 s the volume explicitly reported `no EFS file system is configured`. |
| 8 · PASS | The type refusal appeared on the volume after 50 s as `AWS refused the volume type or its settings`. The encryption key refusal appeared after 10 s as `AWS refused the KMS key for the disk`. Each app remained pending and each check found zero new disks after waiting a further minute. |
| 9 · FAIL | All 13 volumes were available in NCA, but the app missed its 900 s ready limit because its first NVMe device had no recognized filesystem. The second attempt did not reach independent EC2 attachment verification or the 13 writes and reads. Attempt 1 had observed all 13 disks attached to one worker. |
| Control · PASS | The 1.2.5 handler failed clause 1 for the intended reason. After 5 min zero of three apps were ready and one disk was attached. All three creation events had corresponding handler runs, with AWS reporting `InvalidParameterValue` because `/dev/sdf` was already in use. |

After the terminal result, read-only AWS inventory at 13:15:23 UTC verified
both controller tags for this batch and the two exact worker marks. Both
controllers and all four historical workers were terminated. Zero controller
or worker disks and zero EFS access points with those marks remained.

The owner authorized one further round. The remaining verification covers
clauses 1–4, the non-retained half of 5, and 9. The already successful
retained-disk deletion, shared EFS, error messages and negative control
observations carry forward. The EBS apps need to mount fresh encrypted disks
successfully before the drain, abrupt-loss and resize guarantees can be
observed. See the focused `VAWSA-003` launcher for this remaining scope.

Reproduce attempt 2 from the harness commit above.

```sh
AWS_PROFILE=nca-test scripts/aws/check run VAWS-003 VAWSA-005 --ref f110355463ca6b80e30d8e5ff02e0ac0951a2758
```

## Attempt 1 — FAIL

**FAIL.** Attempt 1 on product commit `87d7e5d0980edb9172c83dd851d94ef05d75eea3` using the budgeted AWS harness at `7dd29dcde`. The check used one Ubuntu controller and two `t3.medium` workers in one Availability Zone, with replacements allowed by the harness. The check ran for 4,682 s (78 min 2 s). The product binary SHA-256 was `991c11c3f9c7af5b35ac34ef2a9123bd83f2cd2c46ab431ecd0ddc8b07e43618`.

| Clause | Observation |
| --- | --- |
| 1 | No app was ready at 600 s. EC2 showed three attached encrypted gp3 disks of 1, 1, and 2 GiB with no source snapshot and with the supplied team tag. All three pods reported that their NVMe devices held data but had no recognized filesystem. |
| 2 | The initial 64 MiB write could not run because ingress returned HTTP 503. Drain, checksum and detach were unobserved. |
| 3 | The prior drain did not run. The check tried to remove the undrained worker and received a conflict before it could exercise abrupt loss. |
| 4 | The initial size read returned HTTP 503. Growth and data retention were unobserved. |
| 5 | The retained disk was present in EC2 and disappeared 12 s after explicit removal. The second app missed its 600 s ready limit, so the check did not reach deletion of its non-retained disk. |
| 6 | A direct mount and listing found no cluster folder before the first deployment. At 600 s both pods were pending and the volume reported permanent provider create failure. The helper log identified missing `elasticfilesystem:TagResource` authorization on the test controller role during tagged access-point creation. |
| 7 | At 300 s the volume had given only a generic permanent create failure. The missing file system configuration did not appear on the volume. |
| 8 | Both 600 s waits expired. The helper logged a denied `ec2:CreateVolume` for the disk type and disk creation failure for the missing encryption key alias. The volume showed only generic permanent create failure in both cases. |
| 9 | EC2 showed all 13 disks attached to one worker. The pod missed its 900 s ready limit with the same filesystem refusal as clause 1, so it did not write or read the 13 files. |
| Control | Unobserved. The test received a conflict removing the active volume handler before building or deploying the 1.2.5 control. |

Read-only AWS inventory after cleanup found zero batch controllers, workers, EBS disks and EFS access points. The next check needs successful initialization of fresh EBS devices, authorized tagged EFS access-point creation, actionable volume errors, and a control handoff that respects the active handler guard.

Reproduce from the approved harness with the test profile.

```sh
AWS_PROFILE=nca-test scripts/aws/check run VAWS-003 VAWS-005 --ref 87d7e5d0980edb9172c83dd851d94ef05d75eea3
```
