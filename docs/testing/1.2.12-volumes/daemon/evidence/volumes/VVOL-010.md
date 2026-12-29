# VVOL-010 · PASS

One official run on real AWS on 29 December 2026, on the final program of 1.2.12, built from `ffa9b08fa`. Its SHA-256, the machines
and the times are in [environment.txt](assets/VVOL-010/environment.txt). The control on 1.2.11 fails (1), as it must.

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | `stored` after a reboot | on EBS and EFS, both files with their SHA-256, every line | **Yes**. /data on the disk that EC2 shows for the volume, /shared on EFS, 26 lines each |
| 1 | The same after a stop and a start in EC2 | the same | **Yes**. The same disk, 45 and 44 lines |
| 1 | Starts with a path on the machine's own disk | none | **0 of 3** starts of `stored` |
| 2 | Ready after the worker is active again | 180 s | **31 s** after the reboot, **31 s** after the stop and start |
| 3 | EC2 shows a disk as detaching only after the worker has it mounted nowhere | all three | **All three**: 4.9 s, 15.5 s and 3.3 s after. Never busy |
| 4 | `available` after the last container, with the default | 120 s | **11 s**, and **7 s** for the app whose first new version failed |
| 4 | Gone after the last container, with `retain: false` | 180 s | **22 s** |
| 5 | Between the failed deploy and the good one, 199 s | attached, and written to every second | **Attached** in 100 of 100 answers. 187 lines without a missing number |
| 6 | The disk with the default, adopted by its app | the file and every line | **The same disk**, the SHA-256 and all 49 lines |

- [result.txt](assets/VVOL-010/result.txt) is what the check printed.
- [disks.tsv](assets/VVOL-010/disks.tsv) has every change of a disk, as EC2 showed it and as the worker had it mounted.
- [starts.tsv](assets/VVOL-010/starts.tsv) has what each container found behind its paths when it started.

## Negative control

The release build of 1.2.11 fails (1) after both restarts. `stored` started with both paths on the machine's own disk, with 0 of its
27 lines and without its files, and it was shown as ready ([result](assets/VVOL-010/control/result.txt),
[starts](assets/VVOL-010/control/starts.tsv)). It ran with the handler of 1.2.12, so only the program differs.

## How it was read

- **(1) the machine's own disk**: that disk is ext4 too, so the type does not tell them apart for /data. The check compares the
  serial number of the device behind /data in the running container with the ID of the volume, after each of the three starts.
- **(2) ready**: counted from the start of the daemon on the worker to the first moment that the cluster shows the pod as ready
  after the container has read /data. The container has little processor time and reads 64 MiB for each path, so the line about
  /shared came 57 s after the daemon.
- **(3) mounted nowhere**: on the machine and in every container. The worker was read once a second and EC2 asked every 2 s. For
  each of the three disks EC2 still answered `attached` to a question asked after the last mount was gone.
- **(5) every second**: the app waits 0.8 s after each line and writes it with fsync. The middle gap between two lines was 1.0 s,
  three of 186 were over 1.5 s, and the longest was 2.1 s. The check allows 3 s.
- **(6)**: a disk is adopted only while its app has no pod, so the check removed the app first.
- **A second worker**: the same machines also ran (2) and (5) of [VAWS-003](../../../../1.2.6-aws/daemon/evidence/aws/VAWS-003.md),
  which need one. The four apps of this record ran on the first worker the whole time.

## Before this run

Three rehearsals ran on earlier builds, and they are not attempts. The first, on `85abe44db`, did not pass (1): after the reboot
the recorder repeated old lines, and the check took them for new starts and went on too early. The cluster also said that the app
had run out of memory. Since then each start counts once, and the apps have 128 MiB instead of 24. The next two passed, on
`85abe44db` and on `5806b4ffe`, and the check did not change after them.

## Not observed

- The published image of the handler. This one was built from the same source.
- Other types of machine, and ARM.
- A worker that dies without a restart. [VAWS-003](../../../../1.2.6-aws/daemon/evidence/aws/VAWS-003.md) (3) asked that on 1.2.6.

## Again

The program that makes the machines and asks EC2 is not in this repository. The app, the reading of the mounts and the comparison
of the lines are in [helpers/shared](../../helpers/shared/), the same as on the laptop.
