# VVOL-007 · PASS

First attempt, 29 December 2026, on the final program of 1.2.12, built from `ffa9b08fa`. It took 558 s at a load of at most 2.1.
No shadow copy of Windows fell into it. Program, checks and laptop: [environment-laptop.txt](assets/environment-laptop.txt).

| Case | (1) containers and files in 120 s | (2) pending with the volume and the cause, limit 45 s | (3) ready after it is back, limit 150 s | (4) every line and the file |
| --- | --- | --- | --- | --- |
| Disk missing, machine restarted | none | from 1.1 s | 8.6 s | yes |
| Disk missing, container killed | none | from 0.6 s | 6.6 s | yes |
| Folder refused, machine restarted | none | from 0.1 s | 7.4 s | yes |
| Folder refused, container killed | none | from 0.6 s | 6.1 s | yes |

What the owner reads: `cannot mount volume data-0: disk vol-v007-1 is not attached to this machine (no device names it)`, and
`cannot mount volume shared: mount failed: mount.nfs4: access denied by server while mounting` with the address of the folder.

[output.txt](assets/VVOL-007/output.txt) is what the check printed, [starts.jsonl](assets/VVOL-007/starts.jsonl) what each container
found when it started.

## Negative control

1.2.11 fails (1) after the restart of the machine with the disk missing: the app ran without its disk, was shown as ready, and
left 4 files under the mounts ([control.txt](assets/VVOL-007/control.txt)).

## The fault that the rehearsals found

The record counts "from the moment the running container is killed" and says nothing about how long it ran before. An app that had just
come back from a missing volume, and lost it again, waited minutes for its next start on earlier builds.

| Build | (2) | (3) |
| --- | --- | --- |
| `6b971ec3f`, disk | **Failed**: `failed`, "container exited with code 137", until 119.5 s | **Failed**: the disk was mounted 255 s after it was back |
| `85abe44db`, disk and folder | **Failed** in the same way for all of the 120 s | Passed, because the next start happened to come soon |
| `5806b4ffe`, with the fix of #977 | Passed | Passed |

The check tries this on purpose. It killed the container 2.7 s and 3.0 s after the app was ready again, and stops without a verdict when
that takes more than 10 s. For a while it waited 75 s between the cases, which hid the fault. That pause was taken out before this run.

## How it was read

(2) is judged from 45 s on. In this run the pod showed the volume and the cause from the times in the table.

## Again

```sh
docs/testing/1.2.12-volumes/daemon/helpers/run.sh NCA OUT VVOL-007
```
