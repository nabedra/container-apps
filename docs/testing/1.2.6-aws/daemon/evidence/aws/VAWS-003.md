# VAWS-003 — Disks are made, follow the app, grow and go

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
