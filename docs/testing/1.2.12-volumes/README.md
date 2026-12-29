# 1.2.12 volumes after a restart

- My app keeps its files through restarts and updates, and an external disk follows it between machines, with NCA creating that disk for me on AWS.

What the version promises is in [volumes-after-a-reboot.md](../../../plans/1.2.12/volumes-after-a-reboot.md). The records of the
gradual rollouts of the same version are in [1.2.12](../1.2.12/).

Frozen on 2026-12-29, before any check of these records ran. Whoever wrote them wrote none of the code, and had read
pull request 966 with the measurements in its text. The fix that VVOL-009 and VVOL-010 (3) to (6) ask for was not merged yet.
`python3 check.py` checks the freeze and the status.

## Where the checks run

| Record | Where | Why there |
| --- | --- | --- |
| VVOL-005, VVOL-006, VVOL-007 | Laptop | Real mounts of a loop device and an NFSv4 server show it |
| VVOL-008 | Laptop, alone and at a load below 8 | It is timed, and dropped packets make any file server silent |
| VVOL-009 | Laptop | Only a provider of our own shows the exact moment of a request |
| VVOL-010 | AWS, one controller and one `t3.medium` worker | The restart of an EC2 machine, the name of an EBS disk after it, EFS, and what EC2 does with a detach |

Attempts are in [ATTEMPTS.md](ATTEMPTS.md).

## What this version does to earlier records

| Record | Why |
| --- | --- |
| [VVOL-001](../1.2.0/daemon/rubrics/storage.csv) | Its restarts and its unmount before a detach are asked again here, on one machine |
| [VAWS-003](../1.2.6-aws/daemon/rubrics/aws.csv) | Its (2) and (5), a disk that moves with a drain and one that is deleted, share the code of the detach. One new run of these two |

## Not asked here

The move from 1.2.11 of an app that already runs without its volume: the plan tells its owner to restart it. A disk without a
provider is a folder of its machine and is never mounted, so REC-020 is not asked again.
