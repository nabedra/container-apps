# VVOL-009 · PASS on the second attempt

Two attempts on 29 December 2026 with the same check, on the final program of 1.2.12, built from `ffa9b08fa`. The first is a **FAIL** of
(3). Program, checks and laptop: [environment-laptop.txt](assets/environment-laptop.txt).

| | What | Limit | Attempt 1 | Attempt 2 |
| --- | --- | --- | --- | --- |
| 1 | Disks mounted nowhere when the detach was asked for | 14 of 14 | 14 | **14** |
| 2 | Asked once after the last container with the disk was gone, new pod not restarted | 60 s | at most 3.3 s | at most **2.2 s** |
| 3 | Longest time between two lines in the 3 minutes after the failed deploys, 2 apps | every second, read as at most 3 s | **7.8 s and 7.9 s** | **1.4 s and 1.4 s** |
| 3 | The same during the step and the 60 s, 2 apps | the same | 1.3 s and 1.5 s | **1.4 s and 1.3 s** |
| 3 | Requests to detach or delete in that time | none | 0 | **0** |
| 4 | Retained, no request to delete, clean for `e2fsck -n` | 7 of 7 | 7 | **7** |
| 4 | Adopted by its app again | every line | 43 lines | **45 lines** |
| 5 | With `retain: false`: one request to delete after the detach, then no longer listed | 7 of 7, 60 s | 7 | **7** |
| 6 | Requests while a program holds the disk for 120 s | none | 0 | **0** |
| 6 | Asked after the program ended | 60 s | 1.2 s | **3.7 s** |
| | Verdict | | **FAIL** | **PASS** |

In (6) the owner reads `the disk could not be unmounted on machine 0000000000000001: umount failed: umount: … target is busy`.

What the checks printed: [attempt 1](assets/VVOL-009/attempt-1.txt), [attempt 2](assets/VVOL-009/attempt-2.txt). What the provider was
asked, and when: [attempt 1](assets/VVOL-009/attempt-1-events.json), [attempt 2](assets/VVOL-009/attempt-2-events.json).

## Why the first attempt failed

The old pods of both apps stopped writing at the same moment, from 15:30:04.8 to 15:30:12.6 UTC, and again until 15:30:17.5
([every line around it](assets/VVOL-009/attempt-1-pause.tsv)). No line is missing. The disks stayed mounted in their pods, and nobody
was asked to detach or delete them.

**The likely cause is the laptop, not NCA.** Nobody reproduced it, so this rests on the times:

| UTC | |
| --- | --- |
| 15:30:01.2 | Windows starts the shadow copy of a scheduled restore point |
| 15:30:03.3 | The copy exists |
| 15:30:04.8 to 15:30:12.6 | Both pods write nothing |
| 15:30:14.6 to 15:30:17.5 | They write nothing again |
| 15:30:16.8 | The restore point is done |

- The disk of WSL is a file on the drive that was copied, and Windows holds back writes while it makes such a copy.
- The daemon logged nothing in that time.
- What reads the mounts, and does not wait for that disk, went on without a break.
- No such copy began during the second attempt, and neither the check nor the program changed between the two.

## Negative control

The build of `6b971ec3f`, whose `daemon/` is that of `8cd695fc1`, fails (1): all 4 disks were still mounted when the detach was asked for
([control.txt](assets/VVOL-009/control.txt)).

## How it was read

- (3) "writes to it every second": the app waits 0.8 s after each line and writes with fsync, so the check allows 3 s between two lines.
- (4) a disk is adopted only while its app has no pod, so the check removed the app first. The refusal does not say why, which is an
  open point after 1.2.12.

## Again

```sh
docs/testing/1.2.12-volumes/daemon/helpers/run.sh NCA OUT VVOL-009
```
